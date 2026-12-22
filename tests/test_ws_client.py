"""Unit tests for RFC 6455 client, SSRF guards, lifecycle, and control interlocks."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for p in (ROOT, TESTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import creality_cfs_control_plugin as plugin
from mock_ws_server import MockWsServer, build_server_frame, json_frame


def _patch_loopback():
    """Allow loopback ONLY inside tests so MockWsServer on 127.0.0.1 is reachable."""
    orig_parse = plugin.parse_printer_host

    def fake_parse(raw: str):
        if raw == "192.168.1.50":
            return plugin.ParsedHost("127.0.0.1", False)
        if raw == "192.168.1.51":
            return plugin.ParsedHost("127.0.0.1", False)
        return orig_parse(raw)

    return (
        mock.patch.object(plugin, "is_rfc1918_ipv4", return_value=True),
        mock.patch.object(plugin, "parse_printer_host", side_effect=fake_parse),
    )


class TestHostAndFraming(unittest.TestCase):
    def test_host_validation_accepts_lan_and_mdns(self) -> None:
        self.assertEqual(plugin.parse_printer_host("192.168.1.50").host, "192.168.1.50")
        self.assertEqual(plugin.parse_printer_host("10.0.0.12:7125").host, "10.0.0.12")
        self.assertEqual(plugin.parse_printer_host("http://172.16.0.9:4408/").host, "172.16.0.9")
        self.assertEqual(plugin.parse_printer_host("printer.local").host, "printer.local")

    def test_host_validation_blocks_unsafe_targets(self) -> None:
        for bad in (
            "127.0.0.1",
            "169.254.1.10",
            "8.8.8.8",
            "224.0.0.1",
            "100.64.0.1",
            "172.32.0.1",
            "localhost",
            "localhost.local",
            "192.168.1.50\r\nX-Evil: 1",
            "192.168.1.50 foo",
            "[::1]",
            "user@192.168.1.50",
            "ftp://192.168.1.50",
        ):
            with self.assertRaises(plugin.HostValidationError, msg=f"Should reject {bad!r}"):
                plugin.parse_printer_host(bad)

    def test_accept_key_rfc6455_vector(self) -> None:
        self.assertEqual(
            plugin.compute_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_masking_and_fragmentation_with_interleaved_ping(self) -> None:
        key = os.urandom(4)
        payload = os.urandom(70000)
        self.assertEqual(plugin.apply_mask(plugin.apply_mask(payload, key), key), payload)

        parser = plugin.FrameParser()
        asm = plugin.MessageAssembler()
        stream = (
            plugin.build_frame(plugin.OP_TEXT, b"hello", fin=False)
            + plugin.build_frame(plugin.OP_PING, b"p")
            + plugin.build_frame(plugin.OP_CONT, b" world", fin=True)
        )
        parser.feed(stream[:4])
        self.assertIsNone(parser.next_frame())
        parser.feed(stream[4:])

        events = []
        while (frame := parser.next_frame()) is not None:
            if frame.opcode == plugin.OP_PING:
                events.append(("ping", frame.payload))
                continue
            done = asm.add(frame)
            if done:
                events.append(("msg", done[1].decode("utf-8")))
        self.assertEqual(events, [("ping", b"p"), ("msg", "hello world")])

    def test_frame_size_cap_rejected(self) -> None:
        parser = plugin.FrameParser(max_frame_bytes=64)
        parser.feed(build_server_frame(plugin.OP_TEXT, b"x" * 65))
        with self.assertRaises(plugin.WebSocketProtocolError) as ctx:
            parser.next_frame()
        self.assertEqual(ctx.exception.close_code, plugin.CLOSE_TOO_BIG)


class TestWebSocketClientLoopback(unittest.TestCase):
    def test_rejects_bad_accept_key_and_oversized_header(self) -> None:
        p1, p2 = _patch_loopback()
        with p1, p2:
            with MockWsServer(bad_accept=True) as srv:
                ws = plugin.CfsWebSocket("192.168.1.50", srv.port)
                with self.assertRaises(plugin.WebSocketHandshakeError):
                    ws.connect()

            with MockWsServer(oversized_header=True) as srv:
                ws = plugin.CfsWebSocket("192.168.1.50", srv.port)
                with self.assertRaises(plugin.WebSocketHandshakeError):
                    ws.connect()

            with MockWsServer(extra_header="Sec-WebSocket-Extensions: permessage-deflate\r\n") as srv:
                ws = plugin.CfsWebSocket("192.168.1.50", srv.port)
                with self.assertRaises(plugin.WebSocketHandshakeError):
                    ws.connect()

    def test_post_connect_getpeername_blocks_non_private_peer(self) -> None:
        # Only patch parse_printer_host so is_rfc1918_ipv4 still blocks 127.0.0.1.
        orig_parse = plugin.parse_printer_host
        with mock.patch.object(
            plugin,
            "parse_printer_host",
            side_effect=lambda raw: plugin.ParsedHost("127.0.0.1", False) if raw == "192.168.1.50" else orig_parse(raw),
        ):
            with MockWsServer() as srv:
                ws = plugin.CfsWebSocket("192.168.1.50", srv.port)
                with self.assertRaises(plugin.HostBlockedError):
                    ws.connect()

    def test_leftover_bytes_heartbeat_and_clean_close(self) -> None:
        frames = [
            json_frame({"state": 0, "nozzleTemp": "21.0"}),
            json_frame({"ModeCode": "heart_beat"}),
        ]
        p1, p2 = _patch_loopback()
        with p1, p2, MockWsServer(initial_frames=frames) as srv:
            events: list[tuple[str, str]] = []
            mgr = plugin.PrinterManager(
                lambda k: events.append(("state", k)),
                lambda k, s, msg: events.append(("status", s)),
            )
            mgr.update_printers(plugin.PluginSettings(ws_port=srv.port), [], ("K2 Pro", "192.168.1.50"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and "ok" not in srv.received_texts:
                time.sleep(0.05)

            view = mgr.view()
            self.assertEqual(view["connection"]["status"], plugin.CONN_LIVE)
            self.assertEqual(view["printer"]["status"]["state_label"], "Idle")
            self.assertIn("ok", srv.received_texts)
            self.assertTrue(any('"boxsInfo":1' in t for t in srv.received_texts))
            mgr.shutdown()
            time.sleep(0.1)
            self.assertIn(plugin.CLOSE_NORMAL, srv.close_codes)
            alive = [t.name for t in threading.enumerate() if t.name.startswith("cfs-ws")]
            self.assertEqual(alive, [])

    def test_single_socket_lifecycle_on_tab_switch(self) -> None:
        p1, p2 = _patch_loopback()
        with p1, p2, MockWsServer(initial_frames=[json_frame({"state": 0})]) as srv:
            mgr = plugin.PrinterManager(lambda k: None, lambda k, s, m: None)
            settings = plugin.PluginSettings(ws_port=srv.port)
            mgr.update_printers(
                settings,
                [("Printer B", "192.168.1.51")],
                ("Printer A", "192.168.1.50"),
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and srv.connections < 1:
                time.sleep(0.05)
            # Only one socket opened even with two printer tabs configured.
            self.assertEqual(srv.connections, 1)
            mgr.shutdown()


class TestControlInterlocks(unittest.TestCase):
    def _ready_state(self, printer_state: int = 0) -> plugin.CfsState:
        st = plugin.CfsState()
        st.apply_message({"state": printer_state, "feedState": 0, "deviceState": 0})
        st.apply_message({"boxConfig": {"autoRefill": 1, "cAutoFeed": 1, "cSelfTest": 0, "cAutoUpdateFilament": 0}})
        st.apply_message(
            {
                "boxsInfo": {
                    "enable": 1,
                    "materialBoxs": [
                        {
                            "id": 1,
                            "state": 1,
                            "type": 0,
                            "materials": [
                                {"id": 0, "type": "PLA", "vendor": "Generic", "color": "#0112233", "editStatus": 0},
                                {"id": 1, "type": "PETG", "vendor": "Generic", "color": "#0ffffff", "editStatus": 1},
                            ],
                        }
                    ],
                }
            }
        )
        return st

    def test_disabled_and_busy_and_unknown_blocked(self) -> None:
        st = self._ready_state(0)
        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command("box_config", {"key": "autoRefill", "value": 0}, st, enable_controls=False)
        self.assertEqual(ctx.exception.code, "controls_disabled")

        printing = self._ready_state(1)
        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command("box_config", {"key": "autoRefill", "value": 0}, printing, enable_controls=True)
        self.assertEqual(ctx.exception.code, "printer_busy")

        unknown = plugin.CfsState()
        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command("feed", {}, unknown, enable_controls=True)
        self.assertEqual(ctx.exception.code, "state_unknown")

    def test_feed_modify_and_box_config_validation(self) -> None:
        st = self._ready_state(0)
        cmd = plugin.build_control_command(
            "feed",
            {"box_id": 1, "material_id": 0, "direction": "load", "confirmed": True},
            st,
            enable_controls=True,
        )
        self.assertEqual(cmd, {"method": "set", "params": {"feedInOrOut": {"boxId": 1, "materialId": 0, "isFeed": 1}}})

        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command(
                "feed", {"box_id": 1, "material_id": 0, "direction": "load", "confirmed": False}, st, enable_controls=True
            )
        self.assertEqual(ctx.exception.code, "confirmation_required")

        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command(
                "modify_material",
                {"box_id": 1, "material_id": 0, "color": "#FF0000", "type": "PLA"},
                st,
                enable_controls=True,
            )
        self.assertEqual(ctx.exception.code, "rfid_locked")

        ok_mod = plugin.build_control_command(
            "modify_material",
            {"box_id": 1, "material_id": 1, "color": "#FF0000", "type": "PLA"},
            st,
            enable_controls=True,
        )
        self.assertEqual(ok_mod["params"]["modifyMaterial"]["color"], "#0ff0000")

        with self.assertRaises(plugin.ControlError) as ctx:
            plugin.build_control_command("box_config", {"key": "cSelfTest", "value": 1}, st, enable_controls=True)
        self.assertEqual(ctx.exception.code, "invalid_params")

    def test_session_controls_toggle_through_python_gate(self) -> None:
        p1, p2 = _patch_loopback()
        with p1, p2, MockWsServer(initial_frames=[json_frame({"state": 0, "feedState": 0, "deviceState": 0})]) as srv:
            mgr = plugin.PrinterManager(lambda k: None, lambda k, s, m: None)
            mgr.update_printers(plugin.PluginSettings(ws_port=srv.port), [], ("K2 Pro", "192.168.1.50"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                conn = mgr.connection()
                if conn is not None and conn.status == plugin.CONN_LIVE and conn.state.has_status:
                    break
                time.sleep(0.05)

            conn = mgr.connection()
            assert conn is not None
            conn.state.apply_message({"boxConfig": {"autoRefill": 1, "cAutoFeed": 1, "cSelfTest": 0, "cAutoUpdateFilament": 0}})

            # Default is locked (enable_controls: false).
            self.assertFalse(mgr.controls_enabled())
            self.assertFalse(mgr.view()["enable_controls"])
            with self.assertRaises(plugin.ControlError) as ctx:
                mgr.send_control("box_config", {"key": "autoRefill", "value": 0})
            self.assertEqual(ctx.exception.code, "controls_disabled")

            # Strict bool required.
            self.assertFalse(mgr.set_session_controls("yes"))
            self.assertFalse(mgr.controls_enabled())

            # Unlock for session -> write succeeds while idle.
            self.assertTrue(mgr.set_session_controls(True))
            self.assertTrue(mgr.controls_enabled())
            view = mgr.view()
            self.assertTrue(view["enable_controls"])
            self.assertTrue(view["session_override"])
            payload = mgr.send_control("box_config", {"key": "autoRefill", "value": 0})
            self.assertEqual(payload["params"]["boxConfig"]["autoRefill"], 0)

            # PRINTING interlock still blocks writes even when unlocked.
            conn.state.apply_message({"state": 1})
            with self.assertRaises(plugin.ControlError) as ctx:
                mgr.send_control("box_config", {"key": "autoRefill", "value": 1})
            self.assertEqual(ctx.exception.code, "printer_busy")

            # Re-locking blocks writes again even when idle.
            conn.state.apply_message({"state": 0})
            self.assertTrue(mgr.set_session_controls(False))
            self.assertFalse(mgr.controls_enabled())
            with self.assertRaises(plugin.ControlError) as ctx:
                mgr.send_control("box_config", {"key": "autoRefill", "value": 1})
            self.assertEqual(ctx.exception.code, "controls_disabled")
            mgr.shutdown()

    def test_multi_cfs_write_routing_box_id_3_and_4(self) -> None:
        fixture_path = TESTS_DIR / "fixtures" / "multi_cfs_sample.json"
        import json
        with fixture_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        st = plugin.CfsState()
        st.apply_message({"state": 0, "feedState": 0, "deviceState": 0})
        st.apply_message(data)

        mod3 = plugin.build_control_command(
            "modify_material",
            {"box_id": 3, "material_id": 2, "color": "#336699", "type": "PLA"},
            st,
            enable_controls=True,
        )
        self.assertEqual(mod3["params"]["modifyMaterial"]["boxId"], 3)
        self.assertEqual(mod3["params"]["modifyMaterial"]["id"], 2)

        feed4 = plugin.build_control_command(
            "feed",
            {"box_id": 4, "material_id": 1, "direction": "load", "confirmed": True},
            st,
            enable_controls=True,
        )
        self.assertEqual(
            feed4["params"]["feedInOrOut"],
            {"boxId": 4, "materialId": 1, "isFeed": 1},
        )


if __name__ == "__main__":
    unittest.main()

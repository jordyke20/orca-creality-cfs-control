"""Unit tests for Creality CFS protocol parsing and config validation."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import creality_cfs_control_plugin as plugin

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "k2pro_box_sample.json"
MULTI_FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "multi_cfs_sample.json"


class TestParser(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with FIXTURE_PATH.open("r", encoding="utf-8") as fh:
            cls.fixture = json.load(fh)

    def test_fixture_boxs_info_and_status(self) -> None:
        state = plugin.CfsState()
        self.assertTrue(state.apply_message(self.fixture["statusSnippet"]))
        self.assertTrue(state.apply_message({"boxsInfo": self.fixture["boxsInfo"]}))
        self.assertTrue(state.apply_message({"boxConfig": self.fixture["boxConfig"]}))
        self.assertTrue(state.apply_message({"boxState": self.fixture["boxState"]}))

        snap = state.snapshot()
        self.assertTrue(snap["boxes_received"])
        self.assertTrue(snap["cfs_enabled"])
        self.assertEqual(snap["status"]["state_label"], "Complete")
        self.assertFalse(snap["status"]["busy"])
        self.assertEqual(len(snap["units"]), 1)

        unit = snap["units"][0]
        self.assertEqual(unit["box_id"], 1)
        self.assertEqual(unit["name"], "CFS #1")
        self.assertTrue(unit["connected"])
        self.assertEqual(unit["temp_c"], 13.0)
        self.assertEqual(unit["humidity"], 34.0)  # updated by boxState push
        self.assertEqual(unit["humidity_level"], "dry")
        self.assertIsNone(unit["error_code"])

        slots = unit["slots"]
        self.assertEqual(len(slots), 4)
        self.assertEqual(slots[0]["label"], "1A")
        self.assertEqual(slots[0]["tool"], "T1A")
        self.assertEqual(slots[0]["color"], "#F7B30F")
        self.assertTrue(slots[0]["rfid_locked"])
        self.assertFalse(slots[0]["editable"])
        self.assertEqual(slots[0]["percent"], 75)

        # Slot 1D is non-RFID (editStatus == 1)
        self.assertEqual(slots[3]["label"], "1D")
        self.assertEqual(slots[3]["color"], "#000000")
        self.assertFalse(slots[3]["rfid_locked"])
        self.assertTrue(slots[3]["editable"])
        self.assertIsNone(slots[3]["percent"])

        ext = snap["external"]
        self.assertIsNotNone(ext)
        self.assertEqual(ext["label"], "EXT")
        self.assertTrue(ext["empty"])
        self.assertTrue(ext["editable"])

        self.assertEqual(
            snap["box_config"],
            {"autoRefill": 1, "cAutoFeed": 1, "cSelfTest": 0, "cAutoUpdateFilament": 0},
        )

    def test_zero_and_four_cfs_units(self) -> None:
        empty = plugin.parse_boxs_info({"enable": 0, "materialBoxs": []})
        self.assertEqual(empty["units"], [])
        self.assertIsNone(empty["external"])
        self.assertFalse(empty["enabled"])

        boxes = [
            {
                "id": i,
                "state": 1,
                "type": 0,
                "temp": 20 + i,
                "humidity": 30 + i * 15,
                "errCode": "FH2853" if i == 4 else 0,
                "materials": [{"id": 0, "type": "PLA", "color": "#0112233", "editStatus": 1}],
            }
            for i in range(1, 6)  # 5th unit must be capped at MAX_CFS_UNITS=4
        ]
        parsed = plugin.parse_boxs_info({"enable": 1, "materialBoxs": boxes})
        self.assertEqual(len(parsed["units"]), 4)
        self.assertEqual(parsed["units"][0]["humidity_level"], "moderate")
        self.assertEqual(parsed["units"][1]["humidity_level"], "moderate")
        self.assertEqual(parsed["units"][2]["humidity_level"], "humid")
        self.assertEqual(parsed["units"][3]["error_code"], "FH2853")

    def test_multi_cfs_fixture_sorting_labels_and_states(self) -> None:
        with MULTI_FIXTURE_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        parsed = plugin.parse_boxs_info(data["boxsInfo"])
        units = parsed["units"]
        self.assertEqual([u["box_id"] for u in units], [1, 2, 3, 4])
        self.assertIsNotNone(parsed["external"])
        self.assertEqual(parsed["external"]["box_id"], 0)
        self.assertEqual(parsed["external"]["label"], "EXT")

        labels = [s["label"] for u in units for s in u["slots"]]
        tools = [s["tool"] for u in units for s in u["slots"]]
        self.assertEqual(len(labels), 16)
        self.assertEqual(labels[0], "1A")
        self.assertEqual(labels[-1], "4D")
        self.assertFalse(any(t.startswith("T0") for t in tools))

        # Unit 2 offline, unit 3 half-empty, unit 4 sensor error FH2853
        self.assertFalse(units[1]["connected"])
        self.assertEqual(sum(1 for s in units[2]["slots"] if s["empty"]), 2)
        self.assertEqual(units[3]["error_code"], "FH2853")
        self.assertEqual(units[3]["humidity_level"], "humid")

    def test_hex_color_normalization_and_rejection(self) -> None:
        self.assertEqual(plugin.normalize_hex_color("#0f7b30f"), "#F7B30F")
        self.assertEqual(plugin.normalize_hex_color("0FFFFFF"), "#FFFFFF")
        self.assertEqual(plugin.normalize_hex_color("#0000000"), "#000000")
        self.assertEqual(plugin.normalize_hex_color("#ab12cd"), "#AB12CD")
        for bad in ("#1ffffff", "#abc", "red", "url(x)", "#GGGGGG", "", None, 123):
            self.assertIsNone(plugin.normalize_hex_color(bad), f"Expected None for {bad!r}")

    def test_material_catalog_handles_firmware_typo(self) -> None:
        catalog = plugin.parse_material_catalog(
            [
                {"base": {"id": "01001", "brand": "Creality", "name": "Hyper PLA", "meterialType": "pla", "minTemp": 190, "maxTemp": 240}},
                {"base": {"id": "01001", "brand": "Dup", "name": "Dup", "meterialType": "PLA"}},  # deduped
                {"base": {"id": "bad id", "brand": "X", "name": "X", "meterialType": "PLA"}},  # rejected
                {"base": {"id": "02002", "brand": "Generic", "name": "PETG", "materialType": "PETG", "minTemp": 220, "maxTemp": 260}},
            ]
        )
        self.assertEqual(len(catalog), 2)
        self.assertEqual([c["id"] for c in catalog], ["02002", "01001"])
        self.assertEqual(catalog[1]["type"], "PLA")

    def test_config_validation_per_field_fallback(self) -> None:
        settings, errors = plugin.parse_and_validate_config(
            json.dumps(
                {
                    "printer_ip": "8.8.8.8",
                    "ws_port": "invalid",
                    "ws_path": "no-slash",
                    "enable_controls": "yes",
                    "refresh_throttle_ms": 10,
                    "auto_reconnect": False,
                    "extra_printers": [
                        "192.168.1.60",
                        {"name": "Second K2", "host": "k2-second.local"},
                        "127.0.0.1",
                    ],
                }
            )
        )
        self.assertEqual(settings.printer_ip, "")
        self.assertEqual(settings.ws_port, 9999)
        self.assertEqual(settings.ws_path, "/")
        self.assertFalse(settings.enable_controls)
        self.assertEqual(settings.refresh_throttle_ms, 500)
        self.assertFalse(settings.auto_reconnect)
        self.assertEqual(len(settings.extra_printers), 2)
        self.assertEqual(settings.extra_printers[1].label, "Second K2")
        self.assertGreaterEqual(len(errors), 5)

    def test_redaction(self) -> None:
        data = {
            "sn": "ABC123",
            "macAddr": "AA:BB:CC:DD:EE:FF",
            "ip": "192.168.1.50",
            "wifiSsid": "MyNet",
            "device_id": "dev-1",
            "user_id": "usr-1",
            "description": "See 192.168.1.50 or aa:bb:cc:dd:ee:ff",
            "ship": "ok",
        }
        redacted = plugin.redact(data)
        self.assertEqual(redacted["sn"], plugin.REDACTED)
        self.assertEqual(redacted["macAddr"], plugin.REDACTED)
        self.assertEqual(redacted["ip"], plugin.REDACTED)
        self.assertEqual(redacted["wifiSsid"], plugin.REDACTED)
        self.assertEqual(redacted["device_id"], plugin.REDACTED)
        self.assertEqual(redacted["user_id"], plugin.REDACTED)
        self.assertEqual(redacted["description"], "See [IP] or [MAC]")
        self.assertEqual(redacted["ship"], "ok")


if __name__ == "__main__":
    unittest.main()

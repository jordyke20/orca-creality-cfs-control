#!/usr/bin/env python3
"""Read-only Creality CFS WebSocket (:9999) discovery probe.

Pure Python standard library RFC 6455 plain ``ws://`` client used to capture
redacted protocol samples from a local Creality printer. Sends only read-only
``get`` queries (no ``set`` commands) and answers ``heart_beat`` with ``ok``
unless ``--passive`` is supplied.

Usage:
    python tests/probe_9999.py --ip 192.168.1.50 --duration 12 --out probe.json
    python tests/probe_9999.py --ip 192.168.1.50 --check-moonraker
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import struct
import sys
import time
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HEADER_BYTES = 16 * 1024
MAX_FRAME_BYTES = 4 * 1024 * 1024
READ_ONLY_GET_KEYS = ("boxsInfo", "boxConfig", "reqMaterials", "colorMatch")

SENSITIVE_KEY_TOKENS = (
    "sn",
    "mac",
    "ip",
    "token",
    "secret",
    "passw",
    "ssid",
    "wifi",
    "uuid",
    "device_id",
    "user_id",
)

IPV4_VALUE_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
MAC_VALUE_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")


def is_allowed_lan_ip(ip_str: str) -> bool:
    """Allow only RFC 1918 private IPv4 addresses (reject loopback/link-local/public)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return False
    return addr.is_private


def validate_host(raw_host: str) -> str:
    """Validate an RFC 1918 IPv4 address or .local mDNS hostname."""
    if not raw_host or any(ch in raw_host for ch in ("\r", "\n", "\t", " ", "/", "\\")):
        raise ValueError(f"Invalid host string: {raw_host!r}")
    host = raw_host.strip().rstrip(".")
    if host.lower().endswith(".local"):
        if not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.local", host):
            raise ValueError(f"Invalid .local hostname: {raw_host!r}")
        return host
    if not is_allowed_lan_ip(host):
        raise ValueError(f"Host must be an RFC 1918 private IPv4 or .local hostname: {raw_host!r}")
    return host


def is_sensitive_key(key: str) -> bool:
    """Return True if a JSON key name matches sensitive field tokens."""
    low = key.lower()
    for token in SENSITIVE_KEY_TOKENS:
        if token == "sn":
            if low in ("sn", "serial", "serialnumber", "serial_number") or low.endswith("_sn"):
                return True
        elif token == "ip":
            if low in ("ip", "ipaddr", "ip_addr", "ipv4", "ipaddress", "host") or low.endswith("_ip"):
                return True
        elif token in low:
            return True
    return False


def redact_value(value: Any, key: str = "") -> Any:
    """Recursively redact sensitive keys, IPv4 addresses, and MAC addresses."""
    if key and is_sensitive_key(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): redact_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        text = MAC_VALUE_RE.sub("[MAC]", value)
        text = IPV4_VALUE_RE.sub("[IP]", text)
        return text
    return value


class StdlibWebSocketClient:
    """Minimal RFC 6455 plain ws:// client using only Python stdlib."""

    def __init__(self, host: str, port: int = 9999, path: str = "/", timeout: float = 5.0) -> None:
        self.host = validate_host(host)
        self.port = int(port)
        self.path = path if path.startswith("/") else f"/{path}"
        if any(ch in self.path for ch in ("\r", "\n", " ")):
            raise ValueError("Invalid WebSocket path")
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def connect(self) -> str:
        """Open TCP socket, verify peer IP, and perform RFC 6455 Upgrade handshake."""
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            peer_ip = sock.getpeername()[0]
            if not is_allowed_lan_ip(peer_ip):
                raise PermissionError(f"Blocked non-private peer address after connect: {peer_ip}")
            sock.settimeout(self.timeout)

            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            host_header = f"{self.host}:{self.port}" if self.port != 80 else self.host
            request = (
                f"GET {self.path} HTTP/1.1\r\n"
                f"Host: {host_header}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            )
            sock.sendall(request.encode("ascii"))

            header_bytes = self._read_http_headers(sock)
            lines = header_bytes.decode("latin-1").split("\r\n")
            if not lines or " 101 " not in lines[0]:
                status = lines[0] if lines else "<empty>"
                raise ConnectionError(f"WebSocket upgrade rejected: {status}")

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() != "websocket":
                raise ConnectionError("Missing Upgrade: websocket header")
            if "upgrade" not in headers.get("connection", "").lower():
                raise ConnectionError("Missing Connection: Upgrade header")
            if headers.get("sec-websocket-accept") != expected_accept:
                raise ConnectionError("Invalid Sec-WebSocket-Accept value")

            self._sock = sock
            return "[IP]"
        except Exception:
            sock.close()
            raise

    def _read_http_headers(self, sock: socket.socket) -> bytes:
        raw = bytearray()
        while True:
            idx = raw.find(b"\r\n\r\n")
            if idx != -1:
                header_end = idx + 4
                leftover = bytes(raw[header_end:])
                self._buf.extend(leftover)
                return bytes(raw[:idx])
            if len(raw) >= MAX_HEADER_BYTES:
                raise ValueError("HTTP upgrade response headers exceeded 16 KiB limit")
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("Socket closed during WebSocket handshake")
            raw.extend(chunk)

    def _recv_exact(self, count: int) -> bytes:
        if self._sock is None:
            raise ConnectionError("WebSocket is not connected")
        while len(self._buf) < count:
            chunk = self._sock.recv(max(4096, count - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket connection closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise ConnectionError("WebSocket is not connected")
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask_key = os.urandom(4)
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        """Send a masked UTF-8 text frame."""
        self._send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, payload: bytes = b"") -> None:
        """Send a masked Pong control frame."""
        self._send_frame(0xA, payload[:125])

    def close(self, code: int = 1000) -> None:
        """Send a Close frame and close the underlying TCP socket."""
        if self._sock is not None:
            try:
                self._send_frame(0x8, struct.pack("!H", code))
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def recv_text(self) -> str | None:
        """Receive the next complete text message, handling fragmentation and control frames."""
        fragments: list[bytes] = []
        in_fragment = False
        total_len = 0

        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            if length > MAX_FRAME_BYTES:
                raise ValueError(f"Frame exceeded {MAX_FRAME_BYTES} byte limit")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                return None
            if opcode == 0x9:  # Ping
                self.send_pong(payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2):  # Text / Binary start
                if in_fragment:
                    raise ValueError("Unexpected new data frame inside fragmented message")
                fragments = [payload]
                total_len = len(payload)
                if fin:
                    return payload.decode("utf-8", errors="replace")
                in_fragment = True
            elif opcode == 0x0:  # Continuation
                if not in_fragment:
                    raise ValueError("Unexpected continuation frame")
                total_len += len(payload)
                if total_len > MAX_FRAME_BYTES:
                    raise ValueError(f"Reassembled message exceeded {MAX_FRAME_BYTES} byte limit")
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
            else:
                raise ValueError(f"Unsupported WebSocket opcode: {opcode}")


def check_moonraker(host: str) -> dict[str, Any]:
    """Perform read-only HTTP GET on :4408 and :7125 for /printer/objects/query?box."""
    results: dict[str, Any] = {}
    for port in (4408, 7125):
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(host, port, timeout=4.0)
            conn.connect()
            peer_ip = conn.sock.getpeername()[0] if conn.sock else ""
            if not is_allowed_lan_ip(peer_ip):
                results[str(port)] = {"error": "blocked non-private peer"}
                continue
            conn.request("GET", "/printer/objects/query?box")
            resp = conn.getresponse()
            body = resp.read(256 * 1024).decode("utf-8", errors="replace")
            if resp.status == 200:
                try:
                    parsed = json.loads(body)
                    results[str(port)] = {"status": resp.status, "data": redact_value(parsed)}
                except json.JSONDecodeError:
                    results[str(port)] = {"status": resp.status, "raw_len": len(body)}
            else:
                results[str(port)] = {"status": resp.status}
        except OSError as exc:
            results[str(port)] = {"error": type(exc).__name__}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Creality :9999 WebSocket discovery probe")
    parser.add_argument("--ip", required=True, help="Printer RFC 1918 IPv4 or .local hostname (e.g. 192.168.1.50)")
    parser.add_argument("--port", type=int, default=9999, help="WebSocket port (default: 9999)")
    parser.add_argument("--path", default="/", help="WebSocket path (default: /)")
    parser.add_argument("--duration", type=float, default=12.0, help="Capture duration in seconds (default: 12)")
    parser.add_argument("--passive", action="store_true", help="Do not reply to heart_beat or send get queries")
    parser.add_argument("--out", default="", help="Optional path to save redacted JSON capture")
    parser.add_argument("--check-moonraker", action="store_true", help="Also query :4408 and :7125 read-only")
    args = parser.parse_args()

    try:
        host = validate_host(args.ip)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    client = StdlibWebSocketClient(host=host, port=args.port, path=args.path, timeout=3.0)
    messages: list[dict[str, Any]] = []
    top_keys: set[str] = set()
    heartbeats = 0
    sent_gets: list[str] = []

    try:
        print(f"Connecting to ws://<host>:{args.port}{args.path} ...")
        client.connect()
        print("Connected.")

        if not args.passive:
            for key in READ_ONLY_GET_KEYS:
                payload = json.dumps({"method": "get", "params": {key: 1}})
                client.send_text(payload)
                sent_gets.append(key)
            print(f"Sent read-only get queries: {', '.join(sent_gets)}")

        deadline = time.monotonic() + max(1.0, args.duration)
        while time.monotonic() < deadline:
            try:
                raw = client.recv_text()
            except socket.timeout:
                continue
            if raw is None:
                print("Server closed WebSocket connection.")
                break

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                messages.append({"non_json_len": len(raw)})
                continue

            if isinstance(data, dict):
                top_keys.update(str(k) for k in data.keys())
                if (
                    not args.passive
                    and (
                        data.get("ModeCode") == "heart_beat"
                        or data.get("method") == "heart_beat"
                        or "heart_beat" in data
                    )
                ):
                    heartbeats += 1
                    client.send_text(json.dumps({"ModeCode": "heart_beat", "msg": "ok"}))
                    continue

            messages.append(redact_value(data))
    except (OSError, ValueError, ConnectionError, PermissionError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close(1000)

    report: dict[str, Any] = {
        "port": args.port,
        "path": args.path,
        "passive": args.passive,
        "heartbeats_replied": heartbeats,
        "sent_get_queries": sent_gets,
        "unique_top_level_keys": sorted(top_keys),
        "message_count": len(messages),
        "messages": messages,
    }

    if args.check_moonraker:
        report["moonraker_check"] = check_moonraker(host)

    print(f"Heartbeats replied: {heartbeats}")
    print(f"Messages captured:  {len(messages)}")
    print(f"Unique top keys:    {', '.join(sorted(top_keys)) or '(none)'}")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
        print(f"Saved redacted capture to: {args.out}")
    else:
        print(json.dumps(report, indent=2, ensure_ascii=False)[:4000])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

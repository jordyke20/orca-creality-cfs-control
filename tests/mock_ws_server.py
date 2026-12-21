"""Loopback RFC 6455 mock WebSocket server for unit tests.

Pure Python standard library test helper; binds exclusively to ``127.0.0.1:0``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def build_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """Encode an unmasked RFC 6455 server frame."""
    header = bytearray([(0x80 if fin else 0) | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 1 << 16:
        header.append(126)
        header += struct.pack("!H", length)
    else:
        header.append(127)
        header += struct.pack("!Q", length)
    return bytes(header) + payload


def decode_client_frame(buf: bytearray) -> tuple[bool, int, bytes] | None:
    """Decode one masked client frame from ``buf`` if complete."""
    if len(buf) < 2:
        return None
    b1, b2 = buf[0], buf[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    pos = 2
    if length == 126:
        if len(buf) < 4:
            return None
        (length,) = struct.unpack_from("!H", buf, 2)
        pos = 4
    elif length == 127:
        if len(buf) < 10:
            return None
        (length,) = struct.unpack_from("!Q", buf, 2)
        pos = 10
    mask = b""
    if masked:
        if len(buf) < pos + 4:
            return None
        mask = bytes(buf[pos : pos + 4])
        pos += 4
    if len(buf) < pos + length:
        return None
    payload = bytes(buf[pos : pos + length])
    del buf[: pos + length]
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


class MockWsServer:
    """Single-shot or multi-connection loopback mock WebSocket server."""

    def __init__(
        self,
        *,
        initial_frames: list[bytes] | None = None,
        bad_accept: bool = False,
        reject_status: str = "",
        oversized_header: bool = False,
        extra_header: str = "",
    ) -> None:
        self.initial_frames = list(initial_frames or [])
        self.bad_accept = bad_accept
        self.reject_status = reject_status
        self.oversized_header = oversized_header
        self.extra_header = extra_header
        self.received_frames: list[tuple[int, bytes]] = []
        self.received_texts: list[str] = []
        self.close_codes: list[int] = []
        self.connections: int = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port: int = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._clients: list[socket.socket] = []

    def start(self) -> "MockWsServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            clients = list(self._clients)
        for cli in clients:
            try:
                cli.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "MockWsServer":
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.connections += 1
                self._clients.append(cli)
            t = threading.Thread(target=self._serve_client, args=(cli,), daemon=True)
            t.start()

    def _serve_client(self, cli: socket.socket) -> None:
        try:
            cli.settimeout(2.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = cli.recv(4096)
                if not chunk:
                    return
                req += chunk
            headers = {}
            for line in req.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            ws_key = headers.get("sec-websocket-key", "")
            accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            if self.bad_accept:
                accept = "INVALID_ACCEPT_VALUE=="

            if self.reject_status:
                cli.sendall(f"HTTP/1.1 {self.reject_status}\r\nContent-Length: 0\r\n\r\n".encode("ascii"))
                return

            if self.oversized_header:
                pad = "X" * (18 * 1024)
                cli.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n"
                        f"X-Pad: {pad}\r\n\r\n"
                    ).encode("ascii")
                )
                return

            response = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                f"{self.extra_header}"
                "\r\n"
            ).encode("ascii")
            if self.initial_frames:
                # Coalesce initial frames into the same send to test leftover bytes.
                response += b"".join(self.initial_frames)
            cli.sendall(response)

            buf = bytearray()
            while not self._stop.is_set():
                try:
                    chunk = cli.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while True:
                    decoded = decode_client_frame(buf)
                    if decoded is None:
                        break
                    _, opcode, payload = decoded
                    with self._lock:
                        self.received_frames.append((opcode, payload))
                        if opcode == 0x1:
                            self.received_texts.append(payload.decode("utf-8", errors="replace"))
                    if opcode == 0x9:  # Ping -> Pong
                        cli.sendall(build_server_frame(0xA, payload))
                    elif opcode == 0x8:  # Close
                        code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                        with self._lock:
                            self.close_codes.append(code)
                        cli.sendall(build_server_frame(0x8, struct.pack("!H", code)))
                        return
        except OSError:
            pass
        finally:
            try:
                cli.close()
            except OSError:
                pass


def json_frame(payload: Any) -> bytes:
    """Helper returning an unmasked text frame containing compact JSON."""
    return build_server_frame(0x1, json.dumps(payload, separators=(",", ":")).encode("utf-8"))

# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Creality CFS Control"
# description = "Live Creality CFS (Creality Filament System) status and guarded controls for OrcaSlicer via the printer's local WebSocket (port 9999), with automatic printer detection and zero third-party dependencies."
# author = "orca-creality-cfs-control contributors"
# version = "0.1.0"
# ///
"""Single-file OrcaSlicer plugin for Creality CFS monitoring and control (v0.1.0).

Connects to the local Creality WebSocket service (``ws://<host>:9999/``) using a
pure standard-library RFC 6455 client and renders a ``Creality CFS`` Pages tab
with one printer tab per detected printer profile.

Design rules:
- Only RFC 1918 private IPv4 addresses or ``.local`` mDNS hostnames are
  accepted; the connected peer address is re-validated with ``getpeername()``
  before the HTTP Upgrade request is sent.
- Exactly one printer socket is kept open (the selected printer tab).
- Write commands are locked by default (``enable_controls: false``). Unlock
  them for the current session via the top-bar toggle, or set
  ``enable_controls`` to ``true`` in Config to start unlocked. Busy/printing
  interlocks apply in both modes.
- Sensitive fields (serial numbers, MAC/IP addresses, tokens, ...) are
  redacted from all log output.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from typing import Any, Callable, Iterable

try:  # pragma: no cover - only available inside OrcaSlicer
    import orca  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - unit tests and standalone use
    orca = None  # type: ignore[assignment]

PLUGIN_VERSION: str = "0.1.0"
CAPABILITY_NAME: str = "Creality CFS"
LOG_PREFIX: str = "[creality_cfs_control]"

# --------------------------------------------------------------------------- #
# Configuration defaults & limits
# --------------------------------------------------------------------------- #

DEFAULT_WS_PORT: int = 9999
DEFAULT_WS_PATH: str = "/"
DEFAULT_REFRESH_THROTTLE_MS: int = 500
MIN_REFRESH_THROTTLE_MS: int = 100
MAX_REFRESH_THROTTLE_MS: int = 5000
MAX_EXTRA_PRINTERS: int = 8
MAX_LABEL_LENGTH: int = 48

DEFAULT_CONFIG: dict[str, Any] = {
    "printer_ip": "",
    "extra_printers": [],
    "ws_port": DEFAULT_WS_PORT,
    "ws_path": DEFAULT_WS_PATH,
    "enable_controls": False,
    "refresh_throttle_ms": DEFAULT_REFRESH_THROTTLE_MS,
    "auto_reconnect": True,
}

# --------------------------------------------------------------------------- #
# WebSocket limits & timings
# --------------------------------------------------------------------------- #

WS_GUID: str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HANDSHAKE_HEADER_BYTES: int = 16 * 1024
MAX_FRAME_BYTES: int = 4 * 1024 * 1024
MAX_MESSAGE_BYTES: int = 4 * 1024 * 1024
CONNECT_TIMEOUT_S: float = 5.0
RECV_POLL_S: float = 0.5
IDLE_PING_S: float = 20.0
RECV_STALE_S: float = 60.0
CLOSE_WAIT_S: float = 0.5
BOXS_INFO_POLL_S: float = 10.0
BACKOFF_INITIAL_S: float = 2.0
BACKOFF_MAX_S: float = 30.0
PREDECESSOR_JOIN_S: float = 3.0

OP_CONT, OP_TEXT, OP_BINARY = 0x0, 0x1, 0x2
OP_CLOSE, OP_PING, OP_PONG = 0x8, 0x9, 0xA
_DATA_OPCODES = frozenset({OP_CONT, OP_TEXT, OP_BINARY})
_CONTROL_OPCODES = frozenset({OP_CLOSE, OP_PING, OP_PONG})

CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_INVALID_DATA = 1007
CLOSE_TOO_BIG = 1009

READ_ONLY_QUERY_KEYS: tuple[str, ...] = ("boxsInfo", "boxConfig", "reqMaterials")

# --------------------------------------------------------------------------- #
# Protocol vocabulary (see docs/PROTOCOL_9999.md)
# --------------------------------------------------------------------------- #

EXTERNAL_BOX_ID: int = 0
MAX_CFS_UNITS: int = 4
SLOTS_PER_UNIT: int = 4
SLOT_LETTERS: str = "ABCD"

# Printer ``state`` values as used by Creality K-series firmware. Only ``2``
# (idle after a finished job) has been observed live so far; any value not
# listed in ``IDLE_PRINTER_STATES`` is treated as busy (fail-safe).
PRINTER_STATE_LABELS: dict[int, str] = {
    0: "Idle",
    1: "Printing",
    2: "Complete",
    3: "Failed",
    4: "Stopped",
    5: "Paused",
}
IDLE_PRINTER_STATES: frozenset[int] = frozenset({0, 2, 3, 4})

BOX_CONFIG_KEYS: tuple[str, ...] = ("autoRefill", "cAutoFeed", "cSelfTest", "cAutoUpdateFilament")
WRITABLE_BOX_CONFIG_KEYS: frozenset[str] = frozenset({"autoRefill", "cAutoFeed", "cAutoUpdateFilament"})

DEFAULT_MATERIAL_TYPES: tuple[str, ...] = (
    "ABS", "ABS-CF", "ABS-FR", "ABS-GF", "ASA", "BVOH", "PA", "PA-CF", "PA-GF",
    "PC", "PC-CF", "PET", "PET-CF", "PETG", "PETG-CF", "PETG-GF", "PLA",
    "PLA-CF", "PLA-GF", "PP", "PVA", "TPU",
)
MAX_CATALOG_ENTRIES: int = 300
MIN_NOZZLE_TEMP_C: int = 150
MAX_NOZZLE_TEMP_C: int = 350
WRITE_COOLDOWN_S: float = 1.0
FEED_COOLDOWN_S: float = 5.0

STATUS_FIELDS: tuple[str, ...] = (
    "state", "deviceState", "feedState", "materialStatus", "cfsConnect",
    "printProgress", "dProgress", "layer", "TotalLayer", "printJobTime",
    "printLeftTime", "nozzleTemp", "targetNozzleTemp", "bedTemp0",
    "targetBedTemp0", "boxTemp", "targetBoxTemp", "lightSw", "model", "err",
)

# --------------------------------------------------------------------------- #
# Regular expressions
# --------------------------------------------------------------------------- #

_HEX6_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_RAW_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6,7}$")
_MDNS_LOCAL_RE = re.compile(r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+local$")
_IPV4_LITERAL_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_WS_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}$")
_CATALOG_ID_RE = re.compile(r"^[0-9A-Za-z]{1,16}$")
_TEXT_FIELD_RE = re.compile(r"^[\w .+\-/()]{0,48}$", re.UNICODE)
_IPV4_IN_TEXT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_MAC_IN_TEXT_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_RFC1918_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_BLOCKED_LOCAL_HOSTNAMES: frozenset[str] = frozenset({"localhost.local"})
_OBSERVED_LIFECYCLE_EVENTS: frozenset[str] = frozenset(
    {"PresetSelected", "PresetSaved", "ProjectOpened", "NewProject", "DeviceSelected"}
)

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class HostValidationError(ValueError):
    """Raised when a printer host is not an allowed LAN target."""


class HostBlockedError(ConnectionError):
    """Raised when the connected peer is not an RFC 1918 address (SSRF guard)."""


class WebSocketError(ConnectionError):
    """Base class for WebSocket transport failures."""

    def __init__(self, message: str, close_code: int = CLOSE_PROTOCOL_ERROR) -> None:
        super().__init__(message)
        self.close_code = close_code


class WebSocketHandshakeError(WebSocketError):
    """Raised when the HTTP Upgrade handshake is rejected or malformed."""


class WebSocketProtocolError(WebSocketError):
    """Raised on RFC 6455 framing violations."""


class WebSocketClosed(WebSocketError):
    """Raised when the peer closed the connection."""


class ControlError(ValueError):
    """Raised when a write command is rejected by validation or interlocks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# Logging & redaction
# --------------------------------------------------------------------------- #

_SENSITIVE_EXACT_TOKENS: frozenset[str] = frozenset({"sn", "mac", "ip", "token", "uuid", "hostname"})
_SENSITIVE_SUBSTRINGS: tuple[str, ...] = ("secret", "passw", "ssid", "wifi", "deviceid", "userid", "token")
REDACTED: str = "[REDACTED]"


def is_sensitive_key(key: Any) -> bool:
    """Return ``True`` when a mapping key names a sensitive field.

    Matches whole camelCase/snake_case tokens for short names (``sn``, ``ip``,
    ``mac``, ``uuid``) so that harmless keys such as ``description`` or
    ``ship`` are not redacted, and substrings for distinctive names
    (``secret``, ``passw``, ``ssid``, ``wifi``, ``device_id``, ``user_id``).
    """
    if not isinstance(key, str) or not key:
        return False
    flat = re.sub(r"[^a-z0-9]", "", key.lower())
    if any(sub in flat for sub in _SENSITIVE_SUBSTRINGS):
        return True
    tokens: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", key):
        tokens.extend(t.lower() for t in _CAMEL_SPLIT_RE.findall(part))
    return any(tok in _SENSITIVE_EXACT_TOKENS for tok in tokens)


def redact_text(text: str) -> str:
    """Mask IPv4 and MAC addresses inside free text."""
    text = _MAC_IN_TEXT_RE.sub("[MAC]", text)
    return _IPV4_IN_TEXT_RE.sub("[IP]", text)


def redact(value: Any, _depth: int = 0) -> Any:
    """Return a deep copy of ``value`` with sensitive keys and addresses masked."""
    if _depth > 32:
        return REDACTED
    if isinstance(value, dict):
        return {
            str(k): (REDACTED if is_sensitive_key(k) else redact(v, _depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def log(message: str) -> None:
    """Write a redacted diagnostic line to stderr (never raises)."""
    try:
        print(f"{LOG_PREFIX} {redact_text(str(message))}", file=sys.stderr)
    except Exception:  # pragma: no cover - stderr may be unavailable
        pass


# --------------------------------------------------------------------------- #
# Host parsing & SSRF validation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ParsedHost:
    """Validated printer host (RFC 1918 IPv4 literal or ``.local`` name)."""

    host: str
    is_mdns: bool
    embedded_port: int | None = None


def is_rfc1918_ipv4(value: str) -> bool:
    """Return ``True`` only for RFC 1918 private IPv4 addresses."""
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    return any(addr in net for net in _RFC1918_NETWORKS)


def parse_printer_host(raw: Any) -> ParsedHost:
    """Parse ``IP``, ``IP:port``, ``http://IP:port/`` or ``name.local`` notations.

    Raises:
        HostValidationError: When the value is empty, contains CR/LF or
            whitespace, or is not an RFC 1918 IPv4 / ``.local`` hostname.
    """
    if not isinstance(raw, str):
        raise HostValidationError("Printer host must be a string.")
    value = raw.strip()
    if not value:
        raise HostValidationError("Printer host is empty.")
    if len(value) > 255 or any(ch.isspace() for ch in value) or _CONTROL_CHARS_RE.search(value):
        raise HostValidationError("Printer host contains whitespace or control characters.")

    lowered = value.lower()
    for scheme in ("http://", "https://", "ws://"):
        if lowered.startswith(scheme):
            value = value[len(scheme):]
            break
    else:
        if "://" in value:
            raise HostValidationError("Unsupported URL scheme in printer host.")

    value = value.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in value:
        raise HostValidationError("Credentials in printer host are not allowed.")
    if value.startswith("["):
        raise HostValidationError("IPv6 printer hosts are not supported.")

    host, port = value, None
    if value.count(":") == 1:
        host, port_text = value.split(":", 1)
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise HostValidationError("Invalid port in printer host.")
        port = int(port_text)
    elif value.count(":") > 1:
        raise HostValidationError("IPv6 printer hosts are not supported.")

    host = host.rstrip(".")
    if _IPV4_LITERAL_RE.match(host):
        if not is_rfc1918_ipv4(host):
            raise HostValidationError(
                "Printer IP must be a private LAN address (10/8, 172.16/12, 192.168/16)."
            )
        return ParsedHost(host=str(ipaddress.IPv4Address(host)), is_mdns=False, embedded_port=port)

    lowered_host = host.lower()
    if _MDNS_LOCAL_RE.match(lowered_host) and lowered_host not in _BLOCKED_LOCAL_HOSTNAMES:
        return ParsedHost(host=lowered_host, is_mdns=True, embedded_port=port)
    raise HostValidationError("Printer host must be a private LAN IPv4 address or a .local hostname.")


def sanitize_label(raw: Any, fallback: str) -> str:
    """Return a printable, length-capped label."""
    if not isinstance(raw, str):
        return fallback
    text = _CONTROL_CHARS_RE.sub("", raw).strip()
    return text[:MAX_LABEL_LENGTH] if text else fallback


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ExtraPrinter:
    """Manually configured printer (``extra_printers`` / ``printer_ip``)."""

    host: str
    label: str


@dataclass(frozen=True)
class PluginSettings:
    """Validated, immutable plugin settings snapshot."""

    printer_ip: str = ""
    extra_printers: tuple[ExtraPrinter, ...] = ()
    ws_port: int = DEFAULT_WS_PORT
    ws_path: str = DEFAULT_WS_PATH
    enable_controls: bool = False
    refresh_throttle_ms: int = DEFAULT_REFRESH_THROTTLE_MS
    auto_reconnect: bool = True


def _strict_bool(raw: Any, name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"'{name}' must be true or false.")


def _strict_int(raw: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"'{name}' must be an integer.")
    if not lo <= raw <= hi:
        raise ValueError(f"'{name}' must be between {lo} and {hi}.")
    return raw


def parse_and_validate_config(raw_json: Any) -> tuple[PluginSettings, list[str]]:
    """Parse the capability JSON config, falling back per field on errors.

    Returns:
        ``(settings, errors)``; invalid fields keep their defaults and are
        reported as human-readable error strings (never raises).
    """
    errors: list[str] = []
    data: Any = {}
    if isinstance(raw_json, dict):
        data = raw_json
    elif isinstance(raw_json, str) and raw_json.strip():
        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            return PluginSettings(), [f"Configuration contains invalid JSON: {exc.msg}"]
    if not isinstance(data, dict):
        return PluginSettings(), ["Configuration must be a JSON object."]

    values: dict[str, Any] = {}

    raw_ip = data.get("printer_ip", "")
    if isinstance(raw_ip, str) and raw_ip.strip():
        try:
            values["printer_ip"] = parse_printer_host(raw_ip).host
        except HostValidationError as exc:
            errors.append(f"printer_ip: {exc}")
    elif raw_ip not in ("", None):
        errors.append("printer_ip: must be a string.")

    raw_extra = data.get("extra_printers", [])
    extras: list[ExtraPrinter] = []
    if isinstance(raw_extra, list):
        for idx, item in enumerate(raw_extra[:MAX_EXTRA_PRINTERS]):
            host_raw, label_raw = (item, None) if isinstance(item, str) else (None, None)
            if isinstance(item, dict):
                host_raw, label_raw = item.get("host"), item.get("name")
            try:
                parsed = parse_printer_host(host_raw)
            except HostValidationError as exc:
                errors.append(f"extra_printers[{idx}]: {exc}")
                continue
            extras.append(ExtraPrinter(parsed.host, sanitize_label(label_raw, f"Printer {idx + 1}")))
        if len(raw_extra) > MAX_EXTRA_PRINTERS:
            errors.append(f"extra_printers: only the first {MAX_EXTRA_PRINTERS} entries are used.")
    else:
        errors.append("extra_printers: must be a list.")
    values["extra_printers"] = tuple(extras)

    checks: tuple[tuple[str, Callable[[Any], Any]], ...] = (
        ("ws_port", lambda v: _strict_int(v, "ws_port", 1, 65535)),
        ("enable_controls", lambda v: _strict_bool(v, "enable_controls")),
        ("auto_reconnect", lambda v: _strict_bool(v, "auto_reconnect")),
        (
            "refresh_throttle_ms",
            lambda v: _strict_int(v, "refresh_throttle_ms", MIN_REFRESH_THROTTLE_MS, MAX_REFRESH_THROTTLE_MS),
        ),
    )
    for key, validator in checks:
        if key in data:
            try:
                values[key] = validator(data[key])
            except ValueError as exc:
                errors.append(str(exc))

    if "ws_path" in data:
        path = data["ws_path"]
        if isinstance(path, str) and _WS_PATH_RE.match(path):
            values["ws_path"] = path
        else:
            errors.append("ws_path: must start with '/' and contain only URL-safe characters.")

    return PluginSettings(**values), errors


# --------------------------------------------------------------------------- #
# Color helpers
# --------------------------------------------------------------------------- #


def normalize_hex_color(raw: Any) -> str | None:
    """Normalize Creality ``#0RRGGBB`` / ``0RRGGBB`` / ``#RRGGBB`` to ``#RRGGBB``.

    Returns ``None`` for anything that does not strictly validate against
    ``^#[0-9A-Fa-f]{6}$`` after normalization.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().lstrip("#")
    if not _RAW_HEX_RE.match(text):
        return None
    if len(text) == 7:
        if text[0] != "0":
            return None
        text = text[1:]
    candidate = f"#{text.upper()}"
    return candidate if _HEX6_RE.match(candidate) else None


def to_creality_color(hex_color: str) -> str:
    """Encode a validated ``#RRGGBB`` value in Creality's ``#0rrggbb`` format."""
    if not isinstance(hex_color, str) or not _HEX6_RE.match(hex_color):
        raise ControlError("invalid_color", "Color must match #RRGGBB.")
    return f"#0{hex_color[1:].lower()}"


# --------------------------------------------------------------------------- #
# Defensive protocol parser
# --------------------------------------------------------------------------- #


def _as_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == value:  # reject NaN
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        out = float(value)
    elif isinstance(value, str):
        try:
            out = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return round(out, 1)


def _as_text(value: Any, limit: int = 64) -> str:
    if not isinstance(value, str):
        return ""
    return _CONTROL_CHARS_RE.sub("", value).strip()[:limit]


def humidity_level(humidity: float | None) -> str:
    """Classify relative humidity for the UI indicator."""
    if humidity is None:
        return "unknown"
    if humidity <= 40:
        return "dry"
    if humidity <= 60:
        return "moderate"
    return "humid"


def _extract_error_code(container: dict[str, Any]) -> str | None:
    """Return a display string for any non-zero error code in ``container``."""
    for key in ("errCode", "errorCode", "errcode", "error_code", "err", "error"):
        if key not in container:
            continue
        raw = container[key]
        if isinstance(raw, dict):
            nested = _extract_error_code(raw)
            if nested:
                return nested
            continue
        if isinstance(raw, str):
            text = _as_text(raw, 24)
            if text and text not in ("0", "None", "none"):
                return text
        code = _as_int(raw)
        if code:
            return str(code)
    return None


def parse_slot(box_id: int, raw: Any) -> dict[str, Any] | None:
    """Normalize one ``materials[]`` entry; returns ``None`` when unusable."""
    if not isinstance(raw, dict):
        return None
    material_id = _as_int(raw.get("id"))
    max_slots = 1 if box_id == EXTERNAL_BOX_ID else SLOTS_PER_UNIT
    if material_id is None or not 0 <= material_id < max_slots:
        return None
    material_type = _as_text(raw.get("type"), 24)
    color = normalize_hex_color(raw.get("color"))
    edit_status = _as_int(raw.get("editStatus"))
    rfid_locked = edit_status == 0
    percent = _as_int(raw.get("percent"))
    if percent is not None:
        percent = max(0, min(100, percent))
    if box_id == EXTERNAL_BOX_ID:
        label, tool = "EXT", "EXT"
    else:
        label = f"{box_id}{SLOT_LETTERS[material_id]}"
        tool = f"T{label}"
    return {
        "box_id": box_id,
        "material_id": material_id,
        "label": label,
        "tool": tool,
        "type": material_type,
        "vendor": _as_text(raw.get("vendor"), 32),
        "name": _as_text(raw.get("name"), 48),
        "color": color,
        "rfid_code": _as_text(raw.get("rfid"), 16),
        "rfid_locked": rfid_locked,
        "editable": edit_status in (1, 2),
        "percent": percent if rfid_locked else None,
        "remaining_length_mm": _as_float(raw.get("remaining_length")) if rfid_locked else None,
        "min_temp": _as_int(raw.get("minTemp")),
        "max_temp": _as_int(raw.get("maxTemp")),
        "loaded": _as_int(raw.get("selected")) == 1,
        "state": _as_int(raw.get("state")),
        "empty": not material_type and color is None,
    }


def parse_boxs_info(raw: Any) -> dict[str, Any]:
    """Normalize ``boxsInfo`` into ``{"units": [...], "external": slot|None}``.

    Tolerates 0-4 CFS units, missing fields, empty slots and unknown keys.
    """
    result: dict[str, Any] = {"units": [], "external": None, "enabled": None}
    if not isinstance(raw, dict):
        return result
    enabled = _as_int(raw.get("enable"))
    result["enabled"] = None if enabled is None else enabled == 1
    boxes = raw.get("materialBoxs")
    if not isinstance(boxes, list):
        return result

    units: dict[int, dict[str, Any]] = {}
    for box in boxes[: MAX_CFS_UNITS + 2]:
        if not isinstance(box, dict):
            continue
        box_id = _as_int(box.get("id"))
        box_type = _as_int(box.get("type"))
        if box_id is None:
            continue
        materials = box.get("materials") if isinstance(box.get("materials"), list) else []
        if box_id == EXTERNAL_BOX_ID or box_type == 1:
            for item in materials:
                slot = parse_slot(EXTERNAL_BOX_ID, item)
                if slot is not None:
                    result["external"] = slot
                    break
            continue
        if not 1 <= box_id <= MAX_CFS_UNITS or box_id in units:
            continue
        slots: dict[int, dict[str, Any]] = {}
        for item in materials[: SLOTS_PER_UNIT * 2]:
            slot = parse_slot(box_id, item)
            if slot is not None and slot["material_id"] not in slots:
                slots[slot["material_id"]] = slot
        humidity = _as_float(box.get("humidity"))
        state = _as_int(box.get("state"))
        units[box_id] = {
            "box_id": box_id,
            "name": f"CFS #{box_id}",
            "model": _as_text(box.get("materialBoxName"), 16),
            "state": state,
            "connected": state == 1,
            "temp_c": _as_float(box.get("temp")),
            "humidity": humidity,
            "humidity_level": humidity_level(humidity),
            "error_code": _extract_error_code(box),
            "slots": [slots[i] for i in sorted(slots)],
        }
    result["units"] = [units[i] for i in sorted(units)]
    return result


def parse_box_config(raw: Any) -> dict[str, int]:
    """Return only the known ``boxConfig`` keys that were reported (as 0/1)."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key in BOX_CONFIG_KEYS:
        if key in raw:
            value = _as_int(raw[key])
            if value in (0, 1):
                out[key] = value
    return out


def parse_material_catalog(raw: Any) -> list[dict[str, Any]]:
    """Reduce the large ``retMaterials`` payload to a compact catalog list."""
    if not isinstance(raw, list):
        return []
    catalog: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw:
        if len(catalog) >= MAX_CATALOG_ENTRIES:
            break
        base = entry.get("base") if isinstance(entry, dict) else None
        if not isinstance(base, dict):
            continue
        cat_id = _as_text(base.get("id"), 16)
        material_type = _as_text(base.get("meterialType") or base.get("materialType"), 24).upper()
        if not _CATALOG_ID_RE.match(cat_id) or not material_type or cat_id in seen:
            continue
        seen.add(cat_id)
        catalog.append(
            {
                "id": cat_id,
                "brand": _as_text(base.get("brand"), 32),
                "name": _as_text(base.get("name"), 48),
                "type": material_type,
                "min_temp": _as_int(base.get("minTemp")),
                "max_temp": _as_int(base.get("maxTemp")),
            }
        )
    catalog.sort(key=lambda c: (c["type"], c["brand"], c["name"]))
    return catalog


def printer_state_label(state: int | None) -> str:
    """Return a readable printer state label."""
    if state is None:
        return "Unknown"
    return PRINTER_STATE_LABELS.get(state, f"State {state}")


class CfsState:
    """Thread-safe aggregate of the latest ``:9999`` data for one printer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {}
        self._boxes: dict[str, Any] = {"units": [], "external": None, "enabled": None}
        self._box_config: dict[str, int] = {}
        self._catalog: list[dict[str, Any]] = []
        self._has_boxes = False
        self._updated_at = 0.0

    def apply_message(self, message: Any) -> bool:
        """Merge one decoded JSON message; returns ``True`` when state changed."""
        if not isinstance(message, dict):
            return False
        changed = False
        with self._lock:
            for key in STATUS_FIELDS:
                if key in message and self._status.get(key) != message[key]:
                    self._status[key] = message[key]
                    changed = True
            if "boxsInfo" in message:
                self._boxes = parse_boxs_info(message["boxsInfo"])
                self._has_boxes = True
                changed = True
            if "boxConfig" in message:
                cfg = parse_box_config(message["boxConfig"])
                if cfg != self._box_config:
                    self._box_config = cfg
                    changed = True
            if "retMaterials" in message:
                catalog = parse_material_catalog(message["retMaterials"])
                if catalog:
                    self._catalog = catalog
                    changed = True
            if "boxState" in message:
                changed = self._apply_box_state(message["boxState"]) or changed
            if changed:
                self._updated_at = time.time()
        return changed

    def _apply_box_state(self, raw: Any) -> bool:
        if not isinstance(raw, dict):
            return False
        box_id = _as_int(raw.get("id"))
        for unit in self._boxes.get("units", []):
            if unit["box_id"] != box_id:
                continue
            temp, humidity, state = _as_float(raw.get("temp")), _as_float(raw.get("humidity")), _as_int(raw.get("state"))
            if temp is not None:
                unit["temp_c"] = temp
            if humidity is not None:
                unit["humidity"] = humidity
                unit["humidity_level"] = humidity_level(humidity)
            if state is not None:
                unit["state"] = state
                unit["connected"] = state == 1
            code = _extract_error_code(raw)
            if code:
                unit["error_code"] = code
            return True
        return False

    @property
    def has_status(self) -> bool:
        """Return ``True`` once the printer ``state`` field has been received."""
        with self._lock:
            return "state" in self._status

    def find_slot(self, box_id: int, material_id: int) -> dict[str, Any] | None:
        """Return a copy of the requested slot, or ``None``."""
        with self._lock:
            if box_id == EXTERNAL_BOX_ID:
                ext = self._boxes.get("external")
                return dict(ext) if ext and material_id == 0 else None
            for unit in self._boxes.get("units", []):
                if unit["box_id"] == box_id:
                    for slot in unit["slots"]:
                        if slot["material_id"] == material_id:
                            return dict(slot)
        return None

    def box_config(self) -> dict[str, int]:
        """Return a copy of the last reported ``boxConfig``."""
        with self._lock:
            return dict(self._box_config)

    def catalog(self) -> list[dict[str, Any]]:
        """Return a copy of the material catalog."""
        with self._lock:
            return [dict(c) for c in self._catalog]

    def raw_status(self) -> dict[str, Any]:
        """Return a copy of the whitelisted raw status fields."""
        with self._lock:
            return dict(self._status)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe, UI-ready snapshot."""
        with self._lock:
            st = self._status
            state = _as_int(st.get("state"))
            err = st.get("err") if isinstance(st.get("err"), dict) else {}
            units = json.loads(json.dumps(self._boxes.get("units", [])))
            external = json.loads(json.dumps(self._boxes.get("external")))
            types = sorted({c["type"] for c in self._catalog}) or list(DEFAULT_MATERIAL_TYPES)
            return {
                "status": {
                    "state": state,
                    "state_label": printer_state_label(state),
                    "busy": state is not None and state not in IDLE_PRINTER_STATES,
                    "model": _as_text(st.get("model"), 16),
                    "progress": _as_int(st.get("printProgress")),
                    "layer": _as_int(st.get("layer")),
                    "total_layers": _as_int(st.get("TotalLayer")),
                    "time_left_s": _as_int(st.get("printLeftTime")),
                    "nozzle_temp": _as_float(st.get("nozzleTemp")),
                    "nozzle_target": _as_float(st.get("targetNozzleTemp")),
                    "bed_temp": _as_float(st.get("bedTemp0")),
                    "bed_target": _as_float(st.get("targetBedTemp0")),
                    "chamber_temp": _as_float(st.get("boxTemp")),
                    "chamber_target": _as_float(st.get("targetBoxTemp")),
                    "cfs_connected": None if "cfsConnect" not in st else _as_int(st.get("cfsConnect")) == 1,
                    "feed_state": _as_int(st.get("feedState")),
                    "error_code": _extract_error_code(err) if err else None,
                },
                "boxes_received": self._has_boxes,
                "cfs_enabled": self._boxes.get("enabled"),
                "units": units,
                "external": external,
                "box_config": dict(self._box_config),
                "material_types": types,
                "catalog": [dict(c) for c in self._catalog],
                "updated_at": self._updated_at,
            }


# --------------------------------------------------------------------------- #
# Write dispatcher (guarded by enable_controls + interlocks)
# --------------------------------------------------------------------------- #


def check_interlock(state: CfsState, *, feed: bool = False) -> None:
    """Raise ``ControlError`` unless the printer is verifiably idle.

    Fail-safe: unknown printer state blocks every write. Feed operations
    additionally require ``feedState == 0`` and ``deviceState == 0`` (when
    reported).
    """
    status = state.raw_status()
    printer_state = _as_int(status.get("state"))
    if printer_state is None:
        raise ControlError("state_unknown", "Printer state not received yet; controls are locked.")
    if printer_state not in IDLE_PRINTER_STATES:
        raise ControlError(
            "printer_busy",
            f"Printer is {printer_state_label(printer_state)}; controls are locked until it is idle.",
        )
    feed_state = _as_int(status.get("feedState"), 0)
    device_state = _as_int(status.get("deviceState"), 0)
    if feed_state not in (0, None):
        raise ControlError("feed_busy", "A filament feed operation is already in progress.")
    if feed and device_state not in (0, None):
        raise ControlError("device_busy", "Printer reports a busy device state; load/unload is locked.")


def _require_int(params: dict[str, Any], key: str, lo: int, hi: int) -> int:
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ControlError("invalid_params", f"'{key}' must be an integer between {lo} and {hi}.")
    return value


def build_box_config_command(params: dict[str, Any], state: CfsState) -> dict[str, Any]:
    """Build a ``boxConfig`` set command toggling one writable key."""
    key = params.get("key")
    if key not in WRITABLE_BOX_CONFIG_KEYS:
        raise ControlError("invalid_params", "Unsupported boxConfig key.")
    value = params.get("value")
    if not isinstance(value, bool) and value not in (0, 1):
        raise ControlError("invalid_params", "boxConfig value must be true/false or 0/1.")
    current = state.box_config()
    if key not in current:
        raise ControlError("not_reported", f"'{key}' is not reported by this printer.")
    current[key] = int(bool(value))
    return {"method": "set", "params": {"boxConfig": current}}


def build_modify_material_command(params: dict[str, Any], state: CfsState) -> dict[str, Any]:
    """Build a ``modifyMaterial`` command for a non-RFID slot."""
    box_id = _require_int(params, "box_id", 0, MAX_CFS_UNITS)
    material_id = _require_int(params, "material_id", 0, 0 if box_id == EXTERNAL_BOX_ID else SLOTS_PER_UNIT - 1)
    slot = state.find_slot(box_id, material_id)
    if slot is None:
        raise ControlError("slot_missing", "Selected slot is not reported by the printer.")
    if slot["rfid_locked"] or not slot["editable"]:
        raise ControlError("rfid_locked", "RFID spools cannot be edited.")

    color = params.get("color")
    if not isinstance(color, str) or not _HEX6_RE.match(color):
        raise ControlError("invalid_color", "Color must match #RRGGBB.")

    catalog = state.catalog()
    entry: dict[str, Any] | None = None
    cat_id = params.get("catalog_id")
    if cat_id not in (None, ""):
        if not isinstance(cat_id, str) or not _CATALOG_ID_RE.match(cat_id):
            raise ControlError("invalid_params", "Invalid material catalog id.")
        entry = next((c for c in catalog if c["id"] == cat_id), None)
        if entry is None:
            raise ControlError("invalid_params", "Material is not in the printer catalog.")

    allowed_types = {c["type"] for c in catalog} or set(DEFAULT_MATERIAL_TYPES)
    material_type = entry["type"] if entry else params.get("type")
    if not isinstance(material_type, str) or material_type.upper() not in allowed_types:
        raise ControlError("invalid_params", "Unsupported material type.")
    material_type = material_type.upper()

    vendor = entry["brand"] if entry else params.get("vendor", "Generic")
    name = entry["name"] if entry else params.get("name") or f"{vendor} {material_type}"
    for label, text in (("vendor", vendor), ("name", name)):
        if not isinstance(text, str) or not _TEXT_FIELD_RE.match(text):
            raise ControlError("invalid_params", f"Invalid {label}.")

    default_entry = entry or next((c for c in catalog if c["type"] == material_type), None)
    min_temp = params.get("min_temp", default_entry["min_temp"] if default_entry else None)
    max_temp = params.get("max_temp", default_entry["max_temp"] if default_entry else None)
    if min_temp is None or max_temp is None:
        min_temp, max_temp = 190, 240
    for label, temp in (("min_temp", min_temp), ("max_temp", max_temp)):
        if isinstance(temp, bool) or not isinstance(temp, int) or not MIN_NOZZLE_TEMP_C <= temp <= MAX_NOZZLE_TEMP_C:
            raise ControlError("invalid_params", f"'{label}' must be {MIN_NOZZLE_TEMP_C}-{MAX_NOZZLE_TEMP_C} C.")
    if min_temp > max_temp:
        raise ControlError("invalid_params", "min_temp must not exceed max_temp.")

    return {
        "method": "set",
        "params": {
            "modifyMaterial": {
                "boxId": box_id,
                "id": material_id,
                "rfid": entry["id"] if entry else slot.get("rfid_code", ""),
                "type": material_type,
                "vendor": vendor,
                "name": name,
                "color": to_creality_color(color),
                "minTemp": min_temp,
                "maxTemp": max_temp,
            }
        },
    }


def build_feed_command(params: dict[str, Any], state: CfsState) -> dict[str, Any]:
    """Build a ``feedInOrOut`` load/unload command (CFS slots only, 0-based slot)."""
    box_id = _require_int(params, "box_id", 1, MAX_CFS_UNITS)
    material_id = _require_int(params, "material_id", 0, SLOTS_PER_UNIT - 1)
    direction = params.get("direction")
    if direction not in ("load", "unload"):
        raise ControlError("invalid_params", "direction must be 'load' or 'unload'.")
    slot = state.find_slot(box_id, material_id)
    if slot is None:
        raise ControlError("slot_missing", "Selected slot is not reported by the printer.")
    if direction == "load" and slot["empty"]:
        raise ControlError("slot_empty", "Cannot load from an empty slot.")
    if params.get("confirmed") is not True:
        raise ControlError("confirmation_required", "Load/unload requires explicit confirmation.")
    return {
        "method": "set",
        "params": {
            "feedInOrOut": {
                "boxId": box_id,
                "materialId": material_id,
                "isFeed": 1 if direction == "load" else 0,
            }
        },
    }


CONTROL_BUILDERS: dict[str, Callable[[dict[str, Any], CfsState], dict[str, Any]]] = {
    "box_config": build_box_config_command,
    "modify_material": build_modify_material_command,
    "feed": build_feed_command,
}


def build_control_command(
    action: Any, params: Any, state: CfsState, *, enable_controls: bool
) -> dict[str, Any]:
    """Validate a UI control request and return the WebSocket payload.

    Raises:
        ControlError: When controls are disabled, the interlock blocks the
            action, or the payload fails strict validation.
    """
    if not enable_controls:
        raise ControlError("controls_disabled", "Controls are locked (read-only). Set enable_controls to true.")
    builder = CONTROL_BUILDERS.get(action) if isinstance(action, str) else None
    if builder is None:
        raise ControlError("unknown_action", "Unknown control action.")
    if not isinstance(params, dict):
        raise ControlError("invalid_params", "Control parameters must be an object.")
    check_interlock(state, feed=action == "feed")
    return builder(params, state)


# --------------------------------------------------------------------------- #
# RFC 6455 plain ws:// client
# --------------------------------------------------------------------------- #


def compute_accept_key(client_key: str) -> str:
    """Return the expected ``Sec-WebSocket-Accept`` value for ``client_key``."""
    digest = hashlib.sha1((client_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def apply_mask(payload: bytes, mask_key: bytes) -> bytes:
    """XOR ``payload`` with the 4-byte ``mask_key`` (RFC 6455 section 5.3)."""
    length = len(payload)
    if not length:
        return b""
    repeated = (mask_key * (length // 4 + 1))[:length]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(length, "big")


def build_frame(opcode: int, payload: bytes, *, fin: bool = True, mask_key: bytes | None = None) -> bytes:
    """Encode a single client frame (always masked, as required for clients)."""
    key = mask_key if mask_key is not None else os.urandom(4)
    if len(key) != 4:
        raise ValueError("mask_key must be 4 bytes")
    length = len(payload)
    header = bytearray([(0x80 if fin else 0) | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 1 << 16:
        header.append(0x80 | 126)
        header += struct.pack("!H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", length)
    return bytes(header) + key + apply_mask(payload, key)


@dataclass
class Frame:
    """A decoded WebSocket frame."""

    fin: bool
    opcode: int
    payload: bytes


class FrameParser:
    """Incremental, non-destructive RFC 6455 frame decoder.

    Bytes are only consumed once a complete frame is buffered, so socket
    timeouts in the middle of a frame never corrupt the stream. Server frames
    that are (incorrectly) masked are unmasked for robustness with embedded
    servers.
    """

    def __init__(self, max_frame_bytes: int = MAX_FRAME_BYTES) -> None:
        self._buf = bytearray()
        self._max = max_frame_bytes

    def feed(self, data: bytes) -> None:
        """Append raw bytes received from the socket."""
        self._buf += data

    @property
    def buffered(self) -> int:
        """Return the number of buffered, unparsed bytes."""
        return len(self._buf)

    def next_frame(self) -> Frame | None:
        """Return the next complete frame or ``None`` if more data is needed."""
        buf = self._buf
        if len(buf) < 2:
            return None
        b1, b2 = buf[0], buf[1]
        fin, rsv, opcode = bool(b1 & 0x80), b1 & 0x70, b1 & 0x0F
        masked, length, pos = bool(b2 & 0x80), b2 & 0x7F, 2
        if rsv:
            raise WebSocketProtocolError("Reserved bits set without a negotiated extension.")
        if opcode not in _DATA_OPCODES and opcode not in _CONTROL_OPCODES:
            raise WebSocketProtocolError(f"Unsupported opcode {opcode:#x}.")
        if opcode in _CONTROL_OPCODES and (not fin or length > 125):
            raise WebSocketProtocolError("Invalid control frame (fragmented or too long).")
        if length == 126:
            if len(buf) < 4:
                return None
            (length,) = struct.unpack_from("!H", buf, 2)
            pos = 4
        elif length == 127:
            if len(buf) < 10:
                return None
            (length,) = struct.unpack_from("!Q", buf, 2)
            if length >> 63:
                raise WebSocketProtocolError("Invalid 64-bit payload length.")
            pos = 10
        if length > self._max:
            raise WebSocketProtocolError(f"Frame exceeds {self._max} bytes.", CLOSE_TOO_BIG)
        mask_key = b""
        if masked:
            if len(buf) < pos + 4:
                return None
            mask_key = bytes(buf[pos:pos + 4])
            pos += 4
        if len(buf) < pos + length:
            return None
        payload = bytes(buf[pos:pos + length])
        del buf[:pos + length]
        if masked:
            payload = apply_mask(payload, mask_key)
        return Frame(fin=fin, opcode=opcode, payload=payload)


class MessageAssembler:
    """Reassembles fragmented data frames into complete messages."""

    def __init__(self, max_message_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._max = max_message_bytes
        self._opcode: int | None = None
        self._parts: list[bytes] = []
        self._size = 0

    def add(self, frame: Frame) -> tuple[int, bytes] | None:
        """Add a data frame; returns ``(opcode, payload)`` when complete."""
        if frame.opcode == OP_CONT:
            if self._opcode is None:
                raise WebSocketProtocolError("Continuation frame without a started message.")
        else:
            if self._opcode is not None:
                raise WebSocketProtocolError("New data frame while a fragmented message is pending.")
            self._opcode, self._parts, self._size = frame.opcode, [], 0
        self._size += len(frame.payload)
        if self._size > self._max:
            raise WebSocketProtocolError(f"Message exceeds {self._max} bytes.", CLOSE_TOO_BIG)
        self._parts.append(frame.payload)
        if not frame.fin:
            return None
        opcode, data = self._opcode, b"".join(self._parts)
        self._opcode, self._parts, self._size = None, [], 0
        return opcode, data


class CfsWebSocket:
    """Minimal hardened RFC 6455 ``ws://`` client for the Creality ``:9999`` service."""

    def __init__(self, host: str, port: int = DEFAULT_WS_PORT, path: str = DEFAULT_WS_PATH,
                 timeout: float = CONNECT_TIMEOUT_S) -> None:
        self._target = parse_printer_host(host)
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise HostValidationError("Invalid WebSocket port.")
        if not isinstance(path, str) or not _WS_PATH_RE.match(path):
            raise HostValidationError("Invalid WebSocket path.")
        self._port, self._path, self._timeout = port, path, timeout
        self._sock: socket.socket | None = None
        self._parser = FrameParser()
        self._assembler = MessageAssembler()
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._close_sent = False
        self.last_recv = 0.0
        self.last_send = 0.0
        self.close_code: int | None = None

    @property
    def connected(self) -> bool:
        """Return ``True`` while the socket is open and not closing."""
        return self._sock is not None and not self._closed.is_set()

    def connect(self) -> None:
        """Open TCP, validate the peer, then perform the HTTP Upgrade handshake.

        ``http.client.HTTPConnection.connect()`` is used to open the TCP socket
        so OrcaSlicer's Audit Hook shows a single bare-host permission dialog.

        Raises:
            PermissionError: Propagated unchanged when the Audit Hook denies access.
            HostBlockedError: When the connected peer is not an RFC 1918 address.
            WebSocketHandshakeError: When the upgrade response is invalid.
            OSError: On network errors.
        """
        conn = http.client.HTTPConnection(self._target.host, self._port, timeout=self._timeout)
        conn.connect()
        sock = conn.sock
        conn.sock = None  # take ownership; conn.close() must not close it
        if sock is None:
            raise WebSocketHandshakeError("TCP connection was not established.")
        try:
            peer = sock.getpeername()
            peer_ip = peer[0] if isinstance(peer, tuple) and peer else ""
            if not is_rfc1918_ipv4(str(peer_ip)):
                raise HostBlockedError("Connected peer is not a private LAN address; connection refused.")
            sock.settimeout(self._timeout)
            self._handshake(sock)
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self._sock = sock
        self.last_recv = self.last_send = time.monotonic()

    def _handshake(self, sock: socket.socket) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = self._target.host if self._port == 80 else f"{self._target.host}:{self._port}"
        if any(ch in host_header + self._path for ch in "\r\n \t"):
            raise HostValidationError("CR/LF or whitespace in Host header or path.")
        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: creality-cfs-control/" + PLUGIN_VERSION + "\r\n"
            "\r\n"
        )
        sock.sendall(request.encode("ascii"))

        raw = bytearray()
        while True:
            idx = raw.find(b"\r\n\r\n")
            if idx != -1:
                break
            if len(raw) > MAX_HANDSHAKE_HEADER_BYTES:
                raise WebSocketHandshakeError("Handshake response headers exceed 16 KiB.")
            chunk = sock.recv(4096)
            if not chunk:
                raise WebSocketHandshakeError("Connection closed during handshake.")
            raw += chunk
        if idx > MAX_HANDSHAKE_HEADER_BYTES:
            raise WebSocketHandshakeError("Handshake response headers exceed 16 KiB.")
        header_block, leftover = bytes(raw[:idx]), bytes(raw[idx + 4:])

        lines = header_block.decode("latin-1").split("\r\n")
        status = lines[0].split(" ", 2) if lines else []
        if len(status) < 2 or not status[0].startswith("HTTP/1.") or status[1] != "101":
            raise WebSocketHandshakeError("WebSocket upgrade was rejected by the printer.")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep:
                continue
            lname = name.strip().lower()
            headers[lname] = f"{headers[lname]}, {value.strip()}" if lname in headers else value.strip()
        if headers.get("upgrade", "").lower() != "websocket":
            raise WebSocketHandshakeError("Missing 'Upgrade: websocket' response header.")
        if "upgrade" not in [t.strip().lower() for t in headers.get("connection", "").split(",")]:
            raise WebSocketHandshakeError("Missing 'Connection: Upgrade' response header.")
        if headers.get("sec-websocket-accept", "") != compute_accept_key(key):
            raise WebSocketHandshakeError("Invalid Sec-WebSocket-Accept value.")
        if headers.get("sec-websocket-extensions"):
            raise WebSocketHandshakeError("Server selected an extension that was not requested.")
        if leftover:
            self._parser.feed(leftover)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            sock = self._sock
            if sock is None or (self._close_sent and opcode != OP_CLOSE):
                raise WebSocketClosed("WebSocket is not open.", CLOSE_NORMAL)
            sock.sendall(build_frame(opcode, payload))
            self.last_send = time.monotonic()

    def send_text(self, text: str) -> None:
        """Send a masked UTF-8 text message."""
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_json(self, payload: Any) -> None:
        """Serialize ``payload`` compactly and send it as a text message."""
        self.send_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))

    def ping(self, payload: bytes = b"") -> None:
        """Send a Ping control frame."""
        self._send_frame(OP_PING, payload[:125])

    def recv_messages(self, timeout: float = RECV_POLL_S) -> list[str]:
        """Return complete text messages received within ``timeout``.

        Answers Ping with Pong, ignores Pong and binary messages, and raises
        ``WebSocketClosed`` after replying to a server Close frame.
        """
        sock = self._sock
        if sock is None:
            raise WebSocketClosed("WebSocket is not open.", CLOSE_NORMAL)
        messages = self._drain()
        if messages:
            return messages
        sock.settimeout(timeout)
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            return []
        if not chunk:
            self._closed.set()
            raise WebSocketClosed("Connection closed by the printer.", 1006)
        self.last_recv = time.monotonic()
        self._parser.feed(chunk)
        return self._drain()

    def _drain(self) -> list[str]:
        messages: list[str] = []
        try:
            while True:
                frame = self._parser.next_frame()
                if frame is None:
                    return messages
                if frame.opcode == OP_PING:
                    self._send_frame(OP_PONG, frame.payload)
                    continue
                if frame.opcode == OP_PONG:
                    continue
                if frame.opcode == OP_CLOSE:
                    self._handle_close(frame.payload)
                done = self._assembler.add(frame)
                if done is None:
                    continue
                opcode, data = done
                if opcode == OP_TEXT:
                    try:
                        messages.append(data.decode("utf-8"))
                    except UnicodeDecodeError as exc:
                        raise WebSocketProtocolError("Invalid UTF-8 in text message.", CLOSE_INVALID_DATA) from exc
        except WebSocketProtocolError as exc:
            self.close(exc.close_code)
            raise

    def _handle_close(self, payload: bytes) -> None:
        code = CLOSE_NORMAL
        if len(payload) >= 2:
            (code,) = struct.unpack("!H", payload[:2])
        self.close_code = code
        if not self._close_sent:
            try:
                self._send_frame(OP_CLOSE, struct.pack("!H", code if 1000 <= code < 5000 else CLOSE_NORMAL))
            except OSError:
                pass
            self._close_sent = True
        self._shutdown()
        raise WebSocketClosed(f"Printer closed the connection (code {code}).", code)

    def close(self, code: int = CLOSE_NORMAL) -> None:
        """Send a Close frame (best effort), wait briefly for the reply, and close."""
        if self._sock is None:
            return
        if not self._close_sent:
            try:
                self._send_frame(OP_CLOSE, struct.pack("!H", code))
            except OSError:
                pass
            self._close_sent = True
            deadline = time.monotonic() + CLOSE_WAIT_S
            try:
                while self._sock is not None and time.monotonic() < deadline:
                    self._sock.settimeout(max(0.05, deadline - time.monotonic()))
                    chunk = self._sock.recv(4096)
                    if not chunk:
                        break
                    self._parser.feed(chunk)
                    frame = self._safe_next_frame()
                    while frame is not None and frame.opcode != OP_CLOSE:
                        frame = self._safe_next_frame()
                    if frame is not None:
                        break
            except (OSError, WebSocketError):
                pass
        self._shutdown()

    def _safe_next_frame(self) -> Frame | None:
        try:
            return self._parser.next_frame()
        except WebSocketProtocolError:
            return None

    def _shutdown(self) -> None:
        self._closed.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def is_heart_beat(text: str, decoded: Any) -> bool:
    """Return ``True`` for Creality ``heart_beat`` keep-alive messages."""
    if text.strip().strip('"') == "heart_beat":
        return True
    if isinstance(decoded, dict):
        return decoded.get("ModeCode") == "heart_beat" or decoded.get("method") == "heart_beat"
    return False


# --------------------------------------------------------------------------- #
# Connection worker
# --------------------------------------------------------------------------- #

CONN_CONNECTING = "connecting"
CONN_LIVE = "live"
CONN_PERMISSION = "permission_required"
CONN_OFFLINE = "offline"
CONN_BLOCKED = "blocked"
CONN_STOPPED = "stopped"


@dataclass(frozen=True)
class PrinterEntry:
    """One printer tab."""

    key: str
    host: str
    label: str
    source: str  # "preset" | "config" | "extra"
    active: bool = False


class PrinterConnection:
    """Background worker owning exactly one WebSocket to one printer."""

    def __init__(
        self,
        printer: PrinterEntry,
        settings: PluginSettings,
        on_state: Callable[[str], None],
        on_status: Callable[[str, str, str], None],
        predecessor: threading.Thread | None = None,
        socket_factory: Callable[..., CfsWebSocket] = CfsWebSocket,
    ) -> None:
        self.printer = printer
        self.settings = settings
        self.state = CfsState()
        self._on_state = on_state
        self._on_status = on_status
        self._predecessor = predecessor
        self._socket_factory = socket_factory
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._ws: CfsWebSocket | None = None
        self._ws_lock = threading.Lock()
        self._pending_queries: list[tuple[float, str]] = []
        self._queries_lock = threading.Lock()
        self._last_write = 0.0
        self._last_feed = 0.0
        self.status = CONN_CONNECTING
        self.status_message = ""
        self.thread = threading.Thread(
            target=self._run, name=f"cfs-ws-{printer.key[:24]}", daemon=True
        )

    def start(self) -> None:
        """Start the worker thread."""
        self.thread.start()

    def stop(self) -> None:
        """Request shutdown; the worker sends Close(1000) and exits quickly."""
        self._stop.set()
        self._resume.set()

    def reconnect(self) -> None:
        """Wake a paused/backing-off worker for an immediate retry."""
        self._resume.set()

    @property
    def stopped(self) -> bool:
        """Return ``True`` once stop was requested."""
        return self._stop.is_set()

    def _set_status(self, status: str, message: str = "") -> None:
        self.status, self.status_message = status, message
        if not self._stop.is_set() or status == CONN_STOPPED:
            try:
                self._on_status(self.printer.key, status, message)
            except Exception as exc:  # pragma: no cover - defensive callback guard
                log(f"status callback failed: {exc}")

    def schedule_query(self, key: str, delay_s: float = 0.0) -> None:
        """Queue a read-only ``get`` query to be sent by the worker."""
        if key not in READ_ONLY_QUERY_KEYS:
            return
        with self._queries_lock:
            self._pending_queries.append((time.monotonic() + delay_s, key))

    def send_control(self, payload: dict[str, Any], *, feed: bool = False) -> None:
        """Send a validated write payload, enforcing write cooldowns."""
        now = time.monotonic()
        if now - self._last_write < WRITE_COOLDOWN_S:
            raise ControlError("rate_limited", "Please wait a moment before sending another command.")
        if feed and now - self._last_feed < FEED_COOLDOWN_S:
            raise ControlError("rate_limited", "A load/unload command was sent recently.")
        with self._ws_lock:
            ws = self._ws
        if ws is None or not ws.connected:
            raise ControlError("not_connected", "Printer is not connected.")
        ws.send_json(payload)
        self._last_write = now
        if feed:
            self._last_feed = now
        self.schedule_query("boxsInfo", 1.0)
        self.schedule_query("boxConfig", 1.0)

    def _wait(self, seconds: float) -> bool:
        """Sleep interruptibly; returns ``True`` when woken by stop/reconnect."""
        woke = self._resume.wait(seconds)
        self._resume.clear()
        return woke

    def _run(self) -> None:
        if self._predecessor is not None and self._predecessor.is_alive():
            self._predecessor.join(PREDECESSOR_JOIN_S)
        backoff = BACKOFF_INITIAL_S
        while not self._stop.is_set():
            self._set_status(CONN_CONNECTING)
            ws: CfsWebSocket | None = None
            try:
                ws = self._socket_factory(self.printer.host, self.settings.ws_port, self.settings.ws_path)
                ws.connect()
                with self._ws_lock:
                    self._ws = ws
                backoff = BACKOFF_INITIAL_S
                self._set_status(CONN_LIVE)
                self._session(ws)
                continue  # stop requested or manual reconnect: no backoff
            except PermissionError:
                self._set_status(
                    CONN_PERMISSION,
                    "Network permission was denied. Click Yes in OrcaSlicer's dialog (or allow Local Network access on macOS), then press Reconnect.",
                )
                self._close_ws(ws)
                self._wait(86400.0)  # paused until Reconnect/stop (no retry storm)
                continue
            except (HostBlockedError, HostValidationError) as exc:
                self._set_status(CONN_BLOCKED, str(exc))
                self._close_ws(ws)
                self._wait(86400.0)
                continue
            except socket.gaierror as exc:
                if self._stop.is_set():
                    break
                if self.printer.host.lower().endswith(".local"):
                    msg = "Could not resolve .local hostname. On Linux, enable Avahi/nss-mdns or enter the printer's RFC 1918 IPv4 address in Config."
                else:
                    msg = f"DNS lookup failed: {redact_text(str(exc))[:140]}"
                self._set_status(CONN_OFFLINE, msg)
            except (OSError, WebSocketError, ValueError) as exc:
                if self._stop.is_set():
                    break
                self._set_status(CONN_OFFLINE, f"{type(exc).__name__}: {redact_text(str(exc))[:160]}")
            finally:
                self._close_ws(ws)
            if self._stop.is_set():
                break
            if not self.settings.auto_reconnect:
                self._wait(86400.0)
                continue
            self._wait(backoff)
            backoff = min(BACKOFF_MAX_S, backoff * 2)
        self._set_status(CONN_STOPPED)

    def _close_ws(self, ws: CfsWebSocket | None) -> None:
        with self._ws_lock:
            if self._ws is ws:
                self._ws = None
        if ws is not None:
            try:
                ws.close(CLOSE_NORMAL)
            except Exception:  # pragma: no cover - best effort
                pass

    def _session(self, ws: CfsWebSocket) -> None:
        for key in READ_ONLY_QUERY_KEYS:
            ws.send_json({"method": "get", "params": {key: 1}})
        next_poll = time.monotonic() + BOXS_INFO_POLL_S
        while not self._stop.is_set():
            if self._resume.is_set():
                self._resume.clear()
                return  # manual reconnect requested
            for text in ws.recv_messages(RECV_POLL_S):
                self._handle_text(ws, text)
            now = time.monotonic()
            if now - ws.last_recv > RECV_STALE_S:
                raise WebSocketError("No data received from the printer; reconnecting.", CLOSE_GOING_AWAY)
            if now - ws.last_send > IDLE_PING_S:
                ws.ping()
            if now >= next_poll:
                ws.send_json({"method": "get", "params": {"boxsInfo": 1}})
                next_poll = now + BOXS_INFO_POLL_S
            with self._queries_lock:
                due = [key for when, key in self._pending_queries if when <= now]
                self._pending_queries = [(w, k) for w, k in self._pending_queries if w > now]
            for key in dict.fromkeys(due):
                ws.send_json({"method": "get", "params": {key: 1}})

    def _handle_text(self, ws: CfsWebSocket, text: str) -> None:
        try:
            decoded: Any = json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            decoded = None
        if is_heart_beat(text, decoded):
            ws.send_text("ok")
            return
        if self.state.apply_message(decoded):
            try:
                self._on_state(self.printer.key)
            except Exception as exc:  # pragma: no cover - defensive callback guard
                log(f"state callback failed: {exc}")


# --------------------------------------------------------------------------- #
# Multi-printer manager
# --------------------------------------------------------------------------- #


class PrinterManager:
    """Tracks printer tabs and keeps at most one active connection."""

    def __init__(
        self,
        on_state: Callable[[str], None],
        on_status: Callable[[str, str, str], None],
        socket_factory: Callable[..., CfsWebSocket] = CfsWebSocket,
    ) -> None:
        self._lock = threading.RLock()
        self._on_state = on_state
        self._on_status = on_status
        self._socket_factory = socket_factory
        self._printers: dict[str, PrinterEntry] = {}
        self._remembered: dict[str, PrinterEntry] = {}
        self._selected: str | None = None
        self._follow_active = True
        self._suspended = False
        self._session_controls: bool | None = None
        self._settings = PluginSettings()
        self._conn: PrinterConnection | None = None

    # ----- printer list -------------------------------------------------- #

    def update_printers(
        self,
        settings: PluginSettings,
        presets: Iterable[tuple[str, str]],
        active: tuple[str, str] | None,
    ) -> list[str]:
        """Rebuild the printer list from presets + Config; returns skip notes.

        Args:
            settings: Validated settings.
            presets: ``(label, print_host)`` pairs for known printer presets.
            active: ``(label, print_host)`` of the active printer preset.
        """
        notes: list[str] = []
        entries: dict[str, PrinterEntry] = {}
        active_key: str | None = None

        def add(label: str, raw_host: str, source: str, is_active: bool = False) -> None:
            nonlocal active_key
            try:
                host = parse_printer_host(raw_host).host
            except HostValidationError:
                if raw_host:
                    notes.append(f"Skipped printer '{sanitize_label(label, 'Printer')}' (host not allowed).")
                return
            key = host.lower()
            existing = entries.get(key)
            entries[key] = PrinterEntry(
                key=key,
                host=host,
                label=existing.label if existing else sanitize_label(label, host),
                source=existing.source if existing else source,
                active=is_active or (existing.active if existing else False),
            )
            if is_active:
                active_key = key

        with self._lock:
            if active and active[1]:
                add(active[0], active[1], "preset", True)
                if active_key:
                    self._remembered[active_key] = entries[active_key]
            for label, raw_host in presets:
                add(label, raw_host, "preset")
            for key, entry in self._remembered.items():
                if key not in entries:
                    entries[key] = PrinterEntry(key, entry.host, entry.label, entry.source, False)
            if settings.printer_ip:
                add("Configured printer", settings.printer_ip, "config")
            for extra in settings.extra_printers:
                add(extra.label, extra.host, "extra")

            settings_changed = settings != self._settings
            self._settings = settings
            self._printers = entries

            target = self._selected
            if target not in entries:
                target = None
            if self._follow_active and active_key:
                target = active_key
            if target is None and entries:
                if settings.printer_ip and settings.printer_ip.lower() in entries:
                    target = settings.printer_ip.lower()
                else:
                    target = active_key or next(iter(entries))
            self._apply_selection(target, force_restart=settings_changed)
        return notes

    def printers(self) -> list[PrinterEntry]:
        """Return the current printer tabs."""
        with self._lock:
            return list(self._printers.values())

    @property
    def selected(self) -> str | None:
        """Return the selected printer key."""
        with self._lock:
            return self._selected

    @property
    def settings(self) -> PluginSettings:
        """Return the settings snapshot currently in use."""
        with self._lock:
            return self._settings

    # ----- connection lifecycle ----------------------------------------- #

    def select(self, key: Any) -> bool:
        """Select a printer tab by key (user action)."""
        with self._lock:
            if not isinstance(key, str) or key not in self._printers:
                return False
            self._follow_active = self._printers[key].active
            self._apply_selection(key)
            return True

    def _apply_selection(self, key: str | None, force_restart: bool = False) -> None:
        changed = key != self._selected
        self._selected = key
        if self._suspended:
            return
        if changed or force_restart or self._conn is None or self._conn.stopped:
            self._start_connection()

    def _start_connection(self) -> None:
        old = self._conn
        predecessor: threading.Thread | None = None
        if old is not None:
            old.stop()
            predecessor = old.thread
        self._conn = None
        key = self._selected
        if key is None or key not in self._printers:
            return
        conn = PrinterConnection(
            self._printers[key],
            self._settings,
            self._on_state,
            self._on_status,
            predecessor=predecessor,
            socket_factory=self._socket_factory,
        )
        self._conn = conn
        conn.start()

    def suspend(self) -> None:
        """Close the active socket (page hidden / unload)."""
        with self._lock:
            self._suspended = True
            if self._conn is not None:
                self._conn.stop()

    def resume(self) -> None:
        """Re-open the selected printer socket (page visible again)."""
        with self._lock:
            self._suspended = False
            if self._conn is None or self._conn.stopped:
                self._start_connection()

    def reconnect(self) -> None:
        """Force an immediate reconnect of the selected printer."""
        with self._lock:
            self._suspended = False
            if self._conn is None or self._conn.stopped:
                self._start_connection()
            else:
                self._conn.reconnect()

    def connection(self) -> PrinterConnection | None:
        """Return the active connection (if any)."""
        with self._lock:
            return self._conn

    def shutdown(self, join_timeout: float = 2.0) -> None:
        """Stop the active connection and wait briefly for the worker to exit."""
        with self._lock:
            conn, self._conn = self._conn, None
            self._suspended = True
        if conn is not None:
            conn.stop()
            if conn.thread.is_alive() and conn.thread is not threading.current_thread():
                conn.thread.join(join_timeout)

    def set_session_controls(self, enabled: Any) -> bool:
        """Override write-gate state for the current session (strict bool)."""
        if not isinstance(enabled, bool):
            return False
        with self._lock:
            self._session_controls = enabled
        return True

    def controls_enabled(self) -> bool:
        """Return effective write-gate state (session toggle overrides Config)."""
        with self._lock:
            return self._settings.enable_controls if self._session_controls is None else self._session_controls

    def send_control(self, action: Any, params: Any) -> dict[str, Any]:
        """Validate and send a control command to the selected printer."""
        with self._lock:
            conn = self._conn
            enabled = self._settings.enable_controls if self._session_controls is None else self._session_controls
        if conn is None or conn.stopped:
            raise ControlError("not_connected", "Printer is not connected.")
        payload = build_control_command(action, params, conn.state, enable_controls=enabled)
        conn.send_control(payload, feed=action == "feed")
        return payload

    def view(self) -> dict[str, Any]:
        """Return a JSON-safe view model for the UI."""
        with self._lock:
            conn, selected = self._conn, self._selected
            enabled = self._settings.enable_controls if self._session_controls is None else self._session_controls
            session_override = self._session_controls is not None
            printers = [
                {
                    "key": p.key,
                    "label": p.label,
                    "host": p.host,
                    "source": p.source,
                    "active": p.active,
                    "selected": p.key == self._selected,
                }
                for p in self._printers.values()
            ]
        data: dict[str, Any] = {
            "printers": printers,
            "selected": selected,
            "enable_controls": enabled,
            "session_override": session_override,
            "connection": {"status": CONN_STOPPED, "message": ""},
            "printer": None,
        }
        if conn is not None:
            snap = conn.state.snapshot()
            interlock: str | None = None
            try:
                check_interlock(conn.state)
            except ControlError as exc:
                interlock = str(exc)
            data["connection"] = {"status": conn.status, "message": conn.status_message}
            data["printer"] = snap
            data["interlock"] = interlock
        return data


# --------------------------------------------------------------------------- #
# Post-message throttle
# --------------------------------------------------------------------------- #


class Throttle:
    """Coalesces frequent UI updates to at most one call per interval."""

    def __init__(self, fn: Callable[[], None], interval_ms: int = DEFAULT_REFRESH_THROTTLE_MS) -> None:
        self._fn = fn
        self._interval = interval_ms / 1000.0
        self._lock = threading.Lock()
        self._last = 0.0
        self._timer: threading.Timer | None = None
        self._closed = False

    def set_interval(self, interval_ms: int) -> None:
        """Update the minimum interval."""
        self._interval = max(MIN_REFRESH_THROTTLE_MS, interval_ms) / 1000.0

    def trigger(self) -> None:
        """Run now if allowed, otherwise schedule one trailing call."""
        with self._lock:
            if self._closed:
                return
            wait = self._last + self._interval - time.monotonic()
            if wait <= 0:
                self._last = time.monotonic()
                run_now = True
            else:
                run_now = False
                if self._timer is None:
                    self._timer = threading.Timer(wait, self._fire)
                    self._timer.daemon = True
                    self._timer.start()
        if run_now:
            self._fn()

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed:
                return
            self._last = time.monotonic()
        self._fn()

    def close(self) -> None:
        """Cancel pending calls."""
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


# --------------------------------------------------------------------------- #
# OrcaSlicer host helpers (UI thread only)
# --------------------------------------------------------------------------- #


def is_on_ui_thread() -> bool:
    """Return ``True`` on OrcaSlicer's UI thread (``app_info`` enforces main thread)."""
    host = getattr(orca, "host", None)
    fn = getattr(host, "app_info", None) if host is not None else None
    if not callable(fn):
        return False
    try:
        fn()
        return True
    except Exception:
        return False


def _preset_label_and_host(preset: Any) -> tuple[str, str] | None:
    try:
        raw_host = preset.config_value("print_host")
    except Exception:
        return None
    if not isinstance(raw_host, str) or not raw_host.strip():
        return None
    label = ""
    label_fn = getattr(preset, "label", None)
    try:
        label = label_fn() if callable(label_fn) else str(getattr(preset, "name", "") or "")
    except Exception:
        label = ""
    return (label if isinstance(label, str) else "", raw_host)


def read_printers_on_ui_thread() -> tuple[tuple[str, str] | None, list[tuple[str, str]]]:
    """Return ``(active, others)`` printer ``(label, print_host)`` pairs.

    The active preset API is verified; enumeration of other printer presets is
    attempted defensively and silently skipped when not exposed by the host.
    """
    host = getattr(orca, "host", None)
    bundle_fn = getattr(host, "preset_bundle", None) if host is not None else None
    if not callable(bundle_fn):
        return None, []
    try:
        bundle = bundle_fn()
    except Exception:
        return None, []
    if bundle is None:
        return None, []
    active: tuple[str, str] | None = None
    try:
        preset = bundle.current_printer_preset()
        if preset is not None:
            active = _preset_label_and_host(preset)
    except Exception:
        active = None
    others: list[tuple[str, str]] = []
    for attr in ("printer_presets", "printers"):
        source = getattr(bundle, attr, None)
        try:
            items = source() if callable(source) else source
            if items is None or isinstance(items, (str, bytes)):
                continue
            for idx, item in enumerate(items):
                if idx >= 128:
                    break
                pair = _preset_label_and_host(item)
                if pair is not None:
                    others.append(pair)
        except Exception:
            continue
        if others:
            break
    return active, others


# --------------------------------------------------------------------------- #
# UI (self-contained dark Creality-style Pages interface)
# --------------------------------------------------------------------------- #


UI_HTML: str = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:;">
<title>Creality CFS</title>
<style>
:root{
  --bg:#121417;--bg2:#171a1e;--card:#1d2126;--card2:#23282e;--line:#2d333b;--line2:#3d4652;
  --text:#f0f3f7;--muted:#b6c0cc;--dim:#9aa6b4;--accent:#1ec28b;--accent2:#17a576;
  --warn:#f0a73a;--err:#ef5350;--info:#4aa3ff;--radius:12px;
  --shadow:0 1px 0 rgba(255,255,255,.04) inset,0 6px 18px rgba(0,0,0,.32);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
  font:13px/1.45 "Segoe UI",system-ui,-apple-system,Roboto,"Helvetica Neue",Arial,sans-serif;
  -webkit-font-smoothing:antialiased;user-select:none}
button{font:inherit;color:var(--text)}
.hidden{display:none!important}
/* ---------- top bar ---------- */
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;
  padding:8px 14px;background:linear-gradient(180deg,#191c21,#15181c);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:8px;font-weight:600;letter-spacing:.2px;white-space:nowrap;color:var(--text)}
.brand svg{width:22px;height:22px}
.tabs{display:flex;gap:6px;flex:1;overflow-x:auto;scrollbar-width:thin;padding:2px 0}
.tab{display:flex;align-items:center;gap:8px;padding:6px 12px;border-radius:9px;border:1px solid var(--line);
  background:var(--card);color:var(--text);cursor:pointer;white-space:nowrap;transition:background .15s,border-color .15s}
.tab:hover{background:var(--card2);border-color:var(--line2)}
.tab.sel{border-color:var(--accent);background:rgba(30,194,139,.10)}
.tab .tl{font-weight:600;color:var(--text)}
.tab .th{color:var(--muted);font-size:11px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex:none}
.dot.live{background:var(--accent);box-shadow:0 0 0 3px rgba(30,194,139,.18)}
.dot.connecting{background:var(--info);animation:pulse 1.2s infinite}
.dot.permission_required{background:var(--warn)}
.dot.offline,.dot.blocked{background:var(--err)}
@keyframes pulse{50%{opacity:.35}}
.badge{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:11px;
  font-weight:600;border:1px solid var(--line2);color:var(--muted);background:var(--bg2);white-space:nowrap}
.badge.auto{color:var(--accent);border-color:rgba(30,194,139,.45)}
.badge.lock{color:var(--warn);border-color:rgba(240,167,58,.45)}
.badge.on{color:var(--accent);border-color:rgba(30,194,139,.45)}
.mode-toggle{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;font-size:12px;
  font-weight:700;cursor:pointer;white-space:nowrap;border:1px solid var(--line2);transition:background .15s,border-color .15s}
.mode-toggle.locked{color:var(--text);background:var(--card2);border-color:#535d69}
.mode-toggle.locked:hover{background:#2d343d;border-color:#748191}
.mode-toggle.active{color:#ffd089;background:rgba(240,167,58,.16);border-color:rgba(240,167,58,.75)}
.mode-toggle.active:hover{background:rgba(240,167,58,.24)}
.top-actions{display:flex;align-items:center;gap:8px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:6px 12px;border-radius:8px;
  border:1px solid var(--line2);background:var(--card2);color:var(--text);cursor:pointer;font-weight:600;font-size:12px;
  transition:background .15s,border-color .15s,opacity .15s}
.btn:hover:not(:disabled){background:#2d343d;border-color:#535d69}
.btn:disabled{opacity:.58;color:var(--muted);cursor:not-allowed}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#06140e}
.btn.primary:hover:not(:disabled){background:#27d398}
.btn.danger{color:var(--err);border-color:rgba(239,83,80,.5)}
.btn.sm{padding:3px 8px;font-size:11px;border-radius:6px}
/* ---------- layout ---------- */
.wrap{padding:12px 14px 24px;display:flex;flex-direction:column;gap:12px}
.banner{display:flex;gap:10px;align-items:flex-start;padding:9px 12px;border-radius:10px;border:1px solid;
  font-size:12px}
.banner.warn{border-color:rgba(240,167,58,.4);background:rgba(240,167,58,.08);color:#f6c477}
.banner.err{border-color:rgba(239,83,80,.4);background:rgba(239,83,80,.08);color:#f28b89}
.banner.info{border-color:rgba(74,163,255,.35);background:rgba(74,163,255,.07);color:#9ccaff}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow)}
/* ---------- status strip ---------- */
.statusbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px 18px;padding:10px 14px}
.stat{display:flex;flex-direction:column;min-width:64px}
.stat .k{font-size:10px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted)}
.stat .v{font-weight:600;font-variant-numeric:tabular-nums;color:var(--text)}
.stat .v small{color:var(--muted);font-weight:500}
.chip{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;font-weight:600;
  font-size:12px;background:var(--bg2);border:1px solid var(--line2)}
.chip.idle{color:var(--accent);border-color:rgba(30,194,139,.4)}
.chip.busy{color:var(--info);border-color:rgba(74,163,255,.45)}
.chip.err{color:var(--err);border-color:rgba(239,83,80,.5)}
.chip.warn{color:var(--warn);border-color:rgba(240,167,58,.5)}
.progress{flex:1;min-width:140px;display:flex;align-items:center;gap:8px}
.bar{flex:1;height:6px;border-radius:3px;background:var(--line);overflow:hidden}
.bar>i{display:block;height:100%;background:linear-gradient(90deg,var(--accent2),var(--accent));border-radius:3px}
/* ---------- settings ---------- */
.settings{display:flex;flex-wrap:wrap;align-items:center;gap:8px 22px;padding:10px 14px;color:var(--text)}
.settings h4{margin:0 8px 0 0;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.toggle{display:flex;align-items:center;gap:8px;cursor:pointer;color:var(--text)}
.toggle.dis{cursor:not-allowed;opacity:.82}
.toggle input{display:none}
.sw{width:34px;height:19px;border-radius:10px;background:var(--line2);position:relative;transition:background .15s;flex:none}
.sw::after{content:"";position:absolute;top:2px;left:2px;width:15px;height:15px;border-radius:50%;background:#dce2e9;
  transition:transform .15s}
.toggle input:checked+.sw{background:var(--accent)}
.toggle input:checked+.sw::after{transform:translateX(15px);background:#fff}
.toggle .tt{font-weight:600;color:var(--text)}
/* ---------- units ---------- */
.units{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,520px),1fr));gap:12px}
.unit-head{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;padding:10px 14px;border-bottom:1px solid var(--line);color:var(--text)}
.unit-title{display:flex;align-items:center;gap:8px;font-weight:700;font-size:14px;color:var(--text)}
.unit-title svg{width:20px;height:20px}
.unit-meta{display:flex;align-items:center;gap:14px;margin-left:auto;flex-wrap:wrap}
.env{display:flex;align-items:center;gap:5px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--text)}
.env svg{width:14px;height:14px;opacity:.9}
.hum.dry{color:var(--accent)}.hum.moderate{color:var(--warn)}.hum.humid{color:var(--err)}
.slots{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;padding:12px}
.slots.single{grid-template-columns:minmax(0,1fr)}
@media (max-width:640px){.slots{grid-template-columns:repeat(2,minmax(0,1fr))}.actions .btn.sm{font-size:10px}}
.slot{position:relative;display:flex;flex-direction:column;align-items:center;gap:4px;padding:24px 6px 8px;
  border-radius:10px;background:var(--bg2);border:1px solid var(--line);transition:border-color .15s,background .15s;height:100%}
.slot:hover{border-color:var(--line2);background:#1b2026}
.slot.loaded{border-color:var(--accent);background:rgba(30,194,139,.07)}
.slot svg.spool{width:100%;max-width:112px;height:auto;aspect-ratio:1/1}
.slot.loaded svg.spool{filter:drop-shadow(0 0 6px rgba(30,194,139,.45))}
.slot-label{display:flex;align-items:center;gap:6px;font-weight:700;font-size:13px;color:var(--text)}
.slot-label .th{color:var(--muted);font-weight:600;font-size:12px}
.slot-type{font-weight:600;font-size:12px;color:var(--text);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.slot-name{color:var(--muted);font-size:11px;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-height:16px}
.slot-top-right{position:absolute;top:5px;right:5px;display:flex;align-items:center;gap:4px;z-index:2}
.tag{position:absolute;top:6px;font-size:10px;font-weight:700;padding:1px 6px;border-radius:999px;letter-spacing:.3px}
.tag.rfid{left:6px;color:#9ccaff;background:rgba(74,163,255,.14);border:1px solid rgba(74,163,255,.4)}
.tag.manual{left:6px;color:var(--text);background:var(--card2);border:1px solid var(--line2)}
.tag.loaded{position:static;color:#06140e;background:var(--accent)}
.edit-icon{width:22px;height:22px;padding:0;border-radius:6px;border:1px solid var(--line2);background:var(--card2);color:var(--text);
  display:inline-flex;align-items:center;justify-content:center;cursor:pointer}
.edit-icon:hover:not(:disabled){background:#2d343d;border-color:var(--accent);color:var(--accent)}
.edit-icon:disabled{opacity:.55;cursor:not-allowed}
.actions{display:flex;gap:4px;flex-wrap:nowrap;justify-content:center;margin-top:auto;padding-top:4px;width:100%}
.actions .btn.sm{flex:1 1 0;min-width:0;padding:4px 6px;white-space:nowrap}
.ext-wrap{max-width:260px;justify-self:start}
.empty-state{padding:40px 20px;text-align:center;color:var(--muted)}
.empty-state h3{color:var(--text);margin:0 0 6px}
.empty-state code{background:var(--card2);padding:1px 6px;border-radius:5px;color:var(--text)}
/* ---------- modal ---------- */
.modal{position:fixed;inset:0;z-index:50;display:flex;align-items:center;justify-content:center;
  background:rgba(5,6,8,.62);backdrop-filter:blur(2px);padding:16px}
.dialog{width:min(440px,100%);background:var(--card);border:1px solid var(--line2);border-radius:14px;
  box-shadow:0 20px 50px rgba(0,0,0,.5);overflow:hidden}
.dialog header{display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid var(--line)}
.dialog header h3{margin:0;font-size:15px}
.dialog .body{padding:14px 16px;display:flex;flex-direction:column;gap:12px}
.dialog footer{display:flex;justify-content:flex-end;gap:8px;padding:12px 16px;border-top:1px solid var(--line);background:var(--bg2)}
.edit-grid{display:grid;grid-template-columns:120px 1fr;gap:14px;align-items:center}
.edit-grid svg{width:120px;height:120px}
.field{display:flex;flex-direction:column;gap:5px}
.field label{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
select,input[type=text]{width:100%;padding:7px 9px;border-radius:8px;border:1px solid var(--line2);background:var(--bg2);
  color:var(--text);font:inherit;outline:none;user-select:text}
select:focus,input[type=text]:focus{border-color:var(--accent)}
input[type=text].bad{border-color:var(--err)}
.color-row{display:flex;gap:8px;align-items:center}
input[type=color]{width:38px;height:32px;padding:0;border:1px solid var(--line2);border-radius:8px;background:none;cursor:pointer}
.swatches{display:flex;flex-wrap:wrap;gap:6px}
.swatch{width:20px;height:20px;border-radius:50%;border:1px solid rgba(255,255,255,.18);cursor:pointer;padding:0}
.swatch:hover{transform:scale(1.12)}
.hint{color:var(--muted);font-size:12px}
.form-err{color:var(--err);font-size:12px;min-height:16px}
.x{background:none;border:none;color:var(--muted);cursor:pointer;font-size:18px;line-height:1;padding:2px 6px}
.x:hover{color:var(--text)}
/* ---------- toasts ---------- */
.toasts{position:fixed;right:14px;bottom:14px;z-index:60;display:flex;flex-direction:column;gap:8px;max-width:340px}
.toast{padding:9px 12px;border-radius:9px;background:var(--card2);border:1px solid var(--line2);box-shadow:var(--shadow);
  font-size:12px;animation:tin .18s ease-out}
.toast.ok{border-color:rgba(30,194,139,.5)}.toast.err{border-color:rgba(239,83,80,.55)}
@keyframes tin{from{transform:translateY(6px);opacity:0}}
.foot{color:var(--dim);font-size:11px;text-align:right}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <rect x="2.5" y="4" width="19" height="16" rx="3" stroke="#1ec28b" stroke-width="1.6"/>
      <circle cx="8" cy="12" r="2.6" stroke="#e6e9ee" stroke-width="1.4"/>
      <circle cx="16" cy="12" r="2.6" stroke="#e6e9ee" stroke-width="1.4"/>
    </svg>
    <span>Creality CFS</span>
  </div>
  <nav id="tabs" class="tabs" aria-label="Printers"></nav>
  <div class="top-actions">
    <button id="modeToggle" class="mode-toggle locked" type="button" aria-pressed="false" title="Toggle write controls for this session">Locked (Read-Only)</button>
    <button id="reconnectBtn" class="btn" type="button" title="Reconnect to the selected printer">Reconnect</button>
  </div>
</header>

<div class="wrap">
  <div id="banners"></div>
  <section id="statusbar" class="card statusbar hidden"></section>
  <section id="settings" class="card settings hidden"></section>
  <main id="units" class="units"></main>
  <div id="emptyState" class="empty-state hidden"></div>
  <div id="foot" class="foot"></div>
</div>

<div id="editModal" class="modal hidden" role="dialog" aria-modal="true" aria-labelledby="editTitle">
  <div class="dialog">
    <header><h3 id="editTitle">Edit Spool</h3><button class="x" type="button" data-close="editModal" aria-label="Close">&times;</button></header>
    <div class="body">
      <div class="edit-grid">
        <div id="editPreview"></div>
        <div style="display:flex;flex-direction:column;gap:10px">
          <div class="field"><label for="matSelect">Material</label><select id="matSelect"></select></div>
          <div class="field"><label for="hexInput">Color</label>
            <div class="color-row"><input id="colorInput" type="color" value="#ffffff"><input id="hexInput" type="text" maxlength="7" spellcheck="false" placeholder="#RRGGBB"></div>
          </div>
        </div>
      </div>
      <div id="swatches" class="swatches"></div>
      <div id="editTemps" class="hint"></div>
      <div id="editErr" class="form-err"></div>
    </div>
    <footer><button class="btn" type="button" data-close="editModal">Cancel</button><button id="editSave" class="btn primary" type="button">Save</button></footer>
  </div>
</div>

<div id="confirmModal" class="modal hidden" role="dialog" aria-modal="true" aria-labelledby="confirmTitle">
  <div class="dialog">
    <header><h3 id="confirmTitle">Confirm</h3><button class="x" type="button" data-close="confirmModal" aria-label="Close">&times;</button></header>
    <div class="body"><div id="confirmText"></div><div id="confirmHint" class="hint"></div><div id="confirmErr" class="form-err"></div></div>
    <footer><button class="btn" type="button" data-close="confirmModal">Cancel</button><button id="confirmOk" class="btn primary" type="button">Confirm</button></footer>
  </div>
</div>

<div id="toasts" class="toasts" aria-live="polite"></div>

<script>
(function () {
  "use strict";
  var HEX = /^#[0-9A-Fa-f]{6}$/;
  var SVGNS = "http://www.w3.org/2000/svg";
  var SWATCHES = ["#FFFFFF","#000000","#9EA2A2","#C12E1F","#FF6A14","#FCE300","#4C8D2B","#0A2989","#0032A0","#9E007E","#F3BBCA","#713F2A","#B68601","#7CE0D3"];
  var CONFIG_LABELS = {
    autoRefill: ["Auto-Refill", "Switch to a matching spool when filament runs out"],
    cAutoFeed: ["Auto-Feed", "Feed filament automatically when a spool is inserted"],
    cAutoUpdateFilament: ["Auto-Update Filament", "Update filament info automatically when a spool is inserted"]
  };
  var STATUS_TEXT = {live: "Live", connecting: "Connecting", permission_required: "Permission required",
    offline: "Offline", blocked: "Blocked", stopped: "Disconnected"};

  var view = null, catalog = [], lastSig = "", reqSeq = 0, pending = {}, gradSeq = 0;
  var editCtx = null, confirmCtx = null;

  /* ---------- helpers ---------- */
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function svg(tag, attrs) {
    var n = document.createElementNS(SVGNS, tag);
    if (attrs) for (var k in attrs) if (Object.prototype.hasOwnProperty.call(attrs, k)) n.setAttribute(k, String(attrs[k]));
    return n;
  }
  function safeColor(c) { return (typeof c === "string" && HEX.test(c)) ? c.toUpperCase() : null; }
  function shade(hex, f) {
    var c = safeColor(hex); if (!c) return "#3A414A";
    var out = "#";
    for (var i = 1; i < 7; i += 2) {
      var v = parseInt(c.substr(i, 2), 16);
      v = f < 0 ? Math.round(v * (1 + f)) : Math.round(v + (255 - v) * f);
      v = Math.max(0, Math.min(255, v));
      out += (v < 16 ? "0" : "") + v.toString(16);
    }
    return safeColor(out) || "#3A414A";
  }
  function luminance(hex) {
    var c = safeColor(hex); if (!c) return 0;
    var r = parseInt(c.substr(1, 2), 16), g = parseInt(c.substr(3, 2), 16), b = parseInt(c.substr(5, 2), 16);
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  }
  function num(v, digits) { return (typeof v === "number" && isFinite(v)) ? v.toFixed(digits) : "--"; }
  function fmtTime(s) {
    if (typeof s !== "number" || !isFinite(s) || s <= 0) return "--";
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return h > 0 ? (h + "h " + m + "m") : (m + "m");
  }
  function send(msg) {
    if (window.orca && typeof window.orca.postMessage === "function") {
      try { window.orca.postMessage(msg); } catch (e) { /* host unavailable */ }
    }
  }
  function toast(text, kind) {
    var t = el("div", "toast " + (kind || ""), text);
    $("toasts").appendChild(t);
    setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 4200);
  }
  function icon(kind) {
    var s = svg("svg", {viewBox: "0 0 24 24", fill: "none", "aria-hidden": "true"});
    if (kind === "temp") {
      s.appendChild(svg("path", {d: "M10 4a2 2 0 1 1 4 0v9.5a4 4 0 1 1-4 0z", stroke: "currentColor", "stroke-width": "1.8"}));
    } else if (kind === "hum") {
      s.appendChild(svg("path", {d: "M12 3.5c3.5 4.2 6 7.4 6 10.5a6 6 0 0 1-12 0c0-3.1 2.5-6.3 6-10.5z", stroke: "currentColor", "stroke-width": "1.8"}));
    } else {
      s.appendChild(svg("rect", {x: "3", y: "5", width: "18", height: "14", rx: "3", stroke: "#1ec28b", "stroke-width": "1.6"}));
      for (var i = 0; i < 4; i++) s.appendChild(svg("circle", {cx: String(6.5 + i * 3.7), cy: "12", r: "1.4", fill: "#e6e9ee"}));
    }
    return s;
  }

  /* ---------- spool SVG ---------- */
  function spoolSvg(slot, size) {
    var s = svg("svg", {viewBox: "0 0 120 120", "class": "spool", role: "img"});
    if (size) { s.setAttribute("width", size); s.setAttribute("height", size); }
    var color = slot ? safeColor(slot.color) : null;
    var empty = !slot || slot.empty || !color;
    var gid = "g" + (++gradSeq);
    var defs = svg("defs");
    var grad = svg("radialGradient", {id: gid, cx: "50%", cy: "45%", r: "60%"});
    grad.appendChild(svg("stop", {offset: "0%", "stop-color": empty ? "#2a2f36" : shade(color, 0.22)}));
    grad.appendChild(svg("stop", {offset: "70%", "stop-color": empty ? "#22262c" : color}));
    grad.appendChild(svg("stop", {offset: "100%", "stop-color": empty ? "#1c1f24" : shade(color, -0.35)}));
    defs.appendChild(grad);
    s.appendChild(defs);

    s.appendChild(svg("circle", {cx: 60, cy: 60, r: 57, fill: "#262b31", stroke: "#3a414a", "stroke-width": 1.5}));
    if (empty) {
      s.appendChild(svg("circle", {cx: 60, cy: 60, r: 45, fill: "url(#" + gid + ")", stroke: "#4a525c", "stroke-width": 1.5, "stroke-dasharray": "5 5"}));
    } else {
      var edge = luminance(color) > 0.85 ? "#9aa3ad" : (luminance(color) < 0.08 ? "#4a525c" : shade(color, -0.45));
      s.appendChild(svg("circle", {cx: 60, cy: 60, r: 45, fill: "url(#" + gid + ")", stroke: edge, "stroke-width": 1}));
      [39, 33, 27].forEach(function (r) {
        s.appendChild(svg("circle", {cx: 60, cy: 60, r: r, fill: "none", stroke: "rgba(0,0,0,.16)", "stroke-width": 0.8}));
      });
      s.appendChild(svg("path", {d: "M30 42a36 36 0 0 1 22-16", stroke: "rgba(255,255,255,.28)", "stroke-width": 3, "stroke-linecap": "round", fill: "none"}));
    }
    if (slot && typeof slot.percent === "number") {
      var circ = 2 * Math.PI * 52.5, pct = Math.max(0, Math.min(100, slot.percent));
      s.appendChild(svg("circle", {cx: 60, cy: 60, r: 52.5, fill: "none", stroke: "#323840", "stroke-width": 3.5}));
      var arcColor = pct <= 15 ? "#ef5350" : (pct <= 35 ? "#f0a73a" : "#1ec28b");
      s.appendChild(svg("circle", {cx: 60, cy: 60, r: 52.5, fill: "none", stroke: arcColor, "stroke-width": 3.5,
        "stroke-linecap": "round", "stroke-dasharray": (circ * pct / 100).toFixed(2) + " " + circ.toFixed(2),
        transform: "rotate(-90 60 60)"}));
    }
    s.appendChild(svg("circle", {cx: 60, cy: 60, r: 18, fill: "#1b1e23", stroke: "#4a525c", "stroke-width": 1.5}));
    for (var i = 0; i < 3; i++) {
      var a = (i * 120 - 90) * Math.PI / 180;
      s.appendChild(svg("circle", {cx: (60 + Math.cos(a) * 11).toFixed(2), cy: (60 + Math.sin(a) * 11).toFixed(2), r: 3, fill: "#2c3138"}));
    }
    s.appendChild(svg("circle", {cx: 60, cy: 60, r: 6, fill: "#0e1013", stroke: "#3a414a", "stroke-width": 1}));
    if (empty) {
      var t = svg("text", {x: 60, y: 99, "text-anchor": "middle", fill: "#6b7480", "font-size": 10, "font-weight": 600});
      t.textContent = "EMPTY";
      s.appendChild(t);
    }
    var title = svg("title");
    title.textContent = empty ? "Empty slot" : ((slot.type || "Unknown") + " " + color);
    s.appendChild(title);
    return s;
  }

  /* ---------- control state ---------- */
  function lockReason() {
    if (!view) return "Not connected.";
    if (!view.enable_controls) return "Locked (Read-Only): click Locked (Read-Only) in the top bar or set enable_controls to true in Config.";
    if (!view.connection || view.connection.status !== "live") return "Printer is not connected.";
    if (view.interlock) return view.interlock;
    return null;
  }
  function control(action, params, onDone) {
    var id = "r" + (++reqSeq);
    pending[id] = onDone || null;
    send({type: "control", action: action, params: params, request_id: id});
    setTimeout(function () {
      if (Object.prototype.hasOwnProperty.call(pending, id)) {
        var cb = pending[id]; delete pending[id];
        if (cb) cb({ok: false, message: "No response from plugin."});
      }
    }, 8000);
  }

  /* ---------- render: tabs ---------- */
  function renderTabs() {
    var nav = $("tabs"); nav.replaceChildren();
    var conn = (view && view.connection) ? view.connection.status : "stopped";
    (view && view.printers || []).forEach(function (p) {
      var b = el("button", "tab" + (p.selected ? " sel" : ""));
      b.type = "button";
      b.title = (p.selected ? (STATUS_TEXT[conn] || conn) + " - " : "") + p.label + " (" + p.host + ")";
      b.appendChild(el("span", "dot" + (p.selected ? " " + conn : "")));
      var txt = el("span");
      txt.appendChild(el("span", "tl", p.label));
      txt.appendChild(document.createTextNode(" "));
      txt.appendChild(el("span", "th", p.host));
      b.appendChild(txt);
      if (p.active) b.appendChild(el("span", "badge auto", "Auto"));
      else if (p.source === "extra" || p.source === "config") b.appendChild(el("span", "badge", "Manual"));
      b.addEventListener("click", function () { if (!p.selected) send({type: "select_printer", key: p.key}); });
      nav.appendChild(b);
    });
    var toggle = $("modeToggle");
    if (view && view.enable_controls) {
      toggle.className = "mode-toggle active";
      toggle.textContent = "Controls Active";
      toggle.setAttribute("aria-pressed", "true");
      toggle.title = view.session_override
        ? "Unlocked for this session only. Click to lock (Read-Only)."
        : "Unlocked via Config (enable_controls: true). Click to lock for this session.";
    } else {
      toggle.className = "mode-toggle locked";
      toggle.textContent = "Locked (Read-Only)";
      toggle.setAttribute("aria-pressed", "false");
      toggle.title = "Click to unlock write controls for this session (busy/printing interlocks stay active).";
    }
  }

  /* ---------- render: banners ---------- */
  function renderBanners() {
    var box = $("banners"); box.replaceChildren();
    function add(kind, text) { box.appendChild(el("div", "banner " + kind, text)); }
    if (!view) return;
    var c = view.connection || {};
    if (c.status === "permission_required") add("warn", c.message || "OrcaSlicer needs network permission. Click Yes in the dialog, then press Reconnect.");
    else if (c.status === "blocked") add("err", "Connection blocked: " + (c.message || "host not allowed."));
    else if (c.status === "offline") add("err", "Printer offline. Retrying automatically. " + (c.message || ""));
    else if (c.status === "connecting" && view.printers && view.printers.length) add("info", "Connecting to printer...");
    (view.config_errors || []).forEach(function (e) { add("warn", "Config: " + e); });
    (view.notes || []).forEach(function (n) { add("info", n); });
  }

  /* ---------- render: status strip ---------- */
  function stat(k, v, sub) {
    var d = el("div", "stat"); d.appendChild(el("span", "k", k));
    var vv = el("span", "v", v); if (sub) { vv.appendChild(document.createTextNode(" ")); vv.appendChild(el("small", null, sub)); }
    d.appendChild(vv); return d;
  }
  function renderStatus() {
    var bar = $("statusbar"); bar.replaceChildren();
    var p = view && view.printer; if (!p) { bar.classList.add("hidden"); return; }
    bar.classList.remove("hidden");
    var st = p.status || {};
    var cls = st.error_code ? "err" : (st.busy ? "busy" : (st.state === null || st.state === undefined ? "warn" : "idle"));
    bar.appendChild(el("span", "chip " + cls, st.state_label || "Unknown"));
    if (st.model) bar.appendChild(stat("Model", st.model));
    bar.appendChild(stat("Nozzle", num(st.nozzle_temp, 0) + " \u00B0C", st.nozzle_target ? "/ " + num(st.nozzle_target, 0) : ""));
    bar.appendChild(stat("Bed", num(st.bed_temp, 0) + " \u00B0C", st.bed_target ? "/ " + num(st.bed_target, 0) : ""));
    if (st.chamber_temp !== null && st.chamber_temp !== undefined)
      bar.appendChild(stat("Chamber", num(st.chamber_temp, 0) + " \u00B0C", st.chamber_target ? "/ " + num(st.chamber_target, 0) : ""));
    if (st.cfs_connected !== null && st.cfs_connected !== undefined)
      bar.appendChild(stat("CFS", st.cfs_connected ? "Connected" : "Not connected"));
    var loaded = findLoaded(p);
    if (loaded) bar.appendChild(stat("Active", loaded.tool));
    if (st.busy && typeof st.progress === "number") {
      var pr = el("div", "progress");
      var b = el("div", "bar"), fill = el("i"); fill.style.width = Math.max(0, Math.min(100, st.progress)) + "%";
      b.appendChild(fill); pr.appendChild(b);
      pr.appendChild(el("span", null, st.progress + "%"));
      if (st.total_layers) pr.appendChild(el("span", "th", "L " + (st.layer || 0) + "/" + st.total_layers));
      pr.appendChild(el("span", "th", fmtTime(st.time_left_s) + " left"));
      bar.appendChild(pr);
    }
    if (st.error_code) bar.appendChild(el("span", "chip err", "Error " + st.error_code));
  }
  function findLoaded(p) {
    var hit = null;
    (p.units || []).forEach(function (u) { (u.slots || []).forEach(function (s) { if (s.loaded) hit = s; }); });
    if (!hit && p.external && p.external.loaded) hit = p.external;
    return hit;
  }

  /* ---------- render: settings ---------- */
  function renderSettings() {
    var box = $("settings"); box.replaceChildren();
    var p = view && view.printer;
    var cfg = p && p.box_config ? p.box_config : null;
    var keys = cfg ? Object.keys(CONFIG_LABELS).filter(function (k) { return Object.prototype.hasOwnProperty.call(cfg, k); }) : [];
    if (!cfg || (!keys.length && !Object.prototype.hasOwnProperty.call(cfg, "cSelfTest"))) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    box.appendChild(el("h4", null, "CFS Settings"));
    var lock = lockReason();
    keys.forEach(function (k) {
      var lab = el("label", "toggle" + (lock ? " dis" : ""));
      lab.title = lock || CONFIG_LABELS[k][1];
      var inp = document.createElement("input"); inp.type = "checkbox"; inp.checked = cfg[k] === 1; inp.disabled = !!lock;
      inp.addEventListener("change", function () {
        var want = inp.checked;
        inp.disabled = true;
        control("box_config", {key: k, value: want}, function (r) {
          if (!r.ok) { inp.checked = !want; toast(r.message || "Command rejected.", "err"); }
          else toast(CONFIG_LABELS[k][0] + (want ? " enabled" : " disabled"), "ok");
          inp.disabled = !!lockReason();
        });
      });
      lab.appendChild(inp); lab.appendChild(el("span", "sw")); lab.appendChild(el("span", "tt", CONFIG_LABELS[k][0]));
      box.appendChild(lab);
    });
    if (Object.prototype.hasOwnProperty.call(cfg, "cSelfTest")) {
      var b = el("span", "badge", "Self-Test: " + (cfg.cSelfTest === 1 ? "On" : "Off"));
      b.title = "Read-only";
      box.appendChild(b);
    }
  }

  /* ---------- render: units ---------- */
  function slotCard(slot, unit) {
    var card = el("div", "slot" + (slot && slot.loaded ? " loaded" : ""));
    if (!slot) {
      card.appendChild(spoolSvg(null));
      card.appendChild(el("div", "slot-label", "--"));
      card.appendChild(el("div", "slot-name", "Not reported"));
      return card;
    }
    if (!slot.empty) card.appendChild(el("span", "tag " + (slot.rfid_locked ? "rfid" : "manual"), slot.rfid_locked ? "RFID" : "Manual"));
    var lock = lockReason();
    var topRight = el("div", "slot-top-right");
    if (slot.loaded) topRight.appendChild(el("span", "tag loaded", "LOADED"));
    if (unit && slot.editable && !slot.rfid_locked) {
      var ei = el("button", "edit-icon"); ei.type = "button";
      ei.disabled = !!lock;
      ei.title = lock || "Edit material and color";
      ei.setAttribute("aria-label", "Edit " + slot.label);
      var ps = svg("svg", {viewBox: "0 0 24 24", width: "12", height: "12", fill: "none", "aria-hidden": "true"});
      ps.appendChild(svg("path", {d: "M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3z", stroke: "currentColor", "stroke-width": "2", "stroke-linejoin": "round"}));
      ei.appendChild(ps);
      ei.addEventListener("click", function () { openEdit(slot); });
      topRight.appendChild(ei);
    }
    if (topRight.childNodes.length) card.appendChild(topRight);
    card.appendChild(spoolSvg(slot));
    var lab = el("div", "slot-label", slot.label);
    if (typeof slot.percent === "number") lab.appendChild(el("span", "th", slot.percent + "%"));
    card.appendChild(lab);
    card.appendChild(el("div", "slot-type", slot.empty ? "Empty" : (slot.type || "Unknown")));
    card.appendChild(el("div", "slot-name", slot.empty ? "" : (slot.name || slot.vendor || "")));

    var acts = el("div", "actions");
    if (unit) {
      var l = el("button", "btn sm", "Load"); l.type = "button";
      l.disabled = !!lock || slot.empty; l.title = lock || (slot.empty ? "Slot is empty" : "Load filament from " + slot.label);
      l.addEventListener("click", function () { openConfirm(slot, "load"); });
      var u = el("button", "btn sm", "Unload"); u.type = "button";
      u.disabled = !!lock; u.title = lock || "Unload filament to " + slot.label;
      u.addEventListener("click", function () { openConfirm(slot, "unload"); });
      acts.appendChild(l); acts.appendChild(u);
    } else if (slot.editable && !slot.rfid_locked) {
      var e = el("button", "btn sm", "Edit"); e.type = "button";
      e.disabled = !!lock; e.title = lock || "Edit material and color";
      e.addEventListener("click", function () { openEdit(slot); });
      acts.appendChild(e);
    }
    if (acts.childNodes.length) card.appendChild(acts);
    return card;
  }
  function unitCard(u) {
    var c = el("section", "card");
    var h = el("div", "unit-head");
    var t = el("div", "unit-title"); t.appendChild(icon("cfs")); t.appendChild(document.createTextNode(u.name));
    if (u.model) t.appendChild(el("span", "badge", u.model));
    h.appendChild(t);
    var meta = el("div", "unit-meta");
    var temp = el("span", "env"); temp.appendChild(icon("temp")); temp.appendChild(document.createTextNode(num(u.temp_c, 0) + " \u00B0C"));
    temp.title = "CFS temperature";
    var hum = el("span", "env hum " + (u.humidity_level || "")); hum.appendChild(icon("hum")); hum.appendChild(document.createTextNode(num(u.humidity, 0) + " %"));
    hum.title = "Relative humidity (" + (u.humidity_level || "unknown") + ")";
    meta.appendChild(temp); meta.appendChild(hum);
    meta.appendChild(el("span", "chip " + (u.connected ? "idle" : "err"), u.connected ? "Connected" : "Disconnected"));
    if (u.error_code) meta.appendChild(el("span", "chip err", "Sensor " + u.error_code));
    h.appendChild(meta);
    c.appendChild(h);
    var grid = el("div", "slots");
    var bySlot = {};
    (u.slots || []).forEach(function (s) { bySlot[s.material_id] = s; });
    for (var i = 0; i < 4; i++) grid.appendChild(slotCard(bySlot[i] || null, u));
    c.appendChild(grid);
    return c;
  }
  function externalCard(slot) {
    var c = el("section", "card ext-wrap");
    var h = el("div", "unit-head");
    var t = el("div", "unit-title", "External Spool");
    h.appendChild(t); c.appendChild(h);
    var grid = el("div", "slots single"); grid.appendChild(slotCard(slot, null)); c.appendChild(grid);
    return c;
  }
  function renderUnits() {
    var main = $("units"); main.replaceChildren();
    var empty = $("emptyState"); empty.replaceChildren(); empty.classList.add("hidden");
    if (!view || !view.printers || !view.printers.length) {
      empty.classList.remove("hidden");
      empty.appendChild(el("h3", null, "No printer detected"));
      var p1 = el("p", null, "Select a Creality printer profile with a Hostname/IP in OrcaSlicer, or set ");
      p1.appendChild(el("code", null, "printer_ip")); p1.appendChild(document.createTextNode(" / "));
      p1.appendChild(el("code", null, "extra_printers"));
      p1.appendChild(document.createTextNode(" in the plugin Config."));
      empty.appendChild(p1);
      return;
    }
    var p = view.printer;
    if (!p || !p.boxes_received) {
      empty.classList.remove("hidden");
      empty.appendChild(el("p", null, view.connection && view.connection.status === "live" ? "Waiting for CFS data..." : "No CFS data yet."));
      return;
    }
    (p.units || []).forEach(function (u) { main.appendChild(unitCard(u)); });
    if (p.external) main.appendChild(externalCard(p.external));
    if (!(p.units || []).length) {
      empty.classList.remove("hidden");
      empty.appendChild(el("p", null, "No CFS unit reported by this printer."));
    }
  }

  /* ---------- edit modal ---------- */
  function openModal(id) { $(id).classList.remove("hidden"); }
  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "editModal") editCtx = null;
    if (id === "confirmModal") confirmCtx = null;
  }
  function currentMaterial() {
    var v = $("matSelect").value || "";
    if (v.indexOf("cat:") === 0) {
      var id = v.slice(4);
      for (var i = 0; i < catalog.length; i++) if (catalog[i].id === id) return {catalog: catalog[i]};
    }
    if (v.indexOf("type:") === 0) return {type: v.slice(5)};
    return null;
  }
  function updatePreview() {
    if (!editCtx) return;
    var hex = $("hexInput").value.trim();
    if (hex && hex[0] !== "#") hex = "#" + hex;
    var ok = HEX.test(hex);
    $("hexInput").classList.toggle("bad", !ok);
    if (ok) $("colorInput").value = hex.toLowerCase();
    var m = currentMaterial();
    var slot = {color: ok ? hex : null, empty: !ok, type: m ? (m.catalog ? m.catalog.type : m.type) : "", percent: null};
    $("editPreview").replaceChildren(spoolSvg(slot, 120));
    var tmp = "";
    if (m && m.catalog && m.catalog.min_temp && m.catalog.max_temp) tmp = "Nozzle range: " + m.catalog.min_temp + "\u2013" + m.catalog.max_temp + " \u00B0C";
    $("editTemps").textContent = tmp;
    $("editSave").disabled = !ok || !m || !!lockReason();
  }
  function openEdit(slot) {
    editCtx = {box_id: slot.box_id, material_id: slot.material_id};
    $("editTitle").textContent = "Edit Spool " + slot.label;
    $("editErr").textContent = "";
    var sel = $("matSelect"); sel.replaceChildren();
    var types = (view && view.printer && view.printer.material_types) || [];
    var chosen = "";
    if (catalog.length) {
      var groups = {};
      catalog.forEach(function (c) { (groups[c.type] = groups[c.type] || []).push(c); });
      Object.keys(groups).sort().forEach(function (t) {
        var og = document.createElement("optgroup"); og.label = t;
        groups[t].forEach(function (c) {
          var o = document.createElement("option"); o.value = "cat:" + c.id;
          o.textContent = (c.brand ? c.brand + " " : "") + (c.name || c.type);
          og.appendChild(o);
          if (!chosen && slot.rfid_code && c.id === slot.rfid_code) chosen = o.value;
        });
        sel.appendChild(og);
      });
      if (!chosen) for (var i = 0; i < catalog.length; i++) if (catalog[i].type === slot.type) { chosen = "cat:" + catalog[i].id; break; }
    } else {
      types.forEach(function (t) {
        var o = document.createElement("option"); o.value = "type:" + t; o.textContent = t; sel.appendChild(o);
        if (t === slot.type) chosen = o.value;
      });
    }
    if (chosen) sel.value = chosen;
    var c = safeColor(slot.color) || "#FFFFFF";
    $("hexInput").value = c; $("colorInput").value = c.toLowerCase();
    var sw = $("swatches"); sw.replaceChildren();
    SWATCHES.forEach(function (h) {
      var b = el("button", "swatch"); b.type = "button"; b.title = h; b.style.background = h;
      b.addEventListener("click", function () { $("hexInput").value = h; updatePreview(); });
      sw.appendChild(b);
    });
    updatePreview();
    openModal("editModal");
  }
  function saveEdit() {
    if (!editCtx) return;
    var hex = $("hexInput").value.trim(); if (hex && hex[0] !== "#") hex = "#" + hex;
    var m = currentMaterial();
    if (!HEX.test(hex) || !m) { $("editErr").textContent = "Select a material and a valid #RRGGBB color."; return; }
    var params = {box_id: editCtx.box_id, material_id: editCtx.material_id, color: hex.toUpperCase()};
    if (m.catalog) params.catalog_id = m.catalog.id; else params.type = m.type;
    $("editSave").disabled = true;
    control("modify_material", params, function (r) {
      if (r.ok) { toast("Spool updated.", "ok"); closeModal("editModal"); }
      else { $("editErr").textContent = r.message || "Command rejected."; $("editSave").disabled = false; }
    });
  }

  /* ---------- confirm modal ---------- */
  function openConfirm(slot, direction) {
    confirmCtx = {box_id: slot.box_id, material_id: slot.material_id, direction: direction};
    var verb = direction === "load" ? "Load" : "Unload";
    $("confirmTitle").textContent = verb + " filament";
    $("confirmText").textContent = verb + " slot " + slot.label + (slot.type ? " (" + slot.type + ")" : "") + "?";
    $("confirmHint").textContent = "The printer will move filament through the CFS and toolhead and may heat the nozzle. Keep clear of moving parts.";
    $("confirmErr").textContent = "";
    $("confirmOk").textContent = verb;
    $("confirmOk").disabled = !!lockReason();
    openModal("confirmModal");
  }
  function doConfirm() {
    if (!confirmCtx) return;
    var ctx = confirmCtx;
    $("confirmOk").disabled = true;
    control("feed", {box_id: ctx.box_id, material_id: ctx.material_id, direction: ctx.direction, confirmed: true}, function (r) {
      if (r.ok) { toast((ctx.direction === "load" ? "Load" : "Unload") + " command sent.", "ok"); closeModal("confirmModal"); }
      else { $("confirmErr").textContent = r.message || "Command rejected."; $("confirmOk").disabled = !!lockReason(); }
    });
  }

  /* ---------- message handling ---------- */
  function render() {
    renderTabs(); renderBanners(); renderStatus(); renderSettings(); renderUnits();
    $("foot").textContent = view && view.version ? "v" + view.version : "";
    var lock = lockReason();
    if (editCtx) $("editSave").disabled = !!lock || $("hexInput").classList.contains("bad") || !currentMaterial();
    if (confirmCtx) $("confirmOk").disabled = !!lock;
  }
  function onHostMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "state") {
      var copy = {};
      for (var k in msg) if (k !== "type" && Object.prototype.hasOwnProperty.call(msg, k)) copy[k] = msg[k];
      if (copy.printer) { copy.printer = Object.assign({}, copy.printer); delete copy.printer.updated_at; }
      var sig = JSON.stringify(copy);
      view = msg;
      if (sig === lastSig) return;
      lastSig = sig;
      render();
    } else if (msg.type === "catalog") {
      catalog = Array.isArray(msg.items) ? msg.items.filter(function (c) {
        return c && typeof c.id === "string" && typeof c.type === "string";
      }) : [];
    } else if (msg.type === "control_result") {
      var id = msg.request_id;
      if (typeof id === "string" && Object.prototype.hasOwnProperty.call(pending, id)) {
        var cb = pending[id]; delete pending[id];
        if (cb) cb(msg);
      } else if (!msg.ok) toast(msg.message || "Command rejected.", "err");
    } else if (msg.type === "error") {
      toast(msg.message || "Plugin error.", "err");
    }
  }

  /* ---------- wiring ---------- */
  document.querySelectorAll("[data-close]").forEach(function (b) {
    b.addEventListener("click", function () { closeModal(b.getAttribute("data-close")); });
  });
  ["editModal", "confirmModal"].forEach(function (id) {
    $(id).addEventListener("click", function (ev) { if (ev.target === $(id)) closeModal(id); });
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") { closeModal("editModal"); closeModal("confirmModal"); }
  });
  $("matSelect").addEventListener("change", updatePreview);
  $("hexInput").addEventListener("input", updatePreview);
  $("colorInput").addEventListener("input", function () { $("hexInput").value = $("colorInput").value.toUpperCase(); updatePreview(); });
  $("editSave").addEventListener("click", saveEdit);
  $("confirmOk").addEventListener("click", doConfirm);
  $("modeToggle").addEventListener("click", function () {
    send({type: "set_session_controls", enabled: !(view && view.enable_controls)});
  });
  $("reconnectBtn").addEventListener("click", function () { send({type: "reconnect"}); });
  document.addEventListener("visibilitychange", function () { send({type: document.hidden ? "suspend" : "resume"}); });
  window.addEventListener("pagehide", function () { send({type: "suspend"}); });
  window.addEventListener("beforeunload", function () { send({type: "suspend"}); });

  if (window.orca && typeof window.orca.onMessage === "function") {
    window.orca.onMessage(onHostMessage);
    send({type: "ready"});
  } else {
    var b = el("div", "banner err", "OrcaSlicer bridge unavailable: window.orca was not provided by the host.");
    $("banners").appendChild(b);
  }
  render();
})();
</script>
</body>
</html>
"""


def build_ui_html() -> str:
    """Return the self-contained Pages HTML (no external resources)."""
    return UI_HTML


def split_catalog(view: dict[str, Any]) -> list[dict[str, Any]]:
    """Remove and return the material catalog from a view model.

    The catalog is large and rarely changes, so it is posted to the page
    separately instead of with every throttled state update.
    """
    printer = view.get("printer")
    if isinstance(printer, dict):
        catalog = printer.pop("catalog", None)
        if isinstance(catalog, list):
            return catalog
    return []


# --------------------------------------------------------------------------- #
# OrcaSlicer integration
# --------------------------------------------------------------------------- #

if orca is not None:  # pragma: no cover - exercised inside OrcaSlicer only

    class CrealityCfsPage(orca.pages.PagesPluginCapabilityBase):
        """OrcaSlicer Pages capability hosting the ``Creality CFS`` tab."""

        def __init__(self) -> None:
            super().__init__()
            self._unloaded = threading.Event()
            self._seeded = False
            self._config_errors: list[str] = []
            self._notes: list[str] = []
            self._catalog_lock = threading.Lock()
            self._last_catalog_key: tuple[str | None, str] | None = None
            self._throttle = Throttle(self._post_view)
            self._manager = PrinterManager(self._on_state, self._on_status)

        def get_name(self) -> str:
            """Return the main-window tab label (must not contain ';')."""
            return CAPABILITY_NAME

        def get_default_config(self) -> dict[str, Any]:
            """Return the default capability configuration."""
            return json.loads(json.dumps(DEFAULT_CONFIG))

        def on_load(self) -> None:
            """Loader-thread hook: never touch config or presets here."""
            self._unloaded.clear()

        def on_unload(self) -> None:
            """Close the printer socket and cancel pending UI updates."""
            self._unloaded.set()
            self._throttle.close()
            self._manager.shutdown()

        def get_ui(self) -> str:
            """Return the tab HTML (never raises)."""
            try:
                self._seed_defaults()
            except Exception:
                pass
            return build_ui_html()

        # ----- UI-thread state sync ------------------------------------- #

        def _seed_defaults(self) -> None:
            if self._seeded:
                return
            self._seeded = True
            raw = self.get_config().strip()
            if raw in ("", "{}") and not self.get_config_version().strip():
                self.save_config(json.dumps(DEFAULT_CONFIG))

        def _sync_on_ui_thread(self) -> None:
            try:
                settings, errors = parse_and_validate_config(self.get_config())
            except Exception as exc:
                settings, errors = self._manager.settings, [f"Could not read configuration: {exc}"]
            active, others = read_printers_on_ui_thread()
            self._config_errors = errors
            self._throttle.set_interval(settings.refresh_throttle_ms)
            self._notes = self._manager.update_printers(settings, others, active)

        def on_lifecycle_event(self, event_type: Any, context: Any = None) -> None:
            """Follow the active printer preset when OrcaSlicer switches profiles."""
            del context
            if self._unloaded.is_set():
                return
            if getattr(event_type, "name", str(event_type)) not in _OBSERVED_LIFECYCLE_EVENTS:
                return
            if not is_on_ui_thread():
                return
            self._sync_on_ui_thread()
            self._throttle.trigger()

        # ----- bridge -------------------------------------------------- #

        def _safe_post(self, payload: dict[str, Any]) -> None:
            if self._unloaded.is_set():
                return
            try:
                self.post_message(payload)
            except Exception as exc:
                log(f"post_message failed: {exc}")

        def _post_view(self, *, force_catalog: bool = False) -> None:
            view = self._manager.view()
            catalog = split_catalog(view)
            selected = view.get("selected")
            cat_digest = hashlib.sha1(
                json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            cat_key = (selected, cat_digest)
            send_catalog = False
            with self._catalog_lock:
                if force_catalog or cat_key != self._last_catalog_key:
                    self._last_catalog_key = cat_key
                    send_catalog = True
            if send_catalog:
                self._safe_post({"type": "catalog", "items": catalog})
            view.update(
                {
                    "type": "state",
                    "version": PLUGIN_VERSION,
                    "config_errors": list(self._config_errors),
                    "notes": list(self._notes),
                }
            )
            self._safe_post(view)

        def _on_state(self, key: str) -> None:
            if key == self._manager.selected:
                self._throttle.trigger()

        def _on_status(self, key: str, status: str, message: str) -> None:
            if key == self._manager.selected:
                self._throttle.trigger()

        def on_message(self, data: Any) -> None:
            """Handle ``window.orca.postMessage`` calls (UI thread)."""
            if not isinstance(data, dict):
                return
            msg_type = data.get("type")
            try:
                if msg_type in ("ready", "get_state"):
                    self._seed_defaults()
                    self._sync_on_ui_thread()
                    self._manager.resume()
                    self._post_view(force_catalog=True)
                elif msg_type == "select_printer":
                    self._manager.select(data.get("key"))
                    self._post_view()
                elif msg_type == "set_session_controls":
                    self._manager.set_session_controls(data.get("enabled"))
                    self._post_view()
                elif msg_type == "reconnect":
                    self._sync_on_ui_thread()
                    self._manager.reconnect()
                    self._post_view()
                elif msg_type == "suspend":
                    self._manager.suspend()
                elif msg_type == "resume":
                    self._manager.resume()
                    self._post_view()
                elif msg_type == "control":
                    request_id = data.get("request_id")
                    try:
                        self._manager.send_control(data.get("action"), data.get("params"))
                        self._safe_post({"type": "control_result", "request_id": request_id, "ok": True})
                    except ControlError as exc:
                        self._safe_post(
                            {
                                "type": "control_result",
                                "request_id": request_id,
                                "ok": False,
                                "code": exc.code,
                                "message": str(exc),
                            }
                        )
            except Exception as exc:
                log(f"on_message error: {exc}")
                self._safe_post({"type": "error", "message": "Internal plugin error; see log."})

    @orca.plugin
    class CrealityCfsControlPlugin(orca.base):
        """OrcaSlicer plugin registering the Creality CFS Pages capability."""

        def register_capabilities(self) -> None:
            """Request threading permission and register the capability."""
            orca.request_permissions(threading=True)
            orca.register_capability(CrealityCfsPage)

# orca-creality-cfs-control

A standalone, zero-dependency **OrcaSlicer 2.5.4+** companion plugin (`creality_cfs_control_plugin.py`) for live monitoring and guarded control of the **Creality CFS (Creality Filament System)** directly over the printer's local WebSocket (`ws://<host>:9999/`).

- **No root / SSH required** on the printer.
- **Pure Python standard library** (bundled CPython 3.12+) — no `pip` packages, no external helper binaries.
- **Fully offline** — no CDN assets, no external web resources, no cloud relay.
- **Independent companion project** — separate from `orca-creality-webrtc-camera`; neither plugin depends on or modifies the other.

> **Disclaimer:** Unofficial community project, not affiliated with or endorsed by Creality or OrcaSlicer.

## Status & Compatibility

| Printer / Platform | Read-Only Monitoring (`:9999`) | Write Commands (`boxConfig`, `modifyMaterial`, `feedInOrOut`) |
| --- | --- | --- |
| Creality K2 Pro (`F012`) · Windows 11 · OrcaSlicer 2.5.4 | **Verified** | **Experimental / Unverified** (protocol payloads derived from read-only capture; test carefully while idle) |
| Creality K2 / K2 Plus | Unverified | Unverified |
| Creality Hi | Unverified | Unverified |
| Creality K1C 2025 | Unverified | Unverified |
| macOS / Linux | Unverified | Unverified |

> Write commands use `0`-based `materialId` (`0` = `T1A` .. `3` = `T1D`) and `1`-based `boxId` for CFS units (`0` = external spool), confirmed by `boxsInfo.colorMatch` and `boxsInfo.same_material` on K2 Pro. Exact live write payload behavior (`boxConfig`, `modifyMaterial`, `feedInOrOut`) and `heart_beat` replies should still be confirmed individually on live hardware.

## Features

- **Automatic printer detection & printer tab bar:** Reads OrcaSlicer's active printer preset `print_host` (`IP`, `IP:port`, `http://IP:port/`, `.local` mDNS) and follows profile switches live. Because OrcaSlicer's `PagesPluginCapabilityBase` registers one static top-level tab (`Creality CFS`), each detected printer appears as an interactive tab across the top with a live status indicator (`Live`, `Connecting`, `Permission required`, `Offline`, `Blocked`).
- **Single-socket lifecycle:** Keeps only the selected printer's WebSocket open and sends a clean `Close(1000)` frame on tab switch, page hide (`visibilitychange`), or unload.
- **Live CFS monitoring (up to 4 units + external spool):**
  - Unit connection status, temperature (°C), relative humidity (%) with dry/moderate/humid indicator, and sensor error codes (e.g. `FH2853`).
  - Per-slot inline SVG spool visual with normalized `#RRGGBB` color (from Creality's `#0RRGGBB` format), material type, vendor/name, RFID badge with remaining percentage arc, manual badge, and loaded-slot highlight.
  - Compact printer status bar from the same `:9999` stream (state, model, nozzle/bed/chamber temperatures, progress/layers/time remaining when printing).
  - Current `boxConfig` settings (`autoRefill`, `cAutoFeed`, `cAutoUpdateFilament`, and read-only `cSelfTest`).
- **Guarded controls (`enable_controls`):**
  - `boxConfig` toggles: `autoRefill`, `cAutoFeed`, `cAutoUpdateFilament` (`cSelfTest` stays read-only).
  - `modifyMaterial`: edit modal for non-RFID spools (`editStatus` `1` or `2`) with live spool preview, material catalog dropdown, color picker, swatches, and strict `#RRGGBB` validation.
  - `feedInOrOut`: load/unload buttons per CFS slot with explicit confirmation dialog, `boxId` `1..4`, `materialId` `0..3`, empty-slot guard on load, and cooldown limits (1 s per write, 5 s per feed).
  - **Safety interlocks:** Controls are blocked whenever printer state is unknown or busy/printing, or when `feedState` / `deviceState` is non-zero.
  - When `enable_controls` is `false`, the top bar displays a prominent **`Read-Only (enable_controls: false)`** badge and locks all toggles and action buttons.

## Out of Scope / Known Limits

- **No active CFS "Dry" button:** Standard CFS units are passive desiccant boxes; `boxTempControl` controls the printer's chamber heater, not a CFS dryer.
- **No `multiColorPrint`, G-code upload, or Fluidd replacement.**
- **No Creality Cloud login or cloud relay.**
- **No chamber LED toggle:** `lightSw` is observed read-only in `:9999`, but no write command has been verified.
- **Non-active OrcaSlicer preset enumeration:** OrcaSlicer exposes the active preset via `current_printer_preset()`; enumerating inactive presets is attempted defensively and may require `extra_printers` in Config if not exposed.
- **Heartbeat:** During the initial 12 s idle capture no `heart_beat` frame was sent; the plugin replies `"ok"` when received.

## Screenshots

_Placeholder — screenshots from live OrcaSlicer 2.5.4 + Creality K2 Pro testing can be added here._

## Installation

1. Copy `creality_cfs_control_plugin.py` into OrcaSlicer's plugins directory (or import it via OrcaSlicer's local plugin installer).
2. Enable / **Activate** **Creality CFS Control** in OrcaSlicer `2.5.4+`.
3. Accept OrcaSlicer's **Audit Hook** permission dialog for threading and your printer's LAN host on first connect.
4. Open the **Creality CFS** tab.

## Configuration

Open the plugin **Config** pane in OrcaSlicer:

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `printer_ip` | `string` | `""` | Optional manual RFC 1918 IPv4 or `.local` fallback (e.g. `"192.168.1.50"`). |
| `extra_printers` | `array` | `[]` | Optional list of extra printers: host strings (`"192.168.1.51"`) or `{"name": "Second K2", "host": "k2-second.local"}` (max 8). |
| `ws_port` | `int` | `9999` | Local Creality WebSocket port (`1`–`65535`). |
| `ws_path` | `string` | `"/"` | WebSocket HTTP Upgrade path (must start with `/`). |
| `enable_controls` | `bool` | `true` | Enables `boxConfig`, `modifyMaterial`, and `feedInOrOut` writes. Set to `false` for strict read-only mode (displays `Read-Only (enable_controls: false)`). Safety interlocks remain enforced when `true`. |
| `refresh_throttle_ms` | `int` | `500` | Minimum interval between UI state updates (`100`–`5000` ms). |
| `auto_reconnect` | `bool` | `true` | Retry automatically with exponential backoff (`2s`–`30s`) when offline (paused on permission denial). |

Default JSON:

```json
{
  "printer_ip": "",
  "extra_printers": [],
  "ws_port": 9999,
  "ws_path": "/",
  "enable_controls": true,
  "refresh_throttle_ms": 500,
  "auto_reconnect": true
}
```

> If OrcaSlicer already stored an earlier Config with `"enable_controls": false`, click **Restore defaults** or set it to `true` manually in Config.

## Troubleshooting

- **`Read-Only (enable_controls: false)` badge shown:** Open the plugin **Config**, set `"enable_controls": true`, save, and click **Reconnect**.
- **`Permission required` banner:** OrcaSlicer blocked the first socket attempt on a background thread and opened a permission dialog. Click **Yes** in OrcaSlicer's dialog, then click **Reconnect**.
- **No printer detected / missing second printer:** Ensure the active OrcaSlicer printer preset has a valid `print_host`, or add printers manually via `printer_ip` / `extra_printers`.
- **`.local` mDNS fails to connect:** Some networks or Windows setups do not resolve `.local` reliably; enter the printer's static RFC 1918 IPv4 address in `printer_ip` or `extra_printers`.
- **Controls disabled while `enable_controls` is `true`:** Check the tooltip on any locked toggle/button. Writes are intentionally blocked if the printer is not `Live`, if `state` is unknown or busy/printing, or if `feedState` / `deviceState` is non-zero.
- **Port `9999` unreachable / offline:** Verify the printer is powered on, on the same RFC 1918 LAN subnet, and reachable on TCP port `9999` (check firewall rules if needed).

## Security & Privacy

- **Pure stdlib RFC 6455 client:** No `new WebSocket()` in JS. Enforces `Sec-WebSocket-Accept` SHA-1 verification, `os.urandom(4)` client masking, rejection of unrequested extensions, 16 KiB header cap, 4 MiB frame/message caps, and strict UTF-8 decoding.
- **SSRF & DNS-rebinding defense:** Allows only RFC 1918 private IPv4 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) and `.local` hostnames. Blocks loopback, link-local, multicast, public IPs, IPv6 literals, credentials, and CR/LF/whitespace. Re-validates the connected peer via `getpeername()` before sending the HTTP Upgrade request.
- **Log redaction:** Masks sensitive keys (`sn`, `mac`, `ip`, `token`, `secret`, `passw`, `ssid`, `wifi`, `uuid`, `device_id`, `user_id`, `hostname`) and inline IPv4/MAC literals.
- **Offline UI & XSS hardening:** Strict `<meta http-equiv="Content-Security-Policy">` (`default-src 'none'`), DOM construction via `textContent` / `createElement` / `createElementNS` only (no `innerHTML` with printer data), and strict `^#[0-9A-Fa-f]{6}$` validation before injecting colors into CSS or SVG.

## Repository Structure

```text
orca-creality-cfs-control/
  creality_cfs_control_plugin.py   # Single-file OrcaSlicer plugin (WS client, parser, interlocks, inline UI)
  docs/PROTOCOL_9999.md            # Redacted :9999 protocol notes verified on K2 Pro
  tests/
    probe_9999.py                  # Standalone read-only discovery probe
    mock_ws_server.py              # Loopback RFC 6455 mock server
    test_parser.py                 # Fixture parser, color normalization, config & redaction tests
    test_ws_client.py              # Framing, SSRF, peer-check, lifecycle & interlock tests
    fixtures/k2pro_box_sample.json # Redacted K2 Pro sample capture
  CHANGELOG.md
  LICENSE                          # MIT
  README.md
```

## Development & Tests

Run the unit test suite (pure Python stdlib, loopback mock server):

```bash
python -W default -m unittest discover -s tests -v
```

Run the standalone read-only discovery probe against a local printer (replace placeholder with your printer's LAN IP):

```bash
python tests/probe_9999.py --ip 192.168.1.50 --duration 12 --check-moonraker
```

## License

Licensed under the [MIT License](LICENSE).

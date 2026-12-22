# orca-creality-cfs-control

Local OrcaSlicer `2.5.4+` plugin (`creality_cfs_control_plugin.py`) for viewing and controlling the Creality CFS over the printer's WebSocket on port `9999` (`ws://<host>:9999/`).

It uses only the Python standard library (bundled CPython `3.12+`). No root, no SSH, no `pip` packages, no external assets, and no cloud connection. It is independent of `orca-creality-webrtc-camera`.

Unofficial community project, not affiliated with Creality or OrcaSlicer.

## Tested Hardware

Live tests cover Windows 11 with OrcaSlicer `2.5.4` and a Creality K2 Pro (`F012`) with one CFS unit and the External Spool. The plugin is designed for 1-4 CFS units (`1A`-`4D` / `T1A`-`T4D`) plus macOS and Linux, though those combinations are still unverified. On macOS, approve the Local Network permission dialog if prompted. On Linux, `.local` hostnames require Avahi/`nss-mdns` (otherwise enter the printer's RFC 1918 IPv4 address in Config). If you run 2-4 CFS units, sharing redacted `tests/probe_9999.py` output in an Issue helps verify multi-unit layouts and payloads.

| Printer / OS | Read-only monitoring (`:9999`) | Write commands (`boxConfig`, `modifyMaterial`, `feedInOrOut`) |
| --- | --- | --- |
| Creality K2 Pro (`F012`), Windows 11, OrcaSlicer `2.5.4`, 1 CFS + External Spool | Verified live | Verified live (`cSelfTest` stays read-only) |
| 2-4 linked CFS units (`1A`-`4D` / `T1A`-`T4D`) | Unverified (designed for) | Unverified (designed for) |
| Creality K2 / K2 Plus / Hi / K1C 2025 | Unverified | Unverified |
| macOS / Linux | Unverified (designed for) | Unverified (designed for) |

## What It Does

The plugin follows the active printer preset's `print_host` (`IP`, `IP:port`, `http://IP:port/`, or `.local`). OrcaSlicer `PagesPluginCapabilityBase` only allows one static top-level tab (`Creality CFS`), so detected printers appear in a tab bar at the top with a live status dot (`Live`, `Connecting`, `Permission required`, `Offline`, `Blocked`). Only the selected printer keeps an open socket; switching tabs, hiding the page, or unloading sends `Close(1000)`.

Inside the tab you get:
- Up to 4 CFS units plus the external spool (`boxId 0`).
- Per-unit connection state, temperature (°C), humidity (%) with dry/moderate/humid coloring, and sensor error codes such as `FH2853`.
- Inline SVG spools with `#RRGGBB` color (converted from Creality's `#0RRGGBB`), material type, vendor/name, RFID badge with remaining percentage arc, manual badge, and loaded-slot highlight.
- A compact status strip from the same `:9999` stream (state, model, nozzle/bed/chamber temps, and progress/layers/time left during a print).
- Controls for `boxConfig` (`autoRefill`, `cAutoFeed`, `cAutoUpdateFilament`), `modifyMaterial` on non-RFID slots (`editStatus` `1` or `2`), and `feedInOrOut` load/unload (`boxId` `1..4`, `materialId` `0..3`, confirmed via dialog).

## Safety Model

Write commands start locked (`enable_controls: false`). The top-bar button switches between `Locked (Read-Only)` and `Controls Active` for the current session only; it sends `set_session_controls` to Python over `post_message`, so the Python write gate stays in charge rather than just disabling UI buttons.

The toggle does not rewrite OrcaSlicer's saved Config file. Set `"enable_controls": true` in Config if you want controls unlocked on every startup.

Busy and unknown printer states always block writes, `feedInOrOut` requires `feedState == 0`, `deviceState == 0`, and explicit confirmation, and `cSelfTest` stays read-only. Write cooldowns are 1 s per command and 5 s per feed operation.

## Out of Scope / Known Limits

- No CFS dry button. Standard CFS units are passive desiccant boxes; `boxTempControl` controls the chamber heater.
- No `multiColorPrint`, G-code upload, or Fluidd replacement.
- No Creality Cloud login or relay.
- No chamber LED switch. `lightSw` is read-only on `:9999`; no write command has been checked yet.
- Inactive OrcaSlicer printer presets are read defensively if the host exposes them. Otherwise add extra printers through `extra_printers`.
- No `heart_beat` message appeared during the initial 12 s idle capture. The client replies `"ok"` when one arrives.

## Screenshots

<img width="1204" height="523" alt="image" src="https://github.com/user-attachments/assets/549b39fd-5d5a-4c97-8221-e83f2f575efa" />


## Install

1. Copy `creality_cfs_control_plugin.py` into OrcaSlicer's plugins directory (or import it in the Plugin Manager).
2. Click **Activate** on **Creality CFS Control**.
3. Approve OrcaSlicer's Audit Hook dialog for threading and your printer's LAN host on first connect.
4. Open the **Creality CFS** tab.

## Configuration

Open the plugin **Config** pane in OrcaSlicer:

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `printer_ip` | `string` | `""` | Optional RFC 1918 IPv4 or `.local` fallback, e.g. `"192.168.1.50"`. |
| `extra_printers` | `array` | `[]` | Extra printers as host strings or `{"name": "Second K2", "host": "k2-second.local"}` (max 8). |
| `ws_port` | `int` | `9999` | WebSocket port (`1`–`65535`). |
| `ws_path` | `string` | `"/"` | Upgrade path (must start with `/`). |
| `enable_controls` | `bool` | `false` | Starting state of the write gate. Leave `false` to start read-only and unlock per session in the top bar; set `true` to start unlocked. |
| `refresh_throttle_ms` | `int` | `500` | Minimum delay between UI updates (`100`–`5000` ms). |
| `auto_reconnect` | `bool` | `true` | Reconnect with `2s`–`30s` backoff when offline (paused on permission denial). |

```json
{
  "printer_ip": "",
  "extra_printers": [],
  "ws_port": 9999,
  "ws_path": "/",
  "enable_controls": false,
  "refresh_throttle_ms": 500,
  "auto_reconnect": true
}
```

## Troubleshooting

- `Locked (Read-Only)` shown: click the top-bar toggle to unlock for the current session, or set `"enable_controls": true` in Config.
- `Permission required` banner: OrcaSlicer denied the first background socket until approved. Click **Yes** in the dialog, then click **Reconnect**.
- No printer detected: check that the active printer preset has a valid `print_host`, or add the host under `printer_ip` or `extra_printers`.
- `.local` fails to resolve: use the printer's static RFC 1918 IPv4 address instead.
- Buttons stay disabled while `Controls Active`: hover over the button for the interlock reason. Writes lock when not `Live`, when `state` is unknown or busy, or when `feedState` / `deviceState` is non-zero.
- Printer shows `Offline`: confirm TCP port `9999` is reachable on the same LAN subnet.

## Security & Privacy

The plugin runs its own RFC 6455 plain `ws://` client in Python (no `new WebSocket()` in JS) with SHA-1 `Sec-WebSocket-Accept` checks, `os.urandom(4)` masking, rejection of unrequested extensions, a 16 KiB header limit, 4 MiB frame/message limits, and strict UTF-8 decoding.

Only RFC 1918 IPv4 addresses (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) and `.local` hostnames are accepted. Loopback, link-local, multicast, public IPs, IPv6 literals, credentials, and CR/LF/whitespace are rejected. After TCP connect, `getpeername()` is checked again against RFC 1918 before sending the HTTP Upgrade request.

Logs mask sensitive keys (`sn`, `mac`, `ip`, `token`, `secret`, `passw`, `ssid`, `wifi`, `uuid`, `device_id`, `user_id`, `hostname`) and inline IPv4/MAC values. The UI sets `Content-Security-Policy: default-src 'none'`, builds DOM nodes with `textContent` / `createElement` / `createElementNS`, and validates colors against `^#[0-9A-Fa-f]{6}$`.

## Layout & Tests

```text
orca-creality-cfs-control/
  creality_cfs_control_plugin.py   # Single-file plugin (WS client, parser, interlocks, UI)
  docs/PROTOCOL_9999.md            # Redacted :9999 notes from K2 Pro
  tests/
    probe_9999.py                  # Read-only discovery probe
    mock_ws_server.py              # Loopback RFC 6455 test server
    test_parser.py                 # Parser, color, config, and redaction tests
    test_ws_client.py              # Framing, SSRF, lifecycle, and interlock tests
    fixtures/k2pro_box_sample.json # Redacted K2 Pro sample
  CHANGELOG.md
  LICENSE                          # MIT
  README.md
```

Run tests:

```bash
python -W default -m unittest discover -s tests -v
```

Run the read-only probe (replace the placeholder with your printer's LAN IP):

```bash
python tests/probe_9999.py --ip 192.168.1.50 --duration 12 --check-moonraker
```

## License

[MIT](LICENSE)

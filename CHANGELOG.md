# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-12-21

### Added
- Single-file OrcaSlicer `2.5.4+` plugin (`creality_cfs_control_plugin.py`) using only the Python standard library.
- Hardened RFC 6455 plain `ws://` client (`Sec-WebSocket-Accept`, client masking, fragmentation, interleaved Ping/Pong/Close, header/frame/message caps, `heart_beat` -> `ok`, exponential backoff paused on permission denial, clean `Close(1000)`).
- SSRF and redaction layer (RFC 1918 IPv4 / `.local` validation, CR/LF reject, post-connect `getpeername()` check, sensitive-field and IPv4/MAC log redaction).
- Multi-printer manager following OrcaSlicer's active preset `print_host`, optional `printer_ip` and `extra_printers`, keeping one active WebSocket open at a time.
- Defensive parser verified against a redacted Creality K2 Pro (`F012`) fixture (`boxsInfo`, `boxConfig`, `boxState`, `retMaterials` typo handling, `#0RRGGBB` -> `#RRGGBB` normalization, 0–4 CFS units, external spool, sensor error codes).
- Guarded write-command builders (`boxConfig`, `modifyMaterial`, `feedInOrOut`) gated by `enable_controls` (`true` by default; set `false` for read-only mode) with busy/unknown printer-state interlocks and per-action cooldowns.
- Self-contained dark inline HTML/CSS/SVG/JS UI with offline CSP, printer tab bar, status strip, inline SVG spools, humidity indicators, edit modal with live preview, and load/unload confirmation modal (`textContent`-only DOM updates, strict `#RRGGBB` validation).
- Read-only discovery probe (`tests/probe_9999.py`), redacted protocol notes (`docs/PROTOCOL_9999.md`), fixture (`tests/fixtures/k2pro_box_sample.json`), and stdlib unit test suite (`tests/mock_ws_server.py`, `tests/test_parser.py`, `tests/test_ws_client.py`).

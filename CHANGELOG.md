# Changelog

## [0.1.0] - 2026-12-22

First release, tested on Windows 11 with OrcaSlicer `2.5.4` and Creality K2 Pro (`F012`).

- Single-file OrcaSlicer plugin (`creality_cfs_control_plugin.py`) using only the Python standard library.
- RFC 6455 plain `ws://` client on port `9999` with `Sec-WebSocket-Accept` check, masking, fragmentation, Ping/Pong/Close, 16 KiB header cap, 4 MiB frame/message caps, `heart_beat` -> `ok`, exponential backoff paused on permission denial, and `Close(1000)` cleanup.
- Host allowlist for RFC 1918 IPv4 and `.local`, CR/LF rejection, post-connect `getpeername()` check, and sensitive-field log redaction.
- Printer tab bar following the active preset's `print_host` (plus `printer_ip` and `extra_printers`), keeping one socket open at a time.
- Parser covering 0–4 CFS units, external spool (`boxId 0`), `#0RRGGBB` -> `#RRGGBB` normalization, `boxConfig`, `boxState`, `retMaterials` (including the firmware `meterialType` typo), and unit error codes.
- Write commands default to locked (`enable_controls: false`). Top-bar toggle (`Locked (Read-Only)` / `Controls Active`) unlocks controls for the current session via Python's write gate (`set_session_controls`); `PRINTING`/busy interlocks, confirmation modal for `feedInOrOut`, and read-only `cSelfTest` stay enforced.
- Live-verified on K2 Pro: read-only monitoring, `boxConfig` (excl. `cSelfTest`), `modifyMaterial`, and `feedInOrOut`.
- Read-only discovery probe (`tests/probe_9999.py`), protocol notes (`docs/PROTOCOL_9999.md`), redacted fixture, and stdlib unit tests.

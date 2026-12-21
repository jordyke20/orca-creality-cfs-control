# Creality CFS WebSocket Protocol (`ws://<host>:9999/`)

Verified read-only on **Creality K2 Pro** (`model: F012`) using `tests/probe_9999.py` (standard library RFC 6455 plain `ws://`). No sensitive fields, IPs, serials, UUIDs, or filenames are stored here.

Other models (K2, K2 Plus, Creality Hi) and OS platforms remain **Unverified**.

## Connection & Framing
- Transport: plain WebSocket `ws://<host>:9999/` (RFC 6455).
- Initial push: server immediately sends a status JSON object containing ~79 keys (`nozzleTemp`, `bedTemp0`, `boxTemp`, `cfsConnect`, `deviceState`, `state`, `err`, `lightSw`, `printProgress`, etc.).
- Heartbeat: server may send `heart_beat`; reply with `{"ModeCode": "heart_beat", "msg": "ok"}`. (During the 12-second idle capture, 0 heartbeats were observed.)
- Read-only `get` queries sent:
  - `{"method": "get", "params": {"boxsInfo": 1}}` -> returns `{"boxsInfo": ...}`
  - `{"method": "get", "params": {"boxConfig": 1}}` -> returns `{"boxConfig": ...}`
  - `{"method": "get", "params": {"reqMaterials": 1}}` -> returns `{"retMaterials": [...]}` (~287 KiB, 55 entries)
  - `{"method": "get", "params": {"colorMatch": 1}}` -> returns `{"colorMatch": {"path": "", "list": []}}`
- Periodic pushes observed:
  - `{"boxState": {"id": 1, "state": 1, "humidity": 34.0, "temp": 13.0}}`
  - `{"bedTemp0": "...", "nozzleTemp": "..."}`
  - `{"connectionCount": ...}`

## Verified `boxId` & `materialId` Indexing
Confirmed by `boxsInfo.materialBoxs`, `boxsInfo.same_material`, and `boxsInfo.colorMatch`:
- `boxId = 0` (`type = 1`): **External spool** (`materialId = 0`).
- `boxId = 1` (`type = 0`, `materialBoxName = "MF003"`): **CFS #1**.
- `materialId`: **0-based** (`0` = `T1A`, `1` = `T1B`, `2` = `T1C`, `3` = `T1D`).
- `boxsInfo.colorMatch` maps tool labels directly:
  - `{"id": "T1A", "boxId": 1, "materialId": 0}`
  - `{"id": "T1B", "boxId": 1, "materialId": 1}`
  - `{"id": "T1C", "boxId": 1, "materialId": 2}`
  - `{"id": "T1D", "boxId": 1, "materialId": 3}`

## Color Format
Colors returned by `:9999` use a **7-hex-digit prefixed format**: `#0RRGGBB` (for example `#0f7b30f`, `#0ffffff`, `#0000000`), and `same_material` omits the `#` (`0F7B30F`).
- Parser must normalize `#0RRGGBB` / `0RRGGBB` -> `#RRGGBB` and validate strictly against `^#[0-9A-Fa-f]{6}$` before injecting into CSS/SVG.

## Verified `boxsInfo.materialBoxs[].materials[]` Fields
- `id`: integer (`0..3` for CFS, `0` for external spool)
- `vendor`, `type`, `name`: strings (empty string when slot is empty)
- `rfid`: string (e.g. `"00002"`, `"00003"`, or `""`)
- `color`: `#0RRGGBB` string (or `""`)
- `minTemp`, `maxTemp`: integers (°C)
- `pressure`: float (optional, present on CFS slots)
- `percent`: integer `0..100`
- `remaining_length`: float (optional, mm; absent on non-RFID slot)
- `state`: integer (`1` or `2` observed; exact loaded/idle semantics must be confirmed during live load/unload UAT)
- `selected`: integer (`0` when idle)
- `editStatus`: integer (`0` = RFID/locked, `1` = editable CFS non-RFID, `2` = editable external spool)
- `scrap`: integer (`0`)

## Verified `boxConfig` Fields
Integers (`0` or `1`), not booleans:
```json
{
  "autoRefill": 1,
  "cAutoFeed": 1,
  "cSelfTest": 0,
  "cAutoUpdateFilament": 0
}
```

## `retMaterials` Summary
`{"method": "get", "params": {"reqMaterials": 1}}` returns 55 filament profile entries. Each entry contains `id`, `engineVersion`, `printerIntName`, `printerName`, `nozzleDiameter`, `base`, and `kvParam`.
- Note firmware typo in `base`: key is `meterialType` (not `materialType`).
- Observed `filament_type` values: `ABS`, `ABS-CF`, `ABS-FR`, `ABS-GF`, `ASA`, `BVOH`, `PA`, `PA-CF`, `PA-GF`, `PC`, `PC-CF`, `PET`, `PET-CF`, `PETG`, `PETG-CF`, `PETG-GF`, `PLA`, `PLA-CF`, `PLA-GF`, `PP`, `PVA`, `TPU`.

## Read-Only Moonraker Cross-Check (`:4408`)
`GET http://<host>:4408/printer/objects/query?box` returned HTTP `200` with `result.status.box` containing `T1`–`T4` objects, `map`, `same_material`, `auto_refill`, `enable`, `state`, and per-unit `version`, `type` (`"CFS"`), `temperature`, `dry_and_humidity`, `remain_len`, `color_value`, `material_type`, and `vender` (returns `"unknown"` for non-RFID slot 3).

## OrcaSlicer 2.5.4 Tab Architecture
Reference check of `PagesPluginCapabilityBase`: OrcaSlicer registers a single static tab label (`get_name()`) via `orca.register_capability(...)` and does not support dynamically creating one top-level tab per printer.
- Design: **one top-level `Creality CFS` tab** with a printer tab bar across the top (one tab per detected printer preset + optional `extra_printers` from Config).

## Phase 2 Write Commands (Gated behind `enable_controls: false`)
Write commands were **not** sent during Step 0 discovery. Keep `enable_controls` defaulting to `false` until verified individually during UAT:
- `boxConfig` toggles (`autoRefill`, `cAutoFeed`, `cAutoUpdateFilament`; keep `cSelfTest` omitted or read-only until confirmed safe).
- `modifyMaterial` (non-RFID spools only: `editStatus != 0`).
- `feedInOrOut` (`boxId` 1-based for CFS, `materialId` 0-based `0..3`), gated by busy/`PRINTING` interlock and confirmation modal.
- Chamber LED (`lightSw` is observed read-only; no write command verified yet, so omit the toggle).

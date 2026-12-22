# Creality CFS WebSocket Protocol (`ws://<host>:9999/`)

Captured read-only on a **Creality K2 Pro** (`model: F012`) with `tests/probe_9999.py` (stdlib RFC 6455 plain `ws://`). Write commands were later tested live on the same printer from OrcaSlicer `2.5.4` (Windows 11). No IPs, serials, UUIDs, MACs, or filenames are stored here.

Other models (K2, K2 Plus, Creality Hi, K1C 2025) and macOS/Linux are **Unverified**.

## Connection & Framing
- Transport: plain WebSocket `ws://<host>:9999/`.
- On connect, the printer sends a status JSON object with ~79 keys (`nozzleTemp`, `bedTemp0`, `boxTemp`, `cfsConnect`, `deviceState`, `state`, `err`, `lightSw`, `printProgress`, etc.).
- Heartbeat: reply `"ok"` when `heart_beat` arrives. None arrived during the 12 s idle capture.
- Read-only queries:
  - `{"method": "get", "params": {"boxsInfo": 1}}` -> `{"boxsInfo": ...}`
  - `{"method": "get", "params": {"boxConfig": 1}}` -> `{"boxConfig": ...}`
  - `{"method": "get", "params": {"reqMaterials": 1}}` -> `{"retMaterials": [...]}` (~287 KiB, 55 entries)
  - `{"method": "get", "params": {"colorMatch": 1}}` -> `{"colorMatch": {"path": "", "list": []}}`
- Periodic pushes observed:
  - `{"boxState": {"id": 1, "state": 1, "humidity": 34.0, "temp": 13.0}}`
  - `{"bedTemp0": "...", "nozzleTemp": "..."}`
  - `{"connectionCount": ...}`

## `boxId` & `materialId` Indexing
Confirmed by `boxsInfo.materialBoxs`, `boxsInfo.same_material`, and `boxsInfo.colorMatch`:
- `boxId = 0` (`type = 1`): external spool (`materialId = 0`).
- `boxId = 1` (`type = 0`, `materialBoxName = "MF003"`): CFS #1.
- `materialId` is **0-based**: `0` = `T1A`, `1` = `T1B`, `2` = `T1C`, `3` = `T1D`.
- `boxsInfo.colorMatch`:
  - `{"id": "T1A", "boxId": 1, "materialId": 0}`
  - `{"id": "T1B", "boxId": 1, "materialId": 1}`
  - `{"id": "T1C", "boxId": 1, "materialId": 2}`
  - `{"id": "T1D", "boxId": 1, "materialId": 3}`

## Color Format
Colors on `:9999` use 7 hex digits with a leading `0`: `#0RRGGBB` (e.g. `#0f7b30f`, `#0ffffff`, `#0000000`). `same_material` omits the `#`. The parser normalizes `#0RRGGBB` / `0RRGGBB` to `#RRGGBB` and checks `^#[0-9A-Fa-f]{6}$` before using it in CSS or SVG.

## `boxsInfo.materialBoxs[].materials[]` Fields
- `id`: `0..3` for CFS, `0` for external spool.
- `vendor`, `type`, `name`: strings (empty when the slot is empty).
- `rfid`: string (e.g. `"00002"`, `"00003"`, or `""`).
- `color`: `#0RRGGBB` string or `""`.
- `minTemp`, `maxTemp`: integers (°C).
- `pressure`: optional float (CFS slots).
- `percent`: integer `0..100`.
- `remaining_length`: optional float in mm (absent on non-RFID slot).
- `state`: integer (`1` or `2` observed).
- `selected`: integer (`0` when idle, `1` when loaded).
- `editStatus`: `0` = RFID locked, `1` = editable CFS non-RFID, `2` = editable external spool.
- `scrap`: integer (`0`).

## `boxConfig` Fields
Integers `0` or `1`:
```json
{
  "autoRefill": 1,
  "cAutoFeed": 1,
  "cSelfTest": 0,
  "cAutoUpdateFilament": 0
}
```

## `retMaterials` Summary
`reqMaterials` returns 55 entries with `id`, `engineVersion`, `printerIntName`, `printerName`, `nozzleDiameter`, `base`, and `kvParam`.
- Firmware typo in `base`: key is `meterialType` rather than `materialType`.
- Observed `filament_type` values: `ABS`, `ABS-CF`, `ABS-FR`, `ABS-GF`, `ASA`, `BVOH`, `PA`, `PA-CF`, `PA-GF`, `PC`, `PC-CF`, `PET`, `PET-CF`, `PETG`, `PETG-CF`, `PETG-GF`, `PLA`, `PLA-CF`, `PLA-GF`, `PP`, `PVA`, `TPU`.

## Moonraker Cross-Check (`:4408`)
`GET http://<host>:4408/printer/objects/query?box` returned HTTP `200` with `result.status.box` (`T1`–`T4`, `map`, `same_material`, `auto_refill`, `enable`, `state`, `version`, `type`, `temperature`, `dry_and_humidity`, `remain_len`, `color_value`, `material_type`, and `vender`).

## OrcaSlicer `2.5.4` Tab Layout
`PagesPluginCapabilityBase` registers one static tab label (`get_name()`). OrcaSlicer does not create top-level tabs per printer dynamically, so the plugin uses one `Creality CFS` tab with a printer tab bar across the top.

## Write Commands (Default Locked: `enable_controls: false`)
Controls start locked by default. Users can unlock them for the current session with the top-bar `Locked (Read-Only)` / `Controls Active` toggle (which posts `set_session_controls` to Python's write gate) or start unlocked by setting `enable_controls: true` in Config.

Tested live on Creality K2 Pro (`F012`, Windows 11, OrcaSlicer `2.5.4`):
- `boxConfig` toggles: `autoRefill`, `cAutoFeed`, `cAutoUpdateFilament` verified (`cSelfTest` stays read-only).
- `modifyMaterial`: verified on non-RFID spools (`editStatus != 0`).
- `feedInOrOut`: verified with `boxId` `1..4`, 0-based `materialId` `0..3`, busy/`PRINTING` interlock, and confirmation modal.
- Chamber LED (`lightSw`): read-only; no write command tested, toggle omitted.

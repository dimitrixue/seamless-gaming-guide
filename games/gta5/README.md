# GTA V (`gta5`) 适配器骨架

面向 **ScriptHookV / ScriptHookVDotNet**（RAGE 引擎，`Z-up` 右手坐标系）的接入骨架。

## 推荐接入方式
1. 在 ScriptHookV 插件内直接构造符合 `schemas/telemetry.schema.json` 的 JSON，通过 `POST http://127.0.0.1:17890/api/v1/telemetry` 或 `WS ws://127.0.0.1:17890/ws/ingest` 推流。
2. 如需通过 Python 转换，可在 [adapter.py](adapter.py) 中扩展字段映射，并将 `manifest.json` 对应能力位改为 `true`。

## 典型扩展字段 (`extensions`)
- `wanted_level`: 通缉星级
- `in_vehicle` / `vehicle_name`: 当前载具信息
- `waypoint`: 小地图导航点坐标
- `stocks`: 暗杀任务关联股票行情状态

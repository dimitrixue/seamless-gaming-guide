# 骑马与砍杀 2：霸主 (`bannerlord2`) 适配器骨架

面向 **C# SubModule**（TaleWorlds Engine，`Z-up` 右手坐标系）的接入骨架。

## 双上下文模式 (`session.mode`)
- `campaign_map`: 大地图行军、定居点状态、部队编成与外交态势
- `battle`: 战场实时态势、自身/坐骑血量、兵种阵型与伤亡

## 典型扩展字段 (`extensions`)
- `party_size` / `party_morale`: 部队规模与士气
- `troop_roster`: 兵种构成摘要
- `kingdom_diplomacy`: 战争/停战与封地态势
- `siege_state`: 攻城进度与器械状态

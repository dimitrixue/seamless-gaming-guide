# 史莱姆农场 2 (`slime_rancher2`) 适配器骨架

面向 **Unity (IL2CPP)**（`Y-up` 左手坐标系）或**纯屏幕感知降级模式**的接入骨架。

## 降级能力策略
- 当尚未部署 MelonLoader / BepInEx 内存插件时，只需将 `capabilities.screen_capture` 保持为 `true`，其余不可用能力诚实置为 `false`，由公共框架的按需截屏 + 知识库接管。
- 接入内存数据后，只需补齐 `position`、`biome_name`、`vacpack_slots` 与 `plort_market` 并更新对应能力位即可。

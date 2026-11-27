# 生化危机 4 重制版 (`re4_remake`) 适配器

本项目首个完整跑通的参考适配器。

## 1. 部署游戏侧 Lua 脚本
将 [lua/re4_telemetry.lua](lua/re4_telemetry.lua) 复制到游戏目录：
`<RE4安装目录>/reframework/autorun/re4_telemetry.lua`

游戏运行后会自动输出实时数据到：
`<RE4安装目录>/reframework/data/telemetry_state.json`

（可选）如需重新导出全游戏中文道具/主线目标/枚举静态词典，可临时放入 [tools/re4_export_catalog.lua](tools/re4_export_catalog.lua)。

## 2. 启动桥接器接入统一服务
```bash
# 先验证单帧转换
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --once

# 持续推流到统一接入层
python -m games.re4_remake.adapter --source E:\RE\RE4\reframework\data\telemetry_state.json --server http://127.0.0.1:17890
```

## 3. 已打通字段能力
- 主线章节号（`1~16` + 艾达 DLC）、难度、存档次数
- 当前中文主线目标（`PurposeManager`）
- 玩家坐标、朝向、主相机位置与偏航/俯仰角
- 血量、最大血量与比例；DA 动态难度等级
- 佩塞塔币与尖晶石；手提箱背包与武器实时中文名/弹药
- 附近敌人距离/血量/潜行警戒状态、搭档状态
- 当前区域同组掉落物与蓝牌/发条人偶收集进度
- 已开启文档中文标题与 19 条商人悬赏状态

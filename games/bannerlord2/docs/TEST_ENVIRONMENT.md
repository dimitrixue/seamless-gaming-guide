# 骑砍 2「引路人」AI 功能测试环境手册

> 维护：AI 测试工程助手 · 最近更新：2026-12-26（Asia/Shanghai）
> 适用环境：Steam 版，游戏内容 **PC@v1.5.7.125802**（Steam buildid `26566465`）

## 一、环境事实（阶段一侦测结论）

### F1 语音（2026-12-26 新增 · 团队统一语音栈）

- 核心语音模块随 `codex/sr2-assistant` 通用核心层同步（`core/voice*.py`、`advisory.py`、`freshness.py`、`guide_search.py`、`window_focus.py`）；
- 依赖：`pip install -r requirements.txt`（含 sherpa-onnx / numpy / PyAudio / pycaw；Python 3.14 无 PyAudio 轮子时，`core/voice_audio.py` 自动改用 `sounddevice` 兜底）；
- ASR 模型：`.venv\Scripts\python.exe -m games.bannerlord2.tools.setup_voice`（k2-fsa 中文 14M 流式模型 → `data/runtime/voice`，74MB；已在本机验证）；
- 启动：`python -m core.hud_overlay --server http://127.0.0.1:17890 --game bannerlord2`（录制时加 `--include-in-capture`，否则 OBS 录不到 HUD）；
- 热键（`data/runtime/hotkeys.json`）：**F1** 按住语音提问 / **F2** 淡出主提示 / **Alt+G** 渐进引导 / **Alt+H** 收集面板 / **F8** 截屏分析 / **F9** 文字提问 / **F10** 显隐。
- 本机验证：HUD 日志 `[voice] local ASR ready`；麦克风（Realtek）可读；`Alt+G` 存在 winerr=1409 冲突 → 自动降级轮询触发（仍可用）。

| 项目 | 值 |
| :--- | :--- |
| 平台 | Steam（appmanifest 261550） |
| 配置目录 | `%USERPROFILE%\Documents\Mount and Blade II Bannerlord\Configs\`（OneDrive 未接管，本地路径） |
| 存档目录 | `%USERPROFILE%\Documents\Mount and Blade II Bannerlord\Game Saves\` |
| 原生作弊 | `engine_config.txt` 已置 `cheat_mode = 1`（原文件备份于 `Configs\backup\engine_config_<时间戳>.txt`） |
| Steam 云同步 | **保持开启**（用户选择）；导入外部存档或批量改名前留意同步窗口 |
| 已启用 Mod | Native / SandBoxCore / CustomBattle / Sandbox / StoryMode / **BannerlordGuideTelemetry**（引路人遥测，v1.3.4 实机编译）+ Harmony / ButterLib / UIExtenderEx / MCMv5 / BirthAndDeath / xxFemaleHead |
| 引路人服务 | 统一服务 `python -m core.server`（127.0.0.1:17890，含 discovery 记录）；一键栈 `start_bannerlord2_guide.bat [direct|bridge]`；HUD `python -m core.hud_overlay --game bannerlord2` |

## 二、测试高频操作速查表（原生作弊，cheat_mode=1 生效）

> **2026-12-22 更新**：本机 v1.5.7 发行版**移除了游戏内开发者控制台 UI**（Alt+~ / Ctrl+~ 均无效），
> 控制台命令必须通过 **Bannerlord.GameMaster (BLGM) v1.5.5 + `/systemconsole` 启动参数** 使用：
>
> 1. 启动命令（直接启动，绕过启动器）：
>    `Bannerlord.exe /singleplayer /systemconsole _MODULES_*Bannerlord.Harmony*Bannerlord.ButterLib*Bannerlord.UIExtenderEx*Bannerlord.MBOptionScreen*Native*SandBoxCore*Sandbox*CustomBattle*StoryMode*Bannerlord.GameMaster*xxFemaleHead*BannerlordGuideTelemetry*_MODULES_`
> 2. 启动后桌面上出现**独立的黑色命令行窗口「BLGM Console」**——命令在**那个窗口**输入（不是游戏里）；
> 3. 我们的遥测 Mod 已在加载时触发游戏原生 `CollectCommandLineFunctions()`，使 BLGM 的 `gm.*` 与原生 `campaign.*` 命令注册生效（详见 `submodule/GuideSubModule.cs` 的 `TryEnableNativeCommandRegistration`）；
> 4. 若命令报 `Cheat mode is disabled!`，先输入 `config.cheat_mode 1`（BLGM 自定义命令）；
> 5. 若命令报 `Must be in [mode]` / `A game was not started`，说明战役还没加载完，等进入地图/村庄后再发；
> 6. **注意**：用 `/systemconsole` 启动后游戏窗口可能对模拟点击不响应（提示框「游戏小贴示」模态挡住），真人手动点一下提示框的「继续」即可恢复。
>
> 常用命令速查（玩家家族用 `player` 关键字）：
> - `gm.clan.add_gold_leader player 1000000` — 给主角加钱
> - `gm.clan.add_renown player 5000` — 加声望（连带升家族等级）
> - `campaign.add_influence 5000` — 加影响力
> - `gm.settlement.set_owner_clan town_ES3 player` — 把波罗斯划给玩家（ID 用定居点 StringId）
> - `campaign.create_player_kingdom` — 直接建国（完成后弹公告）
> - `campaign.declare_war [阵营1] [阵营2]` — 宣战（v1.5.7 参数解析格式待验证）

| 场景 | 操作 |
| :--- | :--- |
| 大地图瞬移 | 按住 **Ctrl + 鼠标左键** 点击地图任意位置 |
| 全图去迷雾（找领主/部队） | 大地图按 **Ctrl + Alt + T** |
| 全装备/物资获取 | 打开物品栏，左侧列出全游戏物品可直接拖取 |
| 战斗保命 | 战场中 **Ctrl + H** 回满血；**Ctrl + Shift + H** 给马回血 |
| 控制台 | **Alt + ~** 打开（游戏内） |

### 控制台命令（Alt + ~ 输入，末尾可跟数值）

| 目的 | 命令 |
| :--- | :--- |
| 加钱 | `campaign.add_gold_to_hero 1000000` |
| 加声望/家族等级 | `campaign.add_renown_to_clan 5000` |
| 加影响力 | `campaign.add_influence 5000` |
| 刷兵 | `campaign.give_troops <兵种ID> <数量>`（`campaign.give_troops_help` 查 ID） |
| 直接拿城 | `campaign.give_settlement_to_player <城名>` |
| 全面战争 | `campaign.start_player_vs_world_war` |
| 跳过当前任务 | `campaign.complete_active_quest` |
| 全地图解锁 | `campaign.unlock_all_crafting_pieces`（打铁全配件）/ `campaign.activate_all_policies`（王国政策全开，测外交面板用） |

## 三、标准化测试存档库（制作中）

命名固定为 `TEST_0X_场景名.sav`，全部基于控制台+瞬移现场制作：

| 快照 | 目标状态 | 对应 AI 模块 |
| :--- | :--- | :--- |
| `TEST_01_开局与跑商` | 初始 + 100 万第纳尔，位于城镇旁 | 跑商比价 / 大地图决策 |
| `TEST_02_竞技场与城镇交互` | 人物在主城内满血 | 对话与 UI 识别 |
| `TEST_03_野外百人战` | 满编精锐，瞬移到敌对领主旁开战 | 战场指挥 / 精英识别 |
| `TEST_04_大型攻城战` | 已围城就绪（投石机建好） | 攻城策略 / 围城帧取证 |
| `TEST_05_外交建国` | ✅ **已制作**（2026-12-22）：金币 1000654 / 影响力 5000 / 声望 5020（家族 5 级）/ 波罗斯+3 村 / 已建国（王国版待自动存档捕获） | 外交建国 + 王国政策 |
| `TEST_06_龙旗与阴谋` | ⚠️ v1.5.7 无跳过任务的原生命令，需主线游玩推进或导入对应阶段存档 | 剧情主线链路 / 防剧透门控 |

### 今天优先级（用户选定）
1. **剧情主线链路（龙旗/阴谋）** → TEST_06（用 `campaign.complete_active_quest` 沿主线快进）
2. **外交建国 + 王国政策** → TEST_05（加声望到 4 级家族 + 占城 + 战争）
3. **对话与 UI 识别** → TEST_02（城内 NPC/百科条目截图场景）

## 四、测试用例记录模板

每条用例按以下格式记录，收尾汇总成报告：

```
| 场景快照名 | 测试操作 | AI 预期行为 | 实际表现 | 异常/Bug 简述 |
```

- 快照：用哪个 TEST_0X
- 操作：加载后做了什么（瞬移去哪 / 控制台刷什么 / 触发什么事件）
- 预期：知识库应命中的 L1/L2/L3、卡片、敌人图鉴、HUD 内容
- 实际：真实输出截图/文本
- 异常：错命中、断链（active_story_node=None）、防剧透泄漏、HUD 乱码等

## 五、遗留事项（bannerlord2_new 分支收尾）

- [x] P0/P1/P2 代码修复 + v1.3.4 实机编译零报错（CS2023 警告除外）
- [x] 全量单测 98 项通过（1 项 RE4 环境跳过）
- [x] 实机帧采集 302 帧（村庄/大地图/真实战斗），战斗帧时间戳毫秒递增验证
- [x] discovery 1142 帧真实任务数据（travel_to_village / talk_to_headman / locate_and_rescue_traveler 三连真实 ID 已回填知识库）
- [x] 门禁：`python -m core.hud_overlay --self-test` PASS（4 主题）、`python -m examples.hud_overlay_reference --game bannerlord2 --self-test` PASS
- [x] `core.coverage` 实跑 1142 帧：unmapped=0，其余为已注明的良性启发式提示（见 knowledge/README.md）
- [x] catalog_index 重建：25 个目标目录条目（含 3 个实机 verified + 15 个 native_string_id），0 骨架泄漏
- [x] BOM 修复版 + 命令注册修复版 DLL 已部署（2026-12-22）
- [x] 控制台（BLGM + /systemconsole）全流程打通，TEST_05 快照已保存
- [x] HUD 黑曜鎏金主题 + 大尺寸（用户授权 core 尺寸参数，见阶段二报告备案）
- [ ] 沙盒大地图帧 + 大地图围城帧（围城依赖战争状态）
- [ ] TEST_04 围城 / TEST_06 龙旗阴谋快照（见测试用例报告）
- [ ] 王国版快照重做（5 分钟，命令序列在手）
- [ ] 分支推送（推送前决定 core 改动的去留）

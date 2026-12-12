# GTA V 故事模式接入

使用主仓的 Python 环境和 `requirements.txt`。将 `mod/GTAVTelemetryServer.cs` 编译为 .NET Framework 脚本程序集，引用对应版游戏的 `ScriptHookVDotNet3.dll`、`System.Drawing.dll` 和 `System.Web.Extensions.dll`，然后把构建出的 `GTAVTelemetryServer.dll` 放入故事模式安装目录的 `scripts`。

从主仓根目录启动统一服务、悬浮窗和终端攻略。

```powershell
python games/gta5/tools/launch_live_guide.py
```

Mod 默认在线程后台向 `127.0.0.1:17890/api/v1/telemetry` 推送。服务按清单加载 GTA 适配器，规范化遥测并校验 Schema，然后向攻略和 HUD 发布同一帧。`GET /health` 显示接收频率，`GET /api/v1/state/gta5` 显示最近收到的样本。使用旧版 Mod 时，启动器可加 `--file-bridge`。新版 Mod 也可在启动游戏前设置 `GTAV_COPILOT_FILE_BRIDGE=1` 切换至同一兼容模式。

`python games/gta5/tools/launch_live_guide.py --diagnose` 查看游戏窗口、服务连通性和遥测频率。加 `--game-dir <游戏目录>` 可检查安装目录中的遥测组件。

共享模型客户端从主仓 `.env` 读取 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` 和 `DEEPSEEK_API_KEY`。`Alt+G` 先显示本地指引，连续按可展开 L2/L3。`Num 2` 在任务中显示红线和金牌条件，在自由探索中显示附近收集点。`F8` 和小键盘 `Num 1` 可在通缉期间请求游戏窗口截图分析，`F9` 提问或纠偏，`F10` 显隐 HUD。过场期间暂停 HUD 和截图热键。

使用地图后，若游戏暂停发送数据，实时距离面板会暂时隐藏，收到新数据后恢复。按 F10 可切换主浮窗。请保留启动器终端，退出终端攻略会一起结束本次启动的服务和浮窗。终端运行期间，浮窗异常退出最多重启两次，主动退出不会触发重启。可在 `data/runtime/gta5-launcher.log` 查看进程退出码，在 `data/runtime/gta5-hud.log` 查看点位选择、游戏回执和遥测超时记录。

Mod 默认只读采集，只有玩家明确选择导航目标时才设置游戏路点。启动游戏前显式设置 `GTAV_COPILOT_IN_GAME_HINTS=1` 可启用游戏内路标、绘制和字幕。录制演示时可通过 `python -m core.hud_overlay --game gta5 --include-in-capture` 把 HUD 加入录屏。

## 验证

```powershell
python -m games.gta5.adapter --source games/gta5/samples/legacy_frame.json --once
python -m unittest discover -s tests -v
python -m core.hud_overlay --self-test
python -m examples.hud_overlay_reference --game gta5 --self-test
python -m games.gta5.tools.audit_knowledge
python -m core.coverage --game gta5
```

`fixtures/` 含两份脱敏的 Legacy 标准帧，覆盖自由探索和进行中的任务。覆盖率命令读取实机遥测发现文件，也可用 `--discovery` 指定历史回放生成的报告输入。运行 Launcher 可在 `data/runtime/` 查看遥测服务和 HUD 的启动日志。

知识包审计使用团队的分层校验器检查 L1/L2/L3，并检查同一章节与目标的冲突绑定。GTA 主题参考自检在离屏模式验证主题加载、L1 即时显示、后台静默缓存以及任务简报。实机验收以故事模式中实际的帧率、窗口贴合、鼠标穿透、`F8` 截图和 `F9` 焦点归还为准。

## 知识与进度

`story_graph.json` 保留有实际阶段指引的节点。Mod 监控的 97 个任务脚本都有结构化攻略，具体阶段仍按遥测或玩家描述匹配。`cards.json` 按当前任务和进度检索，包括抢劫筹备和分红取舍。暗杀提示使用已识别的任务或近处明确命名的任务标记。金牌条件和股票时机来自任务知识库。股票价格和团员解锁状态由玩家在游戏里确认。

`pois.json` 包含六类共 240 个原生 RAGE 坐标，来源、固定版本和许可证见 `knowledge/sources.json`。`python games/gta5/tools/import_collectibles.py <coords.h>` 可重新生成。地图点位按已知章节过滤，HUD 以当前位置和朝向计算方位。静态点位的拾取状态取决于遥测是否报告对应 ID。当前任务标记直接进入 `entities.nearby_interactables`。自由探索期间结合 `protagonist` 与区域位置自动推送三主角切换及隐藏/限时随机事件提醒（如利他教搭便车与劫案团员解锁）。

## 收藏点验收

新版插件直接启动 `python games/gta5/tools/launch_live_guide.py`。小键盘 `Num 1` 识图，`Num 2` 切换任务和收集面板。托盘修改的键位单独保存在 `data/runtime/hotkeys.gta5.json`。载入故事模式后在自由探索中按 `Num 2`。新版插件在自由探索时打开可搜索的点位列表。单击某行会替换游戏地图上的玩家路点，游戏自动计算可用的道路路线。只读列表可选“仅显示实时距离”，按 Esc 或再按一次小键盘 2 取消。选择请求仅适用于当前会话，15 秒后失效，任务中或过场中不设置路点。地图按平面坐标导航，屋顶、地下、水中或容器内的点位还需查看高度与现场提示。

信件碎片以游戏实际生成和拾取标记为准。未检测到信件脚本时可在完成《有借有还》后重试。引路人编号 08 位于戴维斯大型商场停车区的垃圾箱里。编号采用本仓库坐标顺序，与网页攻略的序号可能不同。

到点后按 F9 问“碎片在哪”“在桥上还是桥下”或“这个点怎么找”。明确询问信件碎片时按水平距离 120 米检索，在自由探索中只问“找不到”时缩小到 30 米。匹配成功时直接显示本地藏点说明，标题显示三维距离和高低差。指定编号时按引路人列表编号匹配，已确认拾取的点不再推荐。需要结合画面时可以明确要求“看图”并勾选截屏。

信件点位说明保存在 `knowledge/pois.json` 的 `summary`，`guide_numbers` 记录两份攻略各自的索引，来源见 `knowledge/sources.json`。重新导入坐标时保留说明，坐标变化会要求复核。

实时面板按三维距离排序，显示 1800 米内最近的 14 个点。走近时距离应缩短，原地转身时箭头应转动。进入任务后同一按键改为显示任务简报。

| 最早显示章节 | 类别 | 点数 |
| --- | --- | --- |
| 1 | 信件碎片、特技跳跃、穿桥挑战 | 各 50 |
| 3 | 飞船零件 | 50 |
| 4 | 核废料 | 30 |
| 6 | 埃普西隆文献 | 10 |

章节是防剧透过滤条件，实际可互动性还取决于游戏内前置任务。章节未知时只展示第一章点位。自由探索中识别到崔佛时按至少第二章处理。切换存档时请重启旧版文件桥，以免沿用上个存档的会话进度。

故事模式下，角色可操作时插件每两秒重新读取四组物品标记、特技跳跃和穿桥状态。遥测字段 `collected_item_ids` 对应 `pois.json` 的点位 ID，HUD 和攻略检索都跳过已完成项。仅靠近坐标不会标记完成。面板计数只统计当前半径和章节内的点位。

`collection_status=complete` 表示六类均读取成功。若挑战计数不一致、读取失败或穿桥布局未核实，面板显示“进度待核实”，保留对应组点位。穿桥布局仅适用于增强版 1.0.1158.13 和 1.0.1158.16。验收时在自由探索中记录点位编号，拾取后等待一次刷新，再载入拾取前存档检查点位是否恢复。

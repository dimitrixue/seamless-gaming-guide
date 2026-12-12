# GTA V 故事模式接入

使用主仓的 Python 环境和 `requirements.txt`。将 `mod/GTAVTelemetryServer.cs` 编译为 .NET Framework 脚本程序集，引用对应版游戏的 `ScriptHookVDotNet3.dll`、`System.Drawing.dll` 和 `System.Web.Extensions.dll`，然后把构建出的 `GTAVTelemetryServer.dll` 放入故事模式安装目录的 `scripts`。

从主仓根目录启动统一服务、悬浮窗和终端攻略。

```powershell
python games/gta5/tools/launch_live_guide.py
```

Mod 默认在线程后台向 `127.0.0.1:17890/api/v1/telemetry` 推送。服务按清单加载 GTA 适配器，规范化遥测并校验 Schema，然后向攻略和 HUD 发布同一帧。`GET /health` 显示接收频率，`GET /api/v1/state/gta5` 显示最近收到的样本。使用旧版 Mod 时，启动器可加 `--file-bridge`。新版 Mod 也可在启动游戏前设置 `GTAV_COPILOT_FILE_BRIDGE=1` 切换至同一兼容模式。

`python games/gta5/tools/launch_live_guide.py --diagnose` 查看游戏窗口、服务连通性和遥测频率。加 `--game-dir <游戏目录>` 可检查安装目录中的遥测组件。

共享模型客户端从主仓 `.env` 读取 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` 和 `DEEPSEEK_API_KEY`。`Alt+G` 先显示本地指引，连续按可展开 L2/L3。`Alt+H` 在任务中显示红线和金牌条件，在自由探索中显示附近收集点。`F8` 和小键盘 `Num 1` 可在通缉期间请求游戏窗口截图分析，`F9` 提问或纠偏，`F10` 显隐 HUD。过场期间暂停 HUD 和截图热键。

Mod 默认使用只读采集。启动游戏前显式设置 `GTAV_COPILOT_IN_GAME_HINTS=1` 可启用游戏内路标、绘制和字幕。录制演示时可通过 `python -m core.hud_overlay --game gta5 --include-in-capture` 把 HUD 加入录屏。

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

章节使用本次 Mod 会话观测到的任务和可用进度信号。Mod 重新加载后会重新观测。跨存档和上次会话的进度需以游戏内存档为准。

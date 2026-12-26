# 史莱姆农场 2 · 引路人

在 Windows 上双击 [launch_live_guide.bat](tools/launch_live_guide.bat)，打开游戏并进入存档。建议使用窗口化或无边框全屏。默认使用团队统一快捷键，可从系统托盘修改。

| 快捷键 | 用法 |
| --- | --- |
| Alt+Q（SR2 演示配置） | 有已确认的未开启藏宝球时，依次显示大致方向、接近方法、完整步骤。前两级使用八方向，最后一级精确指向。 |
| Alt+H | 开关左侧收集面板。根据玩家移动和朝向刷新距离、方向和高度，自动移除已开启的球。 |
| F1 | 按住说话，松开发送。再次按住可打断上一轮播报。 |
| F2 | 收起主提示文字，继续播报。 |
| F9 | 打开提问模式并自动聚焦。可输入问题、点击按钮，Enter 发送，Esc / 返回游戏交还控制。 |
| F8 | 请求分析当前游戏画面。 |
| F10 | 显示或隐藏右侧指引。 |

F9 提问模式会暂时接管键鼠，发送或关闭后交还游戏。输入期间忽略其他助手热键，问题会保留，并可展开最近回答。SR2 暂无可靠的暂停遥测，面板显示暂停状态未知，不自动触发暂停。

按住 F1，看到「正在听」后问「喷气背包需要哪些材料？」，松开即可联网核对基础配方。F9 输入同一句也可以查询。浮窗会标明 Wiki 在线结果、五分钟内的缓存或本地参考。背包数量未包含精炼厂库存，配方以当前版本制造机为准。

查询灰烬山谷的石像门时，先核对现场，再明确提问“我看到三座石像，石像门怎么开”。

缺少导航目标时会显示当前状态。F9 默认给方法层，命中本地卡片后直接显示。无匹配时，明确的攻略问题可查询 Steam 社区。F1 说“联网查一下粉红戈多”也能查询。在线摘要直接显示在浮窗，F9 的「复制最近来源」可复制链接。外文摘要显示原文，部分社区攻略可能适用于较旧版本。

录制演示时，保留本地服务和游戏采集器，关闭正在运行的 HUD，再从仓库根目录运行以下命令。使用 Alt+Q 切换指引层级。

```powershell
.venv/Scripts/python.exe -m core.hud_overlay --game slime_rancher2 --include-in-capture --hotkeys-file games/slime_rancher2/demo_hotkeys.json
```

语音使用共用模块，安装和配置见[语音指南](../../docs/VOICE_ASSISTANT_GUIDE.md)。

本地藏宝球导航、已收录攻略问答、中文语音识别和 Windows 本地播报无需 API 密钥。开放式 AI 问答和 F8 看图走团队统一服务，需在本机仓库根目录的 .env 配置 DEEPSEEK_API_KEY、DEEPSEEK_BASE_URL 和 DEEPSEEK_MODEL。看图需要支持图像输入的服务。按需分析时，遥测摘要、问题及选用的截图可能发送至所配模型。不要提交 .env、截图或原始快照。

## 首次安装

开发环境使用 Python 3.11+、MelonLoader、Starlight 和 .NET 6 SDK。先让 MelonLoader 生成游戏程序集，再关闭游戏。以下命令在仓库根目录执行，GameDir 替换为本机目录。插件编译目标为 x64，实测环境为 SR2 1.3.0 与 Starlight 4.0.4。

~~~powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
dotnet build games/slime_rancher2/plugin/SR2ReadOnlyBridge.csproj "-p:GameDir=D:/steam/steamapps/common/Slime Rancher 2"
~~~

备份现有插件后，把 plugin/bin/Debug/net6.0/SR2ReadOnlyBridge.dll 放入游戏 Mods 目录。只部署该 DLL，工程与知识库留在仓库。Newbucks、存档身份和藏宝球同步需要 Starlight。新版启动器要求 0.5.0 及以上的文件通道，0.4.0 的旧 HTTP 推送无法直接使用。

~~~powershell
.venv/Scripts/python.exe -m games.slime_rancher2.tools.launch_live_guide
.venv/Scripts/python.exe -m games.slime_rancher2.tools.launch_live_guide --check
~~~

第一条启动或复用本机统一服务，启动适配器和 PyQt6 浮窗。需要命令行问答时首次启动加 --cli，仅启动采集时加 --no-hud。第二条检查服务与快照，healthy 只代表服务可访问，snapshot_fresh 表示快照采集时间在三秒有效期内。游戏关闭后仍有旧文件很正常。进入存档后可在 /health 检查 connected 与 hz，在 /api/v1/state/slime_rancher2 查看最后一帧。服务地址为 http://127.0.0.1:17890 。

原有 PowerShell 启动入口均转到同一个启动器，旧版 Alt+X、WPF 浮窗、点击地图和手工改写开启标记已停用。重复启动受单实例锁保护。退出浮窗后共享服务可继续供其他游戏使用。若快捷键注册冲突，查看 data/runtime/sr2-unified-hud.log 的 fallback_polling 记录，必要时用托盘设置改键。--check 同时输出游戏连接状态、刷新率和各组件日志路径。每个组件启动时将达到 5 MiB 的日志轮转到 .log.1，仅保留一份备份。

## 数据与覆盖范围

- 只读插件在游戏线程读取原生模型，0.5.1 增加主镜头偏航角、血量与体力。镜头不可用时退回角色朝向，生命值或体力不可用时留空。位置、朝向、生命值、体力、背包与币值每 0.5 秒采样，藏宝球每 2 秒采样。后台线程以临时文件原子替换 %LOCALAPPDATA%/YinLuRen/sr2/snapshot.json。可在游戏与适配器设置相同的 SR2_BRIDGE_SNAPSHOT_PATH 绝对路径。
- 本机原始文件含存档名。适配器验证身份、时间和数值，用哈希隔离存档，向 /api/v1/telemetry 发送标准 v1.0 帧。仅上报当前区域已确认未开启、具备三维坐标的候选及有限的开启摘要。缺失或过期不会认定已收集。超过 3 秒没有遥测，浮窗撤掉旧导航。
- 社区目录有 107 项，其中温室 3、彩虹原野 16、灰烬山谷 27 具备原生坐标。共享知识库共 46 项。星光滨岸、粉雪崖及灰烬山谷余下 6 项仍需核对。箭头表示三维目标的水平方位，距离为直线距离，无法判断绕路、洞口和通行条件。
- 温室和彩虹原野共享 Unity 场景。灰烬山谷使用 environmentGorge，灰色迷宫使用 coreSceneLabyrinth。未确认的场景不推断区域。chapter 仅表示当前区域能证明的最低知识阶段，未知时不释放攻略卡。故事图按五个探索区域提供分层建议，不推定任务 ID 和戈多完成状态。焦油怪和狂暴史莱姆支持按名称查询。彩虹原野与粉雪崖尚无独立验证的场景映射。
- [地图校准](survey.py) 使用统一状态接口，本机底图仅覆盖温室和彩虹原野部分范围。至少 6 个拟合点和 3 个独立检查点，误差上限为图宽的 2%。不将这张底图外推至其他岛屿。

## 跑图与验收

原生观测保存在 data/runtime/sr2-pod-observations.sqlite3，按存档哈希与游戏原生 ID 区分。结合 data/runtime/discovery/slime_rancher2.json 核对场景、ID、坐标与持续观测次数。通过人工核验的额外地标可放入本机 data/runtime/sr2-reviewed-pods.json，沿用 treasure_pods.json 的 game_id、name、region 和 world_position 字段，重启适配器后生效。共享知识库导出时忽略本地文件。不要提交本机数据库或未经审核的自动草稿。

~~~powershell
.venv/Scripts/python.exe -m games.slime_rancher2.tools.export_knowledge
.venv/Scripts/python.exe -m core.coverage --game slime_rancher2
.venv/Scripts/python.exe -m games.slime_rancher2.survey check conservatory
dotnet run --project games/slime_rancher2/tools/bridge_checks/BridgeChecks.csproj
.venv/Scripts/python.exe -m unittest discover -s tests -v
.venv/Scripts/python.exe -m core.hud_overlay --self-test
.venv/Scripts/python.exe -m examples.hud_overlay_reference --game slime_rancher2 --self-test
~~~

详见[本轮验收记录](INTEGRATION_CHECKLIST.md)和[脱敏样例说明](fixtures/README.md)。

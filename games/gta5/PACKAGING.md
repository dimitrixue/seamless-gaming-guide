# GTA V 封装交接

正式路线真源是 `games/gta5/knowledge/curated_evasion_routes.json`：9 线、36 段，最高/中/低 2/2/5。最高两线分别为阿尔塔 7 段、卡森 11 段；`highest_hideout_*.json` 和 `verified_gaode_evasion_routes.json` 是同步生成的视图。交付无需开发机 `data/runtime` 路线覆盖。

## 资源归属

| 资源 | App / 交付包位置 | 游戏目录部署 |
| --- | --- | --- |
| 适配器、任务/消星逻辑、manifest（含桌面发现与语音纠错词表）、主题、知识库、路线、fixtures、采点/审计工具及本文 | `games/gta5/`，由 `packaging/desktop-assets.txt` 白名单和 spec 收入；冻结数据副本须与外置白名单文件哈希一致 | 不部署 |
| 遥测插件源码、构建脚本、部署说明 | `plugins/gta5/`；App 资产另含 `games/gta5/mod/` 的同源源码 | 不直接部署源码；避免同名 `.cs` 和 DLL 双加载 |
| 已编译遥测插件及构建清单 | 有匹配 SDK 构建后才收入 `plugins/gta5/bin/GTAVTelemetryServer.dll`、`build-manifest.json`，校验源码/产物 SHA-256 | 安装脚本仅将 DLL 部署到 `scripts/GTAVTelemetryServer.dll`，备份置于 scripts 外 |
| ScriptHookV、ASI loader、SHVDN bootstrap、SHVDN3 及发行版配套依赖 | 外部 SDK/游戏先决条件，不从个人游戏目录复制进 App，不由本项目伪造 | 按对应游戏版本的 SDK 说明安装于游戏根目录；清单见 `plugins/gta5/DEPLOYMENT.md` |
| ASR 四件套：`encoder.int8.onnx`、`decoder.onnx`、`joiner.int8.onnx`、`tokens.txt` | App 外置 `data/runtime/voice/`；固定版本与 SHA-256 要求在 `packaging/voice-model.sha256.json` | 不部署 |
| 路线热覆盖、演示控制状态、采点记录、trail、draft、备份、语音缓存、个人设置与日志 | 用户/开发运行数据；不作为正式路线资产发布。冻结模式使用 EXE 同级 `data/runtime/`，不读取 `_internal/data/runtime` | 不部署 |
| Python、PyInstaller、Qt、pywebview、sherpa-onnx、edge_tts、miniaudio 等 | 构建环境依赖，冻结运行库由 PyInstaller 提供；版本要求见源码仓 `requirements.txt` | 不部署 |

## 队长构建步骤

以下命令在源码仓根执行，路径参数由队长明确选定。运行构建脚本前准备好 `requirements.txt` 和 PyInstaller 所需环境；普通构建脚本在构建环境缺件时可能联网安装，隔离或离线构建必须预先备齐依赖。

```powershell
# 1. 校验固定 ASR 模型与 Python；这是前置检查，不生成 EXE。
./tools/build_desktop_exe.ps1 -ValidateOnly -PythonInterpreter '<Python 3.11+>' -VoiceModelDirectory '<固定模型四件套目录>'

# 2. 用匹配游戏版本的真实 SHVDN3 程序集构建插件，并核验清单摘要。
./games/gta5/mod/build_gtav_mod.ps1 -Shvdn3Reference '<SDK>/ScriptHookVDotNet3.dll'
python tools/plugin_manifest.py --plugin games/gta5/mod --reference '<SDK>/ScriptHookVDotNet3.dll'

# 3. 全量测试和 GTA 数据/派生视图门禁（源码包/编译包重打包单测均使用隔离临时根，不依赖真实 bin 是否存在）。
python -m unittest discover -s tests -v
python -m games.gta5.tools.audit_knowledge
python -m games.gta5.tools.sync_curated_routes --check
python tools/validate_plugin.py --all

# 4. 从全新 staging 生成 EXE 和干净发布包，勿分发保留个人数据的旧 dist。
./tools/build_desktop_exe.ps1 -CleanRelease -PythonInterpreter '<Python 3.11+>' -VoiceModelDirectory '<固定模型四件套目录>'
```

正式交付目录是 `dist/引路人-release/`。`-ValidateOnly` 通过、源码插件套件存在、模拟回放通过都不代表生产 EXE、正式 DLL 或实机故事模式通过。发布校验拒绝冻结目录中的陈旧路线、未审阅游戏数据和 runtime 覆盖；DLL 存在时必须具备匹配源码/产物哈希的构建清单。构建清单还记录 SDK 引用哈希和程序集版本。

最终准入要求：发布器从白名单和插件白名单独立构造 `_internal` 预期集合，缺少路线、manifest、任一插件源码，或编译模式的 DLL/构建清单，都在替换旧发布前失败。第三方冻结运行库保留；模型四件套与模型锁保留外置。`collectibles.LICENSE` 随知识库同时提供外置与冻结副本，闭合 `sources.json` 的引用。

既有 DLL 的 ValidateOnly、spec 和独立 Python 发布器共用 `tools/plugin_manifest.py`：检查 schema `1.0`、artifact `GTAVTelemetryServer.dll`、framework `.NET Framework 4`、三个 SHA-256、四段 SDK 版本及源码/产物摘要。源码仓交接必须包括这个新增工具。独立发布器可用 `--shvdn3-reference '<已授权 SDK>/ScriptHookVDotNet3.dll'` 对照引用摘要；PowerShell 显式指定引用时先真实重编再复核。合法字段只表示准入完整，不证明程序集可加载或 SDK 编译通过。独立发布器也强制模型锁列入白名单并与固定四件套键/摘要一致，锁缺失、损坏或模型漂移均拒绝。

运行时，否定及机制/时长/后果问句不会授权地图写入。既有追捕清零即撤销授权和旧提示，即使同帧缺位置；从零星明确启动的练习保留。采样间隙超过 5 秒或 stale/error 会撤销连续到达/暴露证据，恢复第一帧重新积累证据，不沿用失联前计时换点。待确认文案保留完整路况警示，匹配回执前不承诺紫线。

## 部署与验收

关闭 GTA 后，由队长显式执行 `plugins/gta5/build_gtav_mod.ps1 -Shvdn3Reference '<SDK>/ScriptHookVDotNet3.dll' -Deploy -GameDirectory '<游戏根>'`。安装器检查先决文件和 SDK 引用哈希、备份旧遥测 DLL/源码，源码、知识、模型及 App 运行库留在 App；回滚详见 [mod/DEPLOYMENT.md](mod/DEPLOYMENT.md)。不支持 GTA Online。

干净机器至少逐项确认：默认加载 9/36/2-2-5、游戏插件加载与同会话遥测、导航文件与 `sent:<token>` 回执、HUD 到达/暴露/安全三态、阶段语音、F2 中断/PTT/音量恢复。看到匹配地图目标和本会话回执前，文案只能提示跟随 App 箭头。重新发现、10 秒换点冷却、终点连续暴露 4 秒、缺帧撤销计时、60 秒黑名单、零星/切会话清理及手动路点接管也需复核。自动回归和冻结路径模拟不能替代这组实机验收。

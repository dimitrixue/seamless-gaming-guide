# Codex 全面体检防回退守则（引路人入口 App & RE4 语音链路）

> **致 Codex / 审核 Agent**：在对本仓库进行全面体检、重构或修 Bug 前，请先完整阅读本文件与仓库根目录 [AGENTS.md](../AGENTS.md)。
>
> 本文记录了团队在多轮实机联调与 PR 合入后**已明确约定并锁定的产品决策、工程边界与历史修复**。体检目标是发现真实缺陷（竞态、资源泄漏、异常处理、边界漏洞、性能与可维护性问题），**严禁以“代码简化/风格统一/默认重构”为名把下列约定改回旧实现**。
>
> 若你认为某条约定本身存在缺陷，**请先在体检报告中提出问题与替代方案，等待确认后再改，不得静默回退**。

---

## 0. 全局不可违背红线（所有改动前必查）

1. **`core/` 与 `web_ui/` 零游戏硬编码**：严禁出现具体 `game_id`、`if game_id == ...`、游戏专属物品/章节/地名硬编码（受 `tests/test_hud_and_hotkeys.py::test_core_zero_hardcoding_guard_hud_hotkeys` 等单测强守卫）。游戏差异一律经 `games/<game_id>/manifest.json`、`ui_theme.json`、`knowledge/config.json`、`adapter.py` 与 `TelemetryFrame.extensions` 注入。
2. **四游戏共存保护**：本仓库同时维护 `re4_remake`、`gta5`、`bannerlord2`、`slime_rancher2`。优化入口 App 或 RE4 语音时，**不得破坏其他三款游戏的共用钩子**，包括：`raw_push_adapter`、`flat_panel` / 4px 左侧信号轨、`core/hud_status.py`、`core/waypoint_picker.py`、`core/file_bridge.py`、Windows Raw Input 小键盘热键、只读 Wiki 快捷入口与四游戏主题切换。
3. **防剧透底线**：任何知识检索、Wiki 问答、问题池、快捷提问或语音回复，在 `spoiler_free` / 正常游玩模式下必须严守当前章节上限（`chapter <= current_chapter`），不得泄露未解锁章节与后续剧情。

---

## 1. 引路人入口 App 不可回退约定

涉及文件：`core/desktop_app.py`、`core/desktop_api.py`、`core/launcher.py`、`core/server.py`、`core/adapter_base.py`、`core/companion_config.py`、`core/llm_client.py`、`core/wiki.py`、`web_ui/*`、`packaging/*`。

### 1.1 启动架构、双进程隔离与轮询适配器

| 约定项 | 当前锁定实现 | 禁止回退的旧做法 |
| :--- | :--- | :--- |
| **双进程隔离** (`core/desktop_app.py`) | 主进程承载 Edge WebView2 (`pywebview`) + 本地网关线程；透明穿透 HUD 与托盘运行在独立 `--hud-worker` PyQt6 子进程，通过 `--parent-pid` 心跳保活并在主窗关闭时先发 `shutdown` 命令优雅退出。 | 禁止把 PyQt6 事件循环和 `pywebview` 合并到同一进程；禁止主窗退出时直接 `kill` 跳过 HUD 退出清理（会导致游戏降音未恢复）。 |
| **单实例与 Edge 降级** (`core/desktop_app.py`) | Windows 使用 `data/runtime/desktop_webview.lock` 防止重复双开；`pywebview` 不可用时降级为带独立 `--user-data-dir` 的 Edge `--app=` 模式。 | 禁止移除独立 Edge profile（复用默认 profile 会转交给已有 Edge 进程导致启动器瞬间退出）。 |
| **网关复用校验** (`core/launcher.py`) | `127.0.0.1:17890` 端口已占用时，必须同时校验 `/health`（含 `status=="ok"` 与 `active_game_id`）和 `/api/v1/games`（含 `games` dict）才允许复用。 | 禁止仅凭端口可连或 `/health` 200 就盲目复用陌生进程。 |
| **声明式轮询适配器自动启动** (`6890f7c`, `core/adapter_base.py`, `core/server.py`, `core/launcher.py`) | `manifest.json` 声明 `poll_adapter` + `poll_interval_sec`（RE4 已配置 `Re4RemakeAdapter` / `0.25s`）；`core/launcher.py` 与 `core/server.py::main()` 以 `enable_poll_adapters=True` 自动拉起轮询；`create_app()` 默认 `enable_poll_adapters=False`。 | 禁止删掉自动轮询迫使桌面 App 用户手工另起桥接器；也禁止把 `create_app()` 默认值改成 `True`（会污染单元测试）。 |
| **打包配置** (`packaging/desktop_entry.py`, `packaging/yinluren.spec`) | 保持 `console=False`、`upx=False`、`sys.frozen` 路径适配及 `hiddenimports`（`sherpa_onnx`、`webview`、`comtypes.client`、`bs4`、`core.advisory`、`core.waypoint_picker`、`core.wiki`、`pythonnet`、`clr_loader`）。 | 禁止移除隐藏导入或改回硬编码相对路径（破坏 `ROOT`/`RUNTIME` 冻结运行）。 |

### 1.2 桌面 API 安全边界、凭证隔离与 UI 约定

1. **严格本机安全边界**（`core/desktop_api.py::_desktop_boundary`）：
   - `/app*` 与 `/api/v1/desktop/*` 仅允许 `localhost` / `127.0.0.1` / `::1`，拒绝跨站 `Origin`，`POST` 强制 `application/json`，响应头带 `X-Content-Type-Options: nosniff`、严格 `CSP`、`Cache-Control: no-store`。
   - `/app/{path}` 必须保留 `target.relative_to(ui_root)` 路径穿越拦截；`open_external` 仅白名单 `GITHUB_ISSUES_URL`；`trigger_hotkey` 仅限 `progressive_guide` / `toggle_collectibles`。
2. **LLM 凭证隔离与热重载**（`core/desktop_api.py`, `core/llm_client.py`）：
   - 切换 `base_url` 时**严禁把旧端点的 `api_key` 透传到新端点**（受 `test_settings_never_reuse_credentials_across_endpoints` 守卫）。
   - `validate_endpoint()` 只放行 HTTPS 或本机 HTTP，拒绝用户名、查询参数、fragment、空白和换行符。
   - `.env` 写入走 `atomic_text()`；`OpenAICompatibleLlmClient.config` 监听 `.env` `mtime` 自动热重载，**配置保存后无需重启网关**（受 `test_local_probe_then_reload_without_restart` 守卫）。
3. **HUD 状态真实确认**：
   - `/api/v1/desktop/command` 不得在 HUD 未连接时假装成功（除 `select_game` / `shutdown` 外必须返回 `503`），实际状态由 `--hud-worker` 心跳回传 `/api/v1/desktop/hud-state`（受 `test_worker_ack_and_replay_status` 守卫）。
4. **前端渲染与历史 Bug 修复**（`8b54fc9`, `17ec4a7`, `2561eb8`）：
   - `web_ui/app.js` 渲染 `hotkey_aliases` 时**不得二次 HTML 转义**；`_build_theme_preview` 必须透传 `flat_panel`（受 `test_desktop_app.py` 守卫）。
   - 保留 5 页 WebView2 陪伴结构、3 步首次引导、`CompanionConfig`（`data/runtime/companion.json`）原子写入、自检与实时监控分离、离线 5 态/L1-L3 HUD 迷你预览器。
   - `CompanionConfig.prompt()` 仅影响伴侣称呼与口吻，**不得覆盖防剧透进度锁、事实核对规则与提示层级**。

---

## 2. RE4 语音功能与 HUD 协同不可回退约定

涉及文件：`core/voice.py`、`core/voice_audio.py`、`core/voice_tts.py`、`core/guide_agent.py`、`core/knowledge.py`、`core/poi_matcher.py`、`core/hud_overlay.py`、`core/hotkeys.py`、`core/screen_capture.py`、`games/re4_remake/adapter.py`、`games/re4_remake/knowledge/config.json`。

### 2.1 热键分工与 Alt+G / F1 协同（`13d6658`, `7fa7915`, `17ec4a7`）

- **默认键位不可随意改动**：`Alt+G` 渐进指引、`Alt+H` 收集面板、`F1` 按住说话、`F2` 渐隐并立即打断语音、`F3` 切换常显。仅注册这五个动作，退役 F8/F9/F10 默认注册。迁移时保留用户原绑定，F3 冲突时为常显分配空闲组合键。
- F2 即使在常显下也强制收起。F3 开关两向、主动请求、手动及自动切游戏均解除强制隐藏。
- **兼容性不可删**：保留 `HotkeyBindings.migrate_legacy_bindings`（旧版 `screen_analyze`/`quick_ask` 迁移）、`RegisterHotKey` 冲突（`winerr=1409`）自动降级 `fallback_polling`、以及 Windows Raw Input 小键盘处理。
- **`Alt+G` 锁定本地优先 + 防跳屏**：命中本地确定性 `lock_local` 或 `local_advisory` 时直接 0ms 渲染不发 LLM；异步 Bundle 回来时若玩家正在阅读可见 L1，须静默缓存避免跳屏。
- **`Alt+G` → `F1` 上下文联动**：HUD 每次 `Alt+G` 渲染写入 `_last_altg_hint`，按 `F1` 时截断至 300 字透传为 `VoiceTurn.recent_hud_hint`（注入 `[RECENT HUD GUIDE SHOWN TO PLAYER (Alt+G)]`）；淡出或关闭 HUD 不清空，切换游戏/章节/区域/目标才清空。

### 2.2 音频线程安全、隐私底线、降音与流式 TTS

1. **严禁在 Qt 主线程调用音频/COM/ONNX**：`PyAudio`（及 Python 3.14 兜底 `_SoundDeviceShim`）、`sherpa-onnx`、`pycaw` / `comtypes` 全部串行运行在 `VoiceAudio.worker`（`max_workers=1`）+ `turn_lock` 上；Windows 离线 SAPI TTS 运行在 `core/voice_tts.py` 的独立单线程 COM worker 上。
2. **录音与截屏隐私硬约束**：
   - ASR 仅本地 CPU 识别（`data/runtime/voice/`），按住才开麦、不落盘、不上传音频；`configure_vocabulary` 仅做文本后纠错，保持 Byte-BPE 模型 `greedy_search` 不变。
   - 语音截屏必须固定 `game_only=True, save=False`（仅前台游戏窗口、不回退桌面、不保存图片）；HUD 必须保持 `WDA_EXCLUDEFROMCAPTURE` 防止自拍幻觉。
3. **精准降音与尊重手动音量**：`duck_game` 仅降低 `manifest.window_capture.process_names` 对应游戏进程音量；恢复时校验 `abs(cur - after) < 0.001`，不覆盖播报期间玩家手动改过的音量。
4. **低延迟流式链路与保序打断**：
   - `/ws/voice` 仅接受本机连接且**拒绝携带 `Origin` 头**。
   - `chat_stream` 强制 `thinking={"type": "disabled"}` 压低首字延迟。
   - `SentenceSplitter` 必须剥离 `{{loc:...}}`（禁止把占位符读出声）、保持首句激进切分（8 字遇标点或 18 字）与 160 字播报硬上限。
   - `SpeechPipeline` 保持双槽保序预取（`Semaphore(2)` + 有序队列）、静态语料（`"我看下画面。"` / 提醒语 / 兜底句）原子写入 `voice_cache`、单句 TTS 失败即 fail-fast 跳过后续合成但**完整保留文字字幕**。
   - `OpenAICompatibleLlmClient.synthesize` 仅允许在**首包音频发出前**降级到 Windows SAPI 本地语音，严禁中途重播半句。
   - 再按 `F1` 或按 `F2` 必须立刻关闭 WS，服务端经 `FIRST_COMPLETED` 取消在飞 LLM/TTS；同一大区内子区切换/交战/目标变化只重置文字缓存不强断语音，跨游戏/跨章节/跨大区才停语音；HUD 隐藏时到达的语音回复暂存 `_hidden_reply`，用 `F3` 开启常显时回放。

### 2.3 遥测新鲜度、已拾取失效与自然语言物资检索（含最新修复）

1. **5 秒遥测新鲜度门控**（`core/voice.py::fresh_frame`）：`source_age_sec + last_seen_age_sec > 5` 或存在 `meta.error` 时必须视为无实时帧并强制 `screen_mode="never"`。
2. **本地快路径边界**（`core/guide_agent.py::_voice_local`）：仅拦截明确状态查询（当前目标/所在区/血量/货币/附近收集品）并逐项核对 `frame.capabilities.*`；开放战术提问（如“我现在该干嘛”）必须交给语音 AI。
3. **高信号战术摘要与防污染会话**：
   - `_summarize_voice_extensions` 必须保留 `current_weapon`、`weapons`、`equipped_weapons`、`inventory`、`low_supply_kinds`、`active_player_states`，同时过滤 `*_path` / `*_error` / `debug_*` / `raw_*` 等噪声。
   - 语音使用独立 `session_id = f"voice:{game_id}"`，`(chapter, zone_id, objective_id)` 任一变化自动 `reset_session`，语音纠偏不写入 `corrections.jsonl`。
4. **已拾取失效判定**（`7fa7915`, `core/poi_matcher.py::completed_item_ids`）：结合 `owned_item_ids/names` 与同区有效实机列表淘汰已拿武器/关键物品（如已持有 `W-870` 则过滤取枪卡片与罗盘）；**空列表或跨区列表绝不能当作已拾取证据**。
5. **自然语言物资类别检索（最新修复，重点防回退）**（`core/knowledge.py`, `core/poi_matcher.py`, `core/guide_agent.py`）：
   - **默认问路继续隐藏杂项**：当提问是普通导航（如 `"接下来怎么走？"`、`"我现在该干嘛"`、`DEFAULT_GUIDE_QUESTION`、`DEFAULT_PROGRESSIVE_QUESTION`）时，`infer_queried_item_kinds()` 必须返回空集，**严禁把普通草药/弹药混入主指引**（维持 4 路分离，受 `test_alt_g_inline_live_spatial_tokens_and_pickup_update` 守卫）。
   - **显式物资提问自动放行并防截断**：当玩家用自然语言问 `"哪里有药品"` / `"哪里有药"` / `"回血"` / `"急救喷雾"` / `"哪里有弹药"` / `"手雷"` / `"火药"` 等时：
     - `infer_queried_item_kinds()` 自动映射到对应类别（须保留对 `弹药`/`火药`/`炸药`/`毒药` 的负向后行排除，防止误命中 `healing`），并兼容各游戏 `collectible_kind_labels` 与 `item_query_aliases`；
     - `match_pois(..., priority_live_kinds=...)` 在 `limit=12` 截断前优先保留被问类别，并为实机掉落物补充精确子区域名（如 `位于村庄双层屋 · 数量 1`）；
     - `highlight_kinds` 与 `_collect_spatial_anchors` 并入 `queried_item_kinds`，确保药品等实机点位同时出现在 `telemetry_summary.nearby_interactables`、`poi_match.nearby_live_interactables` 与 `query_matched_pois`；
     - 语音系统提示词保留“玩家询问具体物资位置时优先直接报出实机方位、距离与区域，不要说没有资料”的指令。
6. **RE4 适配器数据治理**（`games/re4_remake/adapter.py`）：
   - 遥测文件自动探测顺序：`RE4_TELEMETRY_SOURCE` → 运行中 `re4.exe` 所在目录 → 默认路径。
   - 必须继续过滤环境生物（`ch8_*`/`ch7_*`/`80000..89999`）与幽灵搭档（零坐标/跨大区/超距），去重脏/净珍珠吊坠；相机 yaw 保持 `(yaw + 360) % 360 - 180` 世界角转换。
   - 物资优先级保持：`weapon`/`melee_weapon` 最高 → 低血（`<55%`）或背包回血 `<=1` 时 `healing` 提权 → `valuable` → 常规补给；未持有对应武器的弹药降权。

---

## 3. 建议 Codex 重点体检的方向（高价值清单）

请优先围绕以下 5 个高风险面展开排查，并给出具体代码位置、复现条件与最小修复方案：

1. **双启动路径冲突检查**：`core/server.py::main()` 现已默认 `enable_poll_adapters=True`，而 `games/re4_remake/tools/launch_live_guide.py`（即 `启动RE4实时引导.bat`）同时还另起了一个 `games.re4_remake.adapter` 推送子进程。请检查两者同时轮询 `telemetry_state.json` 是否会导致重复 ingest、事件双发、日志冗余或竞争问题。
2. **入口 App 生命周期与边界竞态**：
   - `core/desktop_app.py` 单实例锁异常释放、`--hud-worker` 异常退出后的状态同步与自恢复、WebView2/Edge 降级边界；
   - `core/desktop_api.py` 与 `web_ui/app.js` 之间的轮询/状态不同步、`/api/v1/desktop/speak` 试听与 `F1` 语音并发冲突、`.env` 热重载与配置写入竞态。
3. **RE4 语音端到端边界条件**：
   - 极短按键/快速连按 `F1`、`F2` 打断瞬间与 `turn_lock` 的时序；
   - 游戏暂停菜单（`pause_menu_lock=true` 时 `telemetry_state.json` 中 `inventory=[]`、`weapons=[]`）下对 `completed_item_ids`、`low_supply_kinds` 与语音回答的影响；
   - 同 `item_id` 多份实机掉落（如广场 3 株 `绿色草药` 共用 `poi_id="live:114400000"`）在 `query_matched_pois`、`_collect_spatial_anchors` 和动态罗盘中的去重与定位表现。
4. **错误降级与用户可感知提示**：麦克风占用/权限失败、ASR 模型缺损、TTS 超时/限流、网关断开重连时的 HUD 与桌面端提示是否清晰、无静默卡死。
5. **打包与跨环境健壮性**：PyInstaller 冻结模式（`sys.frozen`）下 `ROOT`/`RUNTIME`/`web_ui`/`data/runtime/voice` 路径、中文路径、Windows 代理环境变量（`http_client.py` / `_no_proxy_opener`）是否存在隐患。

---

## 4. 体检修改后的强制回归门禁

任何改动提交前，**必须全部跑通以下测试且 0 回归**：

```powershell
# 入口 App + 语音 + RE4 知识/POI + HUD 热键核心集
python -m unittest tests.test_desktop_app tests.test_voice tests.test_knowledge_and_poi tests.test_hud_and_hotkeys tests.test_guide_agent_and_vlm tests.test_unified_layer -v

# 全仓库完整测试套件
python -m unittest discover -s tests -v
```

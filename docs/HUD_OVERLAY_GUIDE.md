# 无缝悬浮窗与功能实现参考指南 (`HUD Overlay & Feature Reference`)

> 本文档是「引路人」**游戏内悬浮窗（HUD Overlay）与全套实时交互功能**的权威工程参考，面向为其他游戏编写适配器、扩展客户端或移植悬浮窗的开发者与 AI Agent。
> 完整源码位于 [`core/hud_overlay.py`](../core/hud_overlay.py) 与 [`core/hotkeys.py`](../core/hotkeys.py)，并附带零游戏依赖的可运行示例 [`examples/hud_overlay_reference.py`](../examples/hud_overlay_reference.py)。

---

## 1. 接入原则：优先直接复用，而非重造轮子

如果你的游戏运行在 Windows 上（或通过 Python 桥接）：
- **最推荐路径**：**不要重写一套悬浮窗**。你只需完成 `games/<game_id>/` 下的 `manifest.json`（填写 `window_capture.process_names` / `window_titles`）、`ui_theme.json` 与遥测推送（`POST /api/v1/telemetry` 或 `WS /ws/ingest`），然后直接启动公共 HUD：
  ```bash
  python -m core.hud_overlay --server http://127.0.0.1:17890 --game <game_id>
  ```
- 如果你因技术栈原因（如 Electron / C# / C++ ImGui / DXGI Overlay）必须在别的进程或框架里实现悬浮窗，**请严格逐条对齐第 2～5 节的机制与避坑清单**——这也是同类辅助 Agent 最容易出错的地方。

---

## 2. 核心架构总览

我们的 HUD 不是“单纯在屏幕上画一个半透明文本框”，而是由 **4 个协同窗口 + 1 个控制器 + 热键引擎 + 后端协议** 组成的实时系统：

```mermaid
flowchart TB
    SRV["core/server.py<br/>HTTP REST + WS /ws/stream"] -->|telemetry / event / hud_hint| CTRL["HudAppController<br/>状态机 + 本地 L1 预览 + 静默缓存"]
    HK["Win32HotkeyManager<br/>RegisterHotKey + 30ms 轮询兜底"] -->|hotkey_action_signal| CTRL

    CTRL --> MAIN["HudOverlayWindow (主引导浮窗)<br/>方向罗盘 / L1-L3 / 精英战术 / 物资防漏 / TTL 淡出"]
    CTRL --> COL["CollectiblesOverlayWindow (左侧全收集面板)<br/>Alt+H 常亮切换 / 同区动态方位"]
    CTRL --> VOICE["F1 按住说话 / 松开提问 / 再按打断<br/>本地流式识别 → /ws/voice → HUD + PCM 播报"]
    CTRL --> FADE["F2 取消语音并渐隐主提示，F10 即时显隐"]
    CTRL --> ASK["QuickAskPopup (托盘文字提问与玩家纠偏窗)<br/>抢占输入焦点并在提交/Esc 后归还游戏焦点"]
    CTRL --> TRAY["QSystemTrayIcon + HotkeySettingsDialog<br/>热键可视化改绑 + hotkeys.json 持久化 + 主题预览"]
```

---

## 3. 其他 Agent 最常做错的 6 个关键技术点（必须对齐）

### 坑点 1：透明置顶、鼠标穿透、不抢焦点，以及「VLM 截屏自拍死循环」

常见错误：
- 只设 `WindowStaysOnTopHint` + `FramelessWindowHint`，导致鼠标点击或滚轮被浮窗拦截、按热键弹窗后抢走游戏键鼠焦点。
- **更隐蔽的 bug**：VLM 单帧截屏（`PrintWindow` / `BitBlt` / `mss`）把悬浮窗自己也截了进去，导致模型下一轮把上一次提示框当成“游戏画面内容”产生幻觉循环。

本仓库标准解法（见 `core/hud_overlay.py`）：
1. **Qt 窗口标志**：
   ```python
   self.setWindowFlags(
       Qt.WindowType.FramelessWindowHint
       | Qt.WindowType.WindowStaysOnTopHint
       | Qt.WindowType.Tool
       | Qt.WindowType.WindowTransparentForInput
       | Qt.WindowType.WindowDoesNotAcceptFocus
   )
   self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
   self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
   ```
2. **Win32 扩展样式二次加固（`_set_win32_clickthrough`，在 `showEvent` 与每次 `show()` 后调用）**：
   - 追加 `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST`。
   - 调用 **`SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`**（`0x00000011`），让 HUD 从系统截图/录屏采集流中彻底隐身（人眼可见，VLM 截屏不可见）。
3. **交互式弹窗的焦点往返（`QuickAskPopup`）**：
   - 从托盘唤出提问框时必须主动 `show() -> raise_() -> activateWindow() -> setFocus()`，让玩家能正常输入中文。
   - 玩家按 `Enter` 发送或 `Esc`/点取消关闭时，**必须调用 `_restore_game_focus(game_id)`**（通过 `find_game_window_rect` 找到游戏 `hwnd` 并执行 `SetForegroundWindow(win.hwnd)`），立刻把输入焦点交还给游戏。

---

### 坑点 2：多显示器高 DPI 缩放与「窗口模式 / 无边框全屏」自动贴合

常见错误：
- 直接把悬浮窗固定写死在主屏 `(screen_width - 420, 20)`，导致游戏以窗口模式运行、拖动位置、或在 150%/200% DPI 缩放屏上时，HUD 跑到游戏窗口外面或尺寸错乱。

本仓库标准解法（见 `core/screen_capture.py` 的 `find_game_window_rect` 与 `core/hud_overlay.py` 的 `_resolve_game_logical_rect` / `_fit_overlay_to_target`）：
1. 调用 `_ensure_dpi_awareness()`（`PER_MONITOR_AWARE_V2 = -4`），确保 Win32 `GetClientRect` + `ClientToScreen` 返回真实物理客户区坐标（不含标题栏/边框）。
2. 按游戏窗口中心点匹配所在屏幕 `QScreen.devicePixelRatio()`，将物理坐标除以 `dpr` 换算为 Qt 逻辑像素矩形。
3. 根布局使用 `QLayout.SizeConstraint.SetNoConstraint` 并结合 `layout.totalHeightForWidth(hud_w)` 计算动态高度，再按 `ui_theme.json` 的 `overlay.preferred_anchor`（`top_left` / `top_right` / `bottom_left` / `bottom_right`）夹紧到游戏客户区内。
4. 浮窗可见时每 `250ms` 跟随检测一次游戏窗口位置（`_track_timer`），游戏拖动或缩放时自动贴合。

---

### 坑点 3：Windows 全局热键被显卡/录屏软件抢占导致静默失效 (`winerr=1409`)

常见错误：
- 只调用 `RegisterHotKey`，遇到 GeForce Experience / ShadowPlay / Xbox Game Bar / 输入法抢占 `Alt+G` 或 `Alt+H`（返回 `ERROR_HOTKEY_ALREADY_REGISTERED = 1409`）时直接报错退出或悄无声息失效。

本仓库标准解法（见 `core/hotkeys.py` 的 `Win32HotkeyManager`）：
1. 主路径：`RegisterHotKey(..., mods | MOD_NOREPEAT, vk)` + `QAbstractNativeEventFilter` 监听 `windows_generic_MSG` 的 `WM_HOTKEY (0x0312)`。
2. 冲突降级：凡 `RegisterHotKey` 失败的热键，**自动加入 `_fallback_bindings`**，由 `30ms` 定时器调用 `poll_fallback_hotkeys()`（基于 `GetAsyncKeyState` **严格校验全部修饰键** `Alt/Ctrl/Shift/Win` 是否精确匹配，并做**下降/上升沿边沿触发**，长按不连发）。
3. 托盘改绑与单实例锁：提供 `HotkeySettingsDialog`（`QKeySequenceEdit`）写入 `data/runtime/hotkeys.json` 并热重载；进程启动时使用 `QLockFile("data/runtime/hud_overlay.lock")` 防止重复实例抢热键。

---

### 坑点 4：三层渐进交互状态机——「0ms 秒出 L1 + 单次 Bundle + 静默缓存防跳屏」

常见错误：
- 做法 A：按下引导键后显示“正在加载...”，干等 LLM 3~5 秒才出 L1，打断游戏节奏。
- 做法 B：每切一次 L1 → L2 → L3 就重新请求一次 LLM，既慢又贵，且容易前后矛盾。
- 做法 C：先显示本地 L1，等 3 秒后后台 LLM 返回时直接把屏幕上的 L1 标题/正文强行替换掉——**玩家读到一半文字突然跳变（阅读跳屏）**。

本仓库标准解法（见 `HudAppController` 与 `ProgressiveTriggerState`）：

```mermaid
sequenceDiagram
    participant P as 玩家
    participant HUD as HudAppController
    participant KE as 本地知识库 (0ms)
    participant SRV as 统一服务 (/api/v1/guide/progressive)

    P->>HUD: 按 Alt+G (HUD 隐藏态)
    HUD->>KE: _build_instant_local_bundle()
    KE-->>HUD: 确定性本地 L1/L2/L3 预览包 (0ms)
    HUD-->>P: 立即展示 L1 标题+正文+动态方位
    HUD->>SRV: 后台异步 POST /api/v1/guide/progressive (单次生成 L1+L2+L3)
    alt 请求返回时玩家仍在看 L1
        SRV-->>HUD: 返回 LLM Bundle
        HUD->>HUD: 静默缓存 _cached_bundle，不覆写 L1 标题/正文<br/>仅调用 update_followup_and_enemies() 补充后续提示/精英卡
    else 玩家在等待期间连续按 Alt+G 切换层级
        HUD->>HUD: 先用本地预览包切 L2/L3；LLM 返回后直接渲染对应层
    end
    P->>HUD: 再按 Alt+G
    HUD-->>P: 0ms 从 _cached_bundle 瞬时切换 L2 / L3
```

状态重置规则（防止跨场景错用旧缓存）：
- HUD 自动淡出隐藏（`became_hidden`）或玩家手动隐藏时：清空 `_cached_bundle`、`_preview_bundle` 并重置 `ProgressiveTriggerState`（下次唤醒重新从 L1 开始）。
- 收到遥测的 `(game_id, chapter, zone_id, objective_id)` 变化，或 WebSocket 收到 `REGION_CHANGED` / `OBJECTIVE_CHANGED` / `GAME_CONNECTED` 事件时：重置状态机与缓存（`45s` 无操作超时同样重置回 L1）。

---

### 坑点 5：实时遥测驱动的「动态方位罗盘 + 行内 `{{loc:...}}` 模板 + 双浮窗去重」

常见错误：
- 把方向死写进文字（如“往左走 10 米”），玩家一转身提示立刻变反。
- 把“附近收集品”同时塞进右侧主浮窗和左侧收集浮窗，画面重复拥挤。
- 战斗中还显示一大串杂物防漏提示，遮挡精英/Boss 弱点信息。

本仓库标准解法（见 `core/hud_overlay.py` + `core/poi_matcher.py`）：
1. **旋转罗盘控件（`CompassArrowWidget`）**：随着 `WS /ws/stream` 每帧推来的 `telemetry` 帧，调用 `refresh_dynamic_state()` 实时重算目标相对偏转角，矢量化绘制旋转指针。
2. **行内空间占位符 `{{loc:anchor_id}}`**：LLM 或知识节点可在 `body_template` 中嵌入 `{{loc:poi_id}}`，`render_inline_spatial_text()` 随玩家移动/转视角在客户端以 `0ms` 实时重渲染为带颜色的方向/距离标签（如 `↗ 12m ↑高处`；接近时变绿色，已拾取自动变为 `✓ 已拾取`），**无需重新请求 LLM**。
3. **双浮窗联动与防遮挡去重**：
   - 主浮窗（`HudOverlayWindow`，默认右上/右下由主题决定）负责剧情指引、精英/Boss 战术、当前区未拾取物资摘要与防漏。
   - 左侧常亮全收集导航窗（`CollectiblesOverlayWindow`，`Alt+H` 开关，固定锚定 `top_left`）实时列出本区未收集品及方位距离。
   - **联动去重**：当左侧全收集面板可见时，主浮窗自动传入 `hide_collectible_missables=True`，避免重复展示收集品列表。
4. **精英/Boss 战术互斥优先**：当 `enemy_tactics` 非空时，专用高危敌人卡片（`_enemy_label`，含 `[BOSS]`/`[精英]`、弱点、招式、推荐武器与应对）优先显示，同时隐藏普通物资防漏条（`_missables_label`），减少战斗视觉干扰。
5. **TTL 倒计时灯条与 3 秒渐隐**：`L1/L2` 默认 `14s`、`L3` 默认 `22s`，底部绘制动态进度条，最后 `3s`（`_fade_window_ms = 3000.0`）平滑降低窗口透明度并自动隐藏。

---

### 坑点 6：主题系统与能力诚实降级

- 每款游戏通过 `games/<game_id>/ui_theme.json` 声明：
  - `palette`：`background`、`surface`、`border`、`text_primary`、`text_muted`、`accent`、`warning`、`danger`、`safe`
  - `typography`：`font_family`、`mono_font`、`title_letter_spacing`
  - `overlay`：`corner_radius_px`、`border_width_px`、`scanline_opacity`、`preferred_anchor`
- `HudAppController` 监听游戏切换或通过系统托盘「预览游戏主题」菜单实时切换全套控件样式（含主浮窗、全收集浮窗、提问弹窗与托盘图标配色）。
- 当某款游戏暂未接入坐标/收集品遥测（`capabilities.position == false`）时，罗盘、行内 `{{loc:...}}` 与全收集动态导航自动优雅隐藏/回退为静态说明与 VLM 按需截屏，**不展示虚假坐标或报错弹窗**。

---

## 4. 关键契约与接口速查

| 功能 | 服务端接口 / 消息 | 客户端关键类与方法 |
| :--- | :--- | :--- |
| 游戏列表与主题 | `GET /api/v1/games` | `HudAppController._on_games_loaded` / `_apply_game_theme` |
| 实时状态/事件/外推提示 | `WS /ws/stream` (`telemetry` / `event` / `hud_hint`) | `HudAppController._ws_worker` / `refresh_dynamic_state` |
| 三层渐进一次性 Bundle | `POST /api/v1/guide/progressive` | `HudAppController._dispatch_progressive_bundle` / `_on_bundle_finished` |
| 自由提问 / 看图 / 纠偏 | `POST /api/v1/guide/ask` | `QuickAskPopup` / `HudAppController._dispatch_ask` |
| 客户端本地缓存切换上报 | `POST /api/v1/guide/log` | `HudAppController._post_guide_log` |
| 全局热键与降级轮询 | 本地 Win32 API (`RegisterHotKey` / `GetAsyncKeyState`) | `Win32HotkeyManager` / `ProgressiveTriggerState` |

---

## 5. 一键运行示例代码与自检

我们提供了零游戏依赖的完整参考示例 [`examples/hud_overlay_reference.py`](../examples/hud_overlay_reference.py)，会在进程内拉起真实 `core.server`、模拟玩家移动与视角旋转的遥测流，并驱动真实的 `HudAppController`：

```bash
# 1. 启动交互式桌面悬浮窗示例（可真切体验 Alt+G / Alt+H / F1 / F2 / F10 与托盘换肤）
python -m examples.hud_overlay_reference --game re4_remake

# 2. 启动其他游戏主题示例（例如 GTA V / 骑砍 2 / 史莱姆农场 2）
python -m examples.hud_overlay_reference --game gta5

# 3. 无头自动化自检（验证 0ms L1 预览、静默防跳屏、动态方位刷新、双浮窗去重、换肤）
python -m examples.hud_overlay_reference --self-test

# 4. 公共 HUD 自带跨游戏主题离线自检
python -m core.hud_overlay --self-test
```

如果你正在开发新游戏适配或移植悬浮窗，请对照以下验收清单逐项自检：
- [ ] 主浮窗置顶、透明、鼠标穿透，且不抢占游戏键盘/鼠标焦点
- [ ] `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 已启用，VLM 截屏中不包含 HUD 本身
- [ ] 提问/纠偏弹窗打开时可正常打字，提交或 `Esc` 后立即把焦点还给游戏窗口
- [ ] 全局热键在 `winerr=1409` 冲突时能自动降级为边沿轮询触发
- [ ] `Alt+G` 可实现 0ms 本地 L1 秒出、后台单次 Bundle 生成、L1 阅读期间静默缓存不跳屏
- [ ] 玩家移动/转身时罗盘、`{{loc:...}}` 方位标签及左侧收集列表实时刷新
- [ ] 左侧收集浮窗开启时主浮窗自动去重；有精英/Boss 战术时优先展示敌人战术卡
- [ ] 多显示器 DPI 缩放与窗口模式/无边框全屏下浮窗自动贴合游戏客户区内部

## 语音流式协议与首音验收

按住语音热键才打开输入流，松开后在本地完成识别。每轮向回环地址的
`/ws/voice` 发送一次文本请求。原始录音不写文件、不通过网络发送。
后台复用 HTTP 会话，每次语音交互单独建立 WebSocket。再次按键会取消旧轮次。

- JSON `text_delta` 追加到当前轮次的临时正文，`answer` 固化完整回答。二进制帧为
  24 kHz、16 位小端单声道 PCM，可先于完整回答到达。客户端需交错处理两种帧。
- 自动看图允许模型在首轮开头请求一次前台游戏窗口截图。过渡语与捕获并行，截图不保存。
  明确要求查看画面时沿用直接截图策略。关掉自动看图或遥测过期时不会截屏。
- 仅缓存固定提示的合成 PCM。默认目录为 `data/runtime/voice_cache/`，
  可用服务端环境变量 `VOICE_CACHE_DIR` 覆写。两种音色分开缓存，最多 64 条。
- `metrics` 提供本轮服务端指标。失败时可同时包含 `code` 和 `error`，保留已显示的回答。

用同一设备、网络、音色分别测当前目标、一般问答、按需看图，每组至少 20 轮。
在 `data/runtime/hud.log` 过滤 `[voice]`，同次启动内按 `turn` 归组，区分首次和热缓存。
`asr_done_ms`、`text_ready_ms` 和 `first_audio_write_ms` 均从 HUD 检测到松键算起，
分别到识别完成、最终文字就绪和首次输出写入返回。最后一项包含过渡音，不含扬声器硬件延迟。
建议统计中位数、P95 和低于 1200 ms 的比例，另记无音频和主动打断次数。

`ws_connect_ms`、`audio_open_ms`、`llm_ttft_ms`、`tts_ttfb_ms` 是各阶段独立耗时。
`first_sentence_ms` 与 `first_pcm_ms` 从服务端开始处理到首句入队和首包发送前计时。
结合 `fast_path`、`tts_cache_hit` 判断是否跳过模型或命中缓存。
看图时另查 `capture_ms` 与二轮的 `vlm_ttft_ms`。并行阶段有重叠，不能直接相加。

# 实时语音助手实现方案与扩展参考指南 (`Voice Assistant Reference`)

> 本文档是「引路人」**实时语音副驾（Push-to-Talk Voice Co-Pilot）**的完整架构说明与工程参考，面向小组成员用于：
> 1. 快速为各自负责的游戏接入并复用现有语音能力；
> 2. 理解底层音频、WebSocket、流式推理、TTS 播报与上下文协同的全部技术细节与避坑经验；
> 3. 在不破坏核心架构与低延迟基线的前提下，开发后续语音增量功能（主动提醒、免按键唤醒、语音指令、可插拔 ASR/TTS 等）。
>
> 完整源码位于 [`core/voice.py`](../core/voice.py)、[`core/voice_audio.py`](../core/voice_audio.py)、[`core/guide_agent.py`](../core/guide_agent.py) 与 [`core/hud_overlay.py`](../core/hud_overlay.py)，自动化测试位于 [`tests/test_voice.py`](../tests/test_voice.py)。

---

## 1. 整体定位与交互分工（Alt+G 本地 + F1 语音 AI）

在当前的探索架构中，文字 HUD 与语音助手采用**职责解耦 + 上下文联动**设计：

| 入口 | 默认热键 | 核心定位 | AI 介入策略 | 延迟特征 |
| :--- | :--- | :--- | :--- | :--- |
| **文字渐进引导** | `Alt+G` | 稳定的 L1→L2→L3 渐进指引 + 实时防漏/收集/精英面板 + 动态罗盘 | 本地 L1 预览与后台 `/api/v1/guide/progressive` 并行，AI 结果静默缓存，切层时显示 | `0ms` 瞬显 |
| **实时语音参谋** | `F1`（按住说话） | **唯一主 AI 实时副驾**，结合装备、弹药、身处点位、敌人态势与最近一次 `Alt+G` 内容给出动态战术建议 | 除少量纯数值/雷达快路径外，全部走流式 LLM + 按需单帧 VLM 看图 | 首句流式播报（SSE + 边切句边 TTS） |
| **主提示渐隐** | `F2` | 320ms 收起主提示文字，**立即打断语音**，不影响左侧收集面板 | 无 | 即时 |
| **HUD 显隐** | `F10` | 随时显隐主浮窗（隐藏期间迟到的语音回复会缓存，重新显示时回放） | 无 | 即时 |

### 小组成员接入原则

- **优先直接复用，不要重造语音链路**：只要你的游戏已通过 `POST /api/v1/telemetry`（或 `WS /ws/ingest`）推送符合统一 Schema 的遥测，并在 `games/<game_id>/manifest.json` 填好 `window_capture.process_names`，启动 `core.server` + `core.hud_overlay` 后即可直接获得全套语音问答、自动降音、按需看图与 HUD 字幕能力。
- **增量功能尽量在预留扩展点上做**：严禁在 `core/` 下硬编码任何游戏 ID（仓库有 `test_core_zero_hardcoding_guard` 单测强守卫），所有游戏差异通过 `TelemetryFrame.extensions`、`manifest.json` 与 `knowledge/config.json` 注入。

---

## 2. 模块地图与运行依赖

### 2.1 核心文件清单

| 文件路径 | 职责 |
| :--- | :--- |
| [`core/voice.py`](../core/voice.py) | 服务端语音会话入口 `voice_socket` (`/ws/voice`)、请求模型 `VoiceTurn`、设置持久化 `VoiceSettings`、新鲜度校验 `fresh_frame`、流式切句器 `SentenceSplitter`、双槽保序 TTS 管线 `SpeechPipeline`、静态 PCM 磁盘缓存 |
| [`core/voice_audio.py`](../core/voice_audio.py) | 客户端（HUD 进程）离线音频工人 `VoiceAudio`：`sherpa-onnx` 流式中文 ASR、`PyAudio` 16kHz 采集与 24kHz 播放、`pycaw` 游戏进程精准降音 `duck_game`、WebSocket 双向收发与即时打断 |
| [`core/guide_agent.py`](../core/guide_agent.py) | `ask_voice_stream` 流式生成、本地快路径 `_voice_local`、精简高信号扩展提取 `_summarize_voice_extensions`、语音系统提示词与 `[NEED_SCREEN]` 两段式看图升级、上下文感知会话重置 |
| [`core/llm_client.py`](../core/llm_client.py) | OpenAI 兼容流式推理 `chat_stream`（SSE，`thinking=disabled`）与流式语音合成 `synthesize`（`POST /v1/tools/tts`，输出 24kHz mono 16-bit PCM） |
| [`core/hud_overlay.py`](../core/hud_overlay.py) | 按键长按检测（`15ms` 轮询 `hotkey_held`）、语音流式字幕渲染、`Alt+G` 最近提示缓存 `_last_altg_hint` 透传、低血量等主动提醒触发、托盘语音设置菜单 |
| [`core/hotkeys.py`](../core/hotkeys.py) | 全局热键定义（默认 `F1` 语音 / `F2` 渐隐 / `F10` 显隐）、`hotkey_held` 实时按住状态查询、旧版配置别名兼容与 `hotkeys.json` 持久化 |
| [`core/screen_capture.py`](../core/screen_capture.py) | 语音专用隐私截屏模式 `game_only=True`（仅前台游戏窗口、不回退桌面、不落盘保存） |
| [`core/interfaces.py`](../core/interfaces.py) | `GuideRequest` 数据类（包含 `voice: bool` 与 `recent_hud_hint: str | None`） |
| [`core/server.py`](../core/server.py) | 注册 `GET /ws/voice` 路由并绑定 `StateHub` 与 `LlmGuideAgent` |

### 2.2 第三方依赖与本地模型资产

- **Python 依赖**（见 [`requirements.txt`](../requirements.txt)）：
  - `sherpa-onnx>=1.12,<2` + `numpy>=1.24,<3`：纯本地 CPU 流式中文语音识别（不上传录音、零 ASR API 费用）
  - `PyAudio>=0.2.14,<1`：麦克风采集（16kHz）与 PCM 扬声器输出（24kHz）
  - `pycaw>=20240210`（Windows）：基于 `WASAPI / ISimpleAudioVolume` 仅对游戏进程降音
  - `aiohttp>=3.9,<4`、`pydantic>=2.6,<3`：异步 HTTP/WebSocket 与严格参数校验
- **本地 ASR 模型路径**（`data/runtime/voice/`，需存在以下 4 个文件，HUD 启动时在后台线程自动预热加载）：
  - `encoder.int8.onnx`
  - `decoder.onnx`
  - `joiner.int8.onnx`
  - `tokens.txt`
- **运行时配置与缓存**：
  - `data/runtime/voice.json`：`VoiceSettings`（`voice_id`、`duck_percent`、`auto_screen`、`reminders`）
  - `data/runtime/hotkeys.json`：自定义热键持久化
  - `data/runtime/voice_cache/`：静态高频提示语的 24kHz PCM 本地缓存（上限 64 个文件，LRU 清理）

---

## 3. 系统架构与端到端实时流式时序

### 3.1 模块拓扑

```mermaid
flowchart TB
    subgraph HUD["HUD 客户端进程 (core/hud_overlay.py + core/voice_audio.py)"]
        QT["Qt 主线程<br/>HudAppController / HudOverlayWindow"]
        HK["Win32HotkeyManager + 15ms hotkey_held"]
        WORKER["VoiceAudio 单线程 Worker<br/>(ThreadPoolExecutor max_workers=1)"]
        ASR["sherpa-onnx 流式识别<br/>16kHz int16 / 40ms 帧"]
        SPK["PyAudio 24kHz 输出 + pycaw 游戏降音"]
        ASYNC["HUD 后台 asyncio 线程<br/>WS 客户端 + 音频播放队列"]
    end

    subgraph SRV["统一攻略服务进程 (core/server.py + core/voice.py + core/guide_agent.py)"]
        WS["GET /ws/voice (localhost only)<br/>voice_socket + FIRST_COMPLETED 打断"]
        HUB["StateHub<br/>fresh_frame 5s 新鲜度校验"]
        AGENT["LlmGuideAgent.ask_voice_stream<br/>快路径 / 上下文装配 / SSE / 按需 VLM"]
        SPLIT["SentenceSplitter<br/>首句低延迟切分 + 160 字上限"]
        PIPE["SpeechPipeline<br/>Semaphore(2) 双槽保序 TTS 预取"]
        CACHE["voice_cache 磁盘缓存<br/>(静态桥接语/提醒语)"]
    end

    LLM["云端 LLM/VLM (SSE chat_stream)"]
    TTS["云端 TTS (/v1/tools/tts -> 24kHz PCM)"]

    HK -->|"F1 按下 / 松开"| QT
    QT -->|"start / cancel / recent_hud_hint"| ASYNC
    ASYNC <-->|"音频/COM 串行调度"| WORKER
    WORKER --- ASR
    WORKER --- SPK
    ASYNC <-->|"WebSocket TEXT(JSON) + BINARY(PCM)"| WS
    WS --> HUB
    WS --> AGENT
    AGENT -->|"text_delta / NEED_SCREEN"| SPLIT
    AGENT <--> LLM
    SPLIT --> PIPE
    PIPE <--> CACHE
    PIPE <--> TTS
    PIPE -->|"BINARY PCM 1920B 块"| WS
```

### 3.2 单轮语音交互时序（含按需看图与即时打断）

```mermaid
sequenceDiagram
    participant P as 玩家
    participant HUD as HudAppController + VoiceAudio
    participant SRV as /ws/voice (voice.py)
    participant AG as LlmGuideAgent
    participant API as LLM/VLM + TTS

    P->>HUD: 按住 F1（若上一轮在播，立即 cancel + 关旧 WS）
    HUD->>HUD: Worker 开启 16kHz 麦克风 + sherpa-onnx 流式识别
    HUD-->>P: HUD 实时显示识别文字（“正在听…”）
    P->>HUD: 松开 F1（15ms 轮询检测到 release）
    HUD->>HUD: 后台预热 24kHz 扬声器 + pycaw 游戏会话（并行）
    HUD->>SRV: 连接 /ws/voice，发送 VoiceTurn JSON（含 recent_hud_hint）
    SRV->>AG: fresh_frame 校验(<=5s) -> ask_voice_stream()

    alt 命中本地快路径 (_voice_local)
        AG-->>SRV: 直接产出 GuideAnswer（0 LLM 耗时）
    else 走实时 AI 流式推理
        AG->>API: chat_stream (SSE, thinking=disabled)
        opt AI 判断需看图，首 token 输出 [NEED_SCREEN]
            AG-->>SRV: yield NEED_SCREEN
            SRV->>SRV: SpeechPipeline 入队缓存音频 “我看下画面。”
            SRV-->>HUD: BINARY PCM（玩家立刻听到桥接提示，掩盖截屏延迟）
            AG->>AG: capture(game_only=True, save=False) 抓取单帧游戏图
            AG->>API: 附带截图发起第二轮 chat_stream (VLM)
        end
        loop 边生成边切句边合成
            API-->>AG: text_delta
            AG-->>SRV: yield delta
            SRV-->>HUD: JSON {"text_delta": delta}（HUD 实时打字机字幕）
            SRV->>SRV: SentenceSplitter 切句 -> SpeechPipeline(2槽并行 TTS)
            API-->>SRV: 24kHz PCM 流
            SRV-->>HUD: BINARY PCM（1920B / 40ms 块）
            HUD->>HUD: 首包到达时 pycaw 降低游戏音量 + 播放 PCM
        end
    end

    AG-->>SRV: yield 最终 GuideAnswer
    SRV-->>HUD: JSON {"answer": ...} & {"metrics": ...}
    HUD->>HUD: 播完后恢复游戏音量并释放音频流
```

---

## 4. 核心技术细节与工程避坑清单

### 4.1 客户端音频线程安全与 Windows COM 隔离（`core/voice_audio.py`）

**常见坑点**：
- 在 PyQt 主线程调用 `PyAudio` 或 `sherpa-onnx` 会卡死 HUD 渲染；
- 多线程并发调用 `pycaw`（Windows COM）或在前一轮录音未释放麦克风时开启下一轮录音，会引发随机崩溃或设备占用错误；
- 强制恢复游戏音量可能会把玩家在播报期间手动调低的音量又拉回去。

**本仓库标准实现**：
1. **单工人串行执行器 + 异步回合锁**：`VoiceAudio` 内部持有 `ThreadPoolExecutor(max_workers=1)` 与 `asyncio.Lock`（`turn_lock`）。所有录音、ONNX 推理、音频流开关、以及 `comtypes.CoInitialize/CoUninitialize` 全部跑在同一个 worker 线程上；下一轮开始前通过 `turn_lock` 确保上一轮的 `ExitStack.close()`（含 COM 反初始化和流关闭）彻底完成。
2. **音频参数契约**：
   - 录音输入：`paInt16`、单声道、`16000 Hz`、`frames_per_buffer=640`（`40 ms` / 块），单次上限 `30 s`，识别到取消词（`停止 / 别说了 / 取消 / 停 / 算了`）直接取消不发请求。
   - 播报输出：`paInt16`、单声道、`24000 Hz`、`frames_per_buffer=480`（`20 ms` / 块），网络侧按 `1920 bytes`（`40 ms`）切片入播放队列，接收端对奇数残余字节用 `tail` 缓冲区对齐，防止 16-bit 采样错位爆音。
3. **无感游戏降音（`duck_game`）**：
   - 仅遍历匹配当前游戏 `manifest.json -> window_capture.process_names` 的音频会话，不影响音乐、语音通话或系统声音。
   - 降音时记录 `(before, after)`，恢复时校验 `abs(volume.GetMasterVolume() - after) < 0.001`——如果玩家在播报期间自己动过音量滑块，则尊重玩家设置不覆盖。
4. **并行预热降低首音延迟**：在发起 WebSocket 连接和等待 LLM 首 token 的同时，`prepare()` 已在音频 worker 线程里提前枚举游戏音频会话并打开 24kHz 输出流，首包 PCM 到达后直接写入播放。

---

### 4.2 WebSocket `/ws/voice` 协议与即时打断（`core/voice.py`）

**安全边界**：
- `voice_socket` 明确拒绝任何携带 `Origin` 请求头的连接（防网页跨站劫持），且仅接受 `127.0.0.1` / `::1` 来源，单条文本消息上限 `4096 bytes`。

**客户端首包请求格式（`VoiceTurn`，`extra="forbid"`）**：
```json
{
  "game_id": "re4_remake",
  "question": "我现在该干嘛",
  "voice_id": "stella",
  "auto_screen": true,
  "reminder": false,
  "recent_hud_hint": "[L2 · 村庄广场围攻] 进屋后先应对围攻..."
}
```

**服务端下行帧格式**：
- **TEXT (JSON)**：
  - `{"text_delta": "你已经在二楼拿着霰弹枪了，"}`：LLM 增量字幕，HUD 实时追加显示。
  - `{"answer": { ...GuideAnswer... }}`：最终规范化回答（不含内部 `capture_info`/`fallback_reason`）。
  - `{"metrics": { ... }}`：本轮耗时指标；若 TTS 失败会附加 `"code": "tts_failed", "error": "语音合成不可用，已保留文字提示"`（文字照常保留）。
  - `{"code": "turn_failed", "error": "..."}`：致命异常兜底。
- **BINARY**：原始 `24kHz / mono / signed 16-bit LE PCM` 字节流（无 WAV 头，可直接送 `PyAudio.write`）。

**即时打断（Barge-in）机制**：
- 同一大区内切换子区域、交战或目标变化只重置文字指引。切换游戏、章节或大区时自动停止语音。
- 玩家再次按 `F1` 或按 `F2` 时，客户端立刻置位 `interrupted` 事件、停止往扬声器写入、关闭当前 WebSocket 连接。
- 服务端 `voice_socket` 用 `asyncio.wait((reply, disconnect), return_when=FIRST_COMPLETED)` 监听断连；一旦客户端关闭 WS，服务端**立即 cancel LLM 流与所有在飞的 TTS 合成任务**，避免浪费 Token 和 TTS 费用。

---

### 4.3 流式切句与双槽保序 TTS 预取（`SentenceSplitter` + `SpeechPipeline`）

**为什么不能等 LLM 全文生成完再合成 TTS？**
- 等待全文会让首音延迟增加 `1.5s ~ 3s`。边生成边切句、边合成边播放可把首音延迟压到接近“首句生成 + TTS TTFB”。

**关键设计参数**：
1. **`SentenceSplitter`（[`core/voice.py`](../core/voice.py#L84-L122)）**：
   - 自动剥离可能误输出的 `{{loc:...}}` 占位符，绝不把占位符读出声。
   - **首句激进切分**：首句累计 `>= 8` 字遇到标点（`，。！？；、\n`）或达到 `18` 字立即吐出，抢出最快首音；后续句子等完整句末标点（`。！？；\n`）或达到 `28` 字遇逗号再切，兼顾语调自然。
   - **160 字硬上限**：防止模型啰嗦导致长时间占用语音通道。
2. **`SpeechPipeline`（[`core/voice.py`](../core/voice.py#L148-L222)）**：
   - 独立句子队列把模型读取与音频写入分开。正常播报不受整轮 30 秒上限限制，单次 WebSocket 收发空闲限制为 45 秒。
   - `slots = asyncio.Semaphore(2)` + `order = asyncio.Queue(maxsize=2)`：**最多同时预取 2 句 TTS**，既掩盖句间网络往返，又通过有序队列严格保证第 1 句播完才发第 2 句的 PCM。
   - **Fail-Fast 降级**：若某句 TTS 异常（网络抖动/配额不足），立即置位 `failed = True` 跳过后续合成，但文字继续完整流向 HUD，用户不会丢信息。
   - **静态语料原子缓存**：`BRIDGE`（`"我看下画面。"`）、`REMINDER`（`"注意，生命值偏低。"`）与兜底错误句按 `sha256(text)` 缓存至 `data/runtime/voice_cache/{voice}-{hash}.pcm`（临时文件 + `replace` 原子写入，上限 64 条），命中时 `tts_ttfb_ms ≈ 0ms`。

---

### 4.4 高信号战术上下文装配与 Alt+G 联动（`core/guide_agent.py`）

> 实战教训：如果把 `frame.extensions` 整块丢弃，语音 AI 将完全不知道玩家**已持有哪把武器、剩余多少弹药、背包里有什么药和手雷**，于是会照读静态卡片建议已经拿着霰弹枪在二楼的玩家“上楼拿霰弹枪”。

**当前上下文装配流水线**：
1. **5 秒遥测新鲜度门控（`fresh_frame`）**：
   - 计算 `frame.meta.source_age_sec + hub_last_seen_age_sec <= 5` 且无 `meta.error`；若遥测过期或断流，则直接传 `frame=None` 并强制 `screen_mode="never"`，绝不用陈旧坐标误导玩家。
2. **通用高信号扩展摘要（`_summarize_voice_extensions`）**：
   - 从 `frame.extensions` 提取精简、跨游戏通用的战术字段：
     - `current_weapon`（名称、当前装弹/上限、备弹、弹药名）
     - `equipped_weapons`（装备槽武器名，最多 6 个）
     - `weapons`（已拥有武器与弹药概况，最多 10 个）
     - `inventory`（背包物品与数量/损坏标记，自动跳过已在 `weapons` 里的重复项，最多 12 个）
     - `low_supply_kinds`（如缺弹/缺药标记）
     - `active_player_states`（仅提取 `player_state` 中值为 `True` 的活跃战术状态如 `is_battle/is_crouch/in_safe_room`）
     - 其余任意游戏自定义的简洁标量/带 `name` 字典字段自动透传，同时**自动过滤** `*_path / *_dir / *_file / *_error / debug_* / raw_*` 等诊断噪声以及 `quest_progress / files_summary / collectibles` 等大体积原始表。
3. **关键未拾取物资对比（`highlight_kinds`）**：
   - 语音路径合并 `progression_item_kinds | priority_supply_kinds`（例如 `key_item`、`puzzle`、`weapon`），同时送入 `nearby_interactables` 与 `poi_match.nearby_live_interactables`。
   - AI 据此可以清晰对比“**已拥有 (`weapons`)** vs **地上未捡 (`nearby_interactables`)**”以及“**当前已触发身处的点位 (`triggered_pois`)**”。
4. **Alt+G → 语音上下文共享（`recent_hud_hint`）**：
   - HUD 每次通过 `Alt+G` 渲染 L1/L2/L3 时将当前标题/正文记录在 `_last_altg_hint`（仅在切换章节/区域/目标时清空，淡出或关闭 HUD 不清空）。
   - 玩家按 `F1` 提问时自动将 `[L2 · 标题] 正文`（截断至 300 字）随 `VoiceTurn.recent_hud_hint` 发给服务端，注入 Prompt 的 `[RECENT HUD GUIDE SHOWN TO PLAYER (Alt+G)]` 区块。
5. **语音系统提示词与会话作用域**：
   - **状态核对规则**：明确要求 AI 先核对 `current_weapon/weapons`、`inventory`、`triggered_pois`、`nearby_interactables`，已拿到的武器和已到达的点位必须跳过，直接说下一步战术动作。
   - **挡位与篇幅**：默认 `hint_level="approach"`（直接给结合现状的下一步战术/思路；说“具体步骤/一步一步”切 `walkthrough`，说“只给方向/别剧透”切 `direction`）；战斗中（`in_combat=true`）控制在 **1-2 句 / 35-45 字**（动作 + 退路），非战斗 **2-3 句 / 60-80 字**。
   - **临时防污染会话**：语音使用独立 `session_id = f"voice:{game_id}"`，最多保留最近几轮对话；一旦 `(chapter, zone_id, objective_id)` 任一变化，立即 `reset_session`，并清空临时玩家纠偏（语音纠偏不落盘污染 `corrections.jsonl`）。

---

### 4.5 本地快路径与隐私按需看图

**本地快路径边界（`_voice_local`，0ms 零 LLM）**：
- **保留本地秒答**（均严格校验 `frame.capabilities.*`，缺失能力自动回落 AI）：
  - 明确查询任务名：`我现在的目标是什么 / 当前任务`
  - 所在位置：`我在哪 / 这是哪 / 当前区域`
  - 生命值：`我还剩多少血 / 当前状态`
  - 货币：`还有多少钱 / 当前货币`
  - 附近收集品：`附近有什么收集品 / 漏了什么`
- **放开走语音 AI**：
  - 所有开放式战术与行动提问（如`我现在该干嘛`、`下一步去哪`、`现在怎么打`）均直接走语音 AI，结合装备、POI 与知识库实时回答。

**按需隐私看图（`auto_defer` + `game_only=True`）**：
- 玩家说出视觉关键词（`画面 / 眼前 / 看看 / 这是什么 / 符号 / 图案 / 密码` 等）时直接预截屏走单轮 VLM。
- 其余情况走纯遥测首轮流式推理；若模型判断缺少室内楼层/门锁/地形遮挡信息且必须看图，开头输出 `[NEED_SCREEN]` 并立即结束，服务端立刻播放缓存的 `"我看下画面。"`，后台调用 `ScreenCaptureService.capture(..., save=False, game_only=True)`：
  - **仅抓取当前处于前台的游戏进程窗口**（切出游戏时拒绝截屏，防止误拍聊天窗或隐私桌面）；
  - **绝不回退全屏桌面截屏**，且 **绝不落盘保存图片**；
  - HUD 窗口本身通过 `WDA_EXCLUDEFROMCAPTURE` 隐身，避免 VLM 看到自己的提示框产生幻觉循环。

---

### 4.6 全链路延迟埋点与排查

服务端控制台（`[voice]`）与 HUD 日志（`data/runtime/hud.log`）会自动记录每轮关键耗时：

| 指标 | 含义 | 优化排查方向 |
| :--- | :--- | :--- |
| `asr_done_ms` | 松开语音键 → 本地 ASR 输出最终文本 | 正常应 `< 150ms`；偏高检查 CPU 负载或模型是否首次冷加载 |
| `ws_connect_ms` | 本地连接 `/ws/voice` 耗时 | 正常 `< 20ms` |
| `audio_open_ms` | 打开 24kHz 输出设备耗时（已与 LLM 并行预热） | 若持续 `> 500ms` 检查系统默认音频设备驱动 |
| `llm_ttft_ms` / `vlm_ttft_ms` | 请求模型 → 收到首 token 耗时 | 确认 `thinking={"type": "disabled"}` 生效、上下文体积未膨胀 |
| `capture_ms` | 单帧游戏窗口截屏耗时 | 仅触发看图时出现 |
| `first_sentence_ms` | 服务端收到请求 → 切出第一句送入 TTS | 受 `llm_ttft_ms` 与首句切分阈值影响 |
| `tts_ttfb_ms` | 请求 TTS → 收到首包 PCM | 静态语料命中缓存时应为 `0ms`（`tts_cache_hit=True`） |
| `first_pcm_ms` | 服务端收到请求 → 发出首包 PCM 到 WS | 衡量服务端总首音延迟 |
| `first_audio_write_ms` | 松开语音键 → 首包 PCM 写入扬声器 | **玩家感知的真实端到端首音延迟** |
| `text_ready_ms` | 松开语音键 → 收到完整 `GuideAnswer` | 衡量整轮生成结束耗时 |

---

## 5. 新游戏接入语音的最小检查清单

为一款新游戏接入语音助手时，**不需要修改 `core/voice*.py`**，只需确认以下 3 处配置到位：

1. **`games/<game_id>/manifest.json`**：
   - [ ] 配置 `window_capture.process_names`（如 `["GTA5.exe"]`、`["Bannerlord.exe"]`），用于：
     1) `pycaw` 精准只对游戏进程降音；
     2) 语音 `game_only=True` 前台游戏窗口安全截屏。
2. **游戏适配器（`games/<game_id>/adapter.py`）推送的 `TelemetryFrame`**：
   - [ ] 正确填写 `capabilities` 各布尔位（如没有血量或货币就填 `False`，避免 `_voice_local` 读出无效值）。
   - [ ] 填写 `region`（`chapter`、`zone_id`、`zone_name`、`floor`）、`session.in_combat`、`vitals.health_ratio`、`objective.current_id/current_text`。
   - [ ] 将游戏特有装备/背包/状态放进 `extensions`：
     - 推荐沿用标准命名：`current_weapon`、`weapons`、`equipped_weapons`、`inventory`、`low_supply_kinds`、`player_state`（可自动获得结构化精简提取）；
     - 游戏专属核心指标（如通缉等级 `wanted_level`、载具 `vehicle`、部队士气 `morale`、背包槽 `vacpack`）直接作为简洁标量或含 `name` 的 dict 放进 `extensions`，会自动透传给语音 AI；
     - 诊断路径/错误字段请统一以 `_path` / `_error` / `debug_` 命名，语音管道会自动过滤不占 Token。
3. **知识包配置（`games/<game_id>/knowledge/config.json`）**：
   - [ ] 填写 `zone_names`（让“我在哪”和上下文能说出中文地名而非数字 ID）。
   - [ ] 填写 `currency_names`（让“还有多少钱”念出本地化货币名）。
   - [ ] 填写 `progression_item_kinds` 与 `priority_supply_kinds`（让未拾取的关键道具/武器进入语音上下文）。

---

## 6. 后续语音增量功能的拓展蓝图（保留扩展性指南）

为了方便小组成员在统一基线上继续做语音增量开发（而不会把代码改乱或互相冲突），下面列出 **6 个主要扩展方向与推荐落点**：

### 方向 A：更多主动语音提醒（Proactive Event Coaching）
- **现有机制**：[`core/hud_overlay.py`](../core/hud_overlay.py#L2282-L2288) 监听 `/ws/stream` 的 `event`（当前仅接入 `LOW_HEALTH`，带 `60s` 冷却 + `VoiceSettings.reminders` 开关），通过 `VoiceTurn(reminder=True)` 触发，[`core/voice.py`](../core/voice.py#L225-L261) 二次校验非过场/非菜单后直接播放缓存静态音频（0 LLM 耗时）。
- **扩展方式**：
  1. 在 `core/state_hub.py` 的事件检测层增加通用事件（如 `ELITE_SPOTTED`、`LOW_AMMO`、`COLLECTIBLE_NEARBY`、`OBJECTIVE_STALLED`）；
  2. 将 `VoiceTurn.reminder` 扩展为可选 `reminder_type: str | None`（兼容原有 `bool`），在 `core/voice.py` 维护 `REMINDER_PHRASES` 映射表并纳入 `STATIC` 缓存集合；
  3. 坚持**防打扰门控**：过场动画/暂停/菜单/语音活跃/冷却期内一律静默丢弃，优先用 0ms 静态短句，不随意在后台频繁调 LLM。

### 方向 B：免按键触发（VAD 自动停顿 / 唤醒词 / 连续对话）
- **现有机制**：[`core/voice_audio.py`](../core/voice_audio.py#L69-L86) 的 `record(release, partial, owner)` 只依赖一个 `threading.Event`（`release`）来决定何时结束录音，识别主循环 `transcribe(blocks(), partial)` 完全与按键解耦。
- **扩展方式**：
  1. 在 `VoiceSettings` 增加 `trigger_mode: Literal["ptt", "vad", "wake_word"] = "ptt"`；
  2. 新增基于 `sherpa-onnx` VAD 或能量门限的录音迭代器（在说话结束后静音持续 `600~800ms` 自动 `break`，保留 `release` 作为手动打断信号）；
  3. **保留 `turn_lock` 与单工人串行模型**，防止免按键触发时自己播报的声音被麦克风重新录进去（做免按键时务必加播报期间静音/回声抑制门控，或在播放完成前暂停唤醒监听）。

### 方向 C：语音控制动作 / 工具调用（Voice Commands）
- **场景示例**：“帮我打开收集面板”、“看第三层攻略”、“关掉悬浮窗”、“帮我标记这个宝箱不用提醒了”。
- **扩展方式**：
  1. 确定性高频 UI 指令可在 `core/voice_audio.py` 识别完成后（类似现有的 `{"停止", "别说了", "取消"}` 列表）或服务端 `/ws/voice` 返回专用控制帧 `{"action": {"type": "toggle_collectibles"}}`；
  2. `HudAppController._on_turn_event` 新增 `kind == "action"` 分支，直接分发给现有 `_handle_hotkey_action(...)`，无需额外接口。

### 方向 D：可插拔 ASR / TTS 引擎（本地化或切换服务商）
- **现有抽象边界**：
  - **ASR**：只要遵循 `transcribe(blocks_16k_int16, on_partial) -> str` 契约，即可在 `core/voice_audio.py` 无缝替换 `sherpa-onnx` 模型（例如更换更高精度模型、英文/多语种模型、或接入 Whisper/FunASR）；
  - **TTS**：`SpeechPipeline` 仅依赖 `client.synthesize(text, voice_id)` 返回一个 `AsyncIterator[bytes]`（`24kHz / mono / signed 16-bit LE PCM`）。后续要接本地离线 TTS（如 Kokoro、CosyVoice、VITS）或第三方云端 TTS（火山、Azure、OpenAI），只需实现同一个 `synthesize` 接口即可直接享受现有的切句、双槽预取、磁盘缓存与打断逻辑。

### 方向 E：游戏专属本地快路径与语境扩展
- **推荐做法**：不要在 `core/guide_agent.py` 里写 `if game_id == "xxx":`。
- **扩展方式**：
  - 在 `knowledge/config.json` 中支持声明式字段映射（例如扩展 `quick_stats_fields` 或 `status_labels`），由 `_voice_local` 或 `_summarize_voice_extensions` 通用读取；
  - 对于复杂推理问题（如策略游戏战局评估、开放世界载具/任务规划），优先把关键结构化状态写入 `TelemetryFrame.extensions`，交给语音 AI 统一推理。

### 方向 F：个性化语音设置（音色 / 语速 / 风格预设）
- **现有落点**：`VoiceSettings`（[`core/voice.py`](../core/voice.py#L28-L43)）与托盘子菜单（[`core/hud_overlay.py`](../core/hud_overlay.py#L1582-L1598)）。
- 可平滑扩展 `speech_rate`、`persona`（如“简洁战术风 / 剧情陪伴风”）、`combat_verbosity` 等字段；注意新字段都必须提供默认值以兼容旧版 `data/runtime/voice.json`。

---

## 7. 开发协作红线与回归验证

任何对语音模块的增量改动，合入前必须满足以下 5 条约束：

1. **零硬编码守卫**：`core/` 目录下禁止出现任何具体游戏 ID（运行 `tests/test_guide_agent_and_vlm.py` 的 `test_core_zero_hardcoding_guard` 校验）。
2. **线程与 COM 安全**：`PyAudio`、`sherpa-onnx`、`pycaw` / `comtypes` 严禁在 Qt 主线程直接调用，必须通过 `VoiceAudio.worker` 串行化并通过 Qt Signal 回传 UI。
3. **隐私与防剧透底线**：
   - 录音仅本地识别，不落盘、不上传原始音频；
   - 语音截屏必须保持 `game_only=True, save=False`（仅前台游戏窗、不回退桌面、不存图）；
   - 知识检索严格遵守 `chapter <= current_chapter` 防剧透门禁。
4. **可打断与优雅降级**：
   - 任何时候再按语音键必须能在 `< 100ms` 内中止当前播报与服务端推理；
   - TTS 失败、麦克风异常或模型缺失时，必须优雅退化为文字提示，不得导致 HUD 或服务端崩溃。
5. **回归测试必跑**：
   ```powershell
   python -m unittest tests/test_voice.py tests/test_hud_and_hotkeys.py -v
   ```
   全量校验：
   ```powershell
   python -m unittest discover -s tests -v
   ```

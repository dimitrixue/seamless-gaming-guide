# 引路人语音接入与使用

## 玩家操作

按住 F1 说话，松开发送。再次按住 F1 会打断上一轮回答并开始新问题。说“停止”“别说了”“取消”会结束本次提问。录音最多持续 30 秒，识别全程在本机，不保存或上传原始音频。

F2 用 320 毫秒收起主提示文字，播报继续。F10 显示或隐藏浮窗，隐藏期间收到的语音回答会缓存。分层攻略使用当前保存的快捷键，本机配置为 Alt+Q。攻略内容会作为下一轮语音提问的参考。切区、切档或断流后清除旧上下文并停止旧播报。

可以问“我在哪”“还有多少钱”“附近有什么藏宝球”，或说“喷气背包怎么做”。默认给思路，说“只给方向，别剧透”可减少提示，说“具体步骤”可展开。已核验本地内容和数值查询可以离线回答，未覆盖问题需要配置 AI 服务。

## 首次安装

在仓库根目录显式安装依赖和官方中文流式识别模型。启动助手不会自动安装软件。

~~~powershell
.venv/Scripts/python.exe -m pip install -r requirements.txt
.venv/Scripts/python.exe -m games.slime_rancher2.tools.setup_voice
.venv/Scripts/python.exe -m games.slime_rancher2.tools.launch_live_guide
~~~

下载环境需要代理时，可在 setup_voice 命令加 --proxy http://127.0.0.1:7897。使用 k2-fsa 发布的 sherpa-onnx 中文 14M 模型，下载包约 74 MB。模型文件与来源校验值位于 data/runtime/voice，属于本机资产，不提交 Git。

默认通过 Windows 已安装的中文语音进行本地播报。无需云端 TTS 密钥。若本机没有可用音色，仍保留文字。托盘语音设置支持按需看图开关、低生命值提醒和播报时降低游戏音量的百分比。`duck_percent=30` 会保留原音量的 70%，0 表示不降低。提醒默认关闭，只有游戏提供有效生命值数据时才可用。

热键字段为 `voice_assistant`（默认 F1）和 `fade_hint`（默认 F2）。旧配置 `voice_ptt` 自动兼容，同时存在时新字段优先。五条声波在收音时显示本机麦克风峰值，等待回答和播报时使用不同的动画。

## AI 与云端播报

开放式问答使用根目录 .env 中的 DEEPSEEK_API_KEY、DEEPSEEK_BASE_URL 和 DEEPSEEK_MODEL。需要看图时，所选服务必须支持图像输入。语音模式调用 OpenAI 兼容的 SSE chat/completions 接口，thinking 设为 disabled。

如果使用指南中约定的云端 TTS，可配置 VOICE_TTS_BASE_URL 为服务根地址，VOICE_TTS_API_KEY 为该服务密钥。接口需支持 POST /v1/tools/tts，接收 text、voice、format=pcm、sample_rate=24000，返回 24kHz、单声道、16bit 小端 PCM。未配置时自动采用 Windows 本地播报。音色 ID 可在 data/runtime/voice.json 的 voice_id 中指定，default 表示本机优先中文音色。不同服务的 TTS 接口并不通用。

识别后的问题、实时数据摘要和当前提示会发往配置的 AI 服务。语音空间提示只保留目标名称、相对方位、距离和上下层信息。联网搜索按游戏与关键词缓存 5 分钟，每次按当前提示层级重新过滤。自动看图仅在模型请求且用户设置允许时执行，必须是 manifest 指定进程的前台窗口。只读取该游戏窗口，拒绝回退桌面，不落盘保存截图。切出游戏时请使用文字描述。

## 模块与协议

- core/voice_audio.py 在单工人线程处理本地识别、麦克风、扬声器和 COM 音量操作。录音为 16kHz 单声道，播放为 24kHz 单声道，自动对齐 PCM 残余字节。
- core/voice_context.py 负责能力门控、本地快路径、有限上下文与语音会话。数据过期时不给坐标指引，知识卡遵循已有进度门控，不推断未读到的状态。
- core/voice.py 提供只接受本机连接的 /ws/voice，拒绝 Origin 头。首包为 VoiceTurn，包含 game_id、question、voice_id、auto_screen、reminder 和 recent_hud_hint。下行为增量文字、最终回答、耗时信息和 PCM 字节。
- SentenceSplitter 逐句处理，首句尽早播报，最多 160 字。SpeechPipeline 最多同时合成两句，按原顺序播放。连接断开后取消推理与合成。
- core/voice_tts.py 在独立 COM 线程把 Windows 语音渲染为内存 PCM。客户端音量只调节 manifest 中的游戏进程，用户中途自行改音量后不会强制恢复。
- 所有语音设置、模型和缓存位于 data/runtime。核心层没有游戏 ID 分支。新游戏仅需适配标准遥测、进程名称与知识包中的中文地名和 currency_names。

## 验证与边界

~~~powershell
.venv/Scripts/python.exe -m unittest tests.test_voice tests.test_hud_and_hotkeys -v
.venv/Scripts/python.exe -m unittest discover -s tests -v
.venv/Scripts/python.exe -m games.slime_rancher2.tools.launch_live_guide --check
~~~

自动测试覆盖旧热键配置、语音字幕、保序播报、断开取消、PCM 对齐、失败降级、截图拒绝、断流门控和上下文清理。本机使用程序生成的语音验证了本地合成和识别，没有采集用户麦克风。

云端 AI/VLM/TTS 的实际连通性需要有效服务配置。独占全屏、麦克风权限、游戏自身占用 F1、音频驱动及真实玩家发音仍需进入游戏验收。日志不输出录音或完整玩家提问，耗时字段可用于定位连接与音频延迟。

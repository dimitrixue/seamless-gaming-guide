---
name: setup-yinluren
description: 引导 AI Agent 帮助新玩家完成「引路人（YinLuRen）」本体首次初始化配置，包括便携 EXE 版与源码版环境检测、.env 大模型与 TTS 语音配置、离线中文 ASR 模型核验、启动自检与游戏引导衔接。
---

# 引路人本体首次安装与初始化 Skill

## 适用场景
用户刚下载「引路人」压缩包（`dist\引路人\引路人.exe`）或克隆本仓库源码，希望由 Agent 一步步完成初始化配置并确认可正常运行。

## 安全红线
- 读写 `.env` 时**严禁**在终端输出或聊天回复中打印任何明文密钥（仅检查变量是否已填及长度）。
- 覆盖任何已有 `.env` 或配置文件前，先确认保留用户原有设置。

## 执行流程

### 第 1 步：识别运行形态并探测目录
检查用户当前目录是否存在以下任一形态：
1. **便携桌面版（推荐普通玩家）**：存在 `引路人.exe` 与 `_internal/`，工作根目录 `ROOT` 即 `引路人.exe` 所在目录。
2. **源码开发版**：存在 `core/desktop_app.py`、`requirements.txt` 与 `games/`。
   - 检查 `.venv\Scripts\python.exe` 是否存在；若无则先确认后执行：
     ```powershell
     python -m venv .venv
     .\.venv\Scripts\python.exe -m pip install -r requirements.txt
     ```

### 第 2 步：配置 `.env`（可选，无 Key 也可本地 0ms 运行）
1. 检查 `ROOT/.env` 是否存在；若不存在，可从 `.env.example` 生成模板。
2. 询问用户是否配置 AI 大模型（用于开放式语音问答与随行百科详答）：
   - **DeepSeek（默认推荐，同时自带 ~0.9s 高速流式语音）**：`DEEPSEEK_BASE_URL=https://api.deepseek.com`，`DEEPSEEK_MODEL=deepseek-flash`（或 `deepseek-chat`），用户自行填写 `DEEPSEEK_API_KEY`。
   - **其他 OpenAI 兼容服务 / 本机 Ollama**：引导在桌面端「设置中心 → AI 模型配置」一键点选预设填入，配置会自动原子写入 `.env` 并热生效。
3. （可选）如需 4 性格专属高拟人付费语音，引导用户在「设置中心 → 语音合成（TTS）自由接入」选择：
   - **豆包 Seed-TTS 2.0**：填 `DOUBAO_TTS_APP_ID` + `DOUBAO_TTS_ACCESS_TOKEN`（或新版单 Key `DOUBAO_TTS_API_KEY`）。
   - **OpenAI 兼容 / 本地自建 TTS**：填 `TTS_OPENAI_ENDPOINT`、`TTS_OPENAI_MODEL` 与可选 Key，并可自定义 4 性格音色 ID。
   - 若不配付费 TTS：有 DeepSeek Key 时默认自动走 DeepSeek 高速语音；无任何 Key 时自动走免费 Edge 四音色保底（不会退回机械音）。

### 第 3 步：检查离线中文语音识别（ASR）模型
检查 `ROOT/data/runtime/voice/` 下是否齐备 4 个离线模型文件：
- `encoder.int8.onnx`
- `decoder.onnx`
- `joiner.int8.onnx`
- `tokens.txt`

若缺失，提醒用户按 [docs/VOICE_ASSISTANT_GUIDE.md](../../docs/VOICE_ASSISTANT_GUIDE.md) 下载 sherpa-onnx 中文离线模型放入上述目录（不影响文字指引与随行百科）。

### 第 4 步：启动自检与验收
- **便携版**：运行 `.\引路人.exe --smoke-test`，确认退出码为 `0`；随后双击启动 `引路人.exe`，在桌面端「设置中心 → 运行详情与自检」点击「运行自检」。
- **源码版**：运行 `.\.venv\Scripts\python.exe -m core.desktop_app --smoke-test`，确认退出码 `0`。
- 向用户确认当前 5 个默认游戏内热键：`Alt+G` 逐层指引、`Alt+H` 收集罗盘、`F1` 按住说话、`F2` 彻底收起、`F3` 开关常显。

### 第 5 步：衔接具体游戏配置
询问用户打算先玩哪款游戏，并加载对应的游戏配置 Skill：
- 生化危机 4 重制版 → `skills/setup-re4-remake/SKILL.md`
- GTA V 故事模式 → `skills/setup-gta5/SKILL.md`
- 骑马与砍杀 2：霸主 → `skills/setup-bannerlord2/SKILL.md`
- 史莱姆农场 2 → `skills/setup-slime-rancher2/SKILL.md`

# 引路人（YinLuRen）Agent Skills 目录

本目录采用通用 `SKILL.md` 规范，兼容 **Antigravity、Codex、Claude Code、Cursor、OpenClaw** 等任意支持 Skill / 指令加载的 AI Agent。

## 1. 玩家首次安装与游戏初始化（给玩家自己的 Agent 用）

| Skill | 适用场景 | 路径 |
| :--- | :--- | :--- |
| **`setup-yinluren`** | 首次安装/初始化「引路人」本体（环境、`.env`、离线中文 ASR 模型、语音 TTS、启动自检） | [setup-yinluren/SKILL.md](setup-yinluren/SKILL.md) |
| **`setup-re4-remake`** | 生化危机 4 重制版：REFramework + `re4_telemetry.lua` 部署与实机联调 | [setup-re4-remake/SKILL.md](setup-re4-remake/SKILL.md) |
| **`setup-gta5`** | GTA V 故事模式：ScriptHookVDotNet3 + 只读遥测 DLL 编译部署（严禁 Online） | [setup-gta5/SKILL.md](setup-gta5/SKILL.md) |
| **`setup-bannerlord2`** | 骑马与砍杀 2：C# SubModule 免 VS 自动构建、部署与验活 | [setup-bannerlord2/SKILL.md](setup-bannerlord2/SKILL.md) |
| **`setup-slime-rancher2`** | 史莱姆农场 2：MelonLoader 遥测模式 / 纯画面零 Mod 模式双路径配置 | [setup-slime-rancher2/SKILL.md](setup-slime-rancher2/SKILL.md) |

## 2. 社区作者插件开发、打包与发布（给创作者的 Agent 用）

| Skill / 模板 | 适用场景 | 路径 |
| :--- | :--- | :--- |
| **`create-game-plugin`** | 通用主 Skill：立项分级（Tier-1 `.ylr.zip` / Tier-2 开源 PR）→ 脚手架 → 防剧透审核 → `tools/validate_plugin.py` 校验打包发布 | [create-game-plugin/SKILL.md](create-game-plugin/SKILL.md) |
| 线性章节 / 动作解谜模板 | RE4、黑神话、最后生还者等按章推进游戏 | [genre-linear-chapter.md](create-game-plugin/references/genre-linear-chapter.md) |
| 开放世界 / 多线沙盒模板 | GTA V、赛博朋克 2077、艾尔登法环等大地图游戏 | [genre-open-world.md](create-game-plugin/references/genre-open-world.md) |
| 战略经营 / 模拟数值模板 | 骑砍 2、星露谷、文明等宏观数值与势力经营游戏 | [genre-strategy-sim.md](create-game-plugin/references/genre-strategy-sim.md) |
| 纯画面零 Mod / 独立轻游模板 | 史莱姆 2 降级模式、空洞骑士等 1 小时快速出 Tier-1 包 | [genre-screen-only.md](create-game-plugin/references/genre-screen-only.md) |

## 通用安全底线（所有 Skill 强制遵守）

1. **自动探测、先确认再写入**：允许自动扫描 Steam/Epic 目录与环境状态，向用户展示将要修改的精确路径，确认后再写入游戏目录。
2. **只读伴侣、不碰存档**：严禁修改游戏存档、内存数值、注入作弊功能或绕过反作弊；联机游戏模式（如 GTA Online）严禁加载任何本地插件。
3. **不泄露密钥**：读写 `.env` 时严禁在对话或日志中回显明文 `API_KEY` / `ACCESS_TOKEN`。

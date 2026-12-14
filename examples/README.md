# 悬浮窗与核心功能参考示例 (`examples/`)

本目录提供零游戏依赖的**完整参考实现与可运行演示**，供适配其他游戏（GTA V、骑马与砍杀 2、史莱姆农场 2、只狼等）的开发者与 AI Agent 直接运行、对照调试或借鉴移植。

> 强烈建议先阅读 [../docs/HUD_OVERLAY_GUIDE.md](../docs/HUD_OVERLAY_GUIDE.md) 了解透明穿透、防截屏自拍、热键降级轮询、0ms 秒出与防跳屏等关键工程细节。

## 包含示例

- [`hud_overlay_reference.py`](hud_overlay_reference.py)：
  - **交互模式**：在进程内拉起 `core.server`、模拟遥测推流（玩家移动与视角旋转）、模拟延迟 LLM/VLM，并启动完整的 `HudAppController`（主引导浮窗 + 左侧全收集浮窗 + F8 语音输入 + F9 渐隐主提示 + 托盘提问纠偏框 + 系统托盘改绑与主题切换）。
  - **无头自检模式 (`--self-test`)**：在无显示器环境下端到端验证 0ms 本地 L1 预览、后台 Bundle 静默防跳屏、L2/L3 切换、动态罗盘与 `{{loc:...}}` 刷新、双浮窗去重及多主题切换。

## 运行方式

```bash
# 启动 RE4 主题交互式悬浮窗示例（按 Alt+G / Alt+H / F8 / F9 / F10 体验交互，示例服务模拟回答且不合成语音）
python -m examples.hud_overlay_reference --game re4_remake

# 预览其他游戏主题（如 gta5 / bannerlord2 / slime_rancher2）
python -m examples.hud_overlay_reference --game gta5

# 运行自动化无头自检
python -m examples.hud_overlay_reference --self-test
```

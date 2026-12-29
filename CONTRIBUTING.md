# Contributing · 贡献指南

## Local setup · 本地开发

在 Windows 安装 Python 3.13 x64，从 `main` 创建工作分支。在仓库根目录打开 PowerShell，运行以下命令。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt "PyQt6==6.9.1" "PyQt6-Qt6==6.9.1"
$env:PYTHONUTF8 = "1"
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -v
python tools/validate_plugin.py
python -m core.hud_overlay --self-test
```

## Architecture · 开发边界

- 先读 [AGENTS.md](AGENTS.md) 与 [防回退守则](docs/CODEX_AUDIT_GUARDRAILS.md)。`core/`、`web_ui/` 和公共 Schema 禁止硬编码游戏。专属逻辑放在 `games/<game_id>/`，由清单发现插件，专属数据走 `extensions`。
- 防剧透模式只使用玩家当前进度内的事实。默认给 L1 方向，按需展开 L2 方法和 L3 步骤。静态位置用地标描述。
- 只支持单机只读采集。禁止写入存档或游戏状态，禁止绕过反作弊或 DRM。

## Game plugins · 贡献游戏插件

按[插件制作指南](skills/create-game-plugin/SKILL.md)选择路径。

- **Tier-1** 适合主题与知识库。用 `--pack-tier1` 导出零代码 `.ylr.zip`，再用 `python tools/validate_plugin.py --verify-pack "插件路径.ylr.zip"` 校验。
- **Tier-2** 涉及实时遥测。提交开源代码 PR，附不同场景的脱敏样例帧、能力说明和校验结果，供维护者审查。

## Pull requests · 提交审核

每个 PR 聚焦一个问题，目标分支选 `main`。说明复现条件、改动和验证范围，为修复补上回归测试。提交前运行上面的三项检查，确认 CI 的 `test-and-validate` 通过后再合并。不要提交密钥、个人运行记录或未获授权的素材。漏洞请按[安全政策](SECURITY.md)私下报告。

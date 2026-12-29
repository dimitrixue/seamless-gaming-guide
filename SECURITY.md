# Security policy · 安全政策

## Private reporting · 私密报告

请通过 [dimitrixue/seamless-gaming-guide 的 GitHub Security Advisories](https://github.com/dimitrixue/seamless-gaming-guide/security/advisories/new) 提交私密漏洞报告。请注明版本、受影响功能、影响范围和最小复现步骤，用占位符替换凭据和个人信息。

如果仓库尚未开放私密报告，请仅在公开 Issue 中请求维护者开启该功能。**不要在公开 Issue、PR 或讨论中发布漏洞利用细节、密钥、完整日志或配置文件。** 如果密钥已泄露，请立即在服务商处撤销并更换。

## Security boundaries · 使用与分发边界

- 网关仅供本机使用，绑定 `127.0.0.1`。不要向局域网或公网转发端口。使用云模型前请核对目标地址，问题文本和按需截取的游戏画面可能发送给选定服务。
- 本机 `.env` 以明文保存密钥。禁止提交到仓库或随安装包、便携目录分发。分享配置示例时只使用空凭据模板。
- 插件仅限单机只读使用。不得修改存档、玩家属性或任务状态，不得绕过反作弊或 DRM。
- Tier-1 `.ylr.zip` 仅允许零代码数据。导入前用 `python tools/validate_plugin.py --verify-pack "插件路径.ylr.zip"` 检查路径、大小及逐文件 SHA-256。摘要可检查内容与包内清单是否一致，无法证明作者身份。请核实来源，拒绝校验失败的包。含代码的 Tier-2 插件须走开源 PR 审核。

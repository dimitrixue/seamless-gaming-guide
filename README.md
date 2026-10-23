# 引路人 Yinduren v0.3

**卡关不求人，攻略不剧透。** Windows 优先的 Electron 桌面 Demo：导入截图、读取可见线索、确认候选地图，再检索适用攻略，由玩家主动决定提示深度。最新代码增加本地小地图定位和条件路线，使用与验收说明见 [第三步实施记录](docs/第三步实施记录.md)。

## 已实现与边界

- 6 张用户提供的真实游戏测试截图、图库、大图预览、尺寸和画面来源标注。
- 原生文件选择器导入 PNG/JPEG/WebP，最大 15 MiB、4000 万像素。会话内移除，不删除或复制用户原始文件。
- Main 进程独立视觉观察、原图 ROI 裁剪、文字/推断分离、多个地图与楼层候选及人工确认；无证据保留 unknown。
- 本地 JSON 攻略库、问题门类路由、版本与任务前置条件检查、有来源的分层提示。首批覆盖 Minecraft Java 1.21.1 三个结构的入口和机关。
- L1 方向暗示 → L2 具体方法 → L3 完整解法，玩家每次主动操作才单独请求一层，不提前生成高级提示。
- 切图/切换模式清空提示并取消旧请求；重新分析回到 L1；过期响应丢弃；重复点击拦截。
- 55 秒超时、取消、手动重试、未配置 Key、401/402/403/413/422/429/5xx、断网、空响应和无效 JSON 的清晰错误。
- 密钥设置、显示/隐藏输入、保存并测试、测试连接、清除；系统加密存储。
- 始终标注的离线模拟模式、路演精简布局、键盘焦点与减少动画。
- 可校验的同底图地图包、受控工作线程内的旋转/尺度特征匹配与几何验证、误差圈、同层附近目标、有条件的图路线；玩家点选标记，定位失败保留区域攻略。
- 可直接启动的 Windows 文件夹发布包，未签名；保留 v0.2 网页模拟原型及测试。

没有实时抓图、存档识别、账号、在线数据库、自动更新或安装器。当前内置测试截图来自其他游戏，通常不应命中首批 Minecraft 地图库。地图候选需玩家确认。默认地图包清单为空，真实位置能力需要先接入有来源且匹配具体实例的底图；未定位时明确显示未定位。合成回归不能证明真实游戏定位和建议质量，真实模型准确率与攻略质量仍需人工评测。

## 启动、开发与构建

已有发布包：双击 `release/win-unpacked/引路人.exe`，或 `启动引路人.cmd`。复制时携带整个 win-unpacked 文件夹；不能只复制 exe。发布包不携带密钥。

源码环境：Windows 10/11 x64、Node.js 22.12+、npm；本机使用 Node 24.17。进入 `code/seamless-gaming-guide`：

```powershell
npm ci
node node_modules/electron/install.js  # npm 未执行安装脚本时显式安装 Electron
npm run dev                          # 开发窗口和热更新
npm run check                        # TypeScript 类型检查
npm test                             # 新单元测试 + 原 v0.2 测试，无真实请求
npm run build                        # 构建到 out/
npm start                            # 启动构建好的桌面版
npm run package                      # Windows 文件夹包 release/win-unpacked/
npm run test:desktop                  # Electron 窗口端到端测试，API 使用测试替身
npm run test:recognition:desktop      # 原图框选、截图候选、确认与失效的桌面测试
npm run eval:recognition              # 合成观察重放与评测指标；不是真实截图准确率
npm run eval:localization             # 合成底图的旋转、缩放、遮挡与拒识回归
npm run test:localization:desktop     # 合成底图端到端：工作进程、误差圈、条件路线、失效
npm run test:api                      # 可选：已配置密钥时发起三层真实证据提示请求
node scripts/desktop-smoke.mjs --packaged  # 已打包版本验证
npm run legacy                       # 原网页模拟版，http://127.0.0.1:8000
```

Electron 首次安装需联网下载官方运行时。本次安装环境的自动解压未完成，实际使用官方 ZIP、校验 npm 包中 SHA256 后解压到 node_modules/electron/dist，并登记 path.txt。普通环境优先使用标准安装脚本。开发版可读取 HTTPS_PROXY 配置 Electron 网络代理，发行版使用系统代理；不要关闭 TLS 校验或 Web Security。

## 演示方法

1. 保持“真实 AI 模式”，确认右上角“API 已配置”。
2. 导入受支持游戏的截图，可框选小地图、地名和任务栏，点击“识别截图中的地图”。也可直接手动选择游戏、地图和楼层。
3. 查看观察原文和推断，确认候选地图/楼层，填写版本、独立问题及已知任务状态。
4. 点击“获取地图提示”：有适用证据才请求 L1；缺信息先追问，未检索到攻略就明确说明，不消耗等级。
5. 主动点击 L2、L3：每次只发送确认上下文和当前层攻略摘要，不重复上传截图。
6. 修改截图、模式、问题、上下文或 ROI 会清空提示并取消旧请求；过期观察和提示不能写回。配装问题无需地图，但当前库尚无配装素材。

顶部展开按钮切换路演精简布局，不跳过请求。离线模拟始终带横幅、面板标签和正文前缀，使用固定通用文案，不识别图片。真实 API 失败不会自动切换模拟或伪造成功。

## 真实截图与隐私

[完整来源、作者、原图与许可](resources/demo-screenshots/README.md)：

| 文件 | 场景 | 许可 |
| --- | --- | --- |
| ori.jpg | 奥日 · Boss 对峙 | 用户提供，本地测试 |
| dark-souls.jpg | 黑暗之魂3 · 近身交战 | 用户提供，本地测试 |
| wukong.jpg | 黑神话：悟空 · 山间探索 | 用户提供，本地测试 |
| ghostrunner.jpg | 幽灵行者 · 工业设施 | 用户提供，本地测试 |
| red-dead-redemption.jpg | 荒野大镖客2 · 雪地掩护 | 用户提供，本地测试 |
| kingdom-come.jpg | 天国：拯救 · 城堡前垛 | 用户提供，本地测试 |

原图未修改，保留水印。这 6 张截图用于用户指定的本地测试，未声明再分发许可，项目 MIT 代码许可不适用于截图。游戏名按画面初步标注，具体版本不确定时已在图库标明。原三张 SuperTuxKart 图片保留为备用，不在默认图库中，其署名与许可见素材说明。

临时使用请点击“导入本地截图”。原文件路径不返回 Renderer，不复制进仓库，导入项仅当前会话保留。增加内置截图需将有明确再分发许可的文件放入 resources/demo-screenshots，在 manifest.json 增加条目，并补齐来源和许可说明。

Main 校验真实文件字节、大小、解码结果和像素；不支持 GIF、SVG。原始图像、预览和 API 编码分离：全图长边最大 2048、JPEG 90；框选从原始字节裁剪后限制长边，使用 PNG，每个编码最多 10 MiB。原文件路径不返回界面。

**只有点击“识别截图中的地图”时，所选全图和已选区域才发送至 DeepSeek。** 生成各层提示时发送确认上下文、问题和当前层证据摘要。测试连接会发起真实文本请求，可能计费。不上传其他文件，不使用其他图像处理服务。

## 密钥配置与存储

右上角设置中输入 API Key，点击“保存并测试”。保存后输入框清空，状态仅显示“已配置”。测试失败会保留加密配置以便检查或清除。无需把密钥放进源码或聊天。

- Main 使用 safeStorage.encryptString，将密文保存为 userData 下的 credential.bin。Windows 系统保护绑定当前用户；不可当作跨设备备份。
- 开发版数据：项目 `.local/user-data/`；发行版：`app.getPath('userData')`，通常 `%APPDATA%/yinduren-ai-demo/`。
- 安全存储不可用时仅在进程内存保留，界面明确提示，不降级写入明文 JSON。
- Renderer 仅在用户输入时短暂持有输入值，通过白名单 IPC 交给 Main；保存后不会收到完整密钥。Main 不打印密钥、请求头、Base64 图片或完整敏感请求。
- 清除按钮取消当前请求，删除密文文件并清空内存。
- 可选开发变量 DEEPSEEK_API_KEY，或从 .env.example 复制 .env；仅 Main 读取，不自动持久化。清除应用配置后也需删除外部环境变量，否则新进程还会读到它。
- .env*、.local/、node_modules/、out/、release/、日志已忽略；系统加密文件和用户截图不提交。
- 默认 contextIsolation:true、nodeIntegration:false、sandbox:true，Web Security 开启。IPC 验证来源、参数、图片 ID；不提供任意 URL、请求头、系统提示词或通道代理；阻止弹窗、导航和权限请求。

## API 协议与响应

2026-10-20 参照官方文档：[视觉理解](https://api-docs.deepseek.com/guides/vision/)、[Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)、[首次调用](https://api-docs.deepseek.com/)。

固定 `POST https://api.deepseek.com/chat/completions`，模型 `deepseek-flash`，user content 使用 image_url Base64 data URL、detail=high。thinking.type=disabled，response_format.type=json_object，stream=false，最多 1800 输出 token，55 秒超时，无自动重试。请求由 Main 的 Electron net.fetch 发起。

系统提示独立成模块，截图文字属于待分析数据，不能覆盖应用规则。Zod 验证摘要、证据、枚举、文本长度等；额外字段丢弃。提示等级由应用掌握：模型省略重复的 hint_level 元数据时填入本次请求等级；明确返回冲突等级则拒绝。其他缺失内容不伪造为成功。React 只渲染文本，不注入模型 HTML。

## 架构与目录

```text
src/main/index.ts                   窗口、生命周期、白名单 IPC、原生文件选择
src/main/services/apiKeyStore.ts    系统加密或内存存储
src/main/services/galleryService.ts 图库、解码、预览与 API 编码
src/main/services/imageValidation.ts 字节 MIME、大小校验
src/main/services/deepseekClient.ts 官方请求、超时、返回校验
src/main/services/prompt.ts         分层指令、防编造与截图注入边界
src/main/services/session.ts        程序掌握层级、取消和过期响应
src/main/services/offline.ts        明确标注的固定模拟结果
src/preload/index.ts                contextBridge 最小白名单
src/shared/types.ts                 IPC 类型契约
src/renderer/src/                   React + TypeScript + 定制 CSS
resources/demo-screenshots/         原始截图、manifest、许可
scripts/desktop-smoke.mjs           实际 Electron 窗口验收
index.html / app.js / demo/         保留的 v0.2 网页原型
```

## 验证

实际命令和结果见 [验收记录](docs/验收记录.md)。没有单独配置 Lint，不声称运行过 Lint。常规测试不用密钥，不调用真实 API；test:api 是显式可选集成测试。

桌面测试使用实际 Electron 窗口，检查 1366×768 和 1920×1080 无横向溢出，长内容允许纵向滚动。原生导入通过替换选择器返回值来检验实际文件处理，未自动操作系统文件对话框。报告和截图保存在被忽略的 .local/artifacts；测试配置与开发配置分开。

后续可接入经过授权的系统截图、多画面上下文、可靠攻略检索和进度识别；这些能力目前未实现。

## Git / GitHub

沿用现有 main 分支和历史，保留 origin=https://github.com/dimitrixue/seamless-gaming-guide.git。最终提交用 git log -1 --oneline 查看。

本环境没有 gh CLI，无法创建或验证目标私有仓库，未推送、未公开部署。安装 GitHub CLI 并通过浏览器登录后：

```powershell
gh auth login
gh repo view dimitrixue/yinduren-ai-demo --json nameWithOwner,isPrivate
# 仅确认同名仓库不存在时创建；保留 origin，新增远程 yinduren
gh repo create yinduren-ai-demo --private --source=. --remote=yinduren --push
gh repo view dimitrixue/yinduren-ai-demo --json url,isPrivate
git ls-remote yinduren refs/heads/main
```

目标若已存在，先验证私有性和历史兼容性，不强推、不覆盖、不开启 Pages 或公开部署。

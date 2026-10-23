# 游戏实况素材管线 v0.1

这个阶段只做来源固定、字幕/转写和候选帧抽取，不会自动把视频内容发布成已验证攻略。面向多游戏复用：每个视频一个来源ID，游戏和遭遇标签在后续审核层填写，不嵌入抽取器。

## 流程

```text
视频链接
  -> 来源元数据和原始视频
  -> 平台字幕；缺字幕时可选本地 faster-whisper 转写
  -> 场景变化帧 + 固定间隔采样帧
  -> 帧时间戳与前后字幕关联
  -> Wiki/游民等攻略知识包与每帧建立可追溯引用
  -> AI候选片段/游戏状态/知识卡
  -> 去重、冲突与高风险建议队列
  -> 小样本人工抽查后发布版本化攻略包
```

字幕和模型识别只提供候选证据。UP主可能讲错、跳关或剪辑；字幕也可能是自动生成的，不能单独证明画面中的游戏状态。后续 AI 阶段必须保留视频ID、原始时间戳、截图哈希和引文，且只有经过审核的知识卡才能作为发布内容。

## 依赖

- Python 3.10–3.12；`requirements-media.txt` 固定 yt-dlp 和 faster-whisper 版本。
- `.local/tools/` 中的本地 `yt-dlp` 和 FFmpeg（含 `ffprobe`），脚本优先使用项目本地版本；当前 Windows x64 工具版本分别为 yt-dlp `2026.08.19`、FFmpeg `9.0.2 essentials`。
- faster-whisper 无平台字幕时，以 CPU int8 在本机转写；首次使用会下载模型文件。

本工作区已准备本地工具，不需要安装到系统 PATH。首次在另一台 Windows x64 设备复现时，可从以下上游地址获取对应版本，并将可执行文件放入 `.local/tools/`；脚本会优先使用这些本地路径：

- yt-dlp 官方发布页：[2026.08.19 Windows executable](https://github.com/yt-dlp/yt-dlp/releases/download/2026.08.19/yt-dlp.exe)
- FFmpeg essentials：[9.0.2 Windows x64 archive](https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip)
- 可选本地转写仍需安装 `requirements-media.txt`；首次转写会额外下载 faster-whisper 模型。

平台、地区、登录态或视频作者设置可能导致下载器拿不到媒体/字幕；脚本会保留错误并停止，不会伪造成功。

## 执行

```powershell
npm run media:ingest -- --url "https://www.youtube.com/watch?v=..." --id sekiro-playthrough-01 --max-height 1080
```

成功后在 `.local/game-media/sekiro-playthrough-01/` 建立结果目录；处理中使用 `.sekiro-playthrough-01.partial/`，完成后再改名。已存在结果或半成品都会拒绝覆盖。失败原因写入半成品中的 `failure.json`；检查后手动移走/删除该半成品再重跑。Bilibili 页面也传给同一 `--url` 参数。默认最高下载分辨率为 1080p，可用 `--max-height` 降到 720 或调高；参数还可调整采样密度：

```powershell
npm run media:ingest -- --url "https://www.bilibili.com/video/BV..." --id sekiro-run-01 --sample-seconds 45 --scene-threshold 0.36 --max-scenes 350 --asr auto --asr-model small
```

`--asr auto` 是默认值：有平台字幕就保存字幕；没有字幕时调用 faster-whisper。可用 `--asr off` 禁止本地转写，或 `--asr required` 在转写不可用时让任务失败。平台字幕优先，转写文件保留识别模型和语言信息。

## 输出

- `source.json`：视频标题、频道、来源URL、时长、原视频SHA-256和素材路径。
- `source/`：下载的原始媒体及 yt-dlp 信息文件。
- `subtitles/`：平台提供的原始VTT/SRT；不改写原件。
- `transcript.jsonl`：统一后的字幕/ASR时间戳行。
- `frames/scene/`：ffmpeg 场景变化候选帧。
- `frames/sample/`：固定间隔候选帧，补足长镜头和慢速探索。
- `frames.jsonl`：帧类型、相对路径、时间戳、图片哈希和相邻字幕。
- `ingest.json`：抽取参数、依赖阶段状态、数量及未审核标记。只有完整成功后才会生成正式结果目录。

## 攻略库关联与 AI 审核队列

`media:link-guides` 将已导入素材与版本化知识包连接起来。当前首个适配器是《只狼》：知识目录读取桌面提示当前使用的结构化卡片，并将 Fextralife Wiki、游民星空页面的章节、审计时间、修订 URL 和响应文本 SHA-256 一并带入。卡片保留主来源及交叉来源，不复制完整网页或第三方图片。

```powershell
npm run media:link-guides -- --media-dir ".local/game-media/sekiro-laodai-03"
```

默认在素材目录下新建 `ai-knowledge-linkage/`，已存在时拒绝覆盖。可用 `--out` 指定新目录，`--limit 6` 先生成小批量队列。产物为：

- `catalog.json`：攻略摘要、卡片 ID、适用遭遇、等级、条件、来源定位和审计哈希。
- `frame-queue.jsonl`：每帧路径/哈希/时间码、对应字幕、视频来源哈希及待比较卡片 ID，供后续多模态 AI 逐帧判断并回传引用。
- `run.json`：知识包版本、目录哈希、输入数量与处理状态。

本阶段是可复现的离线装配，不会调用 AI，也不会自动识别关卡。AI 后续必须先从画面确认游戏、区域、遭遇与状态，再决定哪些卡片适用；字幕和卡片都是候选证据，回答中的建议必须回指卡片及来源。ASR 专名误识、画面与解说不一致或来源冲突时应输出待确认/冲突，而不能晋升成已验证内容。当前知识目录与运行时提示共用同一组《只狼》卡片；多游戏扩展需要为各游戏提供同样满足来源审计结构的知识包适配器。

在桌面应用中新建或重启构建后，“实况攻略测试通道”可直接选择该目录下的 `run.json`，再按时间码导入单帧并触发只狼识别与知识卡检索。运行记录、帧和攻略目录由主进程校验哈希和版本；真实 AI 只接收所选截图、时间码、有限字幕上下文和玩家补充背景，不会接收整段视频。真实调用可能产生 API 费用。

## 容量和复现

每次只处理一个来源，先用 10–20 分钟片段校准阈值，再处理长流程。完整实况视频可能数 GB；抽帧数量会随剪辑量和阈值变化。提交 `source.json`、字幕/帧清单、工具版本、参数和哈希；原视频、逐帧图片、ASR模型缓存留在被忽略的 `.local/`。同一输入、相同工具版本和参数可追溯处理结果；不同硬件上的ASR文本仍可能有差异，所以运行记录必须保留模型与语言。

## 当前边界

- 这里只自动下载可取得的平台字幕；没有字幕时用本地ASR补全。说话人与游戏内对白目前不做声纹区分。
- 自动抽出的帧是候选，不保证每个关键机制或流程分支都捕获到。
- 本版本尚未将视频内容自动转成知识卡；AI分析、片段归类和多来源冲突裁决是下一阶段。
- 使用前应确认素材可访问并遵守平台条款和权利人授权范围；不要把下载的整段第三方视频随应用分发。当前工具文件放在被忽略的 `.local/tools/`，不会被提交到 Git。

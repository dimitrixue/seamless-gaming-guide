# 品类模板 4：纯画面零 Mod / 独立轻游类（Screen-Only Zero-Mod Tier-1 Pack）

**典型代表**：《空洞骑士》《黑帝斯》《潜水员戴夫》《文字解谜/银河城》《史莱姆农场 2 降级模式》或任何有反作弊/版本频繁更新的单机游戏

## 1. 为什么首选这个模板？
- **1 小时即可从零上线**：无需逆向内存、无需写 C#/C++/Lua、不怕游戏热更新炸 Mod。
- **100% Tier-1 纯数据安全包（`.ylr.zip`）**：零可执行代码，用户下载后无安全顾虑。
- **体验依然完整**：桌面「随行百科（详答+防剧透）」+ 游戏内 `Alt+G` 三层本地指引 + `F1` 按住语音提问自动截前台游戏画面（`game_only=True, save=False`）结合 AI 视觉实时解答！

## 2. 最小必需文件（仅 4 个 JSON + 1 份 README）
1. **`manifest.json`**：
   - `adapter_type`: `"screen_only_pack"`，`transport`: `"screen_only"`
   - `coord_system`: `{"up_axis": "y", "handedness": "left", "unit": "meter"}`（满足核心契约字段）
   - `capabilities`: 将所有内存字段设为 `false`，**仅将 `"screen_capture": true`**！
   - `window_capture.process_names`: 准确填游戏主进程 `.exe`（保证自动检测游戏启动、自动切 HUD 主题、语音播报精准压低游戏音量、以及 `F1` 语音安全截取前台游戏窗口）。
   - `desktop.questions`: 写 `8–12` 条玩家最常问的阶段性问题（如开局路线、Boss 打法、收集品位置、核心机制），可配 `desktop.question_stages` 按阶段解锁。
2. **`ui_theme.json`**：提取游戏标志性的主色、背景色与字体风格，让悬浮窗打开就融入游戏氛围。
3. **`knowledge/cards.json`**：先写 **`30–80` 张高价值核心卡**（按推进阶段标 `chapter: 1..N`），覆盖前期必知机制、主要 Boss/难关、隐藏收集品与易错分支；每张卡写全 `direction` / `approach` / `walkthrough`。
4. **`fixtures/demo_replay.json`**：标准纯画面最小帧（`capabilities.screen_capture = true`，其余为 `false`，`source.adapter = "demo_replay"`），保证离线预览与 Schema 校验通过。

## 3. 可选增强项（大幅提升百科质量）
- **`knowledge/pois.json`**：即使没有 3D 内存坐标，也可填入关键地点/宝箱/NPC 的文字位置摘要（`position` 可省略或留空），桌面「随行百科」会直接检索命中！
- **`fixtures/wiki_tips.json`**：补充 `10–20` 条高频专有名词/配方/护符速查。

## 4. 打包交付命令
```powershell
python tools/validate_plugin.py games/<game_id>
python tools/validate_plugin.py games/<game_id> --pack-tier1 dist/<game_id>.ylr.zip
python tools/validate_plugin.py --verify-pack dist/<game_id>.ylr.zip
```
确认输出 `[PASS]` 后即可直接发布 `.ylr.zip`！

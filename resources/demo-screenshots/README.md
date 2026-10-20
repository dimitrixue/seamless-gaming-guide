# 内置真实游戏截图与许可

三张均为真实 SuperTuxKart 游戏截图，原始文件未修改，2026-10-20 下载。不是生成图片或 CSS 场景。应用运行时仅为预览和 API 请求等比例缩放/编码，不裁剪原图。截图许可独立于本项目代码许可；无作者背书含义。

| 文件 | 作者 / 署名 | 原始文件及来源页 | 使用许可 |
| --- | --- | --- | --- |
| race.png | SuperTuxKart contributors | [STK track 8.png](https://commons.wikimedia.org/wiki/File:STK_track_8.png) · [原图](https://upload.wikimedia.org/wikipedia/commons/f/fc/STK_track_8.png) | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |
| minigolf.png | Supertuxkart core team | [Supertuxkart-0.8.1-screenshot-1.png](https://commons.wikimedia.org/wiki/File:Supertuxkart-0.8.1-screenshot-1.png) · [原图](https://upload.wikimedia.org/wikipedia/commons/7/7a/Supertuxkart-0.8.1-screenshot-1.png) | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) |
| menu.png | TrainAndBus64；游戏内容 SuperTuxKart contributors | [Menu SuperTuxKart in English.png](https://commons.wikimedia.org/wiki/File:Menu_SuperTuxKart_in_English.png) · [原图](https://upload.wikimedia.org/wikipedia/commons/a/aa/Menu_SuperTuxKart_in_English.png) | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) |

再分发时保留本署名及许可链接；改编图片时标注修改并按相同许可分发图片作品。原始文件、来源及作者可从上述页面获取。请勿将本项目 MIT 许可误用到这些截图。

## 增加素材

临时使用：应用内“导入本地截图”，支持 PNG/JPEG/WebP，最大 15 MiB，不支持 GIF。原文件不复制、不删除、不自动加入仓库，退出后导入项消失。

内置素材：只添加有明确再分发许可的截图，将文件放在本目录，在 manifest.json 增加 file/title/game/category/source/license/sourceUrl 条目，并在本表记录署名、来源、完整许可。file 必须是本目录内的相对路径。下一次启动加载；单张失败不影响其他图片。

第一版只覆盖竞速、探索观察和菜单，没有已获授权的商业游戏 Boss 战、背包或解谜截图。可自行导入这类截图进行演示。

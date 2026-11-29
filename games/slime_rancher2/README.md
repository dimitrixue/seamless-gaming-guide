# 史莱姆农场 2 · 引路人

Windows 上的只读 MelonLoader 适配器和本地攻略浮窗。插件每半秒采集位置、朝向、Unity 场景、吸尘器背包和 Newbucks。Newbucks 读取需要 Starlight。适配器将插件数据映射为标准遥测，场景原名和背包槽位放在 `extensions`，游戏内数据在两秒没有更新后视为过期。

从仓库根目录启动（Python 3.11 或更新版本）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File games/slime_rancher2/start-assistant.ps1
```

已有 0.3.8 插件可以直接沿用。如果旧版接收器已占用 `43127`，启动脚本会用 `43128` 中继。若旧版浮窗也在运行，先按 `Ctrl+Shift+Q` 退出它以释放快捷键。没有旧接收器时，新版直接监听 `43127`。两个端口均绑定本机回环。

进入游戏存档，按 **Ctrl+Shift+G** 呼出浮窗。可以输入“辐光矿在哪”“喷气背包怎么做”或“石像门打不开”。首次只显示方向，继续点击才展示方法与材料，以及完整步骤。再次按快捷键或按 Esc 收起。浮窗使用本目录的主题配置。坐标显示为 Unity 世界坐标。截图识别、地图坐标校准与精炼厂库存仍待接入。

统一接口 `GET /api/v1/state/slime_rancher2` 提供最新遥测。浮窗接口 `GET /sr2/state` 仅返回未过期的帧。样例输入 `sample_snapshot.json` 使用合成值来演示 0.3.8 插件的协议。

首次安装插件时，在 MelonLoader 生成 IL2CPP 引用程序集后，用 .NET 6 SDK 编译：

```powershell
dotnet build games/slime_rancher2/plugin/SR2ReadOnlyBridge.csproj -p:GameDir="D:\SteamLibrary\steamapps\common\Slime Rancher 2"
```

退出游戏后，把编译出的 `SR2ReadOnlyBridge.dll` 放到游戏的 `Mods` 目录。先启动接收器，再打开游戏。

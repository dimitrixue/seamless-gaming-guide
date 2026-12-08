# 史莱姆农场 2 · 引路人

按 **Alt+X** 默认自动查找附近藏宝球，无需输入指令；浮窗每半秒更新推荐、距离和方向箭头。箭头上方代表玩家当前面朝方向，随玩家转身旋转。第一、二层只显示八方向的大致方位，完整提示层显示精确直线指向；均不表示可走路线。点击“跟随此目标”锁定一个球，点击“恢复自动推荐”返回按距离推荐；标记开启后自动查找下一候选。遥测失效、朝向缺失或没有候选时隐藏箭头，自动等待恢复。呼出浮窗保留游戏焦点，需要输入时点击搜索框。存档设置默认折叠，档案名称会在本机记住。点击“当前位置”查看地图，蓝点随最新遥测更新。地图接口为 `GET /sr2/map/current`。

点击“附近藏宝球”，或搜索“附近藏宝球”，可以查温室首批三个候选点，按平面距离排序。第一层显示方向，第二层在浮窗内画搜索圈，第三层显示具体参考点和奖励。按钮“标记已开启”会隐藏该球，可通过“显示已开启”再撤销。开启状态由玩家手动记录。切换游戏存档时，在“本地存档档案”填写不同名称并点击“切换”；进度保存在 `data/runtime/sr2-pod-progress.sqlite3`。

三个点位参照 [SR2 Interactive Map](https://sr2interactivemap.com/) 的温室分类，中文提示由本项目编写。网站采用 Web Mercator 投影，`pod_registration.json` 保存其与用户底图的十个共同地块中心，其中两个仅用于检查。候选位置通过现有六点游戏坐标校准换算。距离使用水平世界坐标单位，实际高度和可走入口尚待实机核对。位于校准范围外的候选位置会标明外推估计。奖励数据为社区地图参考，默认折叠。

Windows 上的只读 MelonLoader 适配器和本地攻略浮窗。插件每半秒采集位置、朝向、Unity 场景、吸尘器背包和 Newbucks。Newbucks 读取需要 Starlight。适配器将插件数据映射为标准遥测，场景原名和背包槽位放在 `extensions`，游戏内数据在两秒没有更新后视为过期。

从仓库根目录启动（Python 3.11 或更新版本）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File games/slime_rancher2/start-assistant.ps1
```

已有 0.3.8 插件可以直接沿用。如果旧版接收器已占用 `43127`，启动脚本会用 `43128` 中继。若旧版浮窗也在运行，先按 `Ctrl+Shift+Q` 退出它以释放快捷键。没有旧接收器时，新版直接监听 `43127`。两个端口均绑定本机回环。

进入游戏存档，按 **Alt+X** 呼出浮窗。可以输入“辐光矿在哪”“喷气背包怎么做”或“石像门打不开”。首次显示方向，继续点击可以看方法和材料，再打开完整步骤。配方卡上的材料按钮直接打开对应的采集攻略，背包数量单列，精炼厂库存尚未读入。喷气背包配方标为待当前版本制造机核对。石像门会先请玩家确认现场。再次按快捷键或按 Esc 收起。

本机录点和校准使用你提供的 PNG 地图。温室可录制制造机，灰烬山谷可录制矿物巡查范围和石像机关的两个地标。坐标仍在覆盖范围内时，浮窗第二层显示巡查范围，第三层显示已录制的固定标记。蓝点表示玩家，粉色表示目标。离开区域或遥测过期后，地图标记会收起。

1. 选一张固定缩放和裁切的游戏内地图截图，按实际游戏版本登记。示例命令使用默认的中继端口 `43128`。直连模式在子命令前加 `--port 43127`。
2. 选至少六个分布在地图不同位置的地标做 `fit`，另选至少三个独立地标做 `check`。量出它们在整张 PNG 中的像素坐标，进入游戏站到地标旁，运行录点命令。命令默认等待四秒让你切回游戏。
3. 固定目标记录可到达的位置，例如制造机前或洞口。资源范围沿可巡查区域外围记录至少三个非共线位置。跨层时用 `--floor-y MIN MAX` 把目标限定在实测高度范围。
4. 用 `check` 核对误差和目标覆盖范围。任一地标偏差超过图片宽度的 2% 时，浮窗会显示校准待完成。为温室和灰烬山谷分别登记地图并录制点位。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m games.slime_rancher2.survey init conservatory 'D:\截图\温室地图.png' --game-version 1.3.0
& $py -m games.slime_rancher2.survey anchor conservatory landmark-one fit 320 240
& $py -m games.slime_rancher2.survey target conservatory fabricator --evidence '制造机操作位置'
& $py -m games.slime_rancher2.survey check conservatory
```

`anchor` 示例中的像素值仅演示命令格式。灰烬山谷的矿物目标 ID 是 `radiant-ore-search`。同一个范围 ID 可以重复执行 `target` 来录边界。地图截图和记录默认保存在 `data/runtime/sr2-maps/`。方向标签表示目标的相对方位。机关两点间的虚线表示触发关系。

统一接口 `GET /api/v1/state/slime_rancher2` 提供最新遥测。浮窗接口 `GET /sr2/state` 仅返回未过期的帧。样例输入 `sample_snapshot.json` 使用合成值来演示 0.3.8 插件的协议。

首次安装插件时，在 MelonLoader 生成 IL2CPP 引用程序集后，用 .NET 6 SDK 编译：

```powershell
dotnet build games/slime_rancher2/plugin/SR2ReadOnlyBridge.csproj -p:GameDir="D:\SteamLibrary\steamapps\common\Slime Rancher 2"
```

退出游戏后，把编译出的 `SR2ReadOnlyBridge.dll` 放到游戏的 `Mods` 目录。先启动接收器，再打开游戏。

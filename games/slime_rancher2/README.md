# 史莱姆农场 2 · 引路人

按 **Alt+X** 默认自动查找附近藏宝球，无需输入指令；若该组合被其他程序占用，浮窗依次改用 **Ctrl+Alt+X** 或 **Alt+Z**，并在页脚显示当前组合。浮窗每半秒更新推荐、距离和方向箭头。箭头上方代表玩家当前面朝方向，随玩家转身旋转。第一、二层只显示八方向的大致方位，完整提示层显示精确直线指向；均不表示可走路线。点击“跟随此目标”锁定一个球，点击“恢复自动推荐”返回按距离推荐；标记开启后自动查找下一候选。遥测失效、朝向缺失或没有候选时隐藏箭头，自动等待恢复。呼出浮窗保留游戏焦点，需要输入时点击搜索框。存档设置默认折叠，档案名称会在本机记住。点击“当前位置”查看地图，蓝点随最新遥测更新。地图接口为 `GET /sr2/map/current`。

按 **Alt+X** 自动查找最近的藏宝球，不需要先点“附近藏宝球”。游戏桥接插件只读采集当前存档的藏宝球模型 ID、开关状态、蓝图名称和已加载物体位置，2 秒采样一次。三个温室点位的原生 ID 已用实际蓝图名称和地图位置交叉核对，映射保存在目录中；尚无固定 ID 时，只有蓝图名称与附近位置唯一对应才建立本地绑定。已建立身份的球即使物体卸载，仍能读取其模型状态。原始存档 ID 哈希后用于隔离进度。未返回的球、未匹配点位和过期遥测都显示未知，绝不当成未开启。同步不可用时仍可手动标记纠正，之后可以取消纠正恢复自动同步。旧版 0.3.8 插件仍兼容位置、背包等功能，但开启状态需要升级 0.4.0。状态验证与局限见 [pod-sync-verification.md](pod-sync-verification.md)。

藏宝球目录覆盖温室、彩虹原野、灰烬山谷、星光滨岸和粉雪崖共 107 个社区地图点位。底图是彩虹群岛全域图，按游戏场景保留当前区域名称，附近搜索可跨区域按直线距离排序。插件 0.4.0 会读取整个存档已加载的球体；当前 1.3.0 存档已有 16 个彩虹原野点通过实机模型位置与社区地图坐标交叉核对，加入地图校准后最大误差为 1.64% 图宽，低于 2% 限值。它们的游戏 ID 与精确位置自动同步。其他候选位置由网站 Web Mercator 坐标转换，状态只有在游戏模型位置与奖励唯一匹配时才自动绑定；否则显示未知。社区提示独立改写，地点入口和路线仍需逐点实机核对。

Windows 上的只读 MelonLoader 适配器和本地攻略浮窗。插件每半秒采集位置、朝向、Unity 场景、吸尘器背包和 Newbucks；藏宝球状态和存档标识每两秒读取一次。Newbucks 读取需要 Starlight。适配器将插件数据映射为标准遥测，场景原名、背包槽位和藏宝球清单放在 `extensions`，游戏内数据在两秒没有更新后视为过期。

从仓库根目录启动（Python 3.11 或更新版本）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
powershell.exe -NoProfile -ExecutionPolicy Bypass -File games/slime_rancher2/start-assistant.ps1
```

版本 0.4.0 支持藏宝球状态读取。如果旧版接收器已占用 `43127`，启动脚本会用 `43128` 中继。若旧版浮窗也在运行，从系统托盘菜单退出旧版以释放快捷键。没有旧接收器时，新版直接监听 `43127`。两个端口均绑定本机回环。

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

启动与快捷键可靠性：启动脚本采用单实例守护，等待浮窗心跳后输出本次实际快捷键。首次优先 Alt+X；冲突时尝试 Ctrl+Alt+X、Alt+Z，后续优先保留上次成功的组合。浮窗意外退出或心跳中断超过 15 秒时自动重启。×、Esc、Alt+F4 和 Ctrl+Shift+Q 均只收起浮窗；右下角系统托盘图标的菜单“退出引路人”才会彻底停止。双击托盘图标也可呼出助手。热键注册和触发记录在 data/runtime/sr2-hotkey-events.log，恢复记录在 data/runtime/sr2-overlay-watchdog.log。收到呼出按键后先显示面板，再更新查询。
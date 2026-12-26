<#
.SYNOPSIS
    一键编译并部署 BannerlordGuideTelemetry 到游戏 Modules 目录。

.DESCRIPTION
    1) 调用 build_submodule.ps1 编译 BannerlordGuideTelemetry.dll；
    2) 只把最小运行时产物（DLL + SubModule.xml + 可选 Settings.json 模板）
       同步到 <GameDir>\Modules\BannerlordGuideTelemetry\，绝不复制游戏 DLL、
       源码或构建缓存，不污染游戏目录其他内容。

.PARAMETER GameDir
    骑马与砍杀 2 安装目录（默认 D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord）。

.PARAMETER SkipBuild
    跳过编译步骤，仅执行部署（用于已在别处构建好的场景）。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File games/bannerlord2/tools/deploy_submodule.ps1 -GameDir "D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord"
#>
param(
    [Parameter(Mandatory = $true)][string]$GameDir,
    [switch]$SkipBuild
)
$ErrorActionPreference = "Stop"

$RepoSubmoduleDir = Join-Path (Split-Path -Parent $PSScriptRoot) "submodule"
$TargetDir = Join-Path $GameDir "Modules\BannerlordGuideTelemetry"

if (-not (Test-Path (Join-Path $GameDir "bin\Win64_Shipping_Client\TaleWorlds.MountAndBlade.dll"))) {
    throw "未找到骑砍2主程序 DLL，请检查 GameDir: $GameDir"
}

if (-not $SkipBuild) {
    $buildScript = Join-Path $PSScriptRoot "build_submodule.ps1"
    & $buildScript -GameDir $GameDir
    if ($LASTEXITCODE -ne 0) { throw "编译失败，终止部署" }
}

$dll = Join-Path $RepoSubmoduleDir "BannerlordGuideTelemetry.dll"
if (-not (Test-Path $dll)) {
    throw "未找到编译产物: $dll（请先运行 build_submodule.ps1）"
}

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
# 骑砍模块加载器要求 DLL 位于 <模块>\bin\Win64_Shipping_Client\（与官方模块一致）
$binDir = Join-Path $TargetDir "bin\Win64_Shipping_Client"
New-Item -ItemType Directory -Force -Path $binDir | Out-Null

Copy-Item $dll (Join-Path $binDir "BannerlordGuideTelemetry.dll") -Force
Copy-Item (Join-Path $RepoSubmoduleDir "SubModule.xml") (Join-Path $TargetDir "SubModule.xml") -Force

# 可选配置模板：仅在不存在时写入（保留玩家已有的自定义配置）。
# 键名必须与 TelemetryConfig 的 [JsonProperty] snake_case 映射严格一致。
$settingsTarget = Join-Path $TargetDir "BannerlordGuideTelemetry.Settings.json"
if (-not (Test-Path $settingsTarget)) {
    @"
{
  "server_url": "http://127.0.0.1:17890",
  "enabled": true,
  "dump_state": false,
  "dump_path": "",
  "campaign_interval_sec": 1.0,
  "mission_interval_sec": 0.25,
  "nearby_radius": 12.0,
  "enable_console_command_registration": false
}
"@ | Out-File -FilePath $settingsTarget -Encoding utf8
}

Write-Host ""
Write-Host "[deploy] 部署完成 → $TargetDir" -ForegroundColor Green
Get-ChildItem $TargetDir -Recurse -File | ForEach-Object { Write-Host ("  {0}  ({1:N0} bytes)" -f $_.FullName.Substring($TargetDir.Length + 1), $_.Length) }
Write-Host "[deploy] 提示：启动游戏 → 主菜单 Mods 勾选 BannerlordGuideTelemetry → 进入战役即可自动推送遥测。" -ForegroundColor Cyan
Write-Host "[deploy] 调试：把 Settings.json 的 dump_state 改为 true 后，%LOCALAPPDATA%\BannerlordGuideTelemetry\telemetry_state.json 可用作 adapter.py 文件桥接源。" -ForegroundColor DarkGray

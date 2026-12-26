<#
.SYNOPSIS
    一键构建 BannerlordGuideTelemetry.dll（免 Visual Studio / 免管理员）。

.DESCRIPTION
    自动下载 Roslyn csc（Microsoft.Net.Compilers.Toolset）与 .NET Framework 4.7.2
    参考程序集（Microsoft.NETFramework.ReferenceAssemblies.net472）到本地缓存目录，
    引用 <骑砍2安装目录>\bin\Win64_Shipping_Client 与 SandBox/StoryMode 模块 DLL 编译。
    游戏 DLL 仅引用不复制；工具链缓存位于 %LOCALAPPDATA%\BannerlordGuideTelemetryToolchain，
    不在仓库或游戏目录内留下任何构建垃圾。

.PARAMETER GameDir
    骑马与砍杀 2 安装目录（必须，例如 D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord）。

.PARAMETER Output
    输出 DLL 路径（默认 <本目录上级>\BannerlordGuideTelemetry.dll）。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File games/bannerlord2/tools/build_submodule.ps1 -GameDir "D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord"
#>
param(
    [Parameter(Mandatory = $true)][string]$GameDir,
    [string]$Output = "",
    [string]$ToolchainDir = ""
)
$ErrorActionPreference = "Stop"

$RepoSubmoduleDir = Join-Path (Split-Path -Parent $PSScriptRoot) "submodule"

if (-not (Test-Path (Join-Path $GameDir "bin\Win64_Shipping_Client\TaleWorlds.MountAndBlade.dll"))) {
    throw "未找到骑砍2主程序 DLL，请检查 GameDir: $GameDir"
}
if ($Output -eq "") { $Output = Join-Path $RepoSubmoduleDir "BannerlordGuideTelemetry.dll" }
if ($ToolchainDir -eq "") { $ToolchainDir = Join-Path $env:LOCALAPPDATA "BannerlordGuideTelemetryToolchain" }

$csc = Join-Path $ToolchainDir "toolset\tasks\net472\csc.exe"
$refasmDir = Join-Path $ToolchainDir "refasm\build\.NETFramework\v4.7.2"

function Download-File($Url, $Dest) {
    if (Test-Path $Dest) { return }
    $tmp = "$Dest.part"
    Write-Host "[build] 下载 $Url" -ForegroundColor DarkGray
    try {
        curl.exe -sL --fail -m 900 -o $tmp $Url
        if ($LASTEXITCODE -ne 0) { throw "curl 失败: $LASTEXITCODE" }
        Move-Item $tmp $Dest -Force
    }
    finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

if (-not (Test-Path $csc)) {
    New-Item -ItemType Directory -Force -Path $ToolchainDir | Out-Null
    $toolsetZip = Join-Path $ToolchainDir "toolset.zip"
    $refasmZip = Join-Path $ToolchainDir "refasm.zip"
    Download-File "https://api.nuget.org/v3-flatcontainer/microsoft.net.compilers.toolset/4.14.0/microsoft.net.compilers.toolset.4.14.0.nupkg" $toolsetZip
    Download-File "https://api.nuget.org/v3-flatcontainer/microsoft.netframework.referenceassemblies.net472/1.0.3/microsoft.netframework.referenceassemblies.net472.1.0.3.nupkg" $refasmZip
    Expand-Archive $toolsetZip (Join-Path $ToolchainDir "toolset") -Force
    Expand-Archive $refasmZip (Join-Path $ToolchainDir "refasm") -Force
    Remove-Item $toolsetZip, $refasmZip -Force -ErrorAction SilentlyContinue
    Write-Host "[build] 工具链已就绪: $ToolchainDir"
}

$lines = @()
$lines += "/nologo"
$lines += "/noconfig"
$lines += "/nostdlib+"
$lines += "/target:library"
$lines += "/langversion:10.0"
$lines += "/platform:anycpu"
$lines += "/nowarn:1701,1702"
$lines += "/out:`"$Output`""

Get-ChildItem $refasmDir -Filter *.dll |
    Where-Object { $_.Name -notin @("System.EnterpriseServices.Wrapper.dll", "System.EnterpriseServices.Thunk.dll") } |
    ForEach-Object { $lines += "/r:`"$($_.FullName)`"" }
$netstandardDll = Join-Path $refasmDir "Facades\netstandard.dll"
if (Test-Path $netstandardDll) { $lines += "/r:`"$netstandardDll`"" }

$gameDllDirs = @(
    (Join-Path $GameDir "bin\Win64_Shipping_Client"),
    (Join-Path $GameDir "Modules\SandBox\bin\Win64_Shipping_Client"),
    (Join-Path $GameDir "Modules\StoryMode\bin\Win64_Shipping_Client")
)
foreach ($d in $gameDllDirs) {
    if (Test-Path $d) {
        Get-ChildItem $d -Filter "TaleWorlds.*.dll" | Where-Object { $_.Name -ne "TaleWorlds.Native.dll" } | ForEach-Object { $lines += "/r:`"$($_.FullName)`"" }
        Get-ChildItem $d -Filter "SandBox*.dll" | ForEach-Object { $lines += "/r:`"$($_.FullName)`"" }
        Get-ChildItem $d -Filter "StoryMode*.dll" | ForEach-Object { $lines += "/r:`"$($_.FullName)`"" }
        $nj = Join-Path $d "Newtonsoft.Json.dll"
        if (Test-Path $nj) { $lines += "/r:`"$nj`"" }
    }
}

Get-ChildItem $RepoSubmoduleDir -Filter "*.cs" | ForEach-Object { $lines += "`"$($_.FullName)`"" }

$rsp = Join-Path $env:TEMP ("bannerlord_csc_" + [guid]::NewGuid().ToString("N") + ".rsp")
$lines | Out-File -FilePath $rsp -Encoding utf8
try {
    & $csc "@$rsp"
    if ($LASTEXITCODE -ne 0) { throw "编译失败 (csc exit=$LASTEXITCODE)" }
}
finally {
    Remove-Item $rsp -Force -ErrorAction SilentlyContinue
}

Write-Host "[build] 完成: $Output" -ForegroundColor Green

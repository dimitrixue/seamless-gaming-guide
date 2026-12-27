[CmdletBinding()]
param(
    [string]$Shvdn3Reference,
    [string]$Compiler = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    [string]$OutputDirectory = "$PSScriptRoot\bin",
    [string]$GameDirectory,
    [switch]$Deploy,
    [string]$RollbackBackup
)
$ErrorActionPreference = 'Stop'
function Assert-File([string]$Path, [string]$Description) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) { throw "$Description missing: $Path" }
}
function Install-PluginFiles([string]$Scripts, [string[]]$Files, [string]$Backup) {
    # All inputs are validated by the caller before any existing plugin is moved.
    New-Item -ItemType Directory -Force -Path $Backup | Out-Null
    $moved = @()
    $installed = @()
    try {
        foreach ($name in @('GTAVTelemetryServer.dll','GTAVTelemetryServer.cs')) {
            $old = Join-Path $Scripts $name
            if (Test-Path -LiteralPath $old) {
                Assert-File $old 'Current plugin'
                Move-Item -LiteralPath $old -Destination (Join-Path $Backup $name)
                $moved += $name
            }
        }
        foreach ($file in $Files) {
            $name = Split-Path $file -Leaf
            $installed += $name
            $target = Join-Path $Scripts $name
            Copy-Item -LiteralPath $file -Destination $target -Force
            if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash) { throw "Restored plugin checksum mismatch: $name" }
        }
    } catch {
        foreach ($name in $installed) {
            $target = Join-Path $Scripts $name
            if (Test-Path -LiteralPath $target -PathType Leaf) { Remove-Item -LiteralPath $target -Force }
        }
        foreach ($name in $moved) { Move-Item -LiteralPath (Join-Path $Backup $name) -Destination (Join-Path $Scripts $name) -Force }
        throw
    }
    Write-Output "Deployment backup: $Backup"
}
if ($RollbackBackup) {
    if (!$GameDirectory -or !(Test-Path -LiteralPath $GameDirectory -PathType Container)) { throw 'Rollback requires a valid -GameDirectory.' }
    if (!(Test-Path -LiteralPath $RollbackBackup -PathType Container)) { throw 'Rollback backup directory missing.' }
    $game = (Resolve-Path -LiteralPath $GameDirectory).Path
    $scripts = Join-Path $game 'scripts'
    if (!(Test-Path -LiteralPath $scripts -PathType Container)) { throw 'Rollback target scripts directory missing.' }
    $restore = (Resolve-Path -LiteralPath $RollbackBackup).Path
    if ($restore -eq $scripts -or $restore.StartsWith($scripts + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Rollback backup must be outside scripts.' }
    $files = @('GTAVTelemetryServer.dll','GTAVTelemetryServer.cs') | ForEach-Object { Join-Path $restore $_ } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf }
    # Restoring source and binary together would make SHVDN load the plugin twice.
    if (@($files).Count -ne 1) { throw 'Rollback backup must contain exactly one recoverable plugin (DLL or source), never both.' }
    foreach ($name in @('GTAVTelemetryServer.dll','GTAVTelemetryServer.cs')) {
        $target = Join-Path $scripts $name
        if ((Test-Path -LiteralPath $target) -and !(Test-Path -LiteralPath $target -PathType Leaf)) { throw 'Rollback target must be a regular file.' }
    }
    $backup = Join-Path $game ('yinluren-plugin-backups\' + [guid]::NewGuid().ToString('N'))
    Install-PluginFiles $scripts @($files) $backup
    return
}
Assert-File $Shvdn3Reference 'Matching ScriptHookVDotNet3.dll reference'
Assert-File $Compiler '.NET Framework C# compiler (pass -Compiler explicitly if needed)'
$source = Join-Path $PSScriptRoot 'GTAVTelemetryServer.cs'
$reference = [Reflection.AssemblyName]::GetAssemblyName((Resolve-Path -LiteralPath $Shvdn3Reference).Path)
if ($reference.Name -ne 'ScriptHookVDotNet3') { throw 'Reference must be the actual ScriptHookVDotNet3 assembly, not a telemetry DLL.' }
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$dll = Join-Path $OutputDirectory 'GTAVTelemetryServer.dll'
& $Compiler /nologo /target:library /optimize+ /platform:anycpu "/out:$dll" "/reference:$Shvdn3Reference" /reference:System.Drawing.dll /reference:System.Web.Extensions.dll $source
if ($LASTEXITCODE -ne 0) { throw "GTA plugin compilation failed ($LASTEXITCODE)." }
$manifest = [ordered]@{
    schema_version = '1.0'; framework = '.NET Framework 4'; reference_version = $reference.Version.ToString()
    source_sha256 = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant()
    reference_sha256 = (Get-FileHash -LiteralPath $Shvdn3Reference -Algorithm SHA256).Hash.ToLowerInvariant()
    artifact_sha256 = (Get-FileHash -LiteralPath $dll -Algorithm SHA256).Hash.ToLowerInvariant()
    artifact = 'GTAVTelemetryServer.dll'
}
$manifest | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $OutputDirectory 'build-manifest.json')
if ($Deploy) {
    if (!$GameDirectory) { throw '-GameDirectory is required for deployment/rollback.' }
    $game = (Resolve-Path -LiteralPath $GameDirectory).Path
    foreach ($required in @('ScriptHookV.dll','ScriptHookVDotNet3.dll')) {
        Assert-File (Join-Path $game $required) 'Game prerequisite'
    }
    if (!(Test-Path -LiteralPath (Join-Path $game 'dinput8.dll')) -and !(Test-Path -LiteralPath (Join-Path $game 'xinput1_4.dll'))) { throw 'ASI loader missing in game root.' }
    if (!(Test-Path -LiteralPath (Join-Path $game 'ScriptHookVDotNet.asi')) -and !(Test-Path -LiteralPath (Join-Path $game 'ScriptHookVDotNet-Loader.asi'))) { throw 'SHVDN bootstrap missing in game root.' }
    if ((Get-FileHash -LiteralPath (Join-Path $game 'ScriptHookVDotNet3.dll')).Hash -ne $manifest.reference_sha256.ToUpperInvariant()) { throw 'Game SHVDN3 differs from compile reference.' }
    $scripts = Join-Path $game 'scripts'
    New-Item -ItemType Directory -Force -Path $scripts | Out-Null
    $target = Join-Path $scripts 'GTAVTelemetryServer.dll'
    $backup = Join-Path $game ('yinluren-plugin-backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss-ffff'))
    Install-PluginFiles $scripts @($dll) $backup
}
Write-Output "Built $dll; source/reference/artifact SHA-256 in build-manifest.json"

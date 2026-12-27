[CmdletBinding()]
param([string]$PythonInterpreter, [string]$VoiceModelDirectory, [string]$Shvdn3Reference, [switch]$ValidateOnly, [string]$PluginOutputDirectory, [switch]$CleanRelease)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$name = [string]([char]0x5f15) + [char]0x8def + [char]0x4eba
if (Test-Path -LiteralPath "dist\$name\.env") {
    Write-Warning "DO NOT DISTRIBUTE dist\$name - private .env exists! Use -CleanRelease."
}
if (!$VoiceModelDirectory) { $VoiceModelDirectory = Join-Path $PWD 'data/runtime/voice' }
function Test-VoiceModel([string]$Directory) {
    $lock = Get-Content -Raw -Encoding UTF8 -LiteralPath 'packaging/voice-model.sha256.json' | ConvertFrom-Json
    foreach ($file in @('encoder.int8.onnx','decoder.onnx','joiner.int8.onnx','tokens.txt')) {
        $path = Join-Path $Directory $file
        if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Offline ASR model incomplete: missing $path" }
        $expected = $lock.sha256.$file
        if (!$expected -or (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant() -ne $expected) {
            throw "Offline ASR model SHA-256 mismatch: $path (fixed version: $($lock.url))"
        }
    }
}
# Fail before environment creation, pip or PyInstaller.
Test-VoiceModel $VoiceModelDirectory
if (!$PythonInterpreter) {
    if (Test-Path -LiteralPath '.venv/Scripts/python.exe') { $PythonInterpreter = (Resolve-Path '.venv/Scripts/python.exe').Path }
    else {
        $command = Get-Command python -ErrorAction SilentlyContinue
        if (!$command) { throw 'No Python interpreter. Pass -PythonInterpreter with a working Python 3 executable.' }
        $PythonInterpreter = $command.Source
    }
}
& $PythonInterpreter -c 'import sys; assert sys.version_info >= (3, 11); print(sys.executable)'
if ($LASTEXITCODE) { throw "Python interpreter failed: $PythonInterpreter. Pass -PythonInterpreter explicitly." }
if ($Shvdn3Reference) { & ./games/gta5/mod/build_gtav_mod.ps1 -Shvdn3Reference $Shvdn3Reference }
if (Test-Path -LiteralPath 'games/gta5/mod/bin/GTAVTelemetryServer.dll') {
    $manifestPath = 'games/gta5/mod/bin/build-manifest.json'
    if (!(Test-Path -LiteralPath $manifestPath)) { throw 'Plugin DLL has no checksum manifest; rebuild it.' }
    $manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $manifestPath | ConvertFrom-Json
    if ($manifest.source_sha256 -ne (Get-FileHash 'games/gta5/mod/GTAVTelemetryServer.cs').Hash.ToLowerInvariant() -or
        $manifest.artifact_sha256 -ne (Get-FileHash 'games/gta5/mod/bin/GTAVTelemetryServer.dll').Hash.ToLowerInvariant()) {
        throw 'Plugin DLL/source checksum mismatch; rebuild against the matching SHVDN3 reference.'
    }
} else { Write-Warning 'Source-only plugin kit: compile with matching SHVDN3 before deploying to GTA.' }
function Copy-GtaPluginKit([string]$Destination) {
    $sourceRoot = (Resolve-Path -LiteralPath 'games/gta5/mod').Path
    $targetRoot = [IO.Path]::GetFullPath($Destination)
    if ($targetRoot -eq $sourceRoot -or $sourceRoot.StartsWith($targetRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Plugin output must be separate from the source tree.'
    }
    $files = @('GTAVTelemetryServer.cs', 'build_gtav_mod.ps1', 'DEPLOYMENT.md')
    if (Test-Path -LiteralPath (Join-Path $sourceRoot 'bin/GTAVTelemetryServer.dll')) {
        $files += @('bin/GTAVTelemetryServer.dll', 'bin/build-manifest.json')
    }
    # Stage and verify before replacing managed artifacts. Personal settings are never removed.
    $fresh = Join-Path 'build' ('plugin-kit-' + [guid]::NewGuid().ToString('N'))
    try {
        foreach ($file in $files) {
            $src = Join-Path $sourceRoot $file
            $dst = Join-Path $fresh $file
            New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
            Copy-Item -LiteralPath $src -Destination $dst -Force
            if ((Get-FileHash -Algorithm SHA256 -LiteralPath $src).Hash -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $dst).Hash) { throw "Plugin copy checksum mismatch: $file" }
        }
        if (Test-Path -LiteralPath $targetRoot) {
            # Only this dedicated plugin subtree is managed; .env and personal configs stay intact.
            Get-ChildItem -LiteralPath $targetRoot -Recurse -File | Where-Object {
                $_.Extension -in '.dll','.cs','.ps1' -or $_.Name -in 'build-manifest.json','DEPLOYMENT.md'
            } | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }
        }
        foreach ($file in $files) {
            $dst = Join-Path $targetRoot $file
            New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
            Copy-Item -LiteralPath (Join-Path $fresh $file) -Destination $dst -Force
            if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $sourceRoot $file)).Hash -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $dst).Hash) { throw "Plugin output checksum mismatch: $file" }
        }
        if ($files -notcontains 'bin/GTAVTelemetryServer.dll' -and (Get-ChildItem -LiteralPath $targetRoot -File -Recurse -Filter '*.dll')) { throw 'Source-only plugin output contains a DLL.' }
    } finally {
        $resolvedFresh = [IO.Path]::GetFullPath($fresh)
        $buildRoot = [IO.Path]::GetFullPath('build') + [IO.Path]::DirectorySeparatorChar
        if (!$resolvedFresh.StartsWith($buildRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid plugin staging path.' }
        if (Test-Path -LiteralPath $resolvedFresh) { Remove-Item -LiteralPath $resolvedFresh -Recurse -Force }
    }
}
if ($PluginOutputDirectory) { Copy-GtaPluginKit $PluginOutputDirectory }
if ($ValidateOnly) { Write-Output 'PASS: Python, fixed-version offline ASR model and available plugin checksums validated.'; return }
$py = '.\build\desktop-env\Scripts\python.exe'
if (!(Test-Path -LiteralPath $py)) {
    & $PythonInterpreter -m venv --without-pip build/desktop-env
    if ($LASTEXITCODE) { throw 'Build environment creation failed.' }
}
if (!(Test-Path '.\build\desktop-env\Lib\site-packages\PyInstaller') -or !(Test-Path '.\build\desktop-env\Lib\site-packages\jsonschema') -or !(Test-Path '.\build\desktop-env\Lib\site-packages\webview') -or !(Test-Path '.\build\desktop-env\Lib\site-packages\edge_tts') -or !(Test-Path '.\build\desktop-env\Lib\site-packages\miniaudio.py')) {
    & $PythonInterpreter -m pip --python $py install -r requirements.txt pyinstaller 'PyQt6==6.9.1' 'PyQt6-Qt6==6.9.1'
    if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
}
$env:PYINSTALLER_CONFIG_DIR = "$PWD\build\cache"
& $py -c 'from PyQt6.QtWidgets import QApplication; import webview, edge_tts, miniaudio'
if ($LASTEXITCODE) { throw 'Qt or pywebview runtime unavailable.' }
if (!(Test-Path 'assets\yinluren.ico')) {
    & $py tools/make_desktop_icon.py
    if ($LASTEXITCODE) { throw 'Icon generation failed.' }
}
# New staging artifact; preserve user settings, hot overrides and logs.
$stage = Join-Path 'build' ('stage-' + (Get-Date -Format 'yyyyMMdd-HHmmss-ffff'))
& $py -m PyInstaller --noconfirm --distpath $stage packaging/yinluren.spec
if ($LASTEXITCODE) { throw 'PyInstaller failed.' }
if ($CleanRelease) {
    & $py -X utf8 tools/desktop_release.py --stage "$stage\$name" --voice-model-directory $VoiceModelDirectory
    if ($LASTEXITCODE) { throw 'Clean release failed.' }
    Get-Item "dist\$name-release\$name.exe"
    return
}
$name = [string]([char]0x5f15) + [char]0x8def + [char]0x4eba
$out = "dist\$name"
New-Item -ItemType Directory -Force "$out\data\runtime\voice","$out\assets","$out\web_ui","$out\plugins\gta5" | Out-Null
Copy-Item "$stage\$name\*" $out -Recurse -Force
# Copy only reviewed public assets; keep private settings and logs in the development output.
foreach ($relative in (Get-Content -Encoding UTF8 -LiteralPath 'packaging/desktop-assets.txt')) {
    $path = Join-Path $out $relative
    New-Item -ItemType Directory -Force (Split-Path $path) | Out-Null
    Copy-Item -LiteralPath $relative -Destination $path -Force
}
Copy-GtaPluginKit "$out\plugins\gta5"
if (Test-Path -LiteralPath "$out\_internal\plugins\gta5") {
    # PyInstaller's bundled copy must not retain a DLL from a previous dist merge either.
    Copy-GtaPluginKit "$out\_internal\plugins\gta5"
}
Copy-Item .env.example $out -Force
Copy-Item assets/community.json,assets/yinluren.ico "$out\assets" -Force
foreach ($file in 'encoder.int8.onnx','decoder.onnx','joiner.int8.onnx','tokens.txt') {
    Copy-Item -LiteralPath (Join-Path $VoiceModelDirectory $file) -Destination "$out\data\runtime\voice" -Force
}
Test-VoiceModel "$out\data\runtime\voice"
Copy-Item packaging/voice-model.sha256.json "$out\data\runtime\voice\source.json" -Force
if (Test-Path -LiteralPath "$out\data\runtime\curated_evasion_routes.json") {
    Write-Warning "Existing runtime route override replaces default nine-route pack: $out\data\runtime\curated_evasion_routes.json (preserved)."
}
Get-Item "$out\$name.exe"

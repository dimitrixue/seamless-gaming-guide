param([switch]$CleanRelease)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$name = [string]([char]0x5f15) + [char]0x8def + [char]0x4eba
if (Test-Path -LiteralPath "dist\$name\.env") {
    Write-Warning "DO NOT DISTRIBUTE dist\$name - private .env exists! Use -CleanRelease."
}
$base = ".\.venv\Scripts\python.exe"
if (!(Test-Path $base)) { throw "Create .venv and install requirements.txt first." }
$py = ".\build\desktop-env\Scripts\python.exe"
if (!(Test-Path $py)) { & $base -m venv --without-pip build/desktop-env }
if (!(Test-Path ".\build\desktop-env\Lib\site-packages\PyInstaller") -or
    !(Test-Path ".\build\desktop-env\Lib\site-packages\jsonschema") -or
    !(Test-Path ".\build\desktop-env\Lib\site-packages\webview") -or
    !(Test-Path ".\build\desktop-env\Lib\site-packages\edge_tts") -or
    !(Test-Path ".\build\desktop-env\Lib\site-packages\miniaudio.py")) {
    & $base -m pip --python $py install -r requirements.txt pyinstaller "PyQt6==6.9.1" "PyQt6-Qt6==6.9.1"
    if ($LASTEXITCODE) { throw "Dependency installation failed" }
}
$env:PYINSTALLER_CONFIG_DIR = "$PWD\build\cache"
& $py -c "from PyQt6.QtWidgets import QApplication; import webview, edge_tts, miniaudio"
if ($LASTEXITCODE) { throw "Qt or pywebview runtime unavailable" }
if (!(Test-Path "assets\yinluren.ico")) {
    & $py tools/make_desktop_icon.py
    if ($LASTEXITCODE) { throw "Icon generation failed" }
}
# Stage the bundle separately so a rebuild never deletes user settings or logs.
& $py -m PyInstaller --noconfirm --distpath build/stage packaging/yinluren.spec
if ($LASTEXITCODE) { throw "PyInstaller failed" }
if ($CleanRelease) {
    & $py -X utf8 tools/desktop_release.py
    if ($LASTEXITCODE) { throw "Clean release failed" }
    Get-Item "dist\$name-release\$name.exe"
    return
}
$out = "dist\$name"
New-Item -ItemType Directory -Force "$out\data\runtime\voice","$out\assets","$out\web_ui" | Out-Null
Copy-Item "build\stage\$name\*" $out -Recurse -Force
foreach ($tree in "games","schemas","skills") {
    Get-ChildItem $tree -File -Recurse | Where-Object { $_.Extension -in ".json",".py",".lua",".md" } | ForEach-Object {
        $path = Join-Path $out (Resolve-Path $_.FullName -Relative)
        New-Item -ItemType Directory -Force (Split-Path $path) | Out-Null
        Copy-Item -LiteralPath $_.FullName -Destination $path -Force
    }
}
Copy-Item "web_ui\*" "$out\web_ui" -Recurse -Force
Copy-Item .env.example $out -Force
Copy-Item assets/community.json "$out\assets" -Force
Copy-Item assets/yinluren.ico "$out\assets" -Force
foreach ($file in "encoder.int8.onnx","decoder.onnx","joiner.int8.onnx","tokens.txt") {
    if (Test-Path "data/runtime/voice/$file") {
        Copy-Item "data/runtime/voice/$file" "$out\data\runtime\voice" -Force
    }
}
Get-Item "$out\$name.exe"

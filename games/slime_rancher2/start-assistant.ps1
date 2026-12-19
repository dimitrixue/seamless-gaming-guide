param([string]$Python = '')
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
if (-not $Python) { $Python = Join-Path $repo '.venv/Scripts/python.exe' }
if (-not (Test-Path -LiteralPath $Python)) { throw 'Install root requirements.txt into .venv first.' }
Start-Process -FilePath $Python -ArgumentList @('-m','games.slime_rancher2.tools.launch_live_guide') -WorkingDirectory $repo -WindowStyle Hidden
Write-Output 'Unified guide started. Use your configured guide key; F1 voice; F2 fade; Alt+H collectibles; F9 ask; F10 toggle. Logs: data/runtime/sr2-unified-*.log'
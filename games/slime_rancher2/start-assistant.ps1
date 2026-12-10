param([string]$Python = '')

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$port = 43128
$bridgeOptions = @()
try {
  $legacy = Invoke-RestMethod 'http://127.0.0.1:43127/v1/health' -TimeoutSec 1
  if ($legacy.ok -ne $true) { throw 'Unknown service on the plugin port.' }
}
catch {
  $port = 43127
  $bridgeOptions = @('--direct')
}

function Test-Assistant {
  try {
    $theme = Invoke-RestMethod "http://127.0.0.1:$port/sr2/theme" -TimeoutSec 1
    return $theme.theme_id -eq 'slime_rancher2_rainbow_pastel'
  }
  catch { return $false }
}

if (-not (Test-Assistant)) {
  if (-not $Python) {
    $venvPython = Join-Path $repo '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPython) { $Python = $venvPython }
    else { $Python = (Get-Command python.exe -ErrorAction Stop).Source }
  }
  $runtime = Join-Path $repo 'data\runtime'
  New-Item -ItemType Directory -Path $runtime -Force | Out-Null
  $log = Join-Path $runtime 'sr2-assistant.stderr.log'
  $stdout = Join-Path $runtime 'sr2-assistant.stdout.log'
  $argsForPython = @('-m', 'games.slime_rancher2.bridge') + $bridgeOptions
  $server = Start-Process -FilePath $Python -ArgumentList $argsForPython -WorkingDirectory $repo -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $log -PassThru
  for ($attempt = 0; $attempt -lt 20; $attempt++) {
    if (Test-Assistant) { break }
    if ($server.HasExited) { throw "SR2 service failed to start. See $log" }
    Start-Sleep -Milliseconds 200
  }
  if (-not (Test-Assistant)) { throw "SR2 service did not respond. See $log" }
}

$overlay = Join-Path $PSScriptRoot 'overlay.ps1'
$hostPath = (Get-Command powershell.exe -ErrorAction Stop).Source
$overlayLog = Join-Path $repo 'data\runtime\sr2-overlay.stderr.log'
New-Item -ItemType Directory -Path (Split-Path $overlayLog) -Force | Out-Null
$stopPath = Join-Path $repo 'data\runtime\sr2-overlay.stop'
Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
$watcher = Join-Path $PSScriptRoot 'watch-assistant.ps1'
$watcherPath = [IO.Path]::GetFullPath($watcher)
$runningWatcher = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -and $_.CommandLine.Contains($watcherPath) } | Select-Object -First 1
if (-not $runningWatcher) {
  Start-Process -FilePath $hostPath -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $watcher), '-Port', $port) `
    -WorkingDirectory $repo -WindowStyle Hidden | Out-Null
}
$heartbeat = Join-Path $repo 'data\runtime\sr2-overlay.heartbeat'
$settingsPath = Join-Path $repo 'data\runtime\sr2-overlay-settings.json'
$activeHotkey = $null
for ($attempt = 0; $attempt -lt 30; $attempt++) {
  if ((Test-Path -LiteralPath $heartbeat) -and ((Get-Date).ToUniversalTime() - (Get-Item -LiteralPath $heartbeat).LastWriteTimeUtc).TotalSeconds -lt 8) {
    try { $activeHotkey = (Get-Content -LiteralPath $settingsPath -Raw -Encoding UTF8 | ConvertFrom-Json).active_hotkey } catch { }
    if ($activeHotkey) { break }
  }
  Start-Sleep -Milliseconds 350
}
if (-not $activeHotkey) { throw "The overlay is not responding. See $overlayLog and data/runtime/sr2-overlay-watchdog.log" }
Write-Output "SR2 assistant ready at http://127.0.0.1:$port. Press $activeHotkey. Watchdog will restart it if it exits."

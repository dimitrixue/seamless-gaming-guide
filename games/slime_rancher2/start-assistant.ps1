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
$overlayProcess = Start-Process -FilePath $hostPath -ArgumentList @('-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $overlay), '-Port', $port) -WorkingDirectory $repo -WindowStyle Hidden -RedirectStandardError $overlayLog -PassThru
if ($overlayProcess.WaitForExit(1500)) { throw "SR2 overlay failed to start. See $overlayLog" }
Write-Output "SR2 assistant ready at http://127.0.0.1:$port. Preferred hotkey Alt+X (automatic fallback if occupied)."

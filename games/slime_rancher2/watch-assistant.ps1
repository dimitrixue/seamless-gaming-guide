param([ValidateRange(1, 65535)][int]$Port = 43127)

$ErrorActionPreference = 'Stop'
$runtime = Join-Path $PSScriptRoot '../../data/runtime'
$runtime = [IO.Path]::GetFullPath($runtime)
$lockPath = Join-Path $runtime 'sr2-overlay-watchdog.lock'
$stopPath = Join-Path $runtime 'sr2-overlay.stop'
$heartbeatPath = Join-Path $runtime 'sr2-overlay.heartbeat'
$watchLog = Join-Path $runtime 'sr2-overlay-watchdog.log'
$overlay = Join-Path $PSScriptRoot 'overlay.ps1'
$hostPath = (Get-Command powershell.exe -ErrorAction Stop).Source
$lock = $null
$child = $null

function Write-WatchLog([string]$Message) {
  try { Add-Content -LiteralPath $watchLog -Value (([DateTime]::Now.ToString('s')) + ' ' + $Message) -Encoding UTF8 } catch { }
}

try {
  New-Item -ItemType Directory -Path $runtime -Force | Out-Null
  try {
    $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
  } catch [IO.IOException] { exit 0 }

  while ($true) {
    if (Test-Path -LiteralPath $stopPath) {
      if ($child -and -not $child.HasExited) { Stop-Process -Id $child.Id -ErrorAction SilentlyContinue }
      Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
      Write-WatchLog 'Stopped by the user.'
      break
    }

    if (-not $child -or $child.HasExited) {
      if ($child) { Write-WatchLog "Overlay exited with code $($child.ExitCode); restarting." }
      Remove-Item -LiteralPath $heartbeatPath -Force -ErrorAction SilentlyContinue
      $stderr = Join-Path $runtime 'sr2-overlay.stderr.log'
      $stdout = Join-Path $runtime 'sr2-overlay.stdout.log'
      $child = Start-Process -FilePath $hostPath -ArgumentList @(
        '-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $overlay), '-Port', $Port
      ) -WorkingDirectory (Join-Path $PSScriptRoot '../..') -WindowStyle Hidden `
        -RedirectStandardError $stderr -RedirectStandardOutput $stdout -PassThru
      Write-WatchLog "Started overlay PID $($child.Id)."
    }

    if ($child -and -not $child.HasExited) {
      $age = 0.0
      if (Test-Path -LiteralPath $heartbeatPath) {
        $age = ([DateTime]::UtcNow - (Get-Item -LiteralPath $heartbeatPath).LastWriteTimeUtc).TotalSeconds
      } else {
        $age = ([DateTime]::UtcNow - $child.StartTime.ToUniversalTime()).TotalSeconds
      }
      if ($age -gt 15) {
        Write-WatchLog "Overlay heartbeat stalled for $([Math]::Round($age, 1)) seconds; restarting PID $($child.Id)."
        Stop-Process -Id $child.Id -ErrorAction SilentlyContinue
        $child.WaitForExit(2000) | Out-Null
        $child = $null
      }
    }
    Start-Sleep -Milliseconds 700
  }
}
catch {
  Write-WatchLog ("Watchdog error: " + $_.Exception.GetType().Name)
}
finally {
  if ($lock) { $lock.Dispose() }
}

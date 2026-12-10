param([int]$Port = 43127)
$ErrorActionPreference = 'Stop'
$overlayPath = Join-Path $PSScriptRoot 'overlay.ps1'
$testRuntime = Join-Path $PSScriptRoot ('../../data/runtime/lifecycle-' + [Guid]::NewGuid().ToString('N'))
$testRuntime = [IO.Path]::GetFullPath($testRuntime)
New-Item -ItemType Directory -Path $testRuntime -Force | Out-Null

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class OverlayLifecycleMessages {
  [DllImport("user32.dll")]
  public static extern IntPtr SendMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
}
'@

function Assert-Lifecycle([bool]$Condition, [string]$Message) {
  if (-not $Condition) { throw $Message }
}

function Invoke-LifecycleChecks {
  $originalHandle = $handle
  for ($cycle = 0; $cycle -lt 12; $cycle++) {
    [void][OverlayLifecycleMessages]::SendMessage($handle, 0x0312, [IntPtr]1, [IntPtr]::Zero)
    Assert-Lifecycle $window.IsVisible "Failed to show on cycle $cycle"
    switch ($cycle % 4) {
      0 { [void][OverlayLifecycleMessages]::SendMessage($handle, 0x0312, [IntPtr]1, [IntPtr]::Zero) }
      1 { $window.FindName('HideGuide').RaiseEvent([Windows.RoutedEventArgs]::new([Windows.Controls.Button]::ClickEvent)) }
      2 { $window.Close() } # OS close / Alt+F4 path must cancel close and hide.
      3 { [void][OverlayLifecycleMessages]::SendMessage($handle, 0x0312, [IntPtr]2, [IntPtr]::Zero) }
    }
    Assert-Lifecycle (-not $window.IsVisible) "Failed to hide on cycle $cycle"
    Assert-Lifecycle (-not $source.IsDisposed) "Hide disposed the hotkey window on cycle $cycle"
    Assert-Lifecycle (-not (Test-Path -LiteralPath $stopPath)) "Hide stopped the watchdog on cycle $cycle"
    Assert-Lifecycle (([Windows.Interop.WindowInteropHelper]::new($window).EnsureHandle()) -eq $originalHandle) 'Window handle changed'
  }
  $script:trayIcon.ContextMenuStrip.Items[0].PerformClick()
  Assert-Lifecycle $window.IsVisible 'Tray show did not reopen the window'
  $script:trayIcon.ContextMenuStrip.Items[1].PerformClick()
  Assert-Lifecycle (-not $window.IsVisible) 'Tray hide did not hide the window'
  $script:trayIcon.ContextMenuStrip.Items[3].PerformClick()
  Assert-Lifecycle $script:exitRequested 'Tray exit did not request explicit shutdown'
  Assert-Lifecycle (Test-Path -LiteralPath $stopPath) 'Tray exit did not stop the watchdog'
  'PASS: 12 show/hide cycles via actual WM_HOTKEY, X button, OS close and legacy key; stable window handle; tray show/hide/exit.'
}

$code = Get-Content -LiteralPath $overlayPath -Raw -Encoding UTF8
# Isolate all test settings/heartbeat/shutdown markers from the real watchdog.
$code = $code.Replace('Join-Path $PSScriptRoot ''../../data/runtime/sr2-overlay-settings.json''', ("'" + (Join-Path $testRuntime 'sr2-overlay-settings.json').Replace("'", "''") + "'"))
$code = $code.Replace('Join-Path $PSScriptRoot ''../../data/runtime''', ("'" + $testRuntime.Replace("'", "''") + "'"))
$code = $code.Replace('$PSScriptRoot', ("'" + $PSScriptRoot.Replace("'", "''") + "'"))
$code = $code.Replace('[Windows.Threading.Dispatcher]::Run()', 'Invoke-LifecycleChecks')
. ([scriptblock]::Create($code)) -Port $Port

param(
  [ValidateRange(1, 65535)][int]$Port = 43128,
  [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class GuideHotkey {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool RegisterHotKey(IntPtr window, int id, uint modifiers, uint key);

    [DllImport("user32.dll")]
    public static extern bool UnregisterHotKey(IntPtr window, int id);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr window);
}
"@

$baseUrl = "http://127.0.0.1:$Port"
$window = [Windows.Markup.XamlReader]::Parse((Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot 'overlay.xaml')))
if ($ValidateOnly) { return }

$shell = $window.FindName('Shell')
$stateLabel = $window.FindName('State')
$question = $window.FindName('Question')
$cards = $window.FindName('Cards')
$script:submittedQuery = ''
$script:returnFocus = [IntPtr]::Zero
$script:labels = @{ direction = '方向提示'; approach = '方法与材料'; walkthrough = '完整步骤' }

function Read-GuideJson([string]$Path) {
  $request = [System.Net.HttpWebRequest]::Create($baseUrl + $Path)
  $request.Proxy = $null
  $request.Timeout = 700
  $request.ReadWriteTimeout = 700
  $response = $request.GetResponse()
  try {
    $reader = [IO.StreamReader]::new($response.GetResponseStream(), [Text.Encoding]::UTF8)
    try { return ($reader.ReadToEnd() | ConvertFrom-Json) }
    finally { $reader.Dispose() }
  }
  finally { $response.Dispose() }
}

function Theme-Color([string]$Value) {
  if ($Value -match '^rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)$') {
    $alpha = [double]::Parse($Matches[4], [Globalization.CultureInfo]::InvariantCulture)
    return [Windows.Media.Color]::FromArgb([byte]($alpha * 255), [byte]$Matches[1], [byte]$Matches[2], [byte]$Matches[3])
  }
  return [Windows.Media.ColorConverter]::ConvertFromString($Value)
}

$theme = Read-GuideJson '/sr2/theme'
$tokens = @{ Border = 'border'; Surface = 'surface'; Text = 'text_primary'; Muted = 'text_muted'; Accent = 'accent' }
foreach ($token in $tokens.Keys) {
  $window.Resources[$token] = [Windows.Media.SolidColorBrush]::new((Theme-Color $theme.palette.($tokens[$token])))
}
$shell.Background = [Windows.Media.SolidColorBrush]::new((Theme-Color $theme.palette.background))
$shell.CornerRadius = [Windows.CornerRadius]::new($theme.overlay.corner_radius_px)
$shell.BorderThickness = [Windows.Thickness]::new($theme.overlay.border_width_px)
$font = $theme.typography.font_family -replace '"', ''
$window.FontFamily = [Windows.Media.FontFamily]::new($font)

function Add-Label($Parent, [string]$Text, [int]$Size = 14, [string]$Color = 'Text') {
  $label = [Windows.Controls.TextBlock]::new()
  $label.Text = $Text
  $label.FontSize = $Size
  $label.Foreground = $window.Resources[$Color]
  $label.TextWrapping = [Windows.TextWrapping]::Wrap
  $label.Margin = [Windows.Thickness]::new(0, 0, 0, 5)
  [void]$Parent.Children.Add($label)
}

function Update-State {
  try {
    $data = Read-GuideJson '/sr2/state'
    $frame = $data.frame
    if (-not $data.live -or -not $frame.capabilities.position) {
      $stateLabel.Text = '等待载入存档 · 仍可搜索攻略'
      return
    }
    $location = $frame.pose.position
    $text = '位置 {0:F0}, {1:F0}, {2:F0}' -f $location.x, $location.y, $location.z
    if ($frame.capabilities.vacpack_inventory) {
      $text += '  ·  背包已同步'
    }
    if ($frame.capabilities.economy) {
      $text += '  ·  Newbucks ' + $frame.economy.currencies.newbucks
    }
    $stateLabel.Text = $text
  }
  catch { $stateLabel.Text = '本机助手服务未连接' }
}

function Show-Results([string]$Level = 'direction', [string]$EntryId = '') {
  $cards.Children.Clear()
  if (-not $script:submittedQuery) {
    Add-Label $cards '输入材料、装备或卡住的目标。' 14 'Muted'
    return
  }
  try {
    $encoded = [Uri]::EscapeDataString($script:submittedQuery)
    $response = Read-GuideJson "/sr2/search?q=$encoded&level=$Level&entry=$EntryId"
  }
  catch {
    Add-Label $cards '本机查询暂不可用。' 14 'Muted'
    return
  }

  if (-not $response.results) {
    Add-Label $cards '暂未收录这个问题。可以试试物品英文名。' 14 'Muted'
    return
  }
  foreach ($item in $response.results) {
    $card = [Windows.Controls.StackPanel]::new()
    $card.Margin = [Windows.Thickness]::new(0, 0, 0, 10)
    Add-Label $card $item.name 16 'Accent'
    Add-Label $card $item.verification 11 'Muted'
    Add-Label $card ($script:labels[$Level] + ' · ' + $item.message)

    foreach ($material in $item.materials) {
      $line = $material.name
      if ($null -ne $material.required) { $line += '  ×' + $material.required }
      if ($null -ne $material.in_vacpack) { $line += '  ·  背包 ' + $material.in_vacpack }
      elseif ($material.kind -ne 'currency') { $line += '  ·  背包未知' }
      Add-Label $card $line 12
    }
    if ($item.inventory_note) { Add-Label $card $item.inventory_note 11 'Muted' }
    foreach ($reference in $item.sources) { Add-Label $card ('来源 · ' + $reference.label) 11 'Muted' }

    if ($Level -ne 'walkthrough') {
      $next = [Windows.Controls.Button]::new()
      $nextLevel = if ($Level -eq 'direction') { 'approach' } else { 'walkthrough' }
      $next.Tag = @{ level = $nextLevel; id = $item.id }
      $next.Content = '查看' + $script:labels[$nextLevel]
      $next.HorizontalAlignment = [Windows.HorizontalAlignment]::Left
      $next.Add_Click({ param($sender, $eventArgs) Show-Results $sender.Tag.level $sender.Tag.id })
      [void]$card.Children.Add($next)
    }
    [void]$cards.Children.Add($card)
  }
}

function Submit-Question {
  $script:submittedQuery = $question.Text.Trim()
  Show-Results
}

function Hide-Guide {
  $window.Hide()
  if ($script:returnFocus -ne [IntPtr]::Zero) { [void][GuideHotkey]::SetForegroundWindow($script:returnFocus) }
}

$window.FindName('Search').Add_Click({ Submit-Question })
$window.FindName('HideGuide').Add_Click({ Hide-Guide })
foreach ($name in ('Resource', 'Recipe', 'Goal')) {
  $window.FindName($name).Add_Click({
    param($sender, $eventArgs)
    $question.Text = [string]$sender.Content
    Submit-Question
  })
}
$window.Add_PreviewKeyDown({
  param($sender, $eventArgs)
  switch ($eventArgs.Key) {
    'Escape' { Hide-Guide; $eventArgs.Handled = $true }
    'Return' {
      if ($question.IsKeyboardFocused) { Submit-Question; $eventArgs.Handled = $true }
    }
  }
})
$timer = [Windows.Threading.DispatcherTimer]::new()
$timer.Interval = [TimeSpan]::FromSeconds(1)
$timer.Add_Tick({ if ($window.IsVisible) { Update-State } })

$handle = [Windows.Interop.WindowInteropHelper]::new($window).EnsureHandle()
$source = [Windows.Interop.HwndSource]::FromHwnd($handle)
$hook = [Windows.Interop.HwndSourceHook]{
  param($hwnd, $message, $wParam, $lParam, [ref]$handled)
  if ($message -eq 0x0312) {
    switch ($wParam.ToInt32()) {
      1 {
        if ($window.IsVisible) { Hide-Guide }
        else {
          $script:returnFocus = [GuideHotkey]::GetForegroundWindow()
          $area = [Windows.SystemParameters]::WorkArea
          $window.Left = $area.Right - $window.Width - 26
          $window.Top = $area.Top + 26
          Update-State
          $window.Show()
          [void]$window.Activate()
          [void]$question.Focus()
        }
      }
      2 { $window.Close() }
    }
    $handled.Value = $true
  }
  return [IntPtr]::Zero
}
$source.AddHook($hook)

try {
  $modifiers = 0x4006
  if (-not [GuideHotkey]::RegisterHotKey($handle, 1, $modifiers, 0x47) -or
      -not [GuideHotkey]::RegisterHotKey($handle, 2, $modifiers, 0x51)) {
    throw 'Ctrl+Shift+G or Ctrl+Shift+Q is already in use. Close the other hotkey host and retry.'
  }
  $window.Add_Closed({ [Windows.Threading.Dispatcher]::CurrentDispatcher.BeginInvokeShutdown('Normal') })
  Show-Results
  $timer.Start()
  [Windows.Threading.Dispatcher]::Run()
}
finally {
  $timer.Stop()
  [void][GuideHotkey]::UnregisterHotKey($handle, 1)
  [void][GuideHotkey]::UnregisterHotKey($handle, 2)
}

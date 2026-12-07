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
$script:mapPanels = @()
$script:currentMapView = $false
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
    if ($data.region) { $text = $data.region + ' · ' + $text }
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

function Update-Map($Panel) {
  $hostPanel = $Panel.Host
  $hostPanel.Children.Clear()
  try {
    $map = (Read-GuideJson $Panel.Path).map
    if (-not $map) { return }
    if ($map.status -ne 'ready') {
      $message = switch ($map.status) {
        'survey_pending' { '这个区域还没有完成地图校准。' }
        'outside_survey' { '你已离开地图核验范围。' }
        'other_region' { '到达目标区域后可查看地图标记。' }
        'target_pending' { '这一层暂无已核验的标记。' }
        default { '等待确认游戏内区域。' }
      }
      Add-Label $hostPanel $message 12 'Muted'
      return
    }
    if ($Panel.ImagePath -ne $map.image) {
      $bitmap = [Windows.Media.Imaging.BitmapImage]::new([Uri]($baseUrl + $map.image))
      $Panel.ImagePath = $map.image
      $Panel.Bitmap = $bitmap
    }
    $width = [Math]::Min(345.0, 215.0 * $map.width / $map.height)
    $height = $width * $map.height / $map.width
    $canvas = [Windows.Controls.Canvas]::new()
    $canvas.Width = $width
    $canvas.Height = $height
    $canvas.ClipToBounds = $true
    $canvas.Margin = [Windows.Thickness]::new(0, 5, 0, 7)
    $image = [Windows.Controls.Image]::new()
    $image.Source = $Panel.Bitmap
    $image.Width = $width
    $image.Height = $height
    [void]$canvas.Children.Add($image)
    $centers = @{}
    foreach ($target in $map.targets) {
      if ($target.kind -eq 'area') {
        $shape = [Windows.Shapes.Polygon]::new()
        $shape.Fill = [Windows.Media.SolidColorBrush]::new([Windows.Media.Color]::FromArgb(75, 255, 117, 181))
        $shape.Stroke = $window.Resources['Accent']
        $shape.StrokeThickness = 2
        foreach ($point in $target.points) {
          $shape.Points.Add([Windows.Point]::new(($point[0] * $width), ($point[1] * $height)))
        }
        [void]$canvas.Children.Add($shape)
      } else {
        $centers[$target.id] = $target.points[0]
      }
    }
    foreach ($link in $map.links) {
      $from = $centers[$link[0]]
      $to = $centers[$link[1]]
      if ($null -eq $from -or $null -eq $to) { continue }
      $line = [Windows.Shapes.Line]::new()
      $line.X1 = $from[0] * $width
      $line.Y1 = $from[1] * $height
      $line.X2 = $to[0] * $width
      $line.Y2 = $to[1] * $height
      $line.Stroke = $window.Resources['Accent']
      $line.StrokeThickness = 2
      $line.StrokeDashArray = [Windows.Media.DoubleCollection]::new([double[]]@(3, 2))
      [void]$canvas.Children.Add($line)
    }
    $dots = @($centers.GetEnumerator() | ForEach-Object { @{ XY = $_.Value; Color = 'Accent' } })
    $dots += @{ XY = $map.player; Color = 'Border' }
    foreach ($point in $dots) {
      $dot = [Windows.Shapes.Ellipse]::new()
      $dot.Width = 10
      $dot.Height = 10
      $dot.Fill = $window.Resources[$point.Color]
      $dot.Stroke = [Windows.Media.Brushes]::White
      [Windows.Controls.Canvas]::SetLeft($dot, ($point.XY[0] * $width - 5))
      [Windows.Controls.Canvas]::SetTop($dot, ($point.XY[1] * $height - 5))
      [void]$canvas.Children.Add($dot)
    }
    [void]$hostPanel.Children.Add($canvas)
    $legend = $map.region + ' · 蓝点是你'
    if ($map.targets.Count -gt 0) { $legend += ' · 粉色是目标' }
    Add-Label $hostPanel $legend 11 'Muted'
    foreach ($target in $map.targets) {
      $caption = $target.label
      if ($target.direction) { $caption += ' · ' + $target.direction }
      if ($null -ne $target.height_delta -and [Math]::Abs($target.height_delta) -ge 3) {
        $caption += ' · 有高度差'
      }
      Add-Label $hostPanel $caption 11 'Muted'
    }
  } catch {
    Add-Label $hostPanel '地图暂不可用。' 12 'Muted'
  }
}

function Show-CurrentMap {
  $script:currentMapView = $true
  $cards.Children.Clear()
  $hostPanel = [Windows.Controls.StackPanel]::new()
  [void]$cards.Children.Add($hostPanel)
  $panel = @{ Host = $hostPanel; Path = '/sr2/map/current'; ImagePath = ''; Bitmap = $null }
  $script:mapPanels = @($panel)
  Update-Map $panel
}

function Show-Results([string]$Level = 'direction', [string]$EntryId = '', [bool]$Confirmed = $false) {
  $script:currentMapView = $false
  $cards.Children.Clear()
  $script:mapPanels = @()
  if (-not $script:submittedQuery -and -not $EntryId) {
    Add-Label $cards '输入材料、装备或卡住的目标。' 14 'Muted'
    return
  }
  try {
    $encoded = [Uri]::EscapeDataString($script:submittedQuery)
    $response = Read-GuideJson "/sr2/search?q=$encoded&level=$Level&entry=$EntryId&confirmed=$([int]$Confirmed)"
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
    if ($item.verification) { Add-Label $card $item.verification 11 'Muted' }
    Add-Label $card ($script:labels[$Level] + ' · ' + $item.message)
    foreach ($prerequisite in $item.prerequisites) { Add-Label $card $prerequisite 12 'Muted' }

    foreach ($material in $item.materials) {
      $line = $material.name
      if ($null -ne $material.required) { $line += '  ×' + $material.required }
      if ($null -ne $material.in_vacpack) { $line += '  ·  背包 ' + $material.in_vacpack }
      elseif ($material.kind -ne 'currency') { $line += '  ·  背包未知' }
      Add-Label $card $line 12
      if ($material.guide_id) {
        $materialButton = [Windows.Controls.Button]::new()
        $materialButton.Content = '查看' + $material.name + '的来源'
        $materialButton.Tag = $material.guide_id
        $materialButton.HorizontalAlignment = [Windows.HorizontalAlignment]::Left
        $materialButton.Add_Click({
          param($sender, $eventArgs)
          $question.Clear()
          $script:submittedQuery = ''
          Show-Results 'direction' $sender.Tag
        })
        [void]$card.Children.Add($materialButton)
      }
    }
    if ($item.inventory_note) { Add-Label $card $item.inventory_note 11 'Muted' }
    foreach ($reference in $item.sources) { Add-Label $card ('来源 · ' + $reference.label) 11 'Muted' }

    if ($Level -ne 'direction' -and -not $item.confirmation) {
      $mapHost = [Windows.Controls.StackPanel]::new()
      [void]$card.Children.Add($mapHost)
      $panel = @{
        Host = $mapHost
        Path = "/sr2/map/$($item.id)?level=$Level&confirmed=$([int]$Confirmed)"
        ImagePath = ''
        Bitmap = $null
      }
      $script:mapPanels += $panel
      Update-Map $panel
    }
    if ($item.confirmation -or $Level -ne 'walkthrough') {
      $next = [Windows.Controls.Button]::new()
      $nextLevel = if ($Level -eq 'direction') { 'approach' } else { 'walkthrough' }
      $next.Tag = @{ level = $nextLevel; id = $item.id; confirmed = $Confirmed }
      if ($item.confirmation) {
        $next.Content = $item.confirmation
        $next.Tag.level = 'direction'
        $next.Tag.confirmed = $true
      } else { $next.Content = '查看' + $script:labels[$nextLevel] }
      $next.HorizontalAlignment = [Windows.HorizontalAlignment]::Left
      $next.Add_Click({ param($sender, $eventArgs) Show-Results $sender.Tag.level $sender.Tag.id $sender.Tag.confirmed })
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
$window.FindName('CurrentMap').Add_Click({ Show-CurrentMap })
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
$timer.Add_Tick({
  if ($window.IsVisible) {
    Update-State
    foreach ($panel in $script:mapPanels) { Update-Map $panel }
  }
})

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
          foreach ($panel in $script:mapPanels) { Update-Map $panel }
          $window.ShowActivated = -not $script:currentMapView
          $window.Show()
          if (-not $script:currentMapView) {
            [void]$window.Activate()
            [void]$question.Focus()
          }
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
  Show-CurrentMap
  $timer.Start()
  [Windows.Threading.Dispatcher]::Run()
}
finally {
  $timer.Stop()
  [void][GuideHotkey]::UnregisterHotKey($handle, 1)
  [void][GuideHotkey]::UnregisterHotKey($handle, 2)
}

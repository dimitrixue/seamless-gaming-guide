param(
  [ValidateRange(1, 65535)][int]$Port = 43128,
  [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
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
$script:podProfile = '默认存档'
$script:includeOpenedPods = $false
$script:podDistanceLabels = @{}
$script:podView = $false
$script:podLevel = 'direction'
$script:selectedPod = ''
$script:podRenderKey = ''
$navigation = $window.FindName('Navigation')
$navigationTitle = $window.FindName('NavigationTitle')
$navigationDistance = $window.FindName('NavigationDistance')
$navigationNote = $window.FindName('NavigationNote')
$directionArrow = $window.FindName('DirectionArrow')
$arrowRotation = $window.FindName('ArrowRotation')
$hotkeyHint = $window.FindName('HotkeyHint')
$settingsPath = Join-Path $PSScriptRoot '../../data/runtime/sr2-overlay-settings.json'
$runtimePath = Join-Path $PSScriptRoot '../../data/runtime'
$heartbeatPath = Join-Path $runtimePath 'sr2-overlay.heartbeat'
$stopPath = Join-Path $runtimePath 'sr2-overlay.stop'
$hotkeyLogPath = Join-Path $runtimePath 'sr2-hotkey-events.log'
$script:lastHeartbeat = [DateTime]::MinValue
$script:activeHotkey = ''
$script:preferredHotkey = 'Alt + X'
$script:exitRequested = $false
$script:trayIcon = $null
try {
  if (Test-Path -LiteralPath $settingsPath) {
    $settings = Get-Content -LiteralPath $settingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($settings.active_hotkey -in @('Alt + X', 'Ctrl + Alt + X', 'Alt + Z')) {
      $script:preferredHotkey = $settings.active_hotkey
    }
    if ($settings.profile -is [string] -and $settings.profile.Trim().Length -ge 1 -and $settings.profile.Length -le 64) {
      $script:podProfile = $settings.profile.Trim()
    }
  }
} catch { }
$script:returnFocus = [IntPtr]::Zero
$script:labels = @{ direction = '方向提示'; approach = '方法与材料'; walkthrough = '完整步骤' }

function Read-GuideJson([string]$Path, [string]$Method = 'GET', $Body = $null) {
  $request = [System.Net.HttpWebRequest]::Create($baseUrl + $Path)
  $request.Proxy = $null
  $request.Timeout = 700
  $request.ReadWriteTimeout = 700
  $request.Method = $Method
  if ($null -ne $Body) {
    $bytes = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Compress))
    $request.ContentType = 'application/json; charset=utf-8'
    $request.ContentLength = $bytes.Length
    $stream = $request.GetRequestStream()
    try { $stream.Write($bytes, 0, $bytes.Length) }
    finally { $stream.Dispose() }
  }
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
    if ($map.image -and $Panel.ImagePath -ne $map.image) {
      $bitmap = [Windows.Media.Imaging.BitmapImage]::new([Uri]($baseUrl + $map.image))
      $Panel.ImagePath = $map.image
      $Panel.Bitmap = $bitmap
    }
    $mapHeight = if ($map.kind -eq 'compass') { 150.0 } else { 215.0 }
    $width = [Math]::Min(345.0, $mapHeight * $map.width / $map.height)
    $height = $width * $map.height / $map.width
    $canvas = [Windows.Controls.Canvas]::new()
    $canvas.Width = $width
    $canvas.Height = $height
    $canvas.ClipToBounds = $true
    $canvas.Margin = [Windows.Thickness]::new(0, 5, 0, 7)
    if ($map.kind -eq 'compass') {
      $canvas.Background = $window.Resources['Surface']
      foreach ($axis in @(0,1)) {
        $line = [Windows.Shapes.Line]::new()
        $line.X1 = if ($axis -eq 0) { $width / 2 } else { 0 }
        $line.X2 = if ($axis -eq 0) { $width / 2 } else { $width }
        $line.Y1 = if ($axis -eq 0) { 0 } else { $height / 2 }
        $line.Y2 = if ($axis -eq 0) { $height } else { $height / 2 }
        $line.Stroke = $window.Resources['Muted']
        $line.Opacity = 0.4
        [void]$canvas.Children.Add($line)
      }
      $north = [Windows.Controls.TextBlock]::new()
      $north.Text = '+Z ↑'
      $north.Foreground = $window.Resources['Muted']
      [Windows.Controls.Canvas]::SetLeft($north, $width / 2 + 6)
      [void]$canvas.Children.Add($north)
    } elseif ($map.image) {
      $image = [Windows.Controls.Image]::new()
      $image.Source = $Panel.Bitmap
      $image.Width = $width
      $image.Height = $height
      [void]$canvas.Children.Add($image)
    }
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
    $legend = $(if ($map.display_region) { $map.display_region } else { $map.region }) + ' · 蓝点是你'
    if ($map.targets.Count -gt 0) { $legend += ' · 粉色是目标' }
    Add-Label $hostPanel $legend 11 'Muted'
    if ($map.note) { Add-Label $hostPanel $map.note 11 'Muted' }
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
  $script:podView = $false
  $navigation.Visibility = 'Collapsed'
  $cards.Children.Clear()
  $script:podDistanceLabels = @{}
  $hostPanel = [Windows.Controls.StackPanel]::new()
  [void]$cards.Children.Add($hostPanel)
  $panel = @{ Host = $hostPanel; Path = '/sr2/map/current'; ImagePath = ''; Bitmap = $null }
  $script:mapPanels = @($panel)
  Update-Map $panel
}

function Pod-Path([string]$Level, [string]$PodId = '', [bool]$IncludeOpened = $script:includeOpenedPods) {
  $encodedProfile = [Uri]::EscapeDataString($script:podProfile)
  return "/sr2/pods?profile=$encodedProfile&level=$Level&pod=$PodId&include_opened=$([int]$IncludeOpened)"
}

function Pod-DistanceText($Item) {
  $text = '平面距离约 ' + $Item.distance + ' 世界单位'
  if ($Item.direction) { $text += ' · ' + $Item.direction }
  return $text
}

function Pod-RenderKey($Data) {
  return $Data.profile + ':' + $Data.sync.status + ':' + $Data.status + ':' + ((@($Data.results | ForEach-Object { $_.id + '/' + $_.progress + '/' + $_.progress_source })) -join ',')
}

function Update-Navigation($Data) {
  $navigation.Visibility = 'Visible'
  $item = @($Data.results | Where-Object progress -ne 'opened' | Select-Object -First 1)
  if ($Data.status -ne 'ready' -or -not $item.Count) {
    $directionArrow.Visibility = 'Hidden'
    $navigationTitle.Text = '自动寻找附近藏宝球'
    $navigationDistance.Text = if ($Data.status -eq 'all_opened' -or $Data.status -eq 'ready') { '暂无未标记开启的候选球' } else { '等待当前位置与收录点位' }
    $navigationNote.Text = '连接恢复或进入收录区域后自动重试'
    return
  }
  $target = $item[0]
  $navigationTitle.Text = $(if ($script:selectedPod) { '跟随 · ' } else { '自动推荐 · ' }) + $target.name
  $navigationDistance.Text = Pod-DistanceText $target
  $directionArrow.Visibility = if ($null -ne $target.bearing_deg) { 'Visible' } else { 'Hidden' }
  if ($null -ne $target.bearing_deg) { $arrowRotation.Angle = [double]$target.bearing_deg }
  $navigationNote.Text = if ($null -eq $target.bearing_deg) {
    '朝向不可用或已非常接近，请查看周围地形'
  } elseif ($target.bearing_precision -eq 'precise') {
    '直线参考方向 · 高度和可走路线未核验'
  } else { '大致方位 · 展开完整提示后显示精确指向' }
  if ($target.outside_calibration) { $navigationNote.Text += ' · 外推估计' }
}

function Update-PodDistances {
  if (-not $script:podView) { return }
  try {
    $data = Read-GuideJson (Pod-Path $script:podLevel $script:selectedPod)
    if ($script:selectedPod -and $data.status -eq 'all_opened') {
      Show-Pods
      return
    }
    if ((Pod-RenderKey $data) -ne $script:podRenderKey) {
      Show-Pods $script:podLevel $script:selectedPod $data
      return
    }
    Update-Navigation $data
    foreach ($item in $data.results) {
      if ($script:podDistanceLabels.ContainsKey($item.id)) {
        $script:podDistanceLabels[$item.id].Text = Pod-DistanceText $item
      }
    }
  } catch {
    $directionArrow.Visibility = 'Hidden'
    $navigationTitle.Text = '连接暂不可用'
    $navigationDistance.Text = '自动重连中'
    $navigationNote.Text = '恢复后继续更新，当前不显示旧指向'
    foreach ($label in $script:podDistanceLabels.Values) { $label.Text = '游戏连接暂不可用' }
  }
}

function Show-Pods([string]$Level = 'direction', [string]$PodId = '', $Data = $null) {
  $script:podView = $true
  $script:podLevel = $Level
  $script:selectedPod = $PodId
  $script:currentMapView = $false
  $script:mapPanels = @()
  $script:podDistanceLabels = @{}
  $cards.Children.Clear()

  $profileSection = [Windows.Controls.Expander]::new()
  $profileSection.Header = '存档设置 · ' + $script:podProfile
  $profileSection.Foreground = $window.Resources['Muted']
  $profilePanel = [Windows.Controls.StackPanel]::new()
  $profileSection.Content = $profilePanel
  [void]$cards.Children.Add($profileSection)
  $profileRow = [Windows.Controls.DockPanel]::new()
  $profileInput = [Windows.Controls.TextBox]::new()
  $profileInput.Text = $script:podProfile
  $profileInput.MaxLength = 64
  $profileInput.Padding = [Windows.Thickness]::new(5)
  $switch = [Windows.Controls.Button]::new()
  $switch.Content = '切换'
  $switch.Tag = $profileInput
  $switch.Add_Click({
    param($sender, $eventArgs)
    $name = $sender.Tag.Text.Trim()
    if (-not $name) { return }
    if ($name -match '[\x00-\x1f]') { return }
    $script:podProfile = $name
    try {
      New-Item -ItemType Directory -Path (Split-Path $settingsPath) -Force | Out-Null
      @{ profile = $name; active_hotkey = $script:activeHotkey } | ConvertTo-Json | Set-Content -LiteralPath $settingsPath -Encoding UTF8
    } catch { }
    Show-Pods
  })
  [Windows.Controls.DockPanel]::SetDock($switch, 'Right')
  [void]$profileRow.Children.Add($switch)
  [void]$profileRow.Children.Add($profileInput)
  [void]$profilePanel.Children.Add($profileRow)
  Add-Label $profilePanel '开启记录由你手动标记。切换游戏存档时，也切换这里的档案名称。' 11 'Muted'

  $controls = [Windows.Controls.WrapPanel]::new()
  $refresh = [Windows.Controls.Button]::new()
  $refresh.Content = if ($PodId) { '恢复自动推荐' } else { '自动推荐中' }
  $refresh.Add_Click({ Show-Pods })
  [void]$controls.Children.Add($refresh)
  $toggle = [Windows.Controls.Button]::new()
  $toggle.Content = if ($script:includeOpenedPods) { '隐藏已开启' } else { '显示已开启' }
  $toggle.Add_Click({
    $script:includeOpenedPods = -not $script:includeOpenedPods
    Show-Pods
  })
  [void]$controls.Children.Add($toggle)
  [void]$cards.Children.Add($controls)

  try {
    if ($null -eq $Data) { $Data = Read-GuideJson (Pod-Path $Level $PodId) }
    $script:podRenderKey = Pod-RenderKey $Data
    Update-Navigation $Data
    if ($Data.sync.automatic_profile) {
      $profileSection.Header = '当前游戏存档 · 自动识别'
      $profilePanel.Children.Clear()
      Add-Label $profilePanel '按游戏存档自动隔离记录，无需手动切换档案。' 11 'Muted'
    }
    $syncMessage = switch ($Data.sync.status) {
      'ready' { '藏宝球开启状态已自动同步' }
      'mapping_pending' { '已连接游戏 · 部分点位等待球体 ID 对齐' }
      default { '自动同步暂不可用 · 可手动标记' }
    }
    Add-Label $cards $syncMessage 11 'Muted'
    if ($Data.map_note) { Add-Label $cards $Data.map_note 11 'Muted' }
    if ($Data.coverage) {
      Add-Label $cards ("当前区域收录 $($Data.coverage.catalog) 处，已有 $($Data.coverage.positioned) 处真实坐标可导航。") 11 'Muted'
    }
  }
  catch {
    $script:podRenderKey = ''
    $navigation.Visibility = 'Visible'
    $directionArrow.Visibility = 'Hidden'
    $navigationTitle.Text = '自动重连中'
    $navigationDistance.Text = '暂时无法获取位置'
    $navigationNote.Text = '恢复连接后自动查找'
    Add-Label $cards '查询暂不可用，正在自动重试。' 12 'Muted'
    return
  }
  if ($data.status -ne 'ready') {
    $message = switch ($data.status) {
      'all_opened' { '当前存档的候选球均已开启，可点“显示已开启”查看。' }
      'region_unavailable' { '首版收录温室的三处藏宝球，当前区域暂未收录。' }
      'reference_pending' { '这张地图的藏宝球坐标还需对齐。' }
      'survey_pending' { '当前区域地图尚未完成校准。' }
      'outside_survey' { '当前位置已超出实测校准范围。' }
      'positions_pending' { '剩余候选点还没有可靠游戏坐标，暂不提供猜测的导航。' }
      default { '等待游戏内的实时位置。' }
    }
    Add-Label $cards $message 12 'Muted'
    return
  }
  foreach ($item in $data.results) {
    $card = [Windows.Controls.StackPanel]::new()
    $card.Margin = [Windows.Thickness]::new(0, 12, 0, 4)
    Add-Label $card $item.name 16 'Accent'
    $distance = [Windows.Controls.TextBlock]::new()
    $distance.Text = Pod-DistanceText $item
    $distance.Foreground = $window.Resources['Text']
    $distance.Margin = [Windows.Thickness]::new(0, 0, 0, 5)
    $script:podDistanceLabels[$item.id] = $distance
    [void]$card.Children.Add($distance)
    $progressText = switch ($item.progress) {
      'opened' { if ($item.progress_source -eq 'game') { '游戏已确认开启 · 自动同步' } else { '你已标记开启 · 手动纠正' } }
      'unopened' { if ($item.progress_source -eq 'game') { '游戏已确认未开启 · 自动同步' } else { '你已标记未开启 · 手动纠正' } }
      default { '开启状态未知 · 找到宝球后自动识别' }
    }
    Add-Label $card $progressText 11 'Muted'
    if ($Level -ne 'direction' -and $Data.map.kind -eq 'compass') {
      $hostPanel = [Windows.Controls.StackPanel]::new()
      [void]$card.Children.Add($hostPanel)
      $panel = @{ Host = $hostPanel; Path = (Pod-Path $Level $item.id); ImagePath = ''; Bitmap = $null }
      $script:mapPanels += $panel
      Update-Map $panel
    }
    Add-Label $card $item.message
    if ($null -ne $item.height_delta -and [Math]::Abs($item.height_delta) -ge 3) {
      Add-Label $card ('相对高度 ' + $item.height_delta + ' · 正数在上方，负数在下方') 12 'Muted'
    }
    Add-Label $card $item.verification 11 'Muted'
    Add-Label $card '平面直线距离不等于行走距离；洞穴入口和高差需按现场确认。' 11 'Muted'
    if ($item.outside_calibration -and $item.position_source -ne 'game') {
      Add-Label $card '当前位置或候选点超出实测校准范围，距离和方位为外推估计。' 11 'Muted'
    }
    if ($item.position_source -eq 'game') { Add-Label $card '点位由游戏内藏宝球模型读取。' 11 'Muted' }
    if ($item.reward) { Add-Label $card ('奖励参考 · ' + $item.reward) 12 }
    foreach ($source in $item.sources) { Add-Label $card ('来源 · ' + $source.label) 11 'Muted' }
    if ($Level -ne 'direction' -and $Data.map.kind -ne 'compass') {
      $hostPanel = [Windows.Controls.StackPanel]::new()
      [void]$card.Children.Add($hostPanel)
      $panel = @{ Host = $hostPanel; Path = (Pod-Path $Level $item.id); ImagePath = ''; Bitmap = $null }
      $script:mapPanels += $panel
      Update-Map $panel
    }
    if (-not $PodId -and $item.progress -ne 'opened') {
      $follow = [Windows.Controls.Button]::new()
      $follow.Content = '跟随此目标'
      $follow.Tag = $item.id
      $follow.Add_Click({ param($sender, $eventArgs) Show-Pods 'direction' $sender.Tag })
      [void]$card.Children.Add($follow)
    }
    if ($Level -ne 'walkthrough') {
      $next = [Windows.Controls.Button]::new()
      $nextLevel = if ($Level -eq 'direction') { 'approach' } else { 'walkthrough' }
      $next.Content = if ($Level -eq 'direction') { '查看搜索范围与方法' } else { '查看具体点位与奖励' }
      $next.Tag = @{ Id = $item.id; Level = $nextLevel }
      $next.Add_Click({ param($sender, $eventArgs) Show-Pods $sender.Tag.Level $sender.Tag.Id })
      [void]$card.Children.Add($next)
    }
    $progress = [Windows.Controls.Button]::new()
    $opened = $item.progress -eq 'opened'
    $progress.Content = if ($opened) { '纠正为未开启' } else { '标记已开启' }
    $progress.Tag = @{ Id = $item.id; Opened = (-not $opened); Profile = $Data.profile }
    $progress.Add_Click({
      param($sender, $eventArgs)
      try {
        [void](Read-GuideJson ("/sr2/pods/" + $sender.Tag.Id + "/progress") 'POST' @{
          profile = $sender.Tag.Profile; opened = $sender.Tag.Opened
        })
        Show-Pods
      } catch {
        $sender.Content = '保存失败，点击重试'
      }
    })
    [void]$card.Children.Add($progress)
    if ($item.progress_source -eq 'manual') {
      $reset = [Windows.Controls.Button]::new()
      $reset.Content = '取消手动纠正，恢复自动同步'
      $reset.Tag = @{ Id = $item.id; Profile = $Data.profile }
      $reset.Add_Click({
        param($sender, $eventArgs)
        try {
          [void](Read-GuideJson ("/sr2/pods/" + $sender.Tag.Id + "/progress") 'POST' @{
            profile = $sender.Tag.Profile; reset = $true
          })
          Show-Pods
        } catch { $sender.Content = '恢复失败，点击重试' }
      })
      [void]$card.Children.Add($reset)
    }
    [void]$cards.Children.Add($card)
  }
}

function Show-Results([string]$Level = 'direction', [string]$EntryId = '', [bool]$Confirmed = $false) {
  $script:currentMapView = $false
  $script:podView = $false
  $navigation.Visibility = 'Collapsed'
  $cards.Children.Clear()
  $script:mapPanels = @()
  $script:podDistanceLabels = @{}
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
  if ($script:submittedQuery -match '藏宝球|藏寶球|宝藏球|(?i)treasure\s*pod') { Show-Pods; return }
  Show-Results
}

function Hide-Guide {
  try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + ' action=hide') -Encoding UTF8 } catch { }
  $window.Hide()
  if ($script:returnFocus -ne [IntPtr]::Zero) { [void][GuideHotkey]::SetForegroundWindow($script:returnFocus) }
}

function Show-Guide {
  $script:returnFocus = [GuideHotkey]::GetForegroundWindow()
  $area = [Windows.SystemParameters]::WorkArea
  $window.Left = $area.Right - $window.Width - 26
  $window.Top = $area.Top + 26
  $window.ShowActivated = $false
  $window.Show()
  try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + ' action=show') -Encoding UTF8 } catch { }
  Update-State
  Update-PodDistances
  foreach ($panel in $script:mapPanels) { Update-Map $panel }
}

function Exit-Guide {
  $script:exitRequested = $true
  try { [IO.File]::WriteAllText($stopPath, [DateTime]::UtcNow.ToString('O')) } catch { }
  try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + ' action=exit source=tray') -Encoding UTF8 } catch { }
  $window.Close()
}

$window.Add_Closing({
  param($sender, $eventArgs)
  if (-not $script:exitRequested) {
    $eventArgs.Cancel = $true
    Hide-Guide
  }
})

$window.FindName('Search').Add_Click({ Submit-Question })
$window.FindName('CurrentMap').Add_Click({ Show-CurrentMap })
$window.FindName('NearbyPods').Add_Click({ Show-Pods })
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
$timer.Interval = [TimeSpan]::FromMilliseconds(500)
$timer.Add_Tick({
  if (([DateTime]::UtcNow - $script:lastHeartbeat).TotalSeconds -ge 2) {
    try {
      [IO.File]::WriteAllText($heartbeatPath, [DateTime]::UtcNow.ToString('O'))
      $script:lastHeartbeat = [DateTime]::UtcNow
    } catch { }
  }
  if ($window.IsVisible) {
    Update-State
    Update-PodDistances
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
        try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + " $script:activeHotkey visible=$($window.IsVisible)") -Encoding UTF8 } catch { }
        if ($window.IsVisible) { Hide-Guide }
        else { Show-Guide }
      }
      2 {
        try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + ' source=legacy-hide-shortcut') -Encoding UTF8 } catch { }
        Hide-Guide
      }
    }
    $handled.Value = $true
  }
  return [IntPtr]::Zero
}
$source.AddHook($hook)

try {
  $showModifiers = 0x4001
  $exitModifiers = 0x4006
  [void][GuideHotkey]::RegisterHotKey($handle, 2, $exitModifiers, 0x51)
  $hotkeys = @{
    'Alt + X' = @(0x4001, 0x58)
    'Ctrl + Alt + X' = @(0x4003, 0x58)
    'Alt + Z' = @(0x4001, 0x5A)
  }
  $candidates = @($script:preferredHotkey, 'Alt + X', 'Ctrl + Alt + X', 'Alt + Z') | Select-Object -Unique
  foreach ($name in $candidates) {
    $combination = $hotkeys[$name]
    if ([GuideHotkey]::RegisterHotKey($handle, 1, $combination[0], $combination[1])) {
      $script:activeHotkey = $name
      break
    }
  }
  if (-not $script:activeHotkey) {
    [void][GuideHotkey]::UnregisterHotKey($handle, 2)
    throw 'Alt+X、Ctrl+Alt+X 和 Alt+Z 都被占用。'
  }
  $hotkeyHint.Text = "$script:activeHotkey 收起或呼出 · 托盘菜单可彻底退出"
  try {
    New-Item -ItemType Directory -Path (Split-Path $settingsPath) -Force | Out-Null
    @{ profile = $script:podProfile; active_hotkey = $script:activeHotkey } | ConvertTo-Json | Set-Content -LiteralPath $settingsPath -Encoding UTF8
  } catch { }
  try { Add-Content -LiteralPath $hotkeyLogPath -Value (([DateTime]::Now.ToString('s')) + " registered=$script:activeHotkey pid=$PID") -Encoding UTF8 } catch { }
  $script:trayIcon = [Windows.Forms.NotifyIcon]::new()
  $script:trayIcon.Icon = [Drawing.SystemIcons]::Information
  $script:trayIcon.Text = '引路人 · ' + $script:activeHotkey
  $menu = [Windows.Forms.ContextMenuStrip]::new()
  $showMenu = $menu.Items.Add('呼出助手')
  $showMenu.Add_Click({ Show-Guide })
  $hideMenu = $menu.Items.Add('收起助手')
  $hideMenu.Add_Click({ Hide-Guide })
  [void]$menu.Items.Add([Windows.Forms.ToolStripSeparator]::new())
  $exitMenu = $menu.Items.Add('退出引路人')
  $exitMenu.Add_Click({ Exit-Guide })
  $script:trayIcon.ContextMenuStrip = $menu
  $script:trayIcon.Add_DoubleClick({ Show-Guide })
  $script:trayIcon.Visible = $true
  $window.Add_Closed({ [Windows.Threading.Dispatcher]::CurrentDispatcher.BeginInvokeShutdown('Normal') })
  Show-Pods
  $timer.Start()
  [Windows.Threading.Dispatcher]::Run()
}
finally {
  if ($script:trayIcon) { $script:trayIcon.Visible = $false; $script:trayIcon.Dispose() }
  $timer.Stop()
  [void][GuideHotkey]::UnregisterHotKey($handle, 1)
  [void][GuideHotkey]::UnregisterHotKey($handle, 2)
}

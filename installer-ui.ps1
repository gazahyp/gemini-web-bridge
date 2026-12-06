<#
  Gemini Web Bridge - tampilan Install / Uninstall (WPF).
  Menjalankan setup.ps1 di belakang layar dan menampilkan progresnya.

    installer-ui.ps1                 halaman utama (Install / Perbaiki / Uninstall)
    installer-ui.ps1 -Uninstall      langsung ke halaman konfirmasi uninstall
  Debug:
    -Snapshot out.png -Page home|uninstall|progress|done|fail   render ke PNG lalu tutup
    -AutoRun check|install            klik otomatis, tutup saat selesai (tulis exit code ke -Snapshot)
#>
param(
    [switch]$Uninstall,
    [string]$Snapshot,
    [string]$Page,
    [string]$AutoRun
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase, System.Xaml

$AppDir    = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppName   = 'AI Web Bridge'
$SetupPs1  = Join-Path $AppDir 'setup.ps1'
$ExePath   = Join-Path $AppDir 'Gemini Web Bridge.exe'
$IconPng   = Join-Path $AppDir 'extension\icons\icon-128.png'
$UninstKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\GeminiWebBridge'
$StartVbs  = Join-Path ([Environment]::GetFolderPath('Startup')) "$AppName.vbs"
$DeskLnk   = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"
$Version   = '2.x'
try { $Version = (Get-Content (Join-Path $AppDir 'extension\manifest.json') -Raw | ConvertFrom-Json).version } catch {}

# ======================================================================= XAML
[xml]$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="AI Web Bridge Setup" Width="540" Height="616"
        WindowStyle="None" AllowsTransparency="True" Background="Transparent"
        ResizeMode="NoResize" WindowStartupLocation="CenterScreen"
        FontFamily="Segoe UI Variable Text, Segoe UI" FontSize="13" Foreground="#E8EAF6"
        UseLayoutRounding="True" TextOptions.TextFormattingMode="Display">
  <Window.Resources>
    <SolidColorBrush x:Key="Muted" Color="#8B90B0"/>
    <SolidColorBrush x:Key="Card" Color="#B3161A2E"/>
    <SolidColorBrush x:Key="Line" Color="#262B45"/>
    <LinearGradientBrush x:Key="Accent" StartPoint="0,0" EndPoint="1,1">
      <GradientStop Color="#5B8CFF" Offset="0"/>
      <GradientStop Color="#A26BFF" Offset="1"/>
    </LinearGradientBrush>

    <Style x:Key="Btn" TargetType="Button">
      <Setter Property="Foreground" Value="#E8EAF6"/>
      <Setter Property="Background" Value="#1C2138"/>
      <Setter Property="BorderBrush" Value="#2C3252"/>
      <Setter Property="FontSize" Value="13.5"/>
      <Setter Property="FontWeight" Value="SemiBold"/>
      <Setter Property="Height" Value="42"/>
      <Setter Property="Padding" Value="20,0"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="b" CornerRadius="12" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}" BorderThickness="1" RenderTransformOrigin=".5,.5">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center" Margin="{TemplateBinding Padding}"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="b" Property="Opacity" Value="0.88"/>
              </Trigger>
              <Trigger Property="IsPressed" Value="True">
                <Setter TargetName="b" Property="RenderTransform">
                  <Setter.Value><ScaleTransform ScaleX="0.97" ScaleY="0.97"/></Setter.Value>
                </Setter>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="b" Property="Opacity" Value="0.4"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="Primary" TargetType="Button" BasedOn="{StaticResource Btn}">
      <Setter Property="Background" Value="{StaticResource Accent}"/>
      <Setter Property="BorderBrush" Value="#00000000"/>
      <Setter Property="Foreground" Value="White"/>
    </Style>
    <Style x:Key="Danger" TargetType="Button" BasedOn="{StaticResource Btn}">
      <Setter Property="Background" Value="#33FF5C7A"/>
      <Setter Property="BorderBrush" Value="#66FF5C7A"/>
      <Setter Property="Foreground" Value="#FFB3C0"/>
    </Style>
    <Style x:Key="Link" TargetType="Button">
      <Setter Property="Foreground" Value="#8B90B0"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="FontSize" Value="12.5"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <TextBlock x:Name="t" Text="{TemplateBinding Content}" Foreground="{TemplateBinding Foreground}"/>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="t" Property="Foreground" Value="#C9CCF0"/>
                <Setter TargetName="t" Property="TextDecorations" Value="Underline"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="IconBtn" TargetType="Button">
      <Setter Property="Width" Value="32"/>
      <Setter Property="Height" Value="32"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="b" CornerRadius="10" Background="Transparent">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="b" Property="Background" Value="#22FFFFFF"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>

    <!-- switch -->
    <Style x:Key="Switch" TargetType="CheckBox">
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Foreground" Value="#E8EAF6"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="CheckBox">
            <Grid Background="Transparent">
              <Grid.ColumnDefinitions>
                <ColumnDefinition Width="*"/>
                <ColumnDefinition Width="Auto"/>
              </Grid.ColumnDefinitions>
              <ContentPresenter VerticalAlignment="Center"/>
              <Border x:Name="track" Grid.Column="1" Width="38" Height="22" CornerRadius="11"
                      Background="#262B45" Margin="12,0,0,0">
                <Ellipse x:Name="thumb" Width="16" Height="16" Fill="#C9CCF0" HorizontalAlignment="Left" Margin="3,0,0,0">
                  <Ellipse.RenderTransform><TranslateTransform x:Name="tx" X="0"/></Ellipse.RenderTransform>
                </Ellipse>
              </Border>
            </Grid>
            <ControlTemplate.Triggers>
              <Trigger Property="IsChecked" Value="True">
                <Setter TargetName="track" Property="Background" Value="{StaticResource Accent}"/>
                <Setter TargetName="thumb" Property="Fill" Value="White"/>
                <Trigger.EnterActions>
                  <BeginStoryboard><Storyboard>
                    <DoubleAnimation Storyboard.TargetName="tx" Storyboard.TargetProperty="X" To="16" Duration="0:0:0.22">
                      <DoubleAnimation.EasingFunction><BackEase EasingMode="EaseOut" Amplitude="0.35"/></DoubleAnimation.EasingFunction>
                    </DoubleAnimation>
                  </Storyboard></BeginStoryboard>
                </Trigger.EnterActions>
                <Trigger.ExitActions>
                  <BeginStoryboard><Storyboard>
                    <DoubleAnimation Storyboard.TargetName="tx" Storyboard.TargetProperty="X" To="0" Duration="0:0:0.22">
                      <DoubleAnimation.EasingFunction><BackEase EasingMode="EaseOut" Amplitude="0.35"/></DoubleAnimation.EasingFunction>
                    </DoubleAnimation>
                  </Storyboard></BeginStoryboard>
                </Trigger.ExitActions>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter Property="Opacity" Value="0.45"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>

    <Style x:Key="Lbl" TargetType="TextBlock">
      <Setter Property="Foreground" Value="#8B90B0"/>
      <Setter Property="FontSize" Value="12"/>
    </Style>
  </Window.Resources>

  <Border x:Name="Root" CornerRadius="20" BorderBrush="#2A2F4A" BorderThickness="1" ClipToBounds="True">
    <Border.Background>
      <LinearGradientBrush StartPoint="0,0" EndPoint="0,1">
        <GradientStop Color="#12152A" Offset="0"/>
        <GradientStop Color="#0B0D18" Offset="1"/>
      </LinearGradientBrush>
    </Border.Background>
    <Grid>
      <!-- glow -->
      <Ellipse Width="420" Height="300" HorizontalAlignment="Left" VerticalAlignment="Top" Margin="-160,-170,0,0" Opacity="0.55" IsHitTestVisible="False">
        <Ellipse.Fill><RadialGradientBrush><GradientStop Color="#665B8CFF" Offset="0"/><GradientStop Color="#005B8CFF" Offset="1"/></RadialGradientBrush></Ellipse.Fill>
      </Ellipse>
      <Ellipse Width="420" Height="320" HorizontalAlignment="Right" VerticalAlignment="Top" Margin="0,-190,-170,0" Opacity="0.5" IsHitTestVisible="False">
        <Ellipse.Fill><RadialGradientBrush><GradientStop Color="#66A26BFF" Offset="0"/><GradientStop Color="#00A26BFF" Offset="1"/></RadialGradientBrush></Ellipse.Fill>
      </Ellipse>

      <Grid Margin="26,20,26,22">
        <Grid.RowDefinitions>
          <RowDefinition Height="Auto"/>
          <RowDefinition Height="*"/>
        </Grid.RowDefinitions>

        <!-- header (drag area) -->
        <Grid x:Name="Header" Background="Transparent">
          <Grid.ColumnDefinitions>
            <ColumnDefinition Width="Auto"/>
            <ColumnDefinition Width="*"/>
            <ColumnDefinition Width="Auto"/>
          </Grid.ColumnDefinitions>
          <Border Width="48" Height="48" CornerRadius="14" ClipToBounds="True">
            <Border.Effect><DropShadowEffect Color="#5B8CFF" BlurRadius="22" ShadowDepth="0" Opacity="0.45"/></Border.Effect>
            <Image x:Name="Logo" Stretch="UniformToFill"/>
          </Border>
          <StackPanel Grid.Column="1" Margin="14,2,0,0" VerticalAlignment="Center">
            <TextBlock Text="Gemini Web Bridge" FontSize="19" FontWeight="SemiBold" FontFamily="Segoe UI Variable Display, Segoe UI"/>
            <TextBlock x:Name="SubTitle" Text="Setup" Style="{StaticResource Lbl}" Margin="0,1,0,0"/>
          </StackPanel>
          <StackPanel Grid.Column="2" Orientation="Horizontal" VerticalAlignment="Top">
            <Button x:Name="BtnMin" Style="{StaticResource IconBtn}" ToolTip="Kecilkan">
              <Path Data="M3,8 L13,8" Stroke="#8B90B0" StrokeThickness="1.6" StrokeStartLineCap="Round" StrokeEndLineCap="Round" Width="16" Height="16"/>
            </Button>
            <Button x:Name="BtnClose" Style="{StaticResource IconBtn}" ToolTip="Tutup">
              <Path Data="M4,4 L12,12 M12,4 L4,12" Stroke="#8B90B0" StrokeThickness="1.6" StrokeStartLineCap="Round" StrokeEndLineCap="Round" Width="16" Height="16"/>
            </Button>
          </StackPanel>
        </Grid>

        <Grid Grid.Row="1" Margin="0,20,0,0">

          <!-- ============ HOME ============ -->
          <Grid x:Name="PageHome">
            <Grid.RowDefinitions>
              <RowDefinition Height="Auto"/>
              <RowDefinition Height="Auto"/>
              <RowDefinition Height="*"/>
              <RowDefinition Height="Auto"/>
            </Grid.RowDefinitions>

            <!-- status card -->
            <Border Background="{StaticResource Card}" BorderBrush="{StaticResource Line}" BorderThickness="1" CornerRadius="16" Padding="18,16">
              <Grid>
                <Grid.RowDefinitions>
                  <RowDefinition Height="Auto"/>
                  <RowDefinition Height="Auto"/>
                </Grid.RowDefinitions>
                <StackPanel Orientation="Horizontal">
                  <Border x:Name="StatusPill" CornerRadius="10" Padding="10,4" Background="#223DDC97">
                    <StackPanel Orientation="Horizontal">
                      <Ellipse x:Name="StatusDot" Width="8" Height="8" Fill="#3DDC97" VerticalAlignment="Center"/>
                      <TextBlock x:Name="StatusTxt" Text="Terpasang" Margin="7,0,0,0" FontWeight="SemiBold" FontSize="12" Foreground="#3DDC97"/>
                    </StackPanel>
                  </Border>
                  <Border x:Name="RunPill" CornerRadius="10" Padding="10,4" Background="#1A8B90B0" Margin="8,0,0,0">
                    <StackPanel Orientation="Horizontal">
                      <Ellipse x:Name="RunDot" Width="8" Height="8" Fill="#8B90B0" VerticalAlignment="Center"/>
                      <TextBlock x:Name="RunTxt" Text="Server mati" Margin="7,0,0,0" FontWeight="SemiBold" FontSize="12" Foreground="#8B90B0"/>
                    </StackPanel>
                  </Border>
                </StackPanel>
                <Grid Grid.Row="1" Margin="0,14,0,0">
                  <Grid.ColumnDefinitions>
                    <ColumnDefinition Width="80"/>
                    <ColumnDefinition Width="*"/>
                  </Grid.ColumnDefinitions>
                  <Grid.RowDefinitions>
                    <RowDefinition Height="Auto"/>
                    <RowDefinition Height="Auto"/>
                    <RowDefinition Height="Auto"/>
                  </Grid.RowDefinitions>
                  <TextBlock Text="Versi" Style="{StaticResource Lbl}"/>
                  <TextBlock x:Name="VerTxt" Grid.Column="1" Text="-"/>
                  <TextBlock Grid.Row="1" Text="Lokasi" Style="{StaticResource Lbl}" Margin="0,7,0,0"/>
                  <TextBlock x:Name="DirTxt" Grid.Row="1" Grid.Column="1" Text="-" Margin="0,7,0,0" TextTrimming="CharacterEllipsis"/>
                  <TextBlock Grid.Row="2" Text="Endpoint" Style="{StaticResource Lbl}" Margin="0,7,0,0"/>
                  <TextBlock x:Name="EpTxt" Grid.Row="2" Grid.Column="1" Text="http://127.0.0.1:38480/v1" Margin="0,7,0,0" FontFamily="Cascadia Mono, Consolas" FontSize="12"/>
                </Grid>
              </Grid>
            </Border>

            <!-- options -->
            <Border Grid.Row="1" Margin="0,14,0,0" Background="{StaticResource Card}" BorderBrush="{StaticResource Line}" BorderThickness="1" CornerRadius="16" Padding="18,8">
              <StackPanel>
                <CheckBox x:Name="OptAutostart" Style="{StaticResource Switch}" IsChecked="True" Margin="0,8">
                  <StackPanel><TextBlock Text="Jalan otomatis saat Windows nyala"/><TextBlock Text="Masuk tray diam-diam, tanpa jendela" Style="{StaticResource Lbl}"/></StackPanel>
                </CheckBox>
                <Border Height="1" Background="{StaticResource Line}"/>
                <CheckBox x:Name="OptDesktop" Style="{StaticResource Switch}" IsChecked="True" Margin="0,8">
                  <StackPanel><TextBlock Text="Shortcut di Desktop"/><TextBlock Text="Start Menu selalu dibuat" Style="{StaticResource Lbl}"/></StackPanel>
                </CheckBox>
                <Border Height="1" Background="{StaticResource Line}"/>
                <CheckBox x:Name="OptFirewall" Style="{StaticResource Switch}" Margin="0,8">
                  <StackPanel><TextBlock Text="Izinkan akses dari HP / LAN"/><TextBlock x:Name="FwHint" Text="Buat rule firewall (minta izin admin sekali)" Style="{StaticResource Lbl}"/></StackPanel>
                </CheckBox>
                <Border Height="1" Background="{StaticResource Line}"/>
                <CheckBox x:Name="OptStart" Style="{StaticResource Switch}" IsChecked="True" Margin="0,8">
                  <StackPanel><TextBlock Text="Jalankan setelah selesai"/><TextBlock Text="Cek server + sinkron provider Hermes" Style="{StaticResource Lbl}"/></StackPanel>
                </CheckBox>
              </StackPanel>
            </Border>

            <StackPanel Grid.Row="3">
              <Button x:Name="BtnInstall" Style="{StaticResource Primary}" Content="Install"/>
              <Grid Margin="0,12,0,0">
                <Button x:Name="BtnCheck" Style="{StaticResource Link}" Content="Cek saja (tanpa mengubah)" HorizontalAlignment="Left" VerticalAlignment="Center"/>
                <Button x:Name="BtnGoUninstall" Style="{StaticResource Link}" Content="Uninstall" HorizontalAlignment="Right" VerticalAlignment="Center" Foreground="#FF8FA3"/>
              </Grid>
            </StackPanel>
          </Grid>

          <!-- ============ UNINSTALL CONFIRM ============ -->
          <Grid x:Name="PageUninstall" Visibility="Collapsed">
            <Grid.RowDefinitions>
              <RowDefinition Height="*"/>
              <RowDefinition Height="Auto"/>
            </Grid.RowDefinitions>
            <StackPanel VerticalAlignment="Center">
              <Grid Width="84" Height="84" HorizontalAlignment="Center">
                <Ellipse Fill="#22FF5C7A" Stroke="#55FF5C7A" StrokeThickness="1"/>
                <Path Data="M6,8 L22,8 M11,8 L11,5.5 Q11,4.5 12,4.5 L16,4.5 Q17,4.5 17,5.5 L17,8 M8,8 L9,23 Q9.1,24 10,24 L18,24 Q18.9,24 19,23 L20,8 M12.5,12 L12.5,20 M15.5,12 L15.5,20"
                      Stroke="#FF8FA3" StrokeThickness="1.7" StrokeLineJoin="Round" StrokeStartLineCap="Round" StrokeEndLineCap="Round"
                      Width="28" Height="28" Stretch="None" HorizontalAlignment="Center" VerticalAlignment="Center"/>
              </Grid>
              <TextBlock Text="Uninstall Gemini Web Bridge?" FontSize="20" FontWeight="SemiBold" HorizontalAlignment="Center" Margin="0,18,0,0" FontFamily="Segoe UI Variable Display, Segoe UI"/>
              <TextBlock Text="App dihentikan, lalu shortcut, autostart, dan entri di Settings &gt; Apps dihapus. Kode sumber tetap di folder."
                         Style="{StaticResource Lbl}" FontSize="13" TextWrapping="Wrap" TextAlignment="Center" Margin="30,8,30,0"/>
              <Border Margin="0,24,0,0" Background="{StaticResource Card}" BorderBrush="{StaticResource Line}" BorderThickness="1" CornerRadius="16" Padding="18,10">
                <CheckBox x:Name="OptPurge" Style="{StaticResource Switch}" Margin="0,6">
                  <StackPanel>
                    <TextBlock Text="Hapus juga data &amp; login"/>
                    <TextBlock Text="venv, login akun Google, cache, log - dipindah ke Recycle Bin (masih bisa dipulihkan)" Style="{StaticResource Lbl}" TextWrapping="Wrap" MaxWidth="360" HorizontalAlignment="Left"/>
                  </StackPanel>
                </CheckBox>
              </Border>
            </StackPanel>
            <Grid Grid.Row="1">
              <Grid.ColumnDefinitions>
                <ColumnDefinition Width="*"/>
                <ColumnDefinition Width="12"/>
                <ColumnDefinition Width="*"/>
              </Grid.ColumnDefinitions>
              <Button x:Name="BtnCancelUn" Style="{StaticResource Btn}" Content="Batal"/>
              <Button x:Name="BtnDoUninstall" Grid.Column="2" Style="{StaticResource Danger}" Content="Uninstall"/>
            </Grid>
          </Grid>

          <!-- ============ PROGRESS ============ -->
          <Grid x:Name="PageProgress" Visibility="Collapsed">
            <Grid.RowDefinitions>
              <RowDefinition Height="Auto"/>
              <RowDefinition Height="Auto"/>
              <RowDefinition Height="*"/>
              <RowDefinition Height="Auto"/>
            </Grid.RowDefinitions>
            <Grid>
              <TextBlock x:Name="ProgTitle" Text="Menginstal..." FontSize="18" FontWeight="SemiBold" FontFamily="Segoe UI Variable Display, Segoe UI"/>
              <TextBlock x:Name="ProgPct" Text="0%" HorizontalAlignment="Right" VerticalAlignment="Bottom" Style="{StaticResource Lbl}" FontSize="13"/>
            </Grid>
            <Grid Grid.Row="1" Margin="0,12,0,0" Height="6">
              <Border CornerRadius="3" Background="#1F2440"/>
              <Border x:Name="ProgFill" CornerRadius="3" Background="{StaticResource Accent}" HorizontalAlignment="Left" Width="0"/>
            </Grid>
            <Border Grid.Row="2" Margin="0,16,0,0" Background="{StaticResource Card}" BorderBrush="{StaticResource Line}" BorderThickness="1" CornerRadius="16" Padding="16,6">
              <Grid>
                <StackPanel x:Name="StepList"/>
                <TextBox x:Name="LogBox" Visibility="Collapsed" Background="Transparent" BorderThickness="0" Foreground="#AEB2D0"
                         FontFamily="Cascadia Mono, Consolas" FontSize="11.5" IsReadOnly="True" TextWrapping="NoWrap"
                         VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Auto" Margin="0,6"/>
              </Grid>
            </Border>
            <Grid Grid.Row="3" Margin="0,12,0,0">
              <TextBlock x:Name="ProgLine" Text="" Style="{StaticResource Lbl}" TextTrimming="CharacterEllipsis" Margin="0,0,90,0" VerticalAlignment="Center"/>
              <Button x:Name="BtnLog" Style="{StaticResource Link}" Content="Lihat log" HorizontalAlignment="Right" VerticalAlignment="Center"/>
            </Grid>
          </Grid>

          <!-- ============ DONE ============ -->
          <Grid x:Name="PageDone" Visibility="Collapsed">
            <Grid.RowDefinitions>
              <RowDefinition Height="*"/>
              <RowDefinition Height="Auto"/>
            </Grid.RowDefinitions>
            <StackPanel VerticalAlignment="Center">
              <Grid Width="96" Height="96" HorizontalAlignment="Center" RenderTransformOrigin=".5,.5">
                <Grid.RenderTransform><ScaleTransform x:Name="DoneScale" ScaleX="1" ScaleY="1"/></Grid.RenderTransform>
                <Ellipse x:Name="DoneRing" Fill="#223DDC97" Stroke="#663DDC97" StrokeThickness="1.5"/>
                <Path x:Name="DoneIcon" Data="M10,20 L17,27 L30,12" Stroke="#3DDC97" StrokeThickness="3.2"
                      StrokeStartLineCap="Round" StrokeEndLineCap="Round" StrokeLineJoin="Round"
                      Width="40" Height="40" Stretch="None" HorizontalAlignment="Center" VerticalAlignment="Center"/>
              </Grid>
              <TextBlock x:Name="DoneTitle" Text="Terpasang!" FontSize="22" FontWeight="SemiBold" HorizontalAlignment="Center" Margin="0,20,0,0" FontFamily="Segoe UI Variable Display, Segoe UI"/>
              <TextBlock x:Name="DoneMsg" Text="" Style="{StaticResource Lbl}" FontSize="13" TextWrapping="Wrap" TextAlignment="Center" Margin="24,8,24,0"/>
              <Border x:Name="DoneCard" Margin="0,22,0,0" Background="{StaticResource Card}" BorderBrush="{StaticResource Line}" BorderThickness="1" CornerRadius="16" Padding="18,12">
                <StackPanel x:Name="DoneList"/>
              </Border>
            </StackPanel>
            <Grid Grid.Row="1">
              <Grid.ColumnDefinitions>
                <ColumnDefinition Width="*"/>
                <ColumnDefinition Width="12"/>
                <ColumnDefinition Width="*"/>
              </Grid.ColumnDefinitions>
              <Button x:Name="BtnDoneLeft" Style="{StaticResource Btn}" Content="Lihat log"/>
              <Button x:Name="BtnDoneRight" Grid.Column="2" Style="{StaticResource Primary}" Content="Buka Gemini Web Bridge"/>
            </Grid>
          </Grid>
        </Grid>
      </Grid>
    </Grid>
  </Border>
</Window>
'@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$win = [Windows.Markup.XamlReader]::Load($reader)
$ui = @{}
$xaml.SelectNodes('//*[@*[local-name()="Name"]]') | ForEach-Object {
    $n = $_.GetAttribute('Name', 'http://schemas.microsoft.com/winfx/2006/xaml')
    if ($n) { $ui[$n] = $win.FindName($n) }
}

# ======================================================================= helpers
$bc = New-Object System.Windows.Media.BrushConverter
function Brush([string]$hex) { return $bc.ConvertFromString($hex) }
$C = @{ ok = '#3DDC97'; warn = '#FFB547'; err = '#FF5C7A'; run = '#7FA2FF'; idle = '#4A5070'; muted = '#8B90B0' }
$G = @{
    ok   = 'M4.5,8.5 L7,11 L11.5,5.5'
    warn = 'M8,4.5 L8,9 M8,11.6 L8,11.7'
    err  = 'M5.2,5.2 L10.8,10.8 M10.8,5.2 L5.2,10.8'
}

function Ease { $e = New-Object System.Windows.Media.Animation.CubicEase; $e.EasingMode = 'EaseOut'; return $e }

function Show-Page([string]$name) {
    foreach ($p in 'PageHome', 'PageUninstall', 'PageProgress', 'PageDone') {
        $ui[$p].Visibility = if ($p -eq $name) { 'Visible' } else { 'Collapsed' }
    }
    $el = $ui[$name]
    $tt = New-Object System.Windows.Media.TranslateTransform 0, 14
    $el.RenderTransform = $tt
    $el.Opacity = 0
    $d = [TimeSpan]::FromMilliseconds(320)
    $a1 = New-Object System.Windows.Media.Animation.DoubleAnimation 0, 1, ([System.Windows.Duration]$d)
    $a2 = New-Object System.Windows.Media.Animation.DoubleAnimation 14, 0, ([System.Windows.Duration]$d)
    $a1.EasingFunction = Ease; $a2.EasingFunction = Ease
    $el.BeginAnimation([System.Windows.UIElement]::OpacityProperty, $a1)
    $tt.BeginAnimation([System.Windows.Media.TranslateTransform]::YProperty, $a2)
}

function Test-Installed {
    # entri Settings > Apps = penanda resmi; exe/venv bisa tertinggal setelah uninstall
    return (Test-Path $UninstKey)
}
function Test-Running {
    try {
        $r = [System.Net.WebRequest]::Create('http://127.0.0.1:38480/health'); $r.Timeout = 900
        $resp = $r.GetResponse(); $resp.Close(); return $true
    } catch { return $false }
}

function Set-Pill($pill, $dot, $txt, [string]$text, [string]$hex) {
    $txt.Text = $text; $txt.Foreground = Brush $hex; $dot.Fill = Brush $hex
    $pill.Background = Brush ('#22' + $hex.TrimStart('#'))
}

function Refresh-Home {
    $inst = Test-Installed
    if ($inst) {
        Set-Pill $ui.StatusPill $ui.StatusDot $ui.StatusTxt 'Terpasang' $C.ok
        $ui.BtnInstall.Content = 'Perbaiki & Update'
        $ui.BtnGoUninstall.Visibility = 'Visible'
        $ui.SubTitle.Text = "Setup  -  v$Version"
    } else {
        Set-Pill $ui.StatusPill $ui.StatusDot $ui.StatusTxt 'Belum terpasang' $C.warn
        $ui.BtnInstall.Content = 'Install'
        $ui.BtnGoUninstall.Visibility = 'Collapsed'
        $ui.SubTitle.Text = "Installer  -  v$Version"
    }
    if (Test-Running) { Set-Pill $ui.RunPill $ui.RunDot $ui.RunTxt 'Server jalan' $C.ok }
    else { Set-Pill $ui.RunPill $ui.RunDot $ui.RunTxt 'Server mati' $C.muted }
    $ui.VerTxt.Text = "v$Version"
    $ui.DirTxt.Text = $AppDir
    $ui.DirTxt.ToolTip = $AppDir
    # opsi mengikuti kondisi sekarang
    if ($inst) {
        $ui.OptAutostart.IsChecked = Test-Path $StartVbs
        $ui.OptDesktop.IsChecked = Test-Path $DeskLnk
    }
    $lan = $false
    try { $lan = [bool]((Get-Content (Join-Path $AppDir 'settings.json') -Raw | ConvertFrom-Json).lan_access) } catch {}
    $fw = $false
    try { $fw = [bool](Get-NetFirewallRule -DisplayName 'Gemini Web Bridge (LAN)' -ErrorAction SilentlyContinue) } catch {}
    if ($fw) { $ui.OptFirewall.IsChecked = $true; $ui.OptFirewall.IsEnabled = $false; $ui.FwHint.Text = 'Rule firewall sudah ada' }
    elseif (-not $lan) { $ui.FwHint.Text = 'LAN mati di pengaturan bridge (bisa dinyalakan dari popup)' }
}

# --------------------------------------------------------------- step list
$script:Steps = @()
function New-StepRow([string]$title) {
    $g = New-Object System.Windows.Controls.Grid
    $g.Margin = '0,7,0,7'
    $c0 = New-Object System.Windows.Controls.ColumnDefinition; $c0.Width = 'Auto'
    $c1 = New-Object System.Windows.Controls.ColumnDefinition
    $g.ColumnDefinitions.Add($c0); $g.ColumnDefinitions.Add($c1)

    $ico = New-Object System.Windows.Controls.Grid
    $ico.Width = 24; $ico.Height = 24; $ico.VerticalAlignment = 'Top'
    $ring = New-Object System.Windows.Shapes.Ellipse
    $ring.Stroke = Brush $C.idle; $ring.StrokeThickness = 1.5
    $arc = New-Object System.Windows.Shapes.Path
    $arc.Data = [System.Windows.Media.Geometry]::Parse('M12,1.5 A10.5,10.5 0 0 1 22.5,12')
    $arc.Stroke = Brush $C.run; $arc.StrokeThickness = 2; $arc.StrokeStartLineCap = 'Round'; $arc.StrokeEndLineCap = 'Round'
    $arc.Visibility = 'Collapsed'; $arc.RenderTransformOrigin = '0.5,0.5'
    $rot = New-Object System.Windows.Media.RotateTransform 0; $arc.RenderTransform = $rot
    $mark = New-Object System.Windows.Shapes.Path
    $mark.Width = 16; $mark.Height = 16; $mark.Stretch = 'None'
    $mark.StrokeThickness = 1.9; $mark.StrokeStartLineCap = 'Round'; $mark.StrokeEndLineCap = 'Round'; $mark.StrokeLineJoin = 'Round'
    $mark.HorizontalAlignment = 'Center'; $mark.VerticalAlignment = 'Center'
    [void]$ico.Children.Add($ring); [void]$ico.Children.Add($arc); [void]$ico.Children.Add($mark)

    $sp = New-Object System.Windows.Controls.StackPanel
    $sp.Margin = '12,2,0,0'
    [System.Windows.Controls.Grid]::SetColumn($sp, 1)
    $t = New-Object System.Windows.Controls.TextBlock
    $t.Text = $title; $t.Foreground = Brush '#6B7090'
    $d = New-Object System.Windows.Controls.TextBlock
    $d.Foreground = Brush $C.muted; $d.FontSize = 11.5; $d.TextTrimming = 'CharacterEllipsis'; $d.Visibility = 'Collapsed'
    [void]$sp.Children.Add($t); [void]$sp.Children.Add($d)
    [void]$g.Children.Add($ico); [void]$g.Children.Add($sp)
    [void]$ui.StepList.Children.Add($g)
    return [pscustomobject]@{ Ring = $ring; Arc = $arc; Rot = $rot; Mark = $mark; Title = $t; Detail = $d; State = 'idle'; Worst = 'ok' }
}

function Set-StepState($s, [string]$state) {
    $s.State = $state
    switch ($state) {
        'run' {
            $s.Arc.Visibility = 'Visible'; $s.Mark.Data = $null
            $s.Ring.Stroke = Brush '#2A3050'; $s.Ring.Fill = $null
            $s.Title.Foreground = Brush '#E8EAF6'
            $a = New-Object System.Windows.Media.Animation.DoubleAnimation 0, 360, ([System.Windows.Duration][TimeSpan]::FromMilliseconds(1100))
            $a.RepeatBehavior = [System.Windows.Media.Animation.RepeatBehavior]::Forever
            $s.Rot.BeginAnimation([System.Windows.Media.RotateTransform]::AngleProperty, $a)
        }
        default {
            $s.Rot.BeginAnimation([System.Windows.Media.RotateTransform]::AngleProperty, $null)
            $s.Arc.Visibility = 'Collapsed'
            $hex = $C[$state]
            $s.Ring.Stroke = Brush $hex
            $s.Ring.Fill = Brush ('#22' + $hex.TrimStart('#'))
            $s.Mark.Data = [System.Windows.Media.Geometry]::Parse($G[$state])
            $s.Mark.Stroke = Brush $hex
            $s.Title.Foreground = Brush '#E8EAF6'
            # pop kecil
            $sc = New-Object System.Windows.Media.ScaleTransform 1, 1, 12, 12
            $s.Ring.Parent.RenderTransform = $sc
            $pop = New-Object System.Windows.Media.Animation.DoubleAnimation 0.6, 1, ([System.Windows.Duration][TimeSpan]::FromMilliseconds(260))
            $be = New-Object System.Windows.Media.Animation.BackEase; $be.EasingMode = 'EaseOut'; $pop.EasingFunction = $be
            $sc.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleXProperty, $pop)
            $sc.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $pop)
        }
    }
}

function Set-Progress([double]$frac) {
    $frac = [Math]::Max(0, [Math]::Min(1, $frac))
    $full = $ui.ProgFill.Parent.ActualWidth
    if ($full -le 0) { $full = 486 }
    $a = New-Object System.Windows.Media.Animation.DoubleAnimation ($frac * $full), ([System.Windows.Duration][TimeSpan]::FromMilliseconds(450))
    $a.EasingFunction = Ease
    $ui.ProgFill.BeginAnimation([System.Windows.FrameworkElement]::WidthProperty, $a)
    $ui.ProgPct.Text = '{0}%' -f [int]($frac * 100)
}

$InstallSteps = @('Python & virtualenv', 'Paket Python', 'WebView2 Runtime', 'Pengaturan', 'Aplikasi (exe)', 'Shortcut, autostart & Apps', 'Akses LAN / firewall', 'Jalankan & cek koneksi')
$UninstallSteps = @('Hentikan app', 'Hapus shortcut & autostart', 'Hapus dari Settings > Apps', 'Data aplikasi')

# --------------------------------------------------------------- runner
$script:Proc = $null; $script:ReadTask = $null; $script:Mode = ''; $script:Cur = -1
$script:LogLines = New-Object System.Collections.Generic.List[string]
$script:Problems = New-Object System.Collections.Generic.List[string]
$script:Warns = New-Object System.Collections.Generic.List[string]
$script:Running = $false

function Start-Setup([string]$mode, [string[]]$flags) {
    $script:Mode = $mode; $script:Cur = -1; $script:Running = $true
    $script:LogLines.Clear(); $script:Problems.Clear(); $script:Warns.Clear()
    $ui.StepList.Children.Clear(); $ui.LogBox.Text = ''
    $names = if ($mode -eq 'uninstall') { $UninstallSteps } else { $InstallSteps }
    $script:Steps = @($names | ForEach-Object { New-StepRow $_ })
    $ui.ProgTitle.Text = switch ($mode) { 'uninstall' { 'Meng-uninstall...' } 'check' { 'Mengecek...' } default { 'Menginstal...' } }
    $ui.BtnClose.IsEnabled = $false
    Show-Page 'PageProgress'
    Set-Progress 0.02

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$SetupPs1`" " + ($flags -join ' ')
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.WorkingDirectory = $AppDir
    $psi.EnvironmentVariables['GWB_NOPAUSE'] = '1'
    $script:Proc = [System.Diagnostics.Process]::Start($psi)
    $script:ReadTask = $script:Proc.StandardOutput.ReadLineAsync()
    $script:Timer.Start()
}

function Rank([string]$s) { switch ($s) { 'err' { 3 } 'warn' { 2 } 'ok' { 1 } default { 0 } } }

function On-Line([string]$line) {
    $script:LogLines.Add($line)
    $ui.LogBox.AppendText($line + "`r`n"); $ui.LogBox.ScrollToEnd()
    $t = $line.Trim()
    if ($t -match '^== (\d+)\.\s*(.*)$') {
        $idx = [int]$Matches[1] - 1
        if ($script:Cur -ge 0 -and $script:Cur -lt $script:Steps.Count) {
            $p = $script:Steps[$script:Cur]; Set-StepState $p $p.Worst
        }
        $script:Cur = $idx
        if ($idx -lt $script:Steps.Count) { Set-StepState $script:Steps[$idx] 'run' }
        Set-Progress (($idx + 0.35) / [Math]::Max(1, $script:Steps.Count))
        $ui.ProgLine.Text = $Matches[2]
        return
    }
    $kind = $null; $msg = $null
    if ($t -match '^\[OK\]\s+(.*)') { $kind = 'ok'; $msg = $Matches[1] }
    elseif ($t -match '^\[!\]\s+(.*)') { $kind = 'warn'; $msg = $Matches[1]; $script:Warns.Add($msg) }
    elseif ($t -match '^\[X\]\s+(.*)') { $kind = 'err'; $msg = $Matches[1]; $script:Problems.Add($msg) }
    elseif ($t -match '^\[\.\.\]\s+(.*)') { $kind = 'info'; $msg = $Matches[1] }
    if ($msg) {
        $ui.ProgLine.Text = $msg
        if ($script:Cur -ge 0 -and $script:Cur -lt $script:Steps.Count) {
            $s = $script:Steps[$script:Cur]
            $s.Detail.Text = $msg; $s.Detail.Visibility = 'Visible'; $s.Detail.ToolTip = $msg
            if ($kind -ne 'info' -and (Rank $kind) -gt (Rank $s.Worst)) { $s.Worst = $kind }
            if ($kind -eq 'warn') { $s.Detail.Foreground = Brush $C.warn }
            elseif ($kind -eq 'err') { $s.Detail.Foreground = Brush $C.err }
        }
    }
}

function On-Finished([int]$code) {
    $script:Timer.Stop(); $script:Running = $false
    $ui.BtnClose.IsEnabled = $true
    if ($script:Cur -ge 0 -and $script:Cur -lt $script:Steps.Count) {
        $p = $script:Steps[$script:Cur]; Set-StepState $p $p.Worst
    }
    # langkah yang dilewati (mis. uninstall tidak mencetak semua) -> tandai ok bila sukses
    foreach ($s in $script:Steps) { if ($s.State -eq 'idle' -and $code -eq 0) { Set-StepState $s 'ok' } }
    Set-Progress 1
    try { Add-Content (Join-Path $AppDir 'setup.log') -Value ('{0} [UI] mode={1} exit={2}' -f (Get-Date -Format s), $script:Mode, $code) } catch {}
    Start-Sleep -Milliseconds 350
    Show-Done $code
    if ($AutoRun) {
        Set-Content (Join-Path $env:TEMP 'gwb-ui-autorun.txt') "exit=$code warns=$($script:Warns.Count) errs=$($script:Problems.Count)"
        $script:Shot = New-Object System.Windows.Threading.DispatcherTimer
        $script:Shot.Interval = [TimeSpan]::FromMilliseconds(1200)
        $script:Shot.Add_Tick({ $script:Shot.Stop(); if ($Snapshot) { Save-Snapshot $Snapshot }; $win.Close() })
        $script:Shot.Start()
    }
}

function Add-DoneRow([string]$text, [string]$kind) {
    $sp = New-Object System.Windows.Controls.StackPanel
    $sp.Orientation = 'Horizontal'; $sp.Margin = '0,4,0,4'
    $p = New-Object System.Windows.Shapes.Path
    $p.Data = [System.Windows.Media.Geometry]::Parse($G[$kind]); $p.Stroke = Brush $C[$kind]
    $p.StrokeThickness = 1.8; $p.StrokeStartLineCap = 'Round'; $p.StrokeEndLineCap = 'Round'; $p.StrokeLineJoin = 'Round'
    $p.Width = 16; $p.Height = 16; $p.VerticalAlignment = 'Top'; $p.Margin = '0,1,10,0'
    $t = New-Object System.Windows.Controls.TextBlock
    $t.Text = $text; $t.TextWrapping = 'Wrap'; $t.MaxWidth = 420; $t.FontSize = 12.5
    [void]$sp.Children.Add($p); [void]$sp.Children.Add($t)
    [void]$ui.DoneList.Children.Add($sp)
}

function Show-Done([int]$code) {
    $ui.DoneList.Children.Clear()
    $ok = ($code -eq 0)
    $hex = if ($ok) { $C.ok } else { $C.err }
    $ui.DoneRing.Fill = Brush ('#22' + $hex.TrimStart('#')); $ui.DoneRing.Stroke = Brush ('#66' + $hex.TrimStart('#'))
    $ui.DoneIcon.Stroke = Brush $hex
    $ui.DoneIcon.Data = [System.Windows.Media.Geometry]::Parse($(if ($ok) { 'M10,20 L17,27 L30,12' } else { 'M12,12 L28,28 M28,12 L12,28' }))
    switch ($script:Mode) {
        'uninstall' {
            $ui.DoneTitle.Text = if ($ok) { 'Sudah di-uninstall' } else { 'Uninstall bermasalah' }
            $ui.DoneMsg.Text = if ($ok) { 'Shortcut, autostart, dan entri Apps sudah dihapus. Bisa di-install lagi kapan saja dari folder ini.' } else { 'Ada langkah yang gagal, cek log.' }
            $ui.BtnDoneRight.Content = 'Selesai'
        }
        'check' {
            $ui.DoneTitle.Text = if ($script:Problems.Count) { 'Ada yang perlu diperbaiki' } elseif ($script:Warns.Count) { 'Hampir semua beres' } else { 'Semua beres' }
            $ui.DoneMsg.Text = 'Mode cek tidak mengubah apa pun.'
            $ui.BtnDoneRight.Content = if ($script:Problems.Count -or $script:Warns.Count) { 'Perbaiki sekarang' } else { 'Kembali' }
        }
        default {
            $ui.DoneTitle.Text = if ($ok) { 'Terpasang!' } else { 'Install gagal' }
            $ui.DoneMsg.Text = if ($ok) { 'Gemini Web Bridge siap dipakai. Restart Hermes Desktop kalau provider baru belum muncul di picker model.' } else { 'Beberapa langkah gagal. Perbaiki lalu coba lagi.' }
            $ui.BtnDoneRight.Content = if ($ok) { 'Buka Gemini Web Bridge' } else { 'Coba lagi' }
        }
    }
    foreach ($m in $script:Problems) { Add-DoneRow $m 'err' }
    foreach ($m in $script:Warns) { Add-DoneRow $m 'warn' }
    if ($ok -and -not $script:Problems.Count -and -not $script:Warns.Count) {
        $okLines = @($script:LogLines | Where-Object { $_ -match '\[OK\]\s+(akun|sinkron Hermes|server)' } | ForEach-Object { ($_ -replace '^\s*\[OK\]\s+', '') })
        foreach ($m in ($okLines | Select-Object -First 3)) { Add-DoneRow $m 'ok' }
    }
    $ui.DoneCard.Visibility = if ($ui.DoneList.Children.Count) { 'Visible' } else { 'Collapsed' }
    Show-Page 'PageDone'
    $pop = New-Object System.Windows.Media.Animation.DoubleAnimation 0.4, 1, ([System.Windows.Duration][TimeSpan]::FromMilliseconds(480))
    $be = New-Object System.Windows.Media.Animation.BackEase; $be.EasingMode = 'EaseOut'; $be.Amplitude = 0.5; $pop.EasingFunction = $be
    $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleXProperty, $pop)
    $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $pop)
}

function Save-Snapshot([string]$path) {
    $win.UpdateLayout()
    $dpi = 1.5
    $w = [int]($win.ActualWidth * $dpi); $h = [int]($win.ActualHeight * $dpi)
    $rtb = New-Object System.Windows.Media.Imaging.RenderTargetBitmap $w, $h, (96 * $dpi), (96 * $dpi), ([System.Windows.Media.PixelFormats]::Pbgra32)
    $rtb.Render($ui.Root)
    $enc = New-Object System.Windows.Media.Imaging.PngBitmapEncoder
    $enc.Frames.Add([System.Windows.Media.Imaging.BitmapFrame]::Create($rtb))
    $fs = [IO.File]::Create($path); $enc.Save($fs); $fs.Close()
}

# timer: baca output setup.ps1 tanpa thread tambahan
$script:Timer = New-Object System.Windows.Threading.DispatcherTimer
$script:Timer.Interval = [TimeSpan]::FromMilliseconds(80)
$script:Timer.Add_Tick({
    $n = 0
    while ($script:ReadTask -and $script:ReadTask.IsCompleted -and $n -lt 50) {
        $line = $script:ReadTask.Result
        if ($null -eq $line) {
            $script:ReadTask = $null
            $script:Proc.WaitForExit()
            On-Finished $script:Proc.ExitCode
            return
        }
        On-Line $line
        $script:ReadTask = $script:Proc.StandardOutput.ReadLineAsync()
        $n++
    }
})

function Get-InstallFlags {
    $f = @()
    if (-not $ui.OptAutostart.IsChecked) { $f += '-NoAutostart' }
    if (-not $ui.OptDesktop.IsChecked) { $f += '-NoDesktopShortcut' }
    if ($ui.OptFirewall.IsChecked -and $ui.OptFirewall.IsEnabled) { $f += '-Firewall' }
    if (-not $ui.OptStart.IsChecked) { $f += '-NoStart' }
    elseif (Test-Installed) { $f += '-Restart' }
    return $f
}

# ======================================================================= events
$ui.Header.Add_MouseLeftButtonDown({ if ($_.ButtonState -eq 'Pressed') { try { $win.DragMove() } catch {} } })
$ui.BtnMin.Add_Click({ $win.WindowState = 'Minimized' })
$ui.BtnClose.Add_Click({ if (-not $script:Running) { $win.Close() } })
$win.Add_Closing({ if ($script:Running) { $_.Cancel = $true } })
$win.Add_KeyDown({ if ($_.Key -eq 'Escape' -and -not $script:Running) { $win.Close() } })

$ui.BtnInstall.Add_Click({ Start-Setup 'install' (Get-InstallFlags) })
$ui.BtnCheck.Add_Click({ Start-Setup 'check' @('-Check') })
$ui.BtnGoUninstall.Add_Click({ $ui.OptPurge.IsChecked = $false; Show-Page 'PageUninstall' })
$ui.BtnCancelUn.Add_Click({ Refresh-Home; Show-Page 'PageHome' })
$ui.BtnDoUninstall.Add_Click({
    $f = @('-Uninstall')
    if ($ui.OptPurge.IsChecked) { $f += '-Purge' }
    Start-Setup 'uninstall' $f
})
$ui.BtnLog.Add_Click({
    if (-not $script:Running -and [string]$ui.BtnLog.Content -eq 'Kembali') { Show-Page 'PageDone'; return }
    if ($ui.LogBox.Visibility -eq 'Visible') { $ui.LogBox.Visibility = 'Collapsed'; $ui.StepList.Visibility = 'Visible'; $ui.BtnLog.Content = 'Lihat log' }
    else { $ui.LogBox.Visibility = 'Visible'; $ui.StepList.Visibility = 'Collapsed'; $ui.BtnLog.Content = 'Lihat langkah' }
})
$ui.BtnDoneLeft.Add_Click({
    $ui.LogBox.Visibility = 'Visible'; $ui.StepList.Visibility = 'Collapsed'; $ui.BtnLog.Content = 'Lihat langkah'
    $ui.ProgTitle.Text = 'Log'; $ui.BtnLog.Content = 'Kembali'; Show-Page 'PageProgress'
})
$ui.BtnDoneRight.Add_Click({
    $txt = [string]$ui.BtnDoneRight.Content
    switch -Wildcard ($txt) {
        'Buka*' { if (Test-Path $ExePath) { Start-Process $ExePath -WorkingDirectory $AppDir }; $win.Close() }
        'Perbaiki*' { Refresh-Home; Start-Setup 'install' (Get-InstallFlags) }
        'Coba*' { Refresh-Home; Show-Page 'PageHome' }
        'Kembali' { Refresh-Home; Show-Page 'PageHome' }
        default { $win.Close() }
    }
})

# ======================================================================= start
if (Test-Path $IconPng) {
    $bmp = New-Object System.Windows.Media.Imaging.BitmapImage
    $bmp.BeginInit(); $bmp.UriSource = New-Object Uri $IconPng; $bmp.CacheOption = 'OnLoad'; $bmp.EndInit()
    $ui.Logo.Source = $bmp
    $win.Icon = $bmp
}
Refresh-Home
$ui.PageHome.Visibility = 'Visible'

$win.Add_ContentRendered({
    if ($Uninstall -and -not $Snapshot) { Show-Page 'PageUninstall' }
    if ($AutoRun) {
        switch ($AutoRun) {
            'check' { Start-Setup 'check' @('-Check') }
            'install' { Start-Setup 'install' (Get-InstallFlags) }
            'uninstall' { Start-Setup 'uninstall' @('-Uninstall') }
        }
        return
    }
    if ($Snapshot) {
        switch ($Page) {
            'uninstall' { $ui.PageHome.Visibility = 'Collapsed'; $ui.PageUninstall.Visibility = 'Visible' }
            'progress' {
                $script:Steps = @($InstallSteps | ForEach-Object { New-StepRow $_ })
                Set-StepState $script:Steps[0] 'ok'; $script:Steps[0].Detail.Text = '.venv sehat (Python 3.14.9)'; $script:Steps[0].Detail.Visibility = 'Visible'
                Set-StepState $script:Steps[1] 'ok'
                Set-StepState $script:Steps[2] 'warn'; $script:Steps[2].Detail.Text = 'contoh peringatan'; $script:Steps[2].Detail.Visibility = 'Visible'; $script:Steps[2].Detail.Foreground = Brush $C.warn
                Set-StepState $script:Steps[3] 'run'
                $ui.PageHome.Visibility = 'Collapsed'; $ui.PageProgress.Visibility = 'Visible'
                $ui.ProgFill.Width = 486 * 0.45; $ui.ProgPct.Text = '45%'; $ui.ProgLine.Text = 'pip install -r requirements.txt ...'
            }
            'done' { $script:Mode = 'install'; $script:LogLines.Add('  [OK]   akun: a@gmail.com, b@gmail.com'); $script:LogLines.Add('  [OK]   sinkron Hermes: 3 config, provider 4'); Show-Done 0; $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleXProperty, $null); $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $null) }
            'fail' { $script:Mode = 'install'; $script:Problems.Add('Python >= 3.11 tidak ada'); $script:Warns.Add('WebView2 belum terpasang'); Show-Done 1; $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleXProperty, $null); $ui.DoneScale.BeginAnimation([System.Windows.Media.ScaleTransform]::ScaleYProperty, $null) }
        }
        foreach ($p in 'PageHome', 'PageUninstall', 'PageProgress', 'PageDone') { $ui[$p].BeginAnimation([System.Windows.UIElement]::OpacityProperty, $null); $ui[$p].Opacity = 1; $ui[$p].RenderTransform = $null }
        $win.Dispatcher.Invoke([Action] { Save-Snapshot $Snapshot }, 'ContextIdle')
        $win.Close()
    }
})

[void]$win.ShowDialog()

<#
  Gemini Web Bridge - setup otomatis (idempotent, aman dijalankan berulang).

  Pemakaian (atau klik ganda Setup.cmd):
    setup.ps1                 install / perbaiki semuanya lalu jalankan app
    setup.ps1 -Check          cek saja, tidak mengubah apa pun
    setup.ps1 -Force          paksa install ulang paket pip + rebuild exe
    setup.ps1 -NoStart        jangan jalankan app di akhir
    setup.ps1 -NoAutostart    jangan pasang autostart Windows (hapus kalau ada)
    setup.ps1 -Firewall       buat rule firewall LAN (minta UAC sekali)
    setup.ps1 -Restart        restart app di akhir (pakai kode terbaru)
    setup.ps1 -NoDesktopShortcut  jangan buat shortcut Desktop (hapus kalau ada)
    setup.ps1 -Uninstall      hapus shortcut + autostart + entri Apps + hentikan app (data & venv tetap)
    setup.ps1 -Uninstall -Purge   + pindahkan data (venv, login WebView2, cache, log) ke Recycle Bin
    GUI: "Gemini Web Bridge Setup.exe" / installer-ui.ps1

  Langkah: Python >=3.11 -> .venv -> paket pip -> WebView2 Runtime -> settings.json
           -> build "Gemini Web Bridge.exe" -> VBS + shortcut + autostart
           -> (firewall) -> jalankan + health check + status sinkron Hermes.
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Force,
    [switch]$NoStart,
    [switch]$NoAutostart,
    [switch]$Firewall,
    [switch]$NoDesktopShortcut,
    [switch]$Restart,
    [switch]$Uninstall,
    [switch]$Purge
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$AppDir   = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppName  = 'AI Web Bridge'
$ExeName  = 'Gemini Web Bridge'
$ExePath  = Join-Path $AppDir "$ExeName.exe"
$VbsPath  = Join-Path $AppDir 'Start-Gemini-Web-Bridge.vbs'
$VenvDir  = Join-Path $AppDir '.venv'
$VenvPy   = Join-Path $VenvDir 'Scripts\python.exe'
$ReqFile  = Join-Path $AppDir 'requirements.txt'
$Settings = Join-Path $AppDir 'settings.json'
$LogFile  = Join-Path $AppDir 'setup.log'
$Port     = if ($env:GEMINI_BRIDGE_PORT) { [int]$env:GEMINI_BRIDGE_PORT } else { 38480 }
$Base     = "http://127.0.0.1:$Port"
$Startup  = [Environment]::GetFolderPath('Startup')
if (-not $Startup -and $env:APPDATA) { $Startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
$Programs = [Environment]::GetFolderPath('Programs')
if (-not $Programs -and $env:APPDATA) { $Programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs' }
$Desktop  = [Environment]::GetFolderPath('Desktop')
if (-not $Desktop -and $env:USERPROFILE) { $Desktop = Join-Path $env:USERPROFILE 'Desktop' }
foreach ($sf in @($Startup, $Programs, $Desktop)) { if ($sf) { try { New-Item -ItemType Directory -Path $sf -Force | Out-Null } catch {} } }
$Csc      = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$WV2Guid  = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
$FwRule   = 'AI Web Bridge (LAN)'
$MinPy    = [version]'3.11'
$UninstKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\GeminiWebBridge'
$SetupExe = Join-Path $AppDir "$ExeName Setup.exe"

$script:Problems = New-Object System.Collections.Generic.List[string]

# ------------------------------------------------------------------ util
function Log([string]$msg, [string]$level = 'INFO') {
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 's'), $level, $msg
    try { Add-Content -Path $LogFile -Value $line -Encoding UTF8 } catch {}
}
function Step([string]$m) { Write-Host ''; Write-Host "== $m" -ForegroundColor Cyan; Log "== $m" }
function Ok([string]$m)   { Write-Host "  [OK]   $m" -ForegroundColor Green; Log $m 'OK' }
function Info([string]$m) { Write-Host "  [..]   $m" -ForegroundColor Gray; Log $m }
function Warn([string]$m) { Write-Host "  [!]    $m" -ForegroundColor Yellow; Log $m 'WARN' }
function Bad([string]$m)  { Write-Host "  [X]    $m" -ForegroundColor Red; Log $m 'ERR'; $script:Problems.Add($m) }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-PyVersion([string]$exe) {
    try {
        $v = & $exe -c "import sys;print('%d.%d.%d' % sys.version_info[:3])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $v) { return [version]($v | Select-Object -First 1).Trim() }
    } catch {}
    return $null
}

function Read-PyvenvCfg {
    $cfg = Join-Path $VenvDir 'pyvenv.cfg'
    $h = @{}
    if (Test-Path $cfg) {
        foreach ($l in Get-Content $cfg) {
            $i = $l.IndexOf('=')
            if ($i -gt 0) { $h[$l.Substring(0, $i).Trim()] = $l.Substring($i + 1).Trim() }
        }
    }
    return $h
}

function Test-VenvHealthy {
    if (-not (Test-Path $VenvPy)) { return $false }
    $cfg = Read-PyvenvCfg
    if (-not $cfg['home'] -or -not (Test-Path $cfg['home'])) { return $false }
    $v = Get-PyVersion $VenvPy
    return ($v -and $v -ge $MinPy)
}

function Invoke-NativeQuiet([scriptblock]$Block) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Block 2>&1
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Find-BasePython {
    $cands = New-Object System.Collections.Generic.List[string]
    if ($env:GWB_PYTHON) { $cands.Add($env:GWB_PYTHON) }
    $hermesTools = Join-Path $env:LOCALAPPDATA 'hermes\tools'
    if (Test-Path $hermesTools) {
        Get-ChildItem $hermesTools -Directory -Filter 'python-3.*' -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object { $cands.Add((Join-Path $_.FullName 'python.exe')) }
    }
    foreach ($root in @('C:\', (Join-Path $env:LOCALAPPDATA 'Programs\Python'), $env:ProgramFiles)) {
        if (Test-Path $root) {
            Get-ChildItem $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { $cands.Add((Join-Path $_.FullName 'python.exe')) }
        }
    }
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        try {
            $p = Invoke-NativeQuiet { & $py.Source -3 -c "import sys;print(sys.executable)" } | Where-Object { $_ -is [string] -or $_ -notmatch 'ErrorRecord' }
            $pTxt = ($p | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $pTxt) { $cands.Add(($pTxt -split "`r?`n")[0].Trim()) }
        } catch {}
    }
    Get-Command python.exe -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notmatch 'WindowsApps' } | ForEach-Object { $cands.Add($_.Source) }

    foreach ($c in ($cands | Select-Object -Unique)) {
        if (-not (Test-Path $c)) { continue }
        $v = Get-PyVersion $c
        if ($v -and $v -ge $MinPy) {
            # hanya python "asli" (punya python3XX.dll di folder home) yg bisa dipakai launcher exe
            try {
                $realExe = (& $c -c "import sys;print(getattr(sys,'_base_executable',sys.executable))" 2>$null | Select-Object -First 1).Trim()
                if ($realExe -and (Test-Path $realExe)) { $c = $realExe }
            } catch {}
            $pyHome = Split-Path -Parent $c
            $hasDll = @(Get-ChildItem $pyHome -Filter 'python3*.dll' -ErrorAction SilentlyContinue | Where-Object { $_.BaseName -match '^python3\d+$' }).Count -gt 0
            if ($hasDll) { return @{ Exe = $c; Version = $v } }
        }
    }
    return $null
}

function Get-BridgeProcs {
    $out = @()
    $out += Get-Process -Name $AppName -ErrorAction SilentlyContinue
    try {
        $out += Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and ($_.CommandLine -match [regex]::Escape($AppDir) -or $_.CommandLine -match 'gemini-web-bridge') -and $_.CommandLine -match 'tray_app|server\.py' } |
            ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
    } catch {}
    return @($out | Where-Object { $_ } | Sort-Object Id -Unique)
}

function Stop-Supervisor {
    # supervisor VBS (auto-restart) harus mati dulu, kalau tidak dia menyalakan app lagi
    try {
        Get-CimInstance Win32_Process -Filter "Name='wscript.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'Gemini[- ]Web[- ]Bridge\.vbs' } |
            ForEach-Object { & taskkill.exe /F /PID $_.ProcessId 2>$null | Out-Null; Info "hentikan supervisor PID $($_.ProcessId)" }
    } catch {}
}

function Set-CleanExit([string]$why) {
    # tandai keluar normal supaya crash guard tidak menghitungnya sebagai "mati mendadak"
    $rs = Join-Path $AppDir 'runstate.json'
    if (-not (Test-Path $rs)) { return }
    try {
        $o = Get-Content $rs -Raw | ConvertFrom-Json
        $o.state = 'stopped'; $o.clean = $true
        $o | Add-Member -NotePropertyName exit_reason -NotePropertyValue $why -Force
        [IO.File]::WriteAllText($rs, ($o | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
    } catch {}
}

function Stop-Bridge {
    Stop-Supervisor
    $procs = Get-BridgeProcs
    if (-not $procs) { return $false }
    Set-CleanExit "dihentikan setup.ps1"
    foreach ($p in $procs) {
        Info "hentikan PID $($p.Id) ($($p.ProcessName))"
        & taskkill.exe /T /F /PID $p.Id 2>$null | Out-Null
    }
    for ($i = 0; $i -lt 20; $i++) {
        if (-not (Get-BridgeProcs)) { break }
        Start-Sleep -Milliseconds 300
    }
    Start-Sleep -Milliseconds 800   # lepaskan lock file exe + port
    return $true
}

function Get-Health {
    try { return Invoke-RestMethod -Uri "$Base/health" -TimeoutSec 3 } catch { return $null }
}

function New-Shortcut([string]$lnk, [string]$target, [string]$arguments, [string]$icon) {
    $sh = New-Object -ComObject WScript.Shell
    $s = $sh.CreateShortcut($lnk)
    $s.TargetPath = $target
    $s.Arguments = $arguments
    $s.WorkingDirectory = $AppDir
    if ($icon -and (Test-Path $icon)) { $s.IconLocation = "$icon,0" }
    $s.Description = $AppName
    $s.Save()
}

function Get-WebView2Version {
    foreach ($k in @("HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$WV2Guid",
                     "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$WV2Guid",
                     "HKCU:\Software\Microsoft\EdgeUpdate\Clients\$WV2Guid")) {
        try {
            $pv = (Get-ItemProperty -Path $k -Name pv -ErrorAction Stop).pv
            if ($pv -and $pv -ne '0.0.0.0') { return $pv }
        } catch {}
    }
    return $null
}

# ------------------------------------------------------------------ uninstall
if ($Uninstall) {
    Write-Host "Gemini Web Bridge setup - UNINSTALL" -ForegroundColor Magenta
    Log "---- uninstall start (Purge=$Purge)"
    Step '1. Hentikan app'
    if (Stop-Bridge) { Ok 'app dihentikan' } else { Ok 'app tidak sedang jalan' }

    Step '2. Shortcut & autostart'
    $n = 0
    foreach ($f in @((Join-Path $Startup "$AppName.vbs"), (Join-Path $Startup "$AppName.lnk"),
                     (Join-Path $Desktop "$AppName.lnk"), (Join-Path $Programs "$AppName.lnk"),
                     (Join-Path $Programs "$AppName Setup.lnk"))) {
        if (Test-Path $f) { Remove-Item $f -Force; Ok "hapus $f"; $n++ }
    }
    if ($n -eq 0) { Ok 'tidak ada shortcut tersisa' }

    Step '3. Entri Apps & features'
    if (Test-Path $UninstKey) { Remove-Item $UninstKey -Recurse -Force; Ok 'dihapus dari Settings > Apps' }
    else { Ok 'tidak terdaftar' }
    $aumidKey = 'HKCU:\Software\Classes\AppUserModelId\Gaza.GeminiWebBridge'
    if (Test-Path $aumidKey) { Remove-Item $aumidKey -Recurse -Force -ErrorAction SilentlyContinue }
    if (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue) {
        if (Get-NetFirewallRule -DisplayName $FwRule -ErrorAction SilentlyContinue) {
            Warn "rule firewall '$FwRule' masih ada (hapus manual sebagai admin bila perlu)"
        }
    }

    Step '4. Data aplikasi'
    if (-not $Purge) { Ok 'data, login & venv dipertahankan (install ulang langsung jalan)' }
    else {
        Add-Type -AssemblyName Microsoft.VisualBasic
        $items = @('.venv', 'webview-data', 'brave-profile', 'media', '__pycache__', '_old', '_wvtest', '_wvtest2', '_wvmemtest',
                   'bridge.log', 'launcher.log', 'crash.log', 'setup.log', 'supervisor.log', 'supervisor.count', 'runstate.json',
                   'settings.json', 'settings.json.bak', 'convs.json', 'convs.json.bak', 'accounts_cache.json', 'accounts_cache.json.bak',
                   'bridge-chats.json', 'bridge-chats.json.bak', 'crash_history.json', 'crash_history.json.bak',
                   'update_state.json', '.gwb-version.json', "$AppName.exe.bak")
        foreach ($it in $items) {
            $pth = Join-Path $AppDir $it
            if (-not (Test-Path $pth)) { continue }
            try {
                if ((Get-Item $pth -Force).PSIsContainer) {
                    [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($pth, 'OnlyErrorDialogs', 'SendToRecycleBin')
                } else {
                    [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($pth, 'OnlyErrorDialogs', 'SendToRecycleBin')
                }
                Ok "ke Recycle Bin: $it"
            } catch { Warn "gagal pindah $it : $($_.Exception.Message)" }
        }
    }
    Write-Host ''
    Write-Host 'SELESAI - Gemini Web Bridge di-uninstall. Kode sumber tetap di folder ini.' -ForegroundColor Green
    Log '---- uninstall OK'
    exit 0
}

$modeTxt = if ($Check) { 'CEK SAJA' } else { 'INSTALL / PERBAIKI' }
Write-Host "Gemini Web Bridge setup - $modeTxt" -ForegroundColor Magenta
Write-Host "Folder: $AppDir"
Log "---- setup start (Check=$Check Force=$Force NoStart=$NoStart NoAutostart=$NoAutostart Firewall=$Firewall)"

$needRestart = $false

# ------------------------------------------------------------------ 1. Python + venv
Step '1. Python & virtualenv'
if ((Test-VenvHealthy) -and -not $Force) {
    $cfg = Read-PyvenvCfg
    Ok ".venv sehat (Python $(Get-PyVersion $VenvPy), home $($cfg['home']))"
} else {
    if (Test-Path $VenvPy) { Warn '.venv rusak / home Python hilang' } else { Warn '.venv belum ada' }
    if ($Check) { Bad '.venv perlu dibuat ulang (jalankan tanpa -Check)' }
    else {
        $pyBase = Find-BasePython
        if (-not $pyBase) {
            Warn "Python >= $MinPy tidak ditemukan, coba winget..."
            $wg = Get-Command winget.exe -ErrorAction SilentlyContinue
            if ($wg) {
                & $wg.Source install --id Python.Python.3.13 -e --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
                $pyBase = Find-BasePython
            }
        }
        if (-not $pyBase) { Bad "Python >= $MinPy tidak ada. Install dari python.org lalu jalankan lagi (atau set GWB_PYTHON=path\python.exe)."; }
        else {
            Info "pakai Python $($pyBase.Version) di $($pyBase.Exe)"
            if (Test-Path $VenvDir) {
                if (Stop-Bridge) { $needRestart = $true }
                $bak = "$VenvDir.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
                Rename-Item $VenvDir $bak
                Info "venv lama dipindah ke $bak"
            }
            & $pyBase.Exe -m venv $VenvDir
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) { Bad 'gagal membuat .venv' }
            else { Ok ".venv dibuat (Python $(Get-PyVersion $VenvPy))"; $Force = $true }
        }
    }
}

# ------------------------------------------------------------------ 2. paket pip
Step '2. Paket Python'
$importTest = "import fastapi, uvicorn, webview, pystray, PIL, psutil, yaml, qrcode, clr; print('ok')"
if (Test-Path $VenvPy) {
    $reqHash = (Get-FileHash $ReqFile -Algorithm SHA256).Hash
    $stamp = Join-Path $VenvDir '.gwb-req-hash'
    $oldHash = if (Test-Path $stamp) { (Get-Content $stamp -Raw).Trim() } else { '' }
    $impOk = $false
    try { $r = & $VenvPy -c $importTest 2>$null; $impOk = ($LASTEXITCODE -eq 0 -and "$r" -match 'ok') } catch {}
    if ($impOk -and $oldHash -eq $reqHash -and -not $Force) {
        Ok 'semua paket terpasang & requirements tidak berubah'
    } elseif ($Check) {
        if ($impOk) { Warn 'paket bisa di-import, tapi requirements.txt berubah sejak install terakhir' }
        else { Bad 'ada paket yang hilang (jalankan tanpa -Check)' }
    } else {
        Info 'pip install -r requirements.txt ...'
        Invoke-NativeQuiet { & $VenvPy -m pip install --disable-pip-version-check --upgrade pip -q } | Out-Null
        Invoke-NativeQuiet { & $VenvPy -m pip install --disable-pip-version-check -q -r $ReqFile } | ForEach-Object { Log "pip: $_" }
        $r = Invoke-NativeQuiet { & $VenvPy -c $importTest }
        if ($LASTEXITCODE -eq 0 -and ("$r" -match 'ok')) { Set-Content $stamp $reqHash -Encoding ASCII; Ok 'paket terpasang & import OK' }
        else { Bad "import gagal: $r (lihat setup.log)" }
    }
} else { Bad 'lewati: .venv tidak ada' }

# ------------------------------------------------------------------ 3. WebView2
Step '3. Microsoft Edge WebView2 Runtime'
$wv = Get-WebView2Version
if ($wv) { Ok "WebView2 $wv" }
elseif ($Check) { Bad 'WebView2 Runtime tidak ada' }
else {
    Info 'unduh & pasang WebView2 Runtime...'
    $tmp = Join-Path $env:TEMP 'MicrosoftEdgeWebview2Setup.exe'
    try {
        Invoke-WebRequest 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $tmp -UseBasicParsing
        Start-Process $tmp -ArgumentList '/silent', '/install' -Wait
        $wv = Get-WebView2Version
        if ($wv) { Ok "WebView2 $wv terpasang" } else { Bad 'WebView2 gagal terpasang' }
    } catch { Bad "gagal unduh WebView2: $($_.Exception.Message)" }
}

# ------------------------------------------------------------------ 4. settings.json
Step '4. settings.json'
$defaults = [ordered]@{
    mode = 'auto'; enabled = @{ '0' = $true; '1' = $true; '2' = $true }; paused = $false
    cooldown_min = 30; pin_tabs = $false
    slots = @(0); slots_manual = $false; engine_mode = 'webview2'
    hidden_browser = $true; auto_brave = $true; low_ram = $true; idle_sleep_min = 3
    obsidian_skills = $true; lan_access = $false; local_tools = $true; auto_recover = $true; auto_update = $true
}
$settingsObj = $null
if (Test-Path $Settings) {
    try { $settingsObj = Get-Content $Settings -Raw -Encoding UTF8 | ConvertFrom-Json } catch { Bad "settings.json tidak valid JSON: $($_.Exception.Message)" }
}
if ($settingsObj -or -not (Test-Path $Settings)) {
    if (-not $settingsObj) { $settingsObj = New-Object psobject }
    $added = @()
    foreach ($k in $defaults.Keys) {
        if (-not ($settingsObj.PSObject.Properties.Name -contains $k)) {
            $settingsObj | Add-Member -NotePropertyName $k -NotePropertyValue $defaults[$k]; $added += $k
        }
    }
    if ($settingsObj.lan_access -and -not $settingsObj.lan_token) {
        $tok = 'gwb-' + (-join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ }))
        $settingsObj | Add-Member -NotePropertyName lan_token -NotePropertyValue $tok -Force; $added += 'lan_token'
    }
    if ($added.Count -eq 0) { Ok 'lengkap (nilai milikmu tidak diubah)' }
    elseif ($Check) { Warn "key belum ada: $($added -join ', ')" }
    else {
        if (Test-Path $Settings) { Copy-Item $Settings "$Settings.bak-setup" -Force }
        $json = $settingsObj | ConvertTo-Json -Depth 10
        [IO.File]::WriteAllText($Settings, $json, (New-Object Text.UTF8Encoding $false))
        Ok "ditambah default: $($added -join ', ')"
    }
}
$lanOn = [bool]($settingsObj -and $settingsObj.lan_access)

# ------------------------------------------------------------------ 5. exe launcher
Step "5. $AppName.exe"
$src = Join-Path $AppDir 'tools\launcher.cs'
$ico = Join-Path $AppDir 'extension\icons\icon.ico'
$needBuild = (-not (Test-Path $ExePath)) -or $Force -or
             ((Test-Path $src) -and (Get-Item $src).LastWriteTime -gt (Get-Item $ExePath).LastWriteTime)
if (-not $needBuild) { Ok 'exe up-to-date' }
elseif ($Check) { Warn 'exe perlu di-build ulang (launcher.cs lebih baru / exe hilang)' }
elseif (-not (Test-Path $Csc)) { Warn 'csc.exe (.NET Framework 4) tidak ada -> pakai fallback pythonw via VBS' }
elseif (-not (Test-Path $src)) { Warn 'tools\launcher.cs tidak ada -> pakai fallback pythonw via VBS' }
else {
    $tmpExe = Join-Path $env:TEMP "gwb-build-$PID.exe"
    $cscArgs = @('-nologo', '-target:winexe', '-platform:x64', '-optimize+', "-out:$tmpExe")
    if (Test-Path $ico) { $cscArgs += "-win32icon:$ico" }
    $cscArgs += $src
    $o = Invoke-NativeQuiet { & $Csc @cscArgs }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $tmpExe)) { Bad "build gagal: $o" }
    else {
        if (Stop-Bridge) { $needRestart = $true }
        if (Test-Path $ExePath) { Copy-Item $ExePath "$ExePath.bak" -Force }
        Move-Item $tmpExe $ExePath -Force
        Ok 'exe di-build (deteksi versi Python otomatis)'
    }
}

# Setup.exe (pembuka tampilan install/uninstall)
$setupSrc = Join-Path $AppDir 'tools\setup-launcher.cs'
if ((Test-Path $setupSrc) -and (Test-Path $Csc)) {
    $needSetup = (-not (Test-Path $SetupExe)) -or $Force -or ((Get-Item $setupSrc).LastWriteTime -gt (Get-Item $SetupExe).LastWriteTime)
    if (-not $needSetup) { Ok 'Setup.exe up-to-date' }
    elseif ($Check) { Warn 'Setup.exe perlu di-build' }
    else {
        $sArgs = @('-nologo', '-target:winexe', '-platform:anycpu', '-optimize+', "-out:$SetupExe")
        if (Test-Path $ico) { $sArgs += "-win32icon:$ico" }
        $sArgs += $setupSrc
        $o = Invoke-NativeQuiet { & $Csc @sArgs }
        if ($LASTEXITCODE -eq 0) { Ok "$AppName Setup.exe di-build" } else { Warn "build Setup.exe gagal: $o" }
    }
}

# ------------------------------------------------------------------ 6. VBS, shortcut, autostart
Step '6. Shortcut & autostart'
$useExe = Test-Path $ExePath
$pyw = Join-Path $VenvDir 'Scripts\pythonw.exe'
# Supervisor: jalankan app, tunggu sampai keluar; kalau keluarnya BUKAN normal (crash / dibunuh)
# -> nyalakan lagi otomatis (jeda bertambah, berhenti kalau crash beruntun 5x < 60 dtk).
$appCmd = if ($useExe) { 'q & d & "\' + $AppName + '.exe" & q' } else { 'q & d & "\.venv\Scripts\pythonw.exe" & q & " " & q & d & "\tray_app.py" & q' }
$vbsTpl = @'
' Gemini Web Bridge - launcher + supervisor auto-restart (dibuat oleh setup.ps1)
' Keluar normal (menu Keluar / shutdown Windows) -> berhenti. Crash / dibunuh -> nyala lagi.
Option Explicit
Dim sh, fso, d, q, args, i, rc, started, fast, restarts, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
d = "__DIR__"
sh.CurrentDirectory = d
q = Chr(34)
args = "__DEFARGS__"
For i = 0 To WScript.Arguments.Count - 1
  args = args & " " & WScript.Arguments(i)
Next
fast = 0 : restarts = 0

Function IsClean()
  Dim f, t
  IsClean = False
  If Not fso.FileExists(d & "\runstate.json") Then Exit Function
  Set f = fso.OpenTextFile(d & "\runstate.json", 1)
  t = Replace(Replace(Replace(f.ReadAll, " ", ""), vbCr, ""), vbLf, "") : f.Close
  If InStr(t, """clean"":true") > 0 Then IsClean = True
End Function

Sub LogLine(m)
  Dim f
  On Error Resume Next
  Set f = fso.OpenTextFile(d & "\supervisor.log", 8, True)
  f.WriteLine Now & "  " & m
  f.Close
End Sub

Sub SaveCount()
  Dim f
  On Error Resume Next
  Set f = fso.CreateTextFile(d & "\supervisor.count", True)
  f.Write CStr(restarts)
  f.Close
End Sub

SaveCount
Do
  started = Now
  cmd = __CMD__ & args
  rc = sh.Run(cmd, 0, True)
  If rc = 3 Then Exit Do
  If IsClean() Then Exit Do
  If fso.FileExists(d & "\supervisor.stop") Then Exit Do
  If DateDiff("s", started, Now) < 60 Then fast = fast + 1 Else fast = 0
  If fast >= 5 Then
    LogLine "crash beruntun 5x (<60 dtk) -> supervisor berhenti, cek crash.log / bridge.log"
    Exit Do
  End If
  restarts = restarts + 1
  SaveCount
  LogLine "app keluar mendadak (rc=" & rc & ") -> restart otomatis #" & restarts
  WScript.Sleep 3000 + fast * 5000
  args = " --tray"
Loop
'@
function Get-VbsText([string]$defArgs, [string]$dirExpr = '"__DIR__"', [bool]$isLiteralDir = $true) {
    $tpl = $vbsTpl.Replace('"__DIR__"', $dirExpr).Replace('__DEFARGS__', $defArgs).Replace('__CMD__', $appCmd)
    if ($isLiteralDir) { $tpl = $tpl.Replace('__DIR__', $AppDir) }
    return ($tpl -replace "`r?`n", "`r`n") + "`r`n"
}
$vbsText = Get-VbsText '' 'fso.GetParentFolderName(WScript.ScriptFullName)' $false
$curVbs = if (Test-Path $VbsPath) { Get-Content $VbsPath -Raw } else { '' }
if ($curVbs -eq $vbsText) { Ok 'Start-Gemini-Web-Bridge.vbs (supervisor) OK' }
elseif ($Check) { Warn 'Start-Gemini-Web-Bridge.vbs beda / belum ada' }
else { [IO.File]::WriteAllText($VbsPath, $vbsText, [Text.Encoding]::ASCII); Ok 'Start-Gemini-Web-Bridge.vbs (supervisor auto-restart) ditulis' }

# shortcut lewat supervisor supaya app yang dibuka manual juga dijaga
$target = Join-Path $env:WINDIR 'System32\wscript.exe'
$targs  = "//B `"$VbsPath`""
$icon   = if ($useExe) { $ExePath } else { $ico }
$deskLnk = Join-Path $Desktop "$AppName.lnk"
foreach ($lnk in @($deskLnk, (Join-Path $Programs "$AppName.lnk"))) {
    if ($NoDesktopShortcut -and $lnk -eq $deskLnk) {
        if (Test-Path $lnk) { if ($Check) { Warn 'shortcut Desktop ada (akan dihapus)' } else { Remove-Item $lnk -Force; Ok 'shortcut Desktop dihapus' } }
        else { Ok 'shortcut Desktop: tidak dipakai' }
        continue
    }
    if ($Check) { if (Test-Path $lnk) { Ok "ada: $lnk" } else { Warn "belum ada: $lnk" }; continue }
    New-Shortcut $lnk $target $targs $icon
    Ok "shortcut: $lnk"
}

# entri Settings > Apps (Apps & features) -> Uninstall membuka GUI
$ver = '2.0'
try { $ver = (Get-Content (Join-Path $AppDir 'extension\manifest.json') -Raw | ConvertFrom-Json).version } catch {}
if ($Check) {
    if (Test-Path $UninstKey) { Ok 'terdaftar di Settings > Apps' } else { Warn 'belum terdaftar di Settings > Apps' }
} else {
    $uiCmd = if (Test-Path $SetupExe) { "`"$SetupExe`"" } else { "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File `"$(Join-Path $AppDir 'installer-ui.ps1')`"" }
    New-Item -Path $UninstKey -Force | Out-Null
    $props = @{
        DisplayName = $AppName; DisplayVersion = $ver; Publisher = 'gaza'
        DisplayIcon = $(if ($useExe) { "$ExePath,0" } else { $ico })
        InstallLocation = $AppDir
        UninstallString = "$uiCmd -Uninstall"
        ModifyPath = $uiCmd
        QuietUninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $AppDir 'setup.ps1')`" -Uninstall"
        URLInfoAbout = $Base
    }
    foreach ($k in $props.Keys) { Set-ItemProperty -Path $UninstKey -Name $k -Value $props[$k] }
    Set-ItemProperty -Path $UninstKey -Name NoRepair -Value 0 -Type DWord
    Set-ItemProperty -Path $UninstKey -Name InstallDate -Value (Get-Date -Format yyyyMMdd)
    Ok "terdaftar di Settings > Apps (v$ver)"
    $aumidKey = 'HKCU:\Software\Classes\AppUserModelId\Gaza.GeminiWebBridge'
    $iconPng128 = Join-Path $AppDir 'extension\icons\icon-128.png'
    $toastIcon = if (Test-Path $iconPng128) { $iconPng128 } else { $ico }
    try {
        New-Item -Path $aumidKey -Force | Out-Null
        Set-ItemProperty -Path $aumidKey -Name DisplayName -Value $AppName
        if (Test-Path $toastIcon) { Set-ItemProperty -Path $aumidKey -Name IconUri -Value $toastIcon }
        Set-ItemProperty -Path $aumidKey -Name IconBackgroundColor -Value '00000000'
    } catch {}
    if (Test-Path $SetupExe) {
        New-Shortcut (Join-Path $Programs "$AppName Setup.lnk") $SetupExe '' $SetupExe
        Ok "shortcut Start Menu: $AppName Setup"
    }
    foreach ($oldLnk in @((Join-Path $Desktop 'Gemini Web Bridge.lnk'), (Join-Path $Programs 'Gemini Web Bridge.lnk'), (Join-Path $Programs 'Gemini Web Bridge Setup.lnk'), (Join-Path $Startup 'Gemini Web Bridge.vbs'))) {
        if (Test-Path $oldLnk) { try { Remove-Item $oldLnk -Force } catch {} }
    }
}

$startVbs = Join-Path $Startup "$AppName.vbs"
if ($NoAutostart) {
    if (Test-Path $startVbs) { if ($Check) { Warn 'autostart aktif (akan dihapus dgn -NoAutostart)' } else { Remove-Item $startVbs -Force; Ok 'autostart dihapus' } }
    else { Ok 'autostart nonaktif' }
} elseif ($Check) {
    if (Test-Path $startVbs) { Ok "autostart: $startVbs" } else { Warn 'autostart belum dipasang' }
} else {
    [IO.File]::WriteAllText($startVbs, (Get-VbsText ' --tray'), [Text.Encoding]::ASCII)
    Ok "autostart (tray + auto-restart): $startVbs"
}

# ------------------------------------------------------------------ 7. firewall (opsional)
Step '7. Akses LAN / firewall'
if (-not $lanOn) { Ok 'lan_access=false -> hanya localhost, firewall tidak perlu' }
else {
    $has = $false
    try { $has = [bool](Get-NetFirewallRule -DisplayName $FwRule -ErrorAction SilentlyContinue) } catch {}
    if ($has) { Ok "rule '$FwRule' ada" }
    elseif (-not $Firewall -or $Check) { Warn "Akses LAN nyala tapi firewall belum diizinkan - nyalakan opsi 'Izinkan akses dari HP / LAN' (atau Setup.cmd -Firewall)" }
    else {
        $cmd = "New-NetFirewallRule -DisplayName '$FwRule' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -Profile Private"
        try {
            if (Test-Admin) { Invoke-Expression $cmd | Out-Null }
            else { Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile', '-Command', $cmd }
            Ok "rule '$FwRule' TCP $Port (Private) dibuat"
        } catch { Bad "gagal buat rule firewall: $($_.Exception.Message)" }
    }
}

# ------------------------------------------------------------------ 8. jalankan + health
Step '8. Jalankan & health check'
if ($Restart -and -not $Check -and -not $NoStart) { if (Stop-Bridge) { $needRestart = $true; Info 'restart untuk memakai kode terbaru' } }
$h = Get-Health
if ($h -and -not $needRestart) { Ok "server sudah jalan (extension_online=$($h.extension_online))" }
elseif ($Check) { if ($h) { Ok 'server jalan' } else { Warn "server tidak jalan di $Base" } }
elseif ($NoStart) { Info 'lewati (-NoStart)' }
elseif ($script:Problems.Count -gt 0) { Warn 'tidak dijalankan karena ada error di atas' }
else {
    Start-Process wscript.exe -ArgumentList '//B', "`"$VbsPath`"", '--tray' -WorkingDirectory $AppDir
    Info "menunggu $Base/health ..."
    for ($i = 0; $i -lt 60; $i++) { Start-Sleep 1; $h = Get-Health; if ($h) { break } }
    if ($h) { Ok "server hidup dalam ~$($i + 1) dtk (extension_online=$($h.extension_online))" }
    else { Bad "server tidak merespons 60 dtk. Cek bridge.log / launcher.log" }
}

# status akun + sinkron Hermes (server otomatis sync provider saat startup)
if ($h) {
    for ($i = 0; $i -lt 20; $i++) {
        try { $st = Invoke-RestMethod -Uri "$Base/status" -TimeoutSec 3 } catch { $st = $null }
        if ($st -and $st.hermes -and $st.hermes.configs) { break }
        Start-Sleep 1
    }
    if ($st) {
        if ($st.needs_login) { Warn 'akun Google belum login -> buka app dari tray, klik Login' }
        $accts = @()
        if ($st.accounts) { $accts = @($st.accounts | ForEach-Object { if ($_.email) { $_.email } }) }
        if ($accts.Count) { Ok "akun: $($accts -join ', ')" }
        if ($st.hermes) {
            $n = @($st.hermes.configs).Count
            Ok "sinkron Hermes: $n config, provider $(@($st.hermes.providers).Count)"
        }
    } else { Info '/status tidak bisa dibaca (abaikan kalau UI jalan normal)' }
}

# cek provider Hermes di config root
$hermesCfg = Join-Path $env:LOCALAPPDATA 'hermes\config.yaml'
if (Test-Path $hermesCfg) {
    if (Select-String -Path $hermesCfg -SimpleMatch "127.0.0.1:$Port" -Quiet) { Ok 'provider gemini-web ada di Hermes config.yaml' }
    else { Warn 'provider gemini-web belum ada di Hermes config (server akan menambahkan saat jalan)' }
} else { Info 'Hermes config.yaml tidak ditemukan (Hermes belum terpasang?)' }

# ------------------------------------------------------------------ ringkasan
Write-Host ''
if ($script:Problems.Count -eq 0) {
    Write-Host "SELESAI - semua OK. Endpoint: $Base/v1  (model gemini-web-auto)" -ForegroundColor Green
    Write-Host 'Restart Hermes Desktop kalau provider baru belum muncul di picker.' -ForegroundColor Gray
    Log '---- setup OK'
    exit 0
} else {
    Write-Host "SELESAI dengan $($script:Problems.Count) masalah:" -ForegroundColor Red
    $script:Problems | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
    Write-Host "Log: $LogFile" -ForegroundColor Gray
    Log "---- setup GAGAL ($($script:Problems.Count))"
    exit 1
}

<#
  Gemini Web Bridge - Build clean publishable package (ZIP) without personal data, logs, or .venv.
  Output: dist\Gemini-Web-Bridge.zip
#>
[CmdletBinding()]
param(
    [string]$OutDir = ''
)

$ErrorActionPreference = 'Stop'
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DistRoot = if ($OutDir) { $OutDir } else { Join-Path $AppDir 'dist' }
$Stage = Join-Path $DistRoot 'GeminiWebBridge'
$ZipPath = Join-Path $DistRoot 'Gemini-Web-Bridge.zip'

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

$rootFiles = @(
    'autobrave.py', 'brain.py', 'connectivity.py', 'crashguard.py', 'gpt_worker.py', 'gwb_mcp.py', 'hermes_sync.py',
    'local_tools.py', 'memory_bridge.py', 'server.py', 'skills_bridge.py', 'tray_app.py', 'updater.py', 'wvengine.py',
    'requirements.txt', 'setup.ps1', 'installer-ui.ps1', 'Setup.cmd', '.gitignore', 'README.md',
    'Gemini Web Bridge.exe', 'Gemini Web Bridge Setup.exe'
)
foreach ($f in $rootFiles) {
    $p = Join-Path $AppDir $f
    if (Test-Path $p) { Copy-Item $p -Destination (Join-Path $Stage $f) -Force }
}

foreach ($dir in @('extension', 'tools')) {
    $src = Join-Path $AppDir $dir
    if (-not (Test-Path $src)) { continue }
    $dst = Join-Path $Stage $dir
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    Get-ChildItem $src -Recurse -File | Where-Object {
        $_.Name -notmatch '\.bak' -and $_.FullName -notmatch '\\__pycache__\\'
    } | ForEach-Object {
        $rel = $_.FullName.Substring($src.Length).TrimStart('\')
        $target = Join-Path $dst $rel
        $parent = Split-Path -Parent $target
        if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
        Copy-Item $_.FullName -Destination $target -Force
    }
}

# Pre-publish privacy & portability audit
$bad = @()
$scanExts = @('.py', '.ps1', '.cs', '.js', '.html', '.css', '.json', '.cmd', '.txt', '.md')
Get-ChildItem $Stage -Recurse -File | Where-Object { $scanExts -contains $_.Extension.ToLower() } | ForEach-Object {
    $raw = Get-Content $_.FullName -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($raw) {
        if ($raw -match 'C:\\Users\\Asus|gazahyp@|bhineka|gwb-[A-Za-z0-9_-]{16,}') {
            $bad += $_.FullName.Substring($Stage.Length).TrimStart('\')
        }
    }
}
if ($bad.Count -gt 0) {
    throw "Audit gagal! Ditemukan path/data pribadi di paket publish: $($bad -join ', ')"
}

Compress-Archive -Path (Join-Path $Stage '*') -DestinationPath $ZipPath -CompressionLevel Optimal
$kb = [math]::Round((Get-Item $ZipPath).Length / 1024, 1)
Write-Host "PUBLISH_OK: $ZipPath ($kb KB, clean audit passed)" -ForegroundColor Green

$sfxSrc = Join-Path $AppDir 'tools\sfx-installer.cs'
$sfxExe = Join-Path $DistRoot 'Gemini-Web-Bridge-Installer.exe'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$ico = Join-Path $AppDir 'extension\icons\icon.ico'
if ((Test-Path $sfxSrc) -and (Test-Path $csc)) {
    if (Test-Path $sfxExe) { Remove-Item $sfxExe -Force }
    $cscArgs = @(
        '/nologo', '/target:winexe', '/optimize+',
        "/out:$sfxExe",
        "/resource:$ZipPath,payload.zip",
        '/reference:System.IO.Compression.dll',
        '/reference:System.IO.Compression.FileSystem.dll',
        '/reference:System.Windows.Forms.dll'
    )
    if (Test-Path $ico) { $cscArgs += "/win32icon:$ico" }
    $cscArgs += $sfxSrc
    $cout = & $csc @cscArgs 2>&1
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $sfxExe)) {
        throw "Gagal kompilasi installer tunggal: $($cout -join ' ')"
    }
    $exeKb = [math]::Round((Get-Item $sfxExe).Length / 1024, 1)
    Write-Host "INSTALLER_EXE_OK: $sfxExe ($exeKb KB)" -ForegroundColor Green
}

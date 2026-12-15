# 构建 Rust 版安装包 → artifacts/installer-rust/FunScriptCast-Nexus-Setup-<版本>.exe
#
#   powershell -ExecutionPolicy Bypass -File build\build_rust.ps1
#
# 与 Python 版（build_installer.ps1）的区别：**安装包里没有 Python 运行时**。
# 本安装包携带：Rust 宿主 exe + 前端静态资源 ui-legacy + ffmpeg/ffprobe
# （ffmpeg/ffprobe 用于媒体库时长/缩略图）。

param(
    [switch]$NoBuild,      # 跳过 cargo build（已有 release 产物时用）
    [switch]$NoCompile     # 只组装 dist，不调 ISCC
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$rust = Join-Path $root 'rust'
$dist = Join-Path $root 'artifacts\app-rust'
$installerDir = Join-Path $root 'artifacts\installer-rust'

Write-Host "[1/4] cargo build --release…" -ForegroundColor Cyan
if (-not $NoBuild) {
    Push-Location $rust
    try {
        # BLE 是可选 feature（默认关掉以免 CI 拉蓝牙栈），安装包必须带上，
        # 否则界面扫描设备会直接报"本构建未启用 BLE"。
        & cargo build -p nexus-host --release --features ble
        if ($LASTEXITCODE -ne 0) { throw "cargo build 失败（exit $LASTEXITCODE）" }
    } finally {
        Pop-Location
    }
}
$exe = Join-Path $rust 'target\release\nexus-host.exe'
if (-not (Test-Path $exe)) { throw "找不到 $exe" }

Write-Host "[2/4] 组装 $dist …" -ForegroundColor Cyan
if (Test-Path $dist) { Remove-Item $dist -Recurse -Force }
New-Item -ItemType Directory -Path $dist -Force | Out-Null

# 宿主 exe（安装后叫 FunScriptCast-Nexus.exe，与 Python 版同名，便于替换升级）
Copy-Item $exe (Join-Path $dist 'FunScriptCast-Nexus.exe') -Force
Copy-Item (Join-Path $root 'version.json') $dist -Force
if (Test-Path (Join-Path $root 'README.md')) { Copy-Item (Join-Path $root 'README.md') $dist -Force }

# 前端静态资源（宿主 fallback 到 ui-legacy）
Copy-Item (Join-Path $root 'ui-legacy') (Join-Path $dist 'ui-legacy') -Recurse -Force

# 外部工具：ffmpeg/ffprobe 放宿主 exe 同目录（Windows 的应用目录优先于 PATH），
# 用于媒体库时长/缩略图。
$ffmpegSrc = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
$ffprobeSrc = (Get-Command ffprobe -ErrorAction SilentlyContinue).Source
if (-not $ffmpegSrc -or -not $ffprobeSrc) {
    throw '找不到 ffmpeg/ffprobe：媒体库时长/缩略图依赖它们，请先安装后重试'
}
Copy-Item $ffmpegSrc (Join-Path $dist 'ffmpeg.exe') -Force
Copy-Item $ffprobeSrc (Join-Path $dist 'ffprobe.exe') -Force

$size = (Get-ChildItem $dist -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("  组装完成：{0:N1} MB" -f ($size / 1MB)) -ForegroundColor DarkGray

Write-Host "[3/4] 定位 Inno Setup…" -ForegroundColor Cyan
$iscc = $env:NEXUS_ISCC
if (-not $iscc -or -not (Test-Path $iscc)) {
    $pf86 = [Environment]::GetFolderPath('ProgramFilesX86')
    $cands = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        (Join-Path $pf86 'Inno Setup 6\ISCC.exe'),
        (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
    )
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c)) { $iscc = $c; break }
    }
}
if (-not $iscc) { throw '找不到 ISCC.exe（装 Inno Setup 6，或设 NEXUS_ISCC）' }

$version = (Get-Content (Join-Path $root 'version.json') -Raw | ConvertFrom-Json).versionName

if ($NoCompile) {
    Write-Host "[4/4] 跳过编译（-NoCompile）" -ForegroundColor Yellow
    return
}

Write-Host "[4/4] 编译安装包…" -ForegroundColor Cyan
New-Item -ItemType Directory -Path $installerDir -Force | Out-Null
& $iscc "/DMyAppVersion=$version" "/DStageDir=$dist" (Join-Path $PSScriptRoot 'installer\nexus-rust.iss')
if ($LASTEXITCODE -ne 0) { throw "ISCC 失败（exit $LASTEXITCODE）" }

Get-ChildItem $installerDir -Filter *.exe | ForEach-Object {
    Write-Host ("[完成] " + $_.FullName + ("  ({0:N1} MB)" -f ($_.Length / 1MB))) -ForegroundColor Green
}

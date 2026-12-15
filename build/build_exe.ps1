# 构建 FunScriptCast-Nexus 旧 Python 版的单文件 EXE，并组装 artifacts/app/（EXE + ui-legacy + vendor + tools）
#
#   powershell -ExecutionPolicy Bypass -File build\build_exe.ps1
#   powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -NoBump   # 不递增版本
#
# 产物：
#   artifacts/app\FunScriptCast-Nexus.exe    应用本体（含 pywebview / DLNA / BLE）
#   artifacts/app\ui-legacy\                 前端静态资源（外置，改完即生效）
#   artifacts/app\vendor\                    DLNA / BLE 设备协议 / 媒体探测源码（外置）
#   artifacts/app\tools\                     托盘图标等随包工具
#   artifacts/app\start.bat                  备用启动器（源码模式）
#   artifacts/app\version.json               安装包版本来源
#
# AI 字幕 / 视频 AI 识别 / adb 设备文件同步已剥离：不再打包 vendor\subtitle、vendor\vision、
# vendor\audiocpp、vendor\llama*、runtime 或 tools\adb，也不再建 models / .venv junction。
# artifacts/app 是组装出来的运行目录：用户数据 var\data 先暂存到 build\.cache\app-data，
# 组装完回填（重编不丢设置与 DLNA 数据）。

param([switch]$NoBump)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "找不到 venv Python：$py" }

Write-Host "[1/4] PyInstaller 打包…" -ForegroundColor Cyan
& $py -m PyInstaller (Join-Path $PSScriptRoot 'nexus.spec') --noconfirm --clean --distpath (Join-Path $root 'dist') --workpath (Join-Path $root 'build\work')
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败（exit $LASTEXITCODE）" }

$exe = Join-Path $root 'dist\FunScriptCast-Nexus.exe'
if (-not (Test-Path $exe)) { throw "没有产出 EXE：$exe" }

# 版本号递增必须排在 EXE 产物校验**之后**：此前它在 PyInstaller 之前跑，打包失败
# 也白吃一个版本号，还让仓库 version.json 与 artifacts/app\version.json（安装包版本来源）
# 偏离、git 工作区平白变脏。version.json 是运行时读取的外置文件，不进 EXE 包。
if (-not $NoBump) {
    Write-Host "[1.5/4] 递增版本号（EXE 已产出才消耗版本号）…" -ForegroundColor Cyan
    & powershell -ExecutionPolicy Bypass -File (Join-Path $root 'tools\bump_version.ps1')
    if ($LASTEXITCODE -ne 0) { throw "版本号递增失败" }
}

Write-Host "[2/4] 组装 artifacts/app…" -ForegroundColor Cyan
$out = Join-Path $root 'artifacts/app'
# 只停从 artifacts/app 启动的实例：安装版（%LOCALAPPDATA%\Programs\...）可能正在运行，
# 不应被重编误杀。artifacts/app 里的 EXE 被占用时才需要停进程，否则删除会被锁住。
$outPrefix = [IO.Path]::GetFullPath($out).TrimEnd('\') + '\'
function Get-AppProcesses {
    @(Get-Process -Name 'FunScriptCast-Nexus' -ErrorAction SilentlyContinue | Where-Object {
        $p = $null
        try { $p = $_.Path } catch { }
        $p -and [IO.Path]::GetFullPath($p).StartsWith($outPrefix, [StringComparison]::OrdinalIgnoreCase)
    })
}
$appProcs = @(Get-AppProcesses)
if ($appProcs.Count -gt 0) {
    $appProcs | Stop-Process -Force -ErrorAction SilentlyContinue
    # 有上限轮询确认真的退出：进程没死透就删不掉 artifacts/app，
    # 一旦落到覆盖分支就可能产出残缺目录，所以这里宁可失败也不带病往下走。
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if (@(Get-AppProcesses).Count -eq 0) { break }
        Start-Sleep -Milliseconds 500
    }
    $stillExe = @(Get-AppProcesses)
    if ($stillExe.Count -gt 0) {
        throw ("artifacts/app 中的 FunScriptCast-Nexus 进程仍在（PID {0}），它锁着待替换的 EXE，先关掉该程序再重编。") -f (($stillExe.Id) -join ',')
    }
}

# 用户数据 var\data（设置、DLNA 共享目录等）必须跨重编保留。整目录搬走再搬回，
# 不逐文件读写：这里可能有宿主的 .bak 备份与 .tmp，逐文件搬运会漏掉它们。
# 暂存位置 build\.cache\app-data 在 .gitignore 中；恢复时先建目标父目录，
# 否则 Move-Item 会因 artifacts/app\var 不存在而报错（旧脚本漏建父目录的坑）。
$dataStash = Join-Path $root 'build\.cache\app-data'
$distDataDir = Join-Path $out 'var\data'
$cleanRemoved = -not (Test-Path $out)   # 目录本来就不存在 = 谈不上"清理失败"
if (Test-Path $dataStash) {
    if (-not (Test-Path $distDataDir)) {
        New-Item -ItemType Directory -Path (Split-Path $distDataDir -Parent) -Force | Out-Null
        Move-Item $dataStash $distDataDir -Force
        Write-Host "  发现上次重编遗留的数据暂存，已先回填 artifacts/app\var\data" -ForegroundColor Yellow
    } else {
        # 两边都在：当前 artifacts/app 的更新，旧暂存视为残留清理掉
        Remove-Item $dataStash -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "  已丢弃过期的数据暂存（artifacts/app\var\data 仍是最新）" -ForegroundColor DarkGray
    }
}
$stashedData = $false
if (Test-Path $distDataDir) {
    New-Item -ItemType Directory -Path (Split-Path $dataStash -Parent) -Force | Out-Null
    Remove-Item $dataStash -Recurse -Force -ErrorAction SilentlyContinue
    Move-Item $distDataDir $dataStash -Force
    $stashedData = $true
    $nData = (Get-ChildItem $dataStash -Recurse -File -Force | Measure-Object).Count
    Write-Host "  已摘出 artifacts/app\var\data（运行数据 $nData 个文件），组装完回填" -ForegroundColor DarkGray
}
if (Test-Path $out) {
    # 先摘除顶层链接点（只删链接本身）。旧版 artifacts/app 里曾有 models / .venv junction；
    # PS5.1 的 Remove-Item -Recurse 会跟随 junction 递归删除仓库真身（PowerShell#621）。
    Get-ChildItem $out -Force -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.LinkType } |
        ForEach-Object {
            Write-Host "  摘除链接点 $($_.Name)（保护目标内容不被递归删除）" -ForegroundColor DarkGray
            cmd /c rmdir "$($_.FullName)" 2>$null | Out-Null
        }
    try {
        Remove-Item $out -Recurse -Force -ErrorAction Stop
        $cleanRemoved = $true
    } catch {
        # 目录可能被资源管理器/杀软/上次运行的进程占用，删不掉就原地覆盖
        Write-Host "  artifacts/app 无法删除（被占用），改为原地覆盖写入" -ForegroundColor Yellow
    }
}
New-Item -ItemType Directory -Path $out -Force | Out-Null
Copy-Item $exe $out -Force
foreach ($d in 'ui-legacy', 'vendor', 'tools') {
    $srcDir = Join-Path $root $d
    $dstDir = Join-Path $out $d
    if ($cleanRemoved) {
        Copy-Item $srcDir $dstDir -Recurse -Force
    } else {
        # 回退分支**只能复制内容，不能复制目录本身**：目标目录已存在时
        # `Copy-Item <源目录> <已存在目录> -Recurse` 是"放进容器"语义，会造出
        # vendor\vendor\... 这种嵌套（PS5.1 已用 -WhatIf 实证），而删了一半的
        # vendor 又缺文件——EXE 会跑到旧代码或找不到自己的 vendor。
        # 用 Get-ChildItem -Force 逐项复制（通配符 '*' 漏隐藏文件）。
        if (-not (Test-Path $dstDir)) { New-Item -ItemType Directory -Path $dstDir -Force | Out-Null }
        Get-ChildItem -LiteralPath $srcDir -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $dstDir -Recurse -Force
        }
    }
}
# 布局自检：一旦出现嵌套就立刻失败，不要让它走到"完成"并被打进安装包。
if (Test-Path (Join-Path $out 'vendor\vendor')) {
    throw "组装异常：$out\vendor\vendor 是嵌套目录（覆盖回退写坏），请手工删掉 artifacts/app 后重跑本脚本"
}
foreach ($f in 'version.json', 'start.bat', 'README.md') {
    Copy-Item (Join-Path $root $f) $out -Force
}

# tools 里只有仓库跟踪的脚本/图标需要进产物：.lucide-cache 是本机生成器缓存；
# 若旧工作区还残留 wheels/（已废弃的离线轮子），也不应随包分发。
foreach ($drop in 'tools\.lucide-cache', 'tools\wheels') {
    $dropPath = Join-Path $out $drop
    if (Test-Path $dropPath) { Remove-Item $dropPath -Recurse -Force -ErrorAction SilentlyContinue }
}

# 清理不该进产物/安装包的东西：运行日志、__pycache__（仓库里可能残存，Copy 不看 .gitignore）
foreach ($d in 'vendor', 'ui-legacy', 'tools') {
    $scanDir = Join-Path $out $d
    if (Test-Path $scanDir) {
        Get-ChildItem $scanDir -Recurse -Force -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like '*.log' } |
            Remove-Item -Force -ErrorAction SilentlyContinue
    }
}
Get-ChildItem $out -Recurse -Force -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 回填 artifacts/app\var\data（见上面"摘出"处：设置、DLNA 数据等）。
# 新组装的 out 没有 var 目录，必须补建父目录，否则 Move-Item 找不到路径。
if ($stashedData) {
    $distDataDir = Join-Path $out 'var\data'
    if (Test-Path $distDataDir) { Remove-Item $distDataDir -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Path (Split-Path $distDataDir -Parent) -Force | Out-Null
    Move-Item $dataStash $distDataDir -Force
    Write-Host "  已把 artifacts/app\var\data 回填（设置、DLNA 等用户数据）" -ForegroundColor DarkGray
}

Write-Host "[3/4] 清理临时目录…" -ForegroundColor Cyan
Remove-Item (Join-Path $root 'build\work') -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $root 'dist') -Recurse -Force -ErrorAction SilentlyContinue

Write-Host "[4/4] 完成。" -ForegroundColor Green
Get-ChildItem $out | Select-Object Name, @{n='Size';e={ if($_.PSIsContainer){''}else{"{0:N1} MB" -f ($_.Length/1MB)} }} | Format-Table -AutoSize
Write-Host "产物 = 自包含 EXE + 外置 ui-legacy\、vendor\、tools\；不再需要 .venv / models。" -ForegroundColor Yellow

# 回退分支（原地覆盖）**不能宣称成功**：旧代码只打一行黄字然后照旧打印"[4/4] 完成"
# 并 exit 0，artifacts/app 里的旧文件残留/半删状态会被 build_installer 当正常产物打包。
# build_installer 只看退出码，所以这里必须以非零码收尾把它拦下。
if (-not $cleanRemoved) {
    Write-Host "[!] 未能清理 artifacts/app：本次是原地覆盖写入，旧版三模块等已删除文件仍残留在产物里，产物可能不完整。" -ForegroundColor Red
    Write-Host "    已以非零退出码结束（安装包构建会被拦下）。请关掉占用 artifacts/app 的进程后重跑：" -ForegroundColor Red
    Write-Host "    例如从 artifacts/app 启动的 FunScriptCast-Nexus / 资源管理器预览 / 杀软扫描 / 终端的当前目录停在 artifacts/app 内。" -ForegroundColor Red
    exit 3
}

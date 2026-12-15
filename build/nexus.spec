# -*- mode: python ; coding: utf-8 -*-
"""FunScriptCast-Nexus 旧 Python 版单文件 EXE 打包配置。

设计取舍：
  * **EXE 只装应用本体**（host_server 宿主 + pywebview + DLNA + BLE 设备协议）。
    AI 字幕 / 视频 AI 识别 / adb 设备文件同步模块已剥离：不再打包 torch、模型、
    字幕服务子进程或 runtime。
  * `ui-legacy/`、`vendor/` 与 `tools/` 作为**外置数据**放在 EXE 旁边（不塞进 onefile 包），
    这样启动不用解压、改前端或设备协议脚本不用重打包。
  * 因此产物是「一个 EXE + 外置目录」，由 build_exe.ps1 组装到 artifacts/app/。

构建：
    .venv\\Scripts\\python.exe -m PyInstaller build\\nexus.spec --noconfirm
    （或直接跑 build\\build_exe.ps1，它会顺带组装 artifacts/app/）
"""

from PyInstaller.utils.hooks import collect_data_files

# 必须先打补丁：Python 3.10.0 的 dis._unpack_opargs 有 bug，分析 bottle.py 时会崩。
# 见 build/_pyi_patch.py 的说明。pywebview 的 HTTP 层仍依赖 bottle，因此补丁必须保留。
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(SPEC)))
import _pyi_patch  # noqa: E402

_pyi_patch.apply()

# 一律相对 **spec 所在目录**（SPECPATH）解析路径：PyInstaller 对 pathex 走
# os.path.abspath（依赖调用者的 CWD），对 script/icon 又按 spec 目录解析——两套语义
# 混用，而 build_exe.ps1 从不 Set-Location，于是 pathex=[".."] 会随 CWD 飘，
# 给 Analysis 多塞一条无关搜索路径（同名模块可能被它遮蔽）。
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

block_cipher = None

hiddenimports = [
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr_loader",
    "pythonnet",
    "tkinter",              # 托盘右键菜单用
    "tkinter.font",
]

datas = collect_data_files("webview", subdir="lib")

a = Analysis(
    [os.path.join(ROOT, "host_server.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # AI 字幕 / 识别依赖已从产品和 .venv 需求中剥离，旧版的 torch/onnxruntime 等
    # 排除清单不再需要；Analysis 只跟随 host_server 的实际导入（含 bleak、winrt）。
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="FunScriptCast-Nexus",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # 无控制台窗口；日志走文件与界面
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, "tools", "icon.ico"),
)

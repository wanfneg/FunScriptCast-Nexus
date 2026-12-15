# -*- coding: utf-8 -*-
"""用户数据目录：会变的用户数据统一放在安装目录下的 var/。

目录规则（从原 user_paths 的运行期部分迁入）：

    <安装目录>/var/data    用户数据（设置等）
    <安装目录>/var/logs    日志
    <安装目录>/var/run     运行时临时文件（可随时清理）
    <安装目录>/var/backup  备份

安装目录 = 源码模式下仓库根目录（本文件上两级）；打包（PyInstaller）后为 exe 所在目录。
旧版把 data/logs/run/backup 直接放在安装目录根下，首次运行自动迁入 var/（幂等）。
环境变量 NEXUS_USER_DIR 可整体覆盖用户数据目录（评测/测试应设置它，避免写入真实安装目录）。
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def _app_root() -> Path:
    """安装目录：打包后取 exe 所在目录，源码模式取仓库根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


_ROOT = _app_root()
_VAR = _ROOT / "var"
_migrated_layout = False


def _migrate_legacy_layout() -> None:
    """把旧版安装目录根下的 data/logs/run/backup 并进 var/（升级兼容，幂等）。"""
    global _migrated_layout
    if _migrated_layout:
        return
    _migrated_layout = True
    try:
        _VAR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for name in ("data", "logs", "run", "backup"):
        old, new = _ROOT / name, _VAR / name
        if not old.exists():
            continue
        try:
            if not new.exists():
                old.rename(new)
            elif name == "data":
                # 升级安装可能已铺了出厂种子：以旧目录为准覆盖/补齐
                shutil.copytree(old, new, dirs_exist_ok=True)
        except OSError as e:
            print(f"[paths] 迁移 {old} -> {new} 失败（忽略）：{type(e).__name__}: {e}", flush=True)


def user_dir() -> Path:
    """用户数据目录：<安装目录>/var/data（NEXUS_USER_DIR 可整体覆盖）。"""
    env = os.environ.get("NEXUS_USER_DIR")
    if env:
        return Path(env)
    _migrate_legacy_layout()
    return _VAR / "data"


def logs_dir() -> Path:
    """日志目录：<安装目录>/var/logs。"""
    _migrate_legacy_layout()
    return _VAR / "logs"


def run_dir() -> Path:
    """运行时临时目录：<安装目录>/var/run（内容随时可删）。"""
    _migrate_legacy_layout()
    d = _VAR / "run"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d

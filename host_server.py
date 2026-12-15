# -*- coding: utf-8 -*-
"""FunScriptCast-Nexus —— 宿主进程（后端）

职责：
  1. 拉起 / 停止 **DLNA 服务**（复用 vendor/dlna 的 DlnaApp + SSDPServer）
  2. 托管前端静态资源 + 提供 JSON API（同一端口，纯 stdlib http.server，无额外依赖）
  3. 持有设置与运行日志，供前端轮询
  4. 托管 /api/v2（app/api）：媒体库等只读数据源

设计要点：
  - **单进程 + 一托盘**：DLNA 与 UI 同进程（import 复用，0.06s）。
  - 阻塞操作（启动 DLNA 等）都在后台线程里做，API 立刻返回，
    前端靠 /api/state 轮询拿状态。
  - 无第三方 Web 框架：只用 http.server，内存开销小、启动快。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app import user_paths as _user_paths

# 打包成 EXE（PyInstaller）后 __file__ 指向解包临时目录，必须用 exe 所在目录；
# ui-legacy/ 与 vendor/ 作为**外置数据**跟 EXE 放一起，方便查看与替换，也避免每次
# 启动解压几十 MB 到 %TEMP%。
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
UI_DIR = APP_DIR / "ui-legacy"
VENDOR_DIR = APP_DIR / "vendor"

# ---------------------------------------------------------------- 内置依赖路径
# DLNA 服务 vendor 在 vendor/dlna；媒体库/播放模块在 vendor/player 与 vendor/mpv。
VRDLNA_DIR = Path(os.environ.get("VRDLNA_DIR", str(VENDOR_DIR / "dlna")))


# ---------------------------------------------------------------- 端口
UI_API_PORT = int(os.environ.get("FS_HOST_PORT", "8790"))   # 前端 + API（仅环回）
DLNA_PORT_DEFAULT = 8899

log = logging.getLogger("host")

# ================================================================ 运行状态
class Runtime:
    """宿主进程的可变状态（受 _lock 保护）。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.started_at = time.time()
        self.dlna_server = None
        self.dlna_ssdp = None
        self.dlna_port = DLNA_PORT_DEFAULT
        self.dlna_starting = False
        # start/stop 代数：stop 时 +1，start worker 登记结果前核对——不一致说明
        # 期间用户点了停止，worker 必须撤下刚起的服务，而不是"停了个寂寞"后
        # 照样把它留下来。
        self.dlna_gen = 0
        self.dlna_error = ""
        self.logs: list[dict] = []          # {ts, level, msg}
        self.dlna_logs: list[str] = []

    # ---- 日志 ----
    def add_log(self, msg: str, level: str = "info") -> None:
        with self.lock:
            self.logs.append({"ts": time.time(), "level": level, "msg": msg})
            if len(self.logs) > 500:
                del self.logs[: len(self.logs) - 500]

    def add_dlna_log(self, msg: str) -> None:
        with self.lock:
            self.dlna_logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            if len(self.dlna_logs) > 500:
                del self.dlna_logs[: len(self.dlna_logs) - 500]


RT = Runtime()


# ---------------------------------------------------------------- 用户数据路径
# 会变的用户数据（设置等）统一落 <安装目录>\var\：规则只写一份，在 app\user_paths.py。
# 旧版安装在根目录下的 data/logs/run/backup 会在首次访问时自动迁入 var\。
def data_dir() -> Path:
    return _user_paths.user_dir()


DATA_DIR = data_dir()
LOGS_DIR = _user_paths.logs_dir()


# ---------------------------------------------------------------- 版本
def _is_dev_copy() -> bool:
    """R66 防呆：exe 在 artifacts/app（构建产物）或 Development（源码树）下运行 =
    开发副本，UI 与日志必须亮明身份——用户曾因 E 盘构建产物与 D 盘安装版
    '长得一模一样'反复启动错（R66 实录）。"""
    try:
        low = str(Path(sys.executable if getattr(sys, "frozen", False) else __file__)).lower()
        return ("artifacts" in low and "app" in low) or "development" in low
    except Exception:
        return False


def app_version() -> dict:
    """读取 version.json（每次调用都读，便于开发时直接改文件生效）。"""
    try:
        data = json.loads((APP_DIR / "version.json").read_text(encoding="utf-8"))
        name = str(data.get("versionName") or "0.0.0")
        if _is_dev_copy():
            name += "（开发副本）"
        return {
            "name": name,
            "code": int(data.get("versionCode") or 0),
            "channel": str(data.get("channel") or "dev"),
            "dev_copy": _is_dev_copy(),
        }
    except Exception:
        return {"name": "0.0.0", "code": 0, "channel": "dev", "dev_copy": _is_dev_copy()}


# ================================================================ 设置
# 设置也放**安装目录**下的 `var\data\`（规则见 app/user_paths.py）。
# 曾经在 `%APPDATA%\FunScriptCast-Nexus\`：那会造成"程序在 D 盘、数据在 C 盘"两处寿命，
# 用户删掉安装目录后发现设置还在，看起来像没删干净（R48 用户实际报的就是这个观感）。
SETTINGS_FILE = DATA_DIR / "integrated_settings.json"
# R48 的旧位置：首次运行迁过来（见 _migrate_settings_location）
_LEGACY_SETTINGS_FILE = (Path(os.environ.get("APPDATA") or str(Path.home()))
                         / "FunScriptCast-Nexus" / "integrated_settings.json")

# 设置文件是「读整个文件→改→写整个文件」，HTTP 服务又是多线程的（UI 连续
# 单字段 POST 很常见），不加锁时后写者会拿旧快照覆盖先写者的字段。
_SETTINGS_LOCK = threading.RLock()
# 非空 = 设置文件存在但解析失败（由 load_settings 写、save_settings 读）：
# 此时内存里是默认值，绝不能拿它当基底整文件覆盖回去。
_SETTINGS_READ_ERROR = ""
# 解析成功的设置按 (mtime_ns, size) 缓存（R68）：一次 /api/state 轮询要调
# load_settings 多个读取点（如 /api/state），全都是全量
# 读盘 + JSON 解析。缓存只存解析结果，返回时浅拷贝（调用方只整体改键、
# 不就地改列表，dlna_roots 额外拷一层兜底）；save 走 os.replace，mtime
# 必变，缓存自然失效。读失败（_SETTINGS_READ_ERROR）**不缓存**——
# save_settings 靠每次重读来发现文件仍然坏着。
_SETTINGS_CACHE: dict = {"key": None, "data": None}

DEFAULT_SETTINGS = {
    "dlna_port": DLNA_PORT_DEFAULT,
    "dlna_roots": [],
    "dlna_auto_start": True,
    "start_minimized": False,
    "close_to_tray": True,
    "launch_on_boot": False,
    "theme": "light",
    "motion": "full",
    "library_roots": [],
    "video_link": {},
    "mini_heatmap": True,   # 控件隐藏时的画面底部 mini 热力条（对齐手机端 miniHeatmapEnabled）
    "script_folder": "",
    "video_folder": "",
    # ---- 设备通道（M2）：快捷动作 / 预设 ----
    "device": {
        "script_sync": True,            # 播视频时用 funscript 驱动设备
        "preset_speed": 100,            # 预设播放速度（手机端 presetSpeed 默认 100）
        "a10_mode": None,               # 伪装设备（None=按设备默认）
        "oc_mode": False,               # 狂暴模式
        "orgasm": {"min_percent": 0, "max_percent": 100, "max_speed": 500,
                   "link_percent": False, "link_speed": False},
        "slow": {"min_percent": 0, "max_percent": 100, "max_speed": 100,
                 "idle_detect_seconds": 5, "link_percent": False},
    },
}


_AUTOSTART_RUN_NAME = "FunScriptCast-Nexus"


def _autostart_enabled() -> bool:
    """开机自启是否生效：以 HKCU Run 键的**实际状态**为准（Windows 设置侧改了也算数）。

    值存在但指向的 exe 与当前安装路径不同（挪过盘）视为失效——UI 显示关，
    用户重新打开开关时会用新路径重写。
    """
    if not getattr(sys, "frozen", False):
        return False                 # 源码运行没有可注册的 exe
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                            winreg.KEY_READ) as k:
            v, _ = winreg.QueryValueEx(k, _AUTOSTART_RUN_NAME)
        return bool(str(v).strip('" ')) and             str(v).strip('" ') == str(sys.executable)
    except OSError:
        return False


def _set_autostart(on: bool) -> None:
    if not getattr(sys, "frozen", False):
        return                       # 源码运行：注册表不写
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
        if on:
            winreg.SetValueEx(k, _AUTOSTART_RUN_NAME, 0, winreg.REG_SZ,
                              f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(k, _AUTOSTART_RUN_NAME)
            except FileNotFoundError:
                pass


def load_settings() -> dict:
    global _SETTINGS_READ_ERROR
    key = None
    try:
        st = SETTINGS_FILE.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None                 # 文件不存在：走默认值，不缓存
    # 缓存命中判定与取值必须在**同一把锁**内完成，且 key/data 必须作为一**对**读取
    # （评审 F02）：分两条语句在锁外读写时，两个线程交错会留下
    # "key=新 stat + data=旧内容" 的错配缓存——此后每次轮询都命中它，UI 永远显示旧设置，
    # 而下一次 save_settings 又以这个错配结果为整文件写盘基底，把并发保存的字段静默回滚。
    with _SETTINGS_LOCK:
        cache_key, cache_data = _SETTINGS_CACHE["key"], _SETTINGS_CACHE["data"]
    if key is not None and cache_data is not None and cache_key == key:
        s = dict(cache_data)
        s["dlna_roots"] = list(s.get("dlna_roots") or [])
        s["launch_on_boot"] = _autostart_enabled()
        return s
    s = dict(DEFAULT_SETTINGS)
    _SETTINGS_READ_ERROR = ""
    try:
        if SETTINGS_FILE.exists():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            for k in DEFAULT_SETTINGS:
                if k in data:
                    s[k] = data[k]
            # 不在当前 schema 里的键**原样透传**（F16）：版本降级/多副本互换时文件里
            # 可能有本版本不认识的键——此前只拷已知键，_migrate_settings 一比较就判
            # "不同"并整文件重写，未知键被每次启动静默剪掉，用户的配置无声丢失。
            # 透传后 save_settings 的整文件写回会原样带上它们。
            for k, v in data.items():
                if k not in DEFAULT_SETTINGS:
                    s[k] = v
    except Exception as e:
        # "文件不存在"（给默认值是对的）和"文件存在却读不出来"（给默认值就是错的）
        # 必须分开：后者会让下一次 save_settings（它以本函数返回值作整文件写盘基底）
        # 把"默认值 + 本次改动"落盘，用户的媒体根/设置被永久抹掉。
        # 打包版没有控制台，log.warning 谁也看不见——所以还要把状态传给 save_settings。
        _SETTINGS_READ_ERROR = f"{type(e).__name__}: {e}"
        log.warning("读取设置失败：%s", e)
        return s                   # 读失败不缓存：下次（及 save_settings）必须重读
    # 兼容历史数据：早期版本会把用户粘进来的引号一起存下来（`"D:\my folder"`），
    # 那个路径永远不存在，DLNA 只会安静地列出空目录——头显里就是"文件夹是空的"，
    # 界面上却显示"已启用"。读的时候顺手修掉，落盘由 _migrate_settings 负责。
    # （归一化只在缓存未命中时做一次，命中路径直接返回已归一的结果。）
    for k in PATH_KEYS:
        if isinstance(s.get(k), str):
            s[k] = norm_path(s[k])
    if isinstance(s.get("dlna_roots"), list):
        s["dlna_roots"] = [norm_path(x) for x in s["dlna_roots"] if norm_path(x)]
    # R103 复核修正：launch_on_boot 以注册表为准——文件里的值可能是陈旧的
    # （用户在任务管理器/Windows 设置侧关了自启，或文件根本不存在走默认值），
    # 此前只有缓存命中路径回读真值，其余路径显示与实际相反。
    s["launch_on_boot"] = _autostart_enabled()
    # R111：主题默认值从 dark 改为 light。老配置里存的是**旧默认值**（用户从没主动选过），
    # 用一次性标记迁到 light；用户在界面上改过之后照常持久化，不会再被覆盖。
    if not s.get("_theme_light_default"):
        s["_theme_light_default"] = True
        if s.get("theme") != "light":
            s["theme"] = "light"
    if key is not None:
        # key 与 data 一起换（评审 F02）：见上面命中判定的注释。
        # 若本线程比另一个保存者更晚写回，最坏只是缓存里放了一份**与文件不符的旧对**
        # ——下次比对 stat 必然不命中，会重读文件自愈；绝不会出现"命中却拿到旧数据"。
        with _SETTINGS_LOCK:
            _SETTINGS_CACHE["key"], _SETTINGS_CACHE["data"] = key, dict(s)
    return s


def _migrate_settings_location() -> None:
    """把 R48 放在 `%APPDATA%` 的设置迁到安装目录 `var\\data\\`（只在新位置没有时）。

    用户最容易察觉"数据丢没丢"的就是这里（DLNA 共享目录、主题、开机自启都在内），
    所以迁移必须发生在**任何一次 save_settings 之前**——否则新位置会先被默认值写出来，
    迁移就会因"目标已存在"而跳过，用户看到的是"设置全没了"。
    """
    try:
        if SETTINGS_FILE.exists() or not _LEGACY_SETTINGS_FILE.exists():
            return
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".json.migrating")
        shutil.copy2(_LEGACY_SETTINGS_FILE, tmp)
        os.replace(tmp, SETTINGS_FILE)
        log.info("已迁移设置：%s → %s", _LEGACY_SETTINGS_FILE, SETTINGS_FILE)
    except Exception as e:
        log.warning("设置迁移失败（继续用默认值）：%s", e)


def _migrate_settings() -> None:
    """把规整后的设置写回磁盘（只在内容确实变了时才写）。

    不做的话，历史坏值每次读取都要靠内存里的临时修正，而别的地方（比如
    `/api/dlna/roots` 把 roots 拼给前端）拿到的仍是修正后的值——但文件里
    一直是错的，用户拿文件去核对会以为没问题。
    """
    try:
        if not SETTINGS_FILE.exists():
            return
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        fixed = load_settings()
        # 只比较**已知键**：未知键已由 load_settings 原样透传、save_settings 也会
        # 原样写回，它们本身不构成"需要重写"的理由——旧实现拿两份全量 dumps 比较，
        # 文件里只要存在未知键就必然判"不同"，重写时把未知键静默剪掉（F16）。
        if any(raw.get(k) != fixed.get(k) for k in DEFAULT_SETTINGS):
            save_settings({})
            RT.add_log("已修正设置里带引号的路径（历史数据）", "warn")
    except Exception as e:
        log.warning("设置迁移失败：%s", e)


# 会被当成路径的键：写入前统一规整
PATH_KEYS = ("script_folder", "video_folder")
# 用户可能带上的引号：半角成对、以及中文输入法的全角引号
_QUOTES = ('"', "'", "“", "”", "‘", "’")


def norm_path(v) -> str:
    """规整用户输入的路径。

    **必须做**：用户习惯把带空格的路径连引号一起粘进来（`"D:\\my folder"`），
    这在任何 shell 里都合法，但不处理的话我们会把引号**当成文件名的一部分**存下来
    ——那个路径永远不存在，DLNA 于是列不出任何东西，头显里表现为"目录为空"，
    而界面上还显示"已启用"，完全给不出线索（实测踩过）。
    顺带处理中文输入法的全角引号，以及前后空白。
    """
    s = str(v or "").strip()
    changed = True
    while changed and len(s) >= 2:
        changed = False
        if s[0] in _QUOTES and s[-1] in _QUOTES:
            s = s[1:-1].strip()
            changed = True
    return s


def missing_roots(roots) -> list:
    """返回其中**不存在**的根目录（用于在添加时立刻提示，而不是等头显里看到空目录）。"""
    out = []
    for r in roots or []:
        p = norm_path(r)
        try:
            if not p or not Path(p).is_dir():
                out.append(str(r))
        except OSError:
            out.append(str(r))
    return out


def _clamp_video_link(vl: dict) -> dict:
    """联动页数值夹紧（二次确认 #1）。此前零校验：range_min=90 / range_max=10 存得进去，
    span=-80 → _scale_speed 出负值 → move_to 里 sp=max(0,…)=0，**全部动作速度静默归零**。
    只动请求里出现的键；非法值删键回退代码默认，不注入新键。"""
    out = dict(vl)

    def _num(x, lo, hi):
        try:
            return max(float(lo), min(float(hi), float(x)))
        except (TypeError, ValueError):
            return None

    for key in ("range_min", "range_max", "idle_min", "idle_max", "burst_min", "burst_max"):
        if key in out:
            v2 = _num(out[key], 0, 100)
            if v2 is None:
                out.pop(key)             # 乱值宁可不存（读侧有默认），也不留颗雷
            else:
                out[key] = v2
    for lo_k, hi_k in (("range_min", "range_max"), ("idle_min", "idle_max"),
                       ("burst_min", "burst_max")):
        lo, hi = out.get(lo_k), out.get(hi_k)
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
            out[lo_k], out[hi_k] = hi, lo
    for key in ("max_speed", "idle_speed", "burst_speed"):
        if key in out:
            v2 = _num(out[key], 0, 500)
            if v2 is None:
                out.pop(key)
            else:
                out[key] = int(v2)
    return out


def save_settings(patch: dict) -> dict:
    with _SETTINGS_LOCK:
        s = load_settings()
        if _SETTINGS_READ_ERROR:
            # 读失败时 s 就是默认值：写下去等于把用户配置换成默认值（只保留本次改动）。
            # 宁可拒绝这次保存并保留原文件，也不能静默抹掉用户配置。
            try:
                shutil.copy2(SETTINGS_FILE, str(SETTINGS_FILE) + ".bak")
                kept = f"原文件已备份为 {SETTINGS_FILE.name}.bak"
            except Exception:
                kept = "原文件未改动"
            msg = f"设置文件无法解析（{_SETTINGS_READ_ERROR}），已拒绝覆盖以免清空配置（{kept}）"
            log.warning("%s", msg)
            RT.add_log(msg, "err")
            return {"ok": False, "error": msg}
        if "launch_on_boot" in patch:
            # 开机自启的存储是 HKCU Run 键而非设置文件：Windows 设置侧的改动
            # 也要生效，所以这里即时写注册表，load_settings 再回读真实状态。
            try:
                _set_autostart(bool(patch["launch_on_boot"]))
            except Exception as e:
                msg = f"开机自启设置失败：{type(e).__name__}: {e}"
                log.warning(msg)
                RT.add_log(msg, "err")
                return {"ok": False, "error": msg}
            RT.add_log("开机自动启动：" + ("已开启" if patch["launch_on_boot"] else "已关闭"),
                       "ok")
            patch = {k: v for k, v in patch.items() if k != "launch_on_boot"}
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            # 路径类字段统一规整（去引号/去空白）。放在这一层是因为所有入口都会
            # 经过它：界面输入、托盘、REST 接口——只在前端做的话，别的调用方照样能
            # 把带引号的路径写进来。
            if k in PATH_KEYS and isinstance(v, str):
                v = norm_path(v)
            elif k == "dlna_roots" and isinstance(v, list):
                v = [norm_path(x) for x in v if norm_path(x)]
            elif k == "library_roots" and isinstance(v, list):
                v = [norm_path(x) for x in v if norm_path(x)]
            elif k == "video_link" and isinstance(v, dict):
                v = _clamp_video_link(v)
            s[k] = v
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = SETTINGS_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, SETTINGS_FILE)
        except Exception as e:
            # 写盘失败必须如实上报（F11）：此前仅 log.warning 后照常返回内存结果，
# /api/settings 把它包进外层 ok:true，前端据此清 dirty——保存明明没成功，
# 后续却仍按旧设置继续运行。
            msg = f"设置写盘失败：{type(e).__name__}: {e}"
            log.warning(msg)
            RT.add_log(msg, "err")
            return {"ok": False, "error": msg}
        # **写透缓存**（评审 F02 的第二半）：缓存键是 (mtime_ns, size)，两次"大小相同"
        # 的保存若落在同一 100ns 刻度上键就相同 ⇒ 随后的 load_settings 会命中旧内容。
        # 保存方本来就知道新内容与新 stat，直接成对回填，这个窗口就关掉了。
        try:
            st = SETTINGS_FILE.stat()
            with _SETTINGS_LOCK:
                _SETTINGS_CACHE["key"], _SETTINGS_CACHE["data"] = (st.st_mtime_ns, st.st_size), dict(s)
        except OSError:
            with _SETTINGS_LOCK:      # stat 失败（极少见）：宁可让缓存失效，也不留错配
                _SETTINGS_CACHE["key"], _SETTINGS_CACHE["data"] = None, None
        return s


# ================================================================ DLNA 服务
_vrdlna = None


def _vrdlna_mod():
    """懒加载 VR-DLNA 模块（复用其 DlnaApp / DlnaHTTPServer / SSDPServer）。"""
    global _vrdlna
    if _vrdlna is None:
        sys.path.insert(0, str(VRDLNA_DIR))
        import vr_dlna as m  # noqa: E402

        _vrdlna = m
    return _vrdlna


def lan_ip() -> str:
    try:
        m = _vrdlna_mod()
        ips = m.lan_ips()
        if ips:
            return ips[0]
    except Exception:
        pass
    # 兜底：连一次外部地址拿到本机出口 IP（不实际发包）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def dlna_start(port: int | None = None, roots: list[str] | None = None) -> dict:
    """启动 DLNA（后台线程执行，立即返回）。"""
    with RT.lock:
        if RT.dlna_server is not None:
            return {"ok": True, "already": True}
        if RT.dlna_starting:
            return {"ok": True, "starting": True}
        RT.dlna_starting = True
        RT.dlna_error = ""
        RT.dlna_gen += 1
        gen = RT.dlna_gen
    s = load_settings()
    port = int(port or s.get("dlna_port") or DLNA_PORT_DEFAULT)
    roots = roots if roots is not None else s.get("dlna_roots") or []

    def worker() -> None:
        server = None
        ssdp = None
        try:
            m = _vrdlna_mod()
            from pathlib import Path as _P

            if not roots:
                raise RuntimeError("请先添加至少一个媒体根目录")
            media_roots = [m.MediaRoot(label=_P(p).name or "Videos", path=_P(p)) for p in roots]
            app = m.DlnaApp(media_roots, port)
            server = m.DlnaHTTPServer(("0.0.0.0", port), app)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                ssdp = m.SSDPServer(port, lan_ip())
                ssdp.start()
            except Exception:
                # SSDP 挂了必须把已监听的 HTTP 服务一起撤下：否则 dlna_running()
                # 显示停止、8899 却仍在服务，重试启动还会端口冲突。
                try:
                    server.shutdown()
                    server.server_close()
                except Exception:
                    pass
                server = None
                raise
            with RT.lock:
                # 无论成功还是被取消，都必须复位 starting：dlna_start() 用这个标志
                # 判断"已在启动中"，取消分支此前漏了复位 —— 于是"启动中点停止"之后
                # 本会话内 DLNA 再也起不来（点启动只回 starting，界面永久卡在"启动中"，
                # 只能重启宿主）。R41 加了代数校验撤下服务，但漏了这一个标志。
                RT.dlna_starting = False
                if gen != RT.dlna_gen:      # 期间用户点了停止 → 撤下，不留"僵尸服务"
                    cancelled = True
                else:
                    cancelled = False
                    RT.dlna_server, RT.dlna_ssdp, RT.dlna_port = server, ssdp, port
            if cancelled:
                try:
                    ssdp.stop()
                    server.shutdown()
                    server.server_close()
                except Exception:
                    pass
                RT.add_log("DLNA 启动完成前收到停止请求，已撤下", "info")
                return
            RT.add_log(f"DLNA 已启动 · {lan_ip()}:{port} · {len(roots)} 个媒体根", "ok")
            RT.add_dlna_log(f"服务已启动 http://{lan_ip()}:{port}")
        except Exception as e:
            with RT.lock:
                RT.dlna_starting = False
                RT.dlna_error = f"{type(e).__name__}: {e}"
            RT.add_log(f"DLNA 启动失败：{RT.dlna_error}", "err")
            RT.add_dlna_log(f"启动失败：{RT.dlna_error}")

    threading.Thread(target=worker, daemon=True, name="dlna-start").start()
    return {"ok": True, "starting": True}


def dlna_stop() -> dict:
    with RT.lock:
        ssdp, server = RT.dlna_ssdp, RT.dlna_server
        RT.dlna_ssdp, RT.dlna_server = None, None
        RT.dlna_gen += 1      # 正在启动中的 worker 看到代数变了会自行撤下
    if ssdp:
        try:
            ssdp.stop()
        except Exception:
            pass
    if server:
        def _shutdown(srv):
            try:
                srv.shutdown()
            finally:
                srv.server_close()
        threading.Thread(target=_shutdown, args=(server,), daemon=True, name="dlna-stop").start()
        RT.add_log("DLNA 已停止", "warn")
        RT.add_dlna_log("服务已停止")
    return {"ok": True}


def dlna_running() -> bool:
    with RT.lock:
        return RT.dlna_server is not None


# ================================================================ 下载助手（更新安装包复用）
# 两条下载通道：直连 / 跟随系统代理（注册表，Clash 等）。
# GitHub 直连会被重置、走代理才通；按目标自动选通道并互相兜底。
_DL_OPENER_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DL_OPENER_SYSTEM = urllib.request.build_opener()


def _download_once(opener, url: str, dest: Path, prog=None) -> None:
    """单通道流式下载到 .part（断点续传 + 原子替换）。prog(done, total)。

    两种必须防住的坏例（审查 P0-2 实测复现过）：
      · 发了 Range 服务器却回 200 全量 → 若继续追加会把文件写成"两份拼接"的
        静默损坏。判据：带 Range 请求时响应码必须是 206，否则推倒重下。
      · 416（.part 比服务器内容还长）→ 删 .part 全新重下一次。
    """
    part = dest.with_suffix(dest.suffix + ".part")
    for restart in (0, 1):
        done = part.stat().st_size if part.exists() else 0
        headers = {"User-Agent": "FunScriptCast-Nexus"}
        if done:
            headers["Range"] = "bytes=%d-" % done
        req = urllib.request.Request(url, headers=headers)
        try:
            r = opener.open(req, timeout=60)
        except urllib.error.HTTPError as e:
            if e.code == 416 and part.exists() and restart == 0:
                part.unlink()                # 坏 .part：推倒重来
                continue
            raise
        with r:
            ranged = bool(done) and r.status == 206
            if done and not ranged:
                done = 0                     # 服务器不支持续传：全量重下
            cl = int(r.headers.get("Content-Length") or 0)
            if done and cl == 0:
                # 206 却不带长度头（分块响应）：剩余量未知，无法证明 .part 已完整
                # ——旧实现此时 total==done，会把半截文件**立刻当完整收货**
                # （"断点续传 size>0 误判"的根因形态，R68 修复）。连长度都不给的
                # 服务器，续传协议也没法可靠进行，推倒重下更稳。
                done = 0
            total = cl + done
            if total and done >= total:
                os.replace(part, dest)       # 上次恰好在结尾中断，已完整
                if prog:
                    prog(done, total)
                return
            last_ok = time.time()
            with open(part, "ab" if done else "wb") as f:
                while True:
                    # 停滞看门狗：代理节点"涓流"时数据一直有但极慢，60s 超时永远
                    # 不触发，通道切不出去。90 秒无字节进展就主动掐断换通道。
                    if time.time() - last_ok > 90:
                        raise RuntimeError("下载停滞超过 90 秒（通道无有效进展）")
                    chunk = r.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    last_ok = time.time()
                    if prog:
                        prog(done, total)
        if done == 0:
            raise RuntimeError("服务器没有返回数据：" + url)
        # **半截包不得扶正**（评审 F06）：旧实现无条件 os.replace，于是读循环因连接中断
        # 提前 break 时，一个 done<total 的残缺文件被当成完整文件落到正式名字上，
        # 更新安装时就会拿残包去安装。这里只留 .part：下次（含换通道）能续传。
        if total and done < total:
            raise RuntimeError(
                f"下载不完整（{done}/{total} 字节，连接提前中断）：{url}")
        if not cl:
            # R125 修复（全项目审查中危·zip 死循环的前半环）：全程无 Content-Length
            # ⇒ 无法证明完整性，半截包不得扶正（旧代码 total=0 短路检查后无条件
            # os.replace）。更新源（GitHub releases 资产）都带长度头，不带即视为
            # 不可靠源。
            part.unlink(missing_ok=True)
            raise RuntimeError("服务器未提供 Content-Length，无法验证完整性，已丢弃下载：" + url)
        os.replace(part, dest)
        return
    raise RuntimeError("下载重试仍失败：" + url)


def _download_to_file(url: str, dest: Path, prog=None) -> None:
    """双通道下载：GitHub 类目标走系统代理优先（直连常被重置），
    其余目标直连优先（系统代理没开时会 TLS 失败）。
    两条通道都以 .part 断点续传为基础，切换通道不丢已下载进度。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    import urllib.parse
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    github = host == "github.com" or host.endswith(".github.com")
    channels = (([_DL_OPENER_SYSTEM, "系统代理"], [_DL_OPENER_DIRECT, "直连"]) if github
                else ([_DL_OPENER_DIRECT, "直连"], [_DL_OPENER_SYSTEM, "系统代理"]))
    last_err = None
    for opener, label in channels:
        try:
            _download_once(opener, url, dest, prog)
            return
        except Exception as e:
            last_err = e
            print("[update] 下载通道（%s）失败：%s: %s → 切换下一通道（已下载进度保留）"
                  % (label, type(e).__name__, e), flush=True)
    raise last_err


# ================================================================ 指标
_gpu_cache = {"ts": 0.0, "data": {}}


def gpu_info() -> dict:
    now = time.time()
    if now - _gpu_cache["ts"] < 3.0:
        return _gpu_cache["data"]
    data = {"name": "", "used_mb": 0, "total_mb": 0, "util": 0}
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4, creationflags=flags,
        ).stdout.strip()
        if out:
            parts = [p.strip() for p in out.splitlines()[0].split(",")]
            data = {"name": parts[0], "used_mb": int(parts[1]), "total_mb": int(parts[2]), "util": int(parts[3])}
    except Exception:
        pass
    _gpu_cache.update(ts=now, data=data)
    return data


# CPU / 内存指标（纯 ctypes，零新依赖；给仪表盘的圆环用）
_sys_cache = {"ts": 0.0, "data": {}, "cpu_raw": None}


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]


def sys_info() -> dict:
    """CPU 占比（GetSystemTimes 差分）+ 内存占用（GlobalMemoryStatusEx）。

    CPU 占比必须两次采样做差，单次调用只能拿到累计值——所以首次调用返回 0，
    下个轮询周期起有效（轮询 1s 一次，感知不到这个空窗）。缓存 2s。
    """
    now = time.time()
    if now - _sys_cache["ts"] < 2.0:
        return _sys_cache["data"]
    data = {"cpu_pct": 0, "ram_used_mb": 0, "ram_total_mb": 0}
    try:
        k32 = ctypes.windll.kernel32
        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if k32.GlobalMemoryStatusEx(ctypes.byref(st)):
            data["ram_total_mb"] = int(st.ullTotalPhys // (1024 * 1024))
            data["ram_used_mb"] = int((st.ullTotalPhys - st.ullAvailPhys) // (1024 * 1024))
        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        if k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            def _u64(ft):
                return (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            cur = (_u64(idle), _u64(kernel), _u64(user))
            prev = _sys_cache["cpu_raw"]
            _sys_cache["cpu_raw"] = cur
            if prev:
                d_idle = cur[0] - prev[0]
                d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
                if d_total > 0:
                    data["cpu_pct"] = int(max(0.0, min(100.0, (1 - d_idle / d_total) * 100)))
    except Exception:
        pass
    _sys_cache.update(ts=now, data=data)
    return data


# ================================================================ API

def library_state_payload() -> dict:
    """媒体库只读状态（旧 /api/library/state 的实现，搬到新路由后复用）。"""
    lib = _get_library()
    with lib.lock:
        n = len(lib._cards)   # 直接读字段，不调会二次加锁的 cards()
    return {"ok": True,
            "roots": [r for r in (load_settings().get("library_roots") or []) if r],
            "scanning": lib.scanning, "progress": lib.scan_progress,
            "last_scan": lib.last_scan, "count": n}


def state_payload() -> dict:
    s = load_settings()
    with RT.lock:
        dlna_starting = RT.dlna_starting
        dlna_error = RT.dlna_error
        uptime = time.time() - RT.started_at
        logs = RT.logs[-40:]
        dlna_logs = RT.dlna_logs[-200:]
    dlna_on = dlna_running()
    return {
        "ok": True,
        "version": app_version()["name"],
        "versionInfo": app_version(),
        "uptime": round(uptime, 1),
        "host": {"port": UI_API_PORT, "started_at": RT.started_at},
        "dlna": {
            "running": dlna_on,
            "starting": dlna_starting,
            "error": dlna_error,
            "port": RT.dlna_port,
            "url": f"http://{lan_ip()}:{RT.dlna_port}" if dlna_on else None,
            "roots": s.get("dlna_roots") or [],
            "logs": dlna_logs,
        },
        "update": _update_status(),
        "gpu": gpu_info(),
        "sys": sys_info(),
        "settings": s,
        "events": logs,
    }


class _BodyTooLarge(ValueError):
    """请求体超过上限。与"JSON 解析失败"（普通 ValueError → 400）分开，便于 do_POST
    分别回 413 / 400。"""


class Handler(BaseHTTPRequestHandler):
    server_version = "FSHost/1.0"

    # ---- 工具 ----
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_allowed(self) -> bool:
        """DNS rebinding 栅栏：浏览器发起的请求一定带 Host，且值是地址栏里的域名。

        恶意网页把自己的域名 DNS rebinding 到 127.0.0.1 后与 8790 "同源"，就能读
        /api/state（设置、媒体根、日志、内网 IP）。放行范围与 do_POST 的 Origin
        栅栏同一套（127.0.0.1 / localhost + 本端口）；不带 Host 头的 HTTP/1.0
        客户端（本机脚本）也放行——rebinding 攻击必然带 Host，缺 Host 只可能是
        老客户端，宁可少拦也不误伤。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        return host in (f"127.0.0.1:{UI_API_PORT}", f"localhost:{UI_API_PORT}")

    def _file(self, rel: str) -> None:
        p = (UI_DIR / rel).resolve()
        # is_relative_to 而不是 startswith：后者不带分隔符，`/ui-backup/x` 这类
        # 兄弟目录前缀会被放行（目录遍历防护必须按路径组件比）。
        if not p.is_relative_to(UI_DIR.resolve()) or not p.is_file():
            self.send_error(404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".woff2": "font/woff2",
            ".json": "application/json; charset=utf-8",
        }.get(p.suffix.lower(), "application/octet-stream")
        data = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # 请求体上限：本机 API 的合法请求（设置/配置）都远小于 32MB；
    # 无上限整读会被人一个请求打爆内存。
    MAX_BODY_BYTES = 32 * 1024 * 1024

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > self.MAX_BODY_BYTES:
            # 不读体直接返回错误（读掉才是标准做法，但此处直接断开更省事——
            # 合法客户端永远不会触发这条路）
            raise _BodyTooLarge("请求体过大")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            # 坏 JSON 绝不能吞成 {}：对 /api/settings 这类补丁式接口，那等于把
            # "请求根本没生效"变成一次成功的"无改动保存"并照常回 ok（F15）。
            raise ValueError(f"请求体 JSON 解析失败：{e}") from None

    # ---- 路由 ----
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        # 与 do_POST 的 Origin 栅栏配对：POST 防的是跨站**写**，GET 的 Host 校验
        # 防的是 rebinding 之后的跨站**读**（读路径此前完全裸奔，F12）。
        if not self._host_allowed():
            self._json({"ok": False, "error": "Host 校验失败（疑似 DNS rebinding）"}, 403)
            return
        try:
            # 新底座（app/）优先；未命中则原样回落到下面的历史路由链。
            try:
                from app.bridge import handle as _app_handle
                if _app_handle(self, "GET", path):
                    return
            except ImportError:
                pass
            if path == "/api/state":
                self._json(state_payload())
            elif path == "/api/settings":
                self._json({"ok": True, "settings": load_settings()})
            elif path == "/api/logs":
                # R103 复核修正：锁内只拷贝、锁外序列化写网络——旧写法把
                # wfile.write 也放进 RT.lock，慢/停滞客户端会跨 IO 占住全局锁
                # （add_log/sub_stop/state_payload 同锁全部被卡，与 8791 卡死同族）。
                with RT.lock:
                    logs_snap = list(RT.logs[-300:])
                self._json({"ok": True, "logs": logs_snap})
            elif path == "/api/update/check":
                self._json(update_check())
            elif path == "/api/library/stream":
                # 本地直连流（内置播放器主路径）：支持 Range/206，**不经过 DLNA**。
                # 只允许媒体库目录/DLNA 共享目录里的文件（UI API 仅监听 127.0.0.1）。
                import urllib.parse as _up
                from pathlib import Path as _P
                _q = _up.parse_qs(_up.urlparse(self.path).query)
                _raw = (_q.get("path") or [""])[0]
                _fp = _P(_raw)
                if not _raw or not _fp.is_file():
                    self._json({"ok": False, "error": "文件不存在"}, 404)
                    return
                _st = load_settings()
                _roots: list[str] = []
                for _k in ("library_roots", "dlna_roots", "video_folder", "script_folder"):
                    _v = _st.get(_k)
                    if isinstance(_v, list):
                        _roots += [str(x) for x in _v]
                    elif _v:
                        _roots.append(str(_v))
                # resolve() 折叠 .. 与符号链接后按"祖先关系"判定 —— 裸前缀比较会被
                # `E:\testvideo-evil` 命中 `E:\testvideo`，`..` 则根本不折叠（P1-4）
                _abs = _fp.resolve()
                _allowed = any(_abs == _rt or _rt in _abs.parents
                               for _rt in (_P(r).resolve() for r in _roots if r))
                if not _allowed and os.environ.get("FSC_NEXUS_DEV_STREAM") == "1":
                    _allowed = True          # 源码调试放宽：必须显式设环境变量，默认收紧
                if not _allowed:
                    self._json({"ok": False, "error": "这个文件不在媒体库或 DLNA 目录里"}, 403)
                    return
                _ext = _fp.suffix.lower()
                _ctype = {
                    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
                    ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
                    ".wmv": "video/x-ms-wmv", ".ts": "video/mp2t", ".m2ts": "video/mp2t",
                    ".flv": "video/x-flv", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
                    ".srt": "text/plain; charset=utf-8", ".vtt": "text/vtt",
                    ".funscript": "application/json", ".json": "application/json",
                }.get(_ext, "application/octet-stream")
                _size = _fp.stat().st_size
                _start, _end = 0, _size - 1
                _rng = self.headers.get("Range") or ""
                _partial = False
                if _rng.startswith("bytes="):
                    _spec = _rng[6:].split(",")[0].strip()
                    _a, _, _b = _spec.partition("-")
                    try:
                        if _a:
                            _start = int(_a)
                            _end = int(_b) if _b else _size - 1
                        elif _b:                     # bytes=-N 末尾 N 字节
                            _start = max(0, _size - int(_b))
                    except ValueError:
                        _start, _end = 0, _size - 1
                    _end = min(_end, _size - 1)
                    if _start > _end or _start >= _size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    _partial = True
                _length = _end - _start + 1
                self.send_response(206 if _partial else 200)
                self.send_header("Content-Type", _ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(_length))
                if _partial:
                    self.send_header("Content-Range", f"bytes {_start}-{_end}/{_size}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    with open(_fp, "rb") as _f:
                        _f.seek(_start)
                        _left = _length
                        while _left > 0:
                            _chunk = _f.read(min(262144, _left))
                            if not _chunk:
                                break
                            self.wfile.write(_chunk)
                            _left -= len(_chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass                 # 播放器 seek 会主动断开，正常
            elif path == "/api/library/script":
                from urllib.parse import parse_qs, urlparse as _up2
                q = parse_qs(_up2(self.path).query)
                vp = (q.get("path") or [""])[0]
                fs = Path(vp).with_suffix(".funscript")
                try:
                    if (not vp or not Path(vp).is_file() or not fs.is_file()):
                        self._json({"ok": False, "error": "no script"})
                        return
                    # 与 /api/library/stream 同口径：能播的视频才允许读它的脚本
                    # （resolve 折叠 .. 后判祖先关系；POST 手选任意脚本不在此限）
                    vp_real = Path(vp).resolve()
                    roots_real = [Path(r).resolve() for r in
                                  (load_settings().get("library_roots") or []) if r]
                    roots_real += [Path(load_settings().get(k) or "").resolve()
                                   for k in ("video_folder", "script_folder")
                                   if load_settings().get(k)]
                    if roots_real and not any(
                            vp_real == rr or rr in vp_real.parents for rr in roots_real):
                        self._json({"ok": False, "error": "路径不在媒体库目录内"}, 403)
                        return
                    data = json.loads(fs.read_text(encoding="utf-8"))
                    acts = []
                    for a in (data.get("actions") or []):
                        # 两种历史格式都收：数组 [ms, pos] 与字典 {"at","pos"}
                        if isinstance(a, dict):
                            acts.append([int(a.get("at") or 0), int(a.get("pos") or 0)])
                        elif isinstance(a, (list, tuple)) and len(a) >= 2:
                            acts.append([int(a[0]), int(a[1])])
                    acts.sort(key=lambda a: a[0])
                    self._json({"ok": True, "actions": acts})
                except Exception as e:
                    self._json({"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/library/browse":
                from urllib.parse import parse_qs, urlparse as _up3
                q = parse_qs(_up3(self.path).query)
                bp = (q.get("path") or [""])[0]
                lib = _get_library()
                roots = [r for r in (load_settings().get("library_roots") or []) if r]
                dirs, vids = [], []
                if not bp:
                    dirs = [{"name": Path(r).name or r, "path": r} for r in roots if Path(r).is_dir()]
                else:
                    # 同 stream：resolve() 折叠 .. 后判祖先关系，`E:\testvideo\..\..\Windows`
                    # 这类"过校验落别处"的路径直接 403（P1-4）
                    bp_real = Path(bp).resolve()
                    roots_real = [Path(r).resolve() for r in roots]
                    if not any(bp_real == r or r in bp_real.parents for r in roots_real):
                        self._json({"ok": False, "error": "路径不在媒体库目录内"}, 403)
                        return
                    try:
                        for e2 in os.scandir(str(bp_real)):
                            if e2.name.startswith((".", "$")):
                                continue
                            try:
                                if e2.is_dir():
                                    dirs.append({"name": e2.name, "path": e2.path})
                                elif Path(e2.name).suffix.lower() in (".mp4", ".mkv", ".wmv", ".avi",
                                                                      ".mov", ".webm", ".m2ts", ".ts"):
                                    fs = e2.path.rsplit(".", 1)[0] + ".funscript"
                                    with lib.lock:
                                        card = next((c for c in lib._cards
                                                     if e2.path in c.get("paths", [])), None)
                                    vids.append({
                                        "name": e2.name, "path": e2.path,
                                        "has_funscript": Path(fs).is_file(),
                                        "has_srt": Path(e2.path.rsplit(".", 1)[0] + ".srt").is_file(),
                                        "dur": (card["duration"] if card else 0.0),
                                        "thumb": lib.thumb_name_for(e2.path) or "",
                                        "pos": (card["progress"]["pos"] if card and card.get("progress") else 0.0),
                                    })
                            except OSError:
                                continue
                    except OSError as e2:
                        self._json({"ok": False, "error": str(e2)}, 400)
                        return
                    dirs.sort(key=lambda x: x["name"].lower())
                    vids.sort(key=lambda x: x["name"].lower())
                self._json({"ok": True, "path": bp, "dirs": dirs, "videos": vids})
            elif path == "/api/library/items":
                lib = _get_library()
                with lib.lock:
                    items = list(lib._cards)
                self._json({"ok": True, "items": items,
                            "scanning": lib.scanning, "progress": lib.scan_progress,
                            "last_scan": lib.last_scan})
            elif path == "/api/device/state":
                d = _get_device()
                st = d["ch"].state_dict()
                st["quick"] = d["quick"].state()
                st["preset"] = d["preset"].state()
                st["sync"] = d["sync"].state()
                st["available"] = _bleak_ok()
                self._json({"ok": True, "device": st})
            elif path == "/api/library/state":
                self._json(library_state_payload())
            elif path == "/api/library/thumb":
                # 缩略图：name 必须是纯文件名（防路径穿越），只服务 thumb 目录
                from urllib.parse import parse_qs, urlparse as _up
                q = parse_qs(_up(self.path).query)
                name = (q.get("name") or [""])[0]
                if not re.fullmatch(r"[0-9a-f]{16}\.jpg", name):
                    self._json({"ok": False, "error": "bad name"}, 400)
                    return
                f = _get_library().thumb_dir / name
                if not f.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(body)
            elif path in ("/", "/index.html"):
                self._file("index.html")
            else:
                self._file(path.lstrip("/"))
        except Exception as e:
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        try:
            # CSRF 栅栏：浏览器发起的**跨站** POST 一定带 Origin 头；curl / 头显
            # (OkHttp) / 本机脚本不带。8790 能退出应用、改设置，
            # 不能放任用户浏览器里的任意网页对它发请求（PNA 只救得了新 Chrome）。
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                host = urllib.parse.urlparse(origin).netloc.lower()
                if host not in (f"127.0.0.1:{UI_API_PORT}", f"localhost:{UI_API_PORT}"):
                    self._json({"ok": False, "error": "跨站请求被拒绝"}, 403)
                    return
            body = self._body()
        except _BodyTooLarge as e:
            self._json({"ok": False, "error": str(e)}, 413)
            return
        except ValueError as e:
            self._json({"ok": False, "error": str(e)}, 400)
            return
        except Exception as e:
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
            return
        try:
            # 新底座（app/）优先；未命中则原样回落到下面的历史路由链。
            try:
                from app.bridge import handle as _app_handle
                if _app_handle(self, "POST", path, body):
                    return
            except ImportError:
                pass
            if path == "/api/settings":
                res = save_settings(body)
                # save_settings 失败时返回 {"ok": False, "error": ...}：必须原样
                # 透传成响应顶层字段，让前端保持 dirty 并弹错（F11）。
                if res.get("ok") is False:
                    self._json(res)
                else:
                    _apply_device_settings()
                    self._json({"ok": True, "settings": res})
            elif path == "/api/js-error":
                # 前端未捕获异常上报（打包版无控制台，否则前端崩溃完全不可见）
                kind = str(body.get("kind") or "error")
                msg = str(body.get("message") or "")
                det = str(body.get("detail") or "")
                line = f"[前端 {kind}] {msg}"
                if det:
                    line = line + "\n" + det[:2000]
                RT.add_log(line, "err")
                log.error("%s", line)
                self._json({"ok": True})
            elif path == "/api/win/show":
                # 供「重复启动」唤起已有实例的窗口（见 run() 开头的单实例处理）。
                # 托盘图标可能被系统收进溢出面板、用户找不到入口，这条路始终可用。
                TRAY.show_window()
                self._json({"ok": True})
            # ---------------- 媒体库（M1）----------------
            # ---------------- 脚本同步（M2） ----------------
            elif path == "/api/sync/start":
                d = _get_device()
                vp = str(body.get("path") or "")
                if not vp:
                    self._json({"ok": False, "error": "缺少 path"}, 400)
                    return
                if not d["ch"].state.connected:
                    self._json({"ok": False, "error": "设备未连接", "no_device": True})
                    return
                # 单一写者仲裁：脚本跑起来才停预设/快捷动作；加载失败不动别人
                self._json(d["arbiter"].start_script(vp))
            elif path == "/api/sync/tick":
                d = _get_device()
                t_now = float(body.get("t") or 0)
                # rate = 播放倍速：段速要乘它（手机端 computeMove 的 playbackRate）
                d["sync"].tick(t_now, float(body.get("rate") or 1))
                # 「跳过无动作」：判定出静止段时把快进目标带回界面（seek 语义，Q2 裁定）
                self._json({"ok": True, "seek_to": d["sync"].pop_seek()})
            elif path == "/api/sync/delay":
                d = _get_device()
                d["sync"].delay_ms = float(body.get("ms") or 0)
                self._json({"ok": True, "delay_ms": d["sync"].delay_ms})
            elif path == "/api/sync/stop":
                d = _get_device()
                self._json(d["sync"].stop())
            # ---------------- 设备通道（M2） ----------------
            elif path == "/api/device/scan":
                d = _get_device()
                if not _bleak_ok():
                    self._json({"ok": False, "error": "缺少 bleak（BLE 依赖未安装）"})
                    return
                try:
                    # 10s 扫描窗口（对齐手机端 SCAN_TIMEOUT_MS=10000）；扫到支持设备即刻返回
                    self._json({"ok": True, "devices": d["ch"].submit(d["ch"].scan(10.0), timeout=50)})
                except Exception as e:
                    self._json({"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/device/connect":
                d = _get_device()
                addr = str(body.get("address") or "")
                if not addr:
                    self._json({"ok": False, "error": "缺少 address"}, 400)
                    return
                _conn = d["ch"].submit(d["ch"].connect(addr, str(body.get("toy") or "") or None), timeout=60)
                # 重连成功后缓动从"现在"重新计时（I5 会话边界）：否则用断开前的旧
                # 空闲时间戳，一连上缓动可能立刻开跑
                if _DEV["obj"] and _DEV["obj"]["ch"].state.connected:
                    _DEV["obj"]["quick"].note_external()
                self._json(_conn)
            elif path == "/api/device/disconnect":
                d = _get_device()
                try:
                    res = d["ch"].submit(d["ch"].disconnect(), timeout=20)
                except Exception as e:
                    # BLE 提交超时（connect 持锁时常见）不能把后面的会话清理跳掉 ——
                    # 否则"断开了但预设/缓动还在跑，迟到帧照写"。
                    res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                finally:
                    d["arbiter"].stop_all()
                self._json(res)
            elif path == "/api/device/move":
                d = _get_device()
                pct = float(body.get("percent") or 0)
                sp = body.get("speed")
                # 手动移动同样受急停闸门约束（急停 = 设备停，解除前手动也不动）
                ok = d["ch"].submit(d["ch"].move_to(pct, int(sp) if sp is not None else None), timeout=10)
                self._json({"ok": bool(ok)})
            elif path == "/api/device/limit":
                d = _get_device()
                ok = d["ch"].submit(d["ch"].set_limit(int(body.get("min") or 0), int(body.get("max") or 100),
                                                       int(body.get("speed") or 0)), timeout=10)
                self._json({"ok": bool(ok)})
            elif path == "/api/device/mode":
                d = _get_device()
                ok = d["ch"].submit(d["ch"].set_mode(int(body.get("a10") or 0)), timeout=10)
                self._json({"ok": bool(ok)})
            elif path == "/api/device/refresh":   # 设备信息「刷新」
                d = _get_device()
                self._json(d["ch"].submit(d["ch"].refresh_info(), timeout=10))
            elif path == "/api/device/settings":   # device/settings-refresh
                # 设备段设置（快捷动作/预设速度/A10 模式）持久化到 settings.device
                dev = dict((load_settings().get("device") or {}))
                for k in ("orgasm", "slow"):
                    if isinstance(body.get(k), dict):
                        dev[k] = {**(dev.get(k) or {}), **{kk: vv for kk, vv in body[k].items() if vv is not None}}
                if body.get("reversed") is not None:
                    dev["reversed"] = bool(body["reversed"])
                if body.get("skip_idle") is not None:
                    dev["skip_idle"] = bool(body["skip_idle"])
                if body.get("idle_threshold") is not None:
                    dev["idle_threshold"] = float(body["idle_threshold"])
                for k in ("preset_speed", "a10_mode", "oc_mode"):
                    if body.get(k) is not None:
                        dev[k] = body[k]
                save_settings({"device": dev})
                _apply_device_settings()
                d = _get_device()
                try:
                    if body.get("a10_mode") is not None:
                        d["ch"].submit(d["ch"].set_mode(int(body["a10_mode"])), timeout=10)
                    if body.get("oc_mode") is not None:      # 狂暴模式真下发 MotorMaxPower
                        d["ch"].submit(d["ch"].set_oc_mode(bool(body["oc_mode"])), timeout=10)
                except Exception:
                    pass
                self._json({"ok": True, "device": dev})
            elif path == "/api/quick":
                d = _get_device()
                kind = str(body.get("kind") or "")
                on = bool(body.get("on"))
                q = d["quick"]
                if kind == "stop":
                    # F1：QuickMoves 没有 is_stop 属性，旧写法在读属性时就抛异常 →
                    # 急停接口 100% 变 500，set_allow_move 永不可达
                    was = not d["ch"].state.allow_move
                    if on:
                        # 急停 = 四个会话（脚本/预设/爆发/缓动）全部停止本身（I6，
                        # 用户裁定"四个全受"），不是"继续播但不写帧"；
                        # 解除后不自动恢复，要动需重新启动（有意严于手机端）。
                        d["arbiter"].stop_all()
                    res = q.set_stop(on)
                    if was and not on:
                        d["sync"].reset_last_index()   # 手机端：急停→继续 强制重发当前段
                elif kind in ("orgasm", "slow") and on:
                    # 单一写者仲裁：接管设备前停掉脚本/预设/另一快捷动作
                    res = d["arbiter"].start_orgasm() if kind == "orgasm" else d["arbiter"].start_slow()
                elif kind in ("orgasm", "slow"):
                    res = q.stop_orgasm() if kind == "orgasm" else q.stop_slow()
                elif kind == "pause":
                    res = q.pause_for_player()
                elif kind == "resume":
                    if d["preset"].playing:
                        # 预设在播：丢弃恢复旗标，不让暂停过的爆发/缓动复活抢设备（§三#7）
                        res = q.discard_resume()
                    else:
                        # 经仲裁恢复（单一写者）：爆发重新接管时脚本写帧让路；
                        # 直连 start_orgasm 会绕过仲裁，和脚本同步两个写者抢设备
                        want_o, want_s = q.take_resume_flags()
                        if want_o:
                            res = d["arbiter"].start_orgasm()
                        elif want_s:
                            res = d["arbiter"].start_slow()
                        else:
                            res = q.state()
                else:
                    self._json({"ok": False, "error": "未知快捷动作"}, 400)
                    return
                self._json({"ok": True, "quick": res})
            elif path == "/api/preset":
                d = _get_device()
                act = str(body.get("action") or "")
                p = d["preset"]
                if act == "select":
                    res = p.select(body.get("id") or None)
                elif act in ("play", "start"):
                    res = d["arbiter"].start_preset()   # 三件事：清脚本+停快捷动作+开预设（不关视频）
                elif act in ("pause", "stop"):
                    res = p.stop()
                elif act == "toggle_play":
                    res = d["arbiter"].toggle_preset()
                elif act == "random":
                    res = p.toggle_random()
                elif act == "boost":
                    res = p.toggle_boost()
                    # R125 修复（全项目审查中危）：只有**取消**（恢复原速）才落盘——
                    # 旧代码激活时把 BOOST 的临时 500 一并持久化（注释声称"照手机端"
                    # 写回是错的：手机端激活分支明确不持久化、仅取消落盘恢复的原速），
                    # 之后 _apply_device_settings 回读 500 驱动物理设备满速；激活中
                    # 保存设置还会覆写 _boost_prev_speed 导致取消后也回不到原速。
                    if not p.boost:
                        _remember_preset_speed(p.speed)
                elif act == "speed":
                    res = p.set_speed(int(body.get("speed") or 100))
                    _remember_preset_speed(p.speed)   # 落盘（手机端 persistDebounced）：否则下次
                    # 任意 /api/settings 保存都会用磁盘旧值把运行中的速度拨回去
                else:
                    self._json({"ok": False, "error": "未知预设动作"}, 400)
                    return
                self._json(res if isinstance(res, dict) else {"ok": True, "preset": res})
            elif path == "/api/library/rescan":
                lib = _get_library()
                if lib.scanning:
                    self._json({"ok": False, "error": "扫描已在进行"}, 400)
                    return
                threading.Thread(target=_library_scan_bg, daemon=True,
                                 name="library-scan").start()
                self._json({"ok": True})
            elif path == "/api/library/progress":
                # 内置播放器（WebView <video>）的观看进度上报——此前只有外挂 mpv 会记，
                # 用内置播放器看过的视频永远没有进度条（用户实测反馈）
                vp2 = str(body.get("path") or "")
                if not vp2:
                    self._json({"ok": False, "error": "缺少 path"}, 400)
                    return
                _get_library().set_progress(vp2, float(body.get("pos") or 0),
                                            float(body.get("dur") or 0), time.time())
                self._json({"ok": True})
            elif path == "/api/dlna/start":
                self._json(dlna_start(body.get("port"), body.get("roots")))
            elif path == "/api/dlna/stop":
                self._json(dlna_stop())
            elif path == "/api/dlna/roots":
                s = load_settings()
                roots = body.get("roots")
                if isinstance(roots, list):
                    roots = [norm_path(x) for x in roots if norm_path(x)]
                    saved = save_settings({"dlna_roots": roots})
                    # save_settings 成功返回设置字典本身（不含 ok），只有失败才带
                    # ok=False：判失败必须 is False（同 /api/settings）。真值判断
                    # 会把成功恒判成失败，下面的 missing/need_restart 全不可达。
                    if saved.get("ok") is False:
                        # 写盘失败如实上报（与 /api/settings 同口径）：沉默会让
                        # 前端按"已添加"提示，目录却根本没存下来。
                        self._json(saved)
                        return
                    # 立刻校验：路径不存在的话 DLNA 会安静地列出空目录，
                    # 那头显里就只是"文件夹是空的"，完全猜不到是路径写错了。
                    bad = missing_roots(roots)
                    if bad:
                        RT.add_log(f"这些媒体根目录不存在：{'；'.join(bad)}", "err")
                    # 媒体库是 DLNA 启动期一次性构建的，运行中改 roots 不会热重载；
                    # 不提示的话用户只会在头显里看到"新目录没出现"而无所适从（F14）。
                    running = dlna_running()
                    self._json({
                        "ok": True, "roots": roots, "missing": bad,
                        "need_restart": running,
                        "restart_hint": "DLNA 正在运行，停止并重新启动 DLNA 后新目录才会生效" if running else "",
                    })
                else:
                    self._json({"ok": True, "roots": s.get("dlna_roots")})
            elif path == "/api/update/check":
                self._json(update_check())
            elif path == "/api/update/download":
                self._json(update_download())
            elif path == "/api/update/install":
                self._json(update_install())
            elif path == "/api/library/script":
                # 手动选择 .funscript（前端 vlPickScript）：此前 do_POST 无此分支，
                # 该按钮 100% 失败（404）。按任意脚本路径解析动作并返回（两种历史
                # 格式都收，与 GET 分支同口径）。
                sp = (body.get("script") or "").strip()
                try:
                    if not sp or not Path(sp).is_file():
                        self._json({"ok": False, "error": "no script"})
                        return
                    data = json.loads(Path(sp).read_text(encoding="utf-8"))
                    acts = []
                    for a in (data.get("actions") or []):
                        if isinstance(a, dict):
                            acts.append([int(a.get("at") or 0), int(a.get("pos") or 0)])
                        elif isinstance(a, (list, tuple)) and len(a) >= 2:
                            acts.append([int(a[0]), int(a[1])])
                    acts.sort(key=lambda a: a[0])
                    self._json({"ok": True, "actions": acts, "script": sp})
                except Exception as e:
                    self._json({"ok": False, "error": f"{type(e).__name__}: {e}"})
            elif path == "/api/quit":
                self._json({"ok": True})
                request_quit()
            else:
                self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def log_message(self, fmt: str, *args) -> None:  # 静默访问日志
        return


# ================================================================ 头显接口
class ExclusiveHTTPServer(ThreadingHTTPServer):
    """禁用 SO_REUSEADDR 的 HTTP 服务。

    Python 的 HTTPServer 默认 `allow_reuse_address = 1`。这在 Linux 上只是允许
    快速重启，但在 **Windows 上允许两个进程绑同一个端口**，之后连接会随机落到
    其中一个进程上——表现是"接口时好时坏、日志对不上、改了代码却不生效"，
    极难排查（本机调试就踩过：新进程明明有新路由，请求却被打到旧进程上返回 403）。

    宁可让第二个实例启动就明确报错，也不要留两个半残的服务在同一个端口上抢请求。
    """

    allow_reuse_address = False


# ---------------------------------------------------------------- 应用更新（R73）
# 启动时后台查一次 + 设置页手动查：对比 GitHub 最新 release 与本地 version.json。
# 有新版时 UI 弹窗提醒，确认后用既有双通道下载器拉 Setup 安装包，下载完可就地
# 静默升级（收尾进程等本进程退出后跑安装器，装完自动把应用拉起来）。
_UPDATE_LOCK = threading.Lock()
_UPDATE: dict = {"state": "idle"}
_GH_LATEST_API = "https://api.github.com/repos/wanfneg/FunScriptCast-Nexus/releases/latest"
_SETUP_RE = re.compile(r"^FunScriptCast-Nexus-Setup-(\d+\.\d+\.\d+)\.exe$")


def _ver_tuple(v: str) -> tuple:
    # R103 复核修正：剥掉"（开发副本）"等非数字尾巴——开发副本的 version name
    # 带后缀，旧实现 int() 失败回退 (0,)，对任何远端版本都恒判"有更新"。
    parts = []
    for x in str(v).strip().lstrip("vV").split("."):
        m = re.match(r"(\d+)", x.strip())
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts) or (0,)


def _update_status() -> dict:
    with _UPDATE_LOCK:
        st = dict(_UPDATE)
    st["ok"] = True
    st.setdefault("pct", 0)
    return st


def _parse_release(data: dict) -> tuple:
    """从 release JSON 取 (最新版本号, Setup 资产 URL, 字节数)。

    版本优先取 Setup 资产文件名（资产与版本一一对应，比 tag 可靠）；
    没有 Setup 资产就退回 tag 名，URL 留空（无可下载项）。
    """
    url, size, latest = "", 0, ""
    for a in (data.get("assets") or []):
        m = _SETUP_RE.match(str(a.get("name") or ""))
        if m:
            latest = m.group(1)
            url = str(a.get("browser_download_url") or "")
            size = int(a.get("size") or 0)
            break
    if not latest:
        latest = str(data.get("tag_name") or "").lstrip("vV")
    return latest, url, size


def update_check() -> dict:
    """查 GitHub 最新 release 并与本地版本比对（网络失败如实报 error）。"""
    with _UPDATE_LOCK:
        if _UPDATE.get("state") == "downloading":
            return _update_status()
        _UPDATE.update(state="checking", error="")
    try:
        req = urllib.request.Request(_GH_LATEST_API, headers={
            "User-Agent": "FunScriptCast-Nexus",
            "Accept": "application/vnd.github+json"})
        # GitHub 直连常被重置：与下载器同策略，系统代理通道优先
        with _DL_OPENER_SYSTEM.open(req, timeout=15) as r:
            latest, url, size = _parse_release(json.loads(r.read().decode("utf-8")))
    except Exception as e:
        with _UPDATE_LOCK:
            _UPDATE.update(state="error", error=f"{type(e).__name__}: {e}")
        return _update_status()
    cur = app_version()["name"]
    has_update = bool(latest) and _ver_tuple(latest) > _ver_tuple(cur)
    with _UPDATE_LOCK:
        _UPDATE.update(state="available" if has_update else "none",
                       latest=latest, current=cur, has_update=has_update,
                       asset_url=url, size=size, pct=0, file="",
                       checked_ts=time.time(), error="")
    return _update_status()


def _update_dl_worker(url: str, dest: Path, size: int) -> None:
    try:
        def prog(done: int, total: int) -> None:
            if total:
                _UPDATE.update(pct=int(done * 100 / total))
        _download_to_file(url, dest, prog)
        if size and dest.stat().st_size != size:
            raise RuntimeError(f"安装包大小不符：本地 {dest.stat().st_size} / 远端 {size}")
        with _UPDATE_LOCK:
            _UPDATE.update(state="ready", pct=100, file=str(dest))
        RT.add_log(f"更新安装包已下载：{dest.name}", "info")
    except Exception as e:
        with _UPDATE_LOCK:
            _UPDATE.update(state="error", error=f"{type(e).__name__}: {e}", pct=0)


def update_download() -> dict:
    """下载检查到的更新安装包到 data/update/（同一时间只允许一个在途）。"""
    with _UPDATE_LOCK:
        if _UPDATE.get("state") in ("downloading", "ready"):
            return _update_status()
        url = str(_UPDATE.get("asset_url") or "")
        latest = str(_UPDATE.get("latest") or "")
        size = int(_UPDATE.get("size") or 0)
        if not url or not latest:
            return {"ok": False, "error": "请先检查更新"}
        dest = DATA_DIR / "update" / f"FunScriptCast-Nexus-Setup-{latest}.exe"
        _UPDATE.update(state="downloading", pct=0, error="", file=str(dest))
    dest.parent.mkdir(parents=True, exist_ok=True)
    for old in dest.parent.glob("FunScriptCast-Nexus-Setup-*.exe"):
        if old != dest:
            try:
                old.unlink()
            except OSError:
                pass
    threading.Thread(target=_update_dl_worker, args=(url, dest, size), daemon=True).start()
    return _update_status()


def _update_wait_ports() -> list:
    """就地更新前需要"等它们释放"的端口。

    为什么是端口而不是进程名：安装器（Inno）用 RestartManager 判断"谁占着我要覆盖
    的文件"，而**任何**跑在安装目录里的进程都会被它揪出来（1.0.39 实测：交接进程
    自己就是 `<app>\\runtime\\python.exe`，于是 RestartManager 报
    `found an application using one of our files: Python` → 关不掉 → 30 秒后
    "无法自动关闭所有应用程序" → 中止并回滚）。所以交接期必须保证安装目录里没有
    活着的进程；这些进程各自握着下面这些端口，端口空了就说明它们真的退干净了。
    """
    ports = [UI_API_PORT]
    out = []
    for p in ports:
        try:
            p = int(p)
        except Exception:
            continue
        if p > 0 and p not in out:
            out.append(p)
    return out


def _build_update_waiter(appdir: Path, setup: Path, app_exe: Path,
                         logfile: Path, host_pid: int) -> str:
    """就地更新的"交接进程"命令（返回要写入 .cmd 的文本）。

    ⚠️ 必须用 **cmd.exe**（系统盘里的 C:\\Windows\\System32\\cmd.exe）而不是
    `<app>\\runtime\\python.exe`：交接进程要在宿主退出后、安装器运行期间一直活着，
    而它一旦跑在安装目录里，Inno 的 RestartManager 就会把它算成"占着待覆盖文件的
    应用"，然后**关不掉它**（它正是安装器的父进程）→ 静默安装 30 秒后放弃并回滚。
    1.0.39 的用户实测就是这个：卡在"正在关闭应用程序…"→"正在撤销修改…"，
    而手动双击同一个安装包却正常（那时没有"安装目录里的 python"）。

    .cmd 放在 `var\\data\\` 下（Inno 的 [Files]/[InstallDelete] 从不碰用户数据区，见
    setup.iss 的说明），所以它自己不会成为"待覆盖文件"。整份脚本**只用 ASCII**：
    中文日志由调用方先写进日志文件（UTF-8），批处理只追加 ASCII 状态行，
    免得踩批处理的代码页坑。

    ⚠️ 行尾必须是 **CRLF**：cmd.exe 解析 LF-only 的批处理会在 `goto`/标签处
    静默走错（1.0.40 实测：LF 版本跑起来什么都没干，日志一个字都没写）。
    """
    ports = " ".join(str(p) for p in _update_wait_ports())
    esc = lambda s: str(s).replace("%", "%%")     # 批处理里 % 要写成 %%
    text = f"""@echo off
setlocal EnableExtensions
set "HOSTPID={host_pid}"
set "EXENAME={esc(app_exe.name)}"
set "SETUP={esc(setup)}"
set "APPDIR={esc(appdir)}"
set "APPEXE={esc(app_exe)}"
set "LOG={esc(logfile)}"
set "PORTS={ports}"

rem ---- 1) wait until no process of our own image is left (up to ~120s) ----
rem Wait by IMAGE NAME, not just the host PID: a onefile-packaged exe runs as TWO
rem same-named processes (bootstrap parent + app child). The parent disappears only
rem after the child exits and it cleans the temp dir, and it also locks <app>\*.exe.
rem Waiting on the PID alone would install inside that window -> RestartManager.
set /a _n=0
:wait_host
tasklist /FI "IMAGENAME eq %EXENAME%" /NH 2>nul | findstr /I /C:"%EXENAME%" >nul
if errorlevel 1 goto host_gone
set /a _n+=1
if %_n% GEQ 120 goto host_timeout
ping -n 2 127.0.0.1 >nul
goto wait_host
:host_timeout
>>"%LOG%" echo [waiter] TIMEOUT: %EXENAME% (host pid %HOSTPID%) still running, abort
exit /b 2
:host_gone
>>"%LOG%" echo [waiter] host exited (no %EXENAME% process left)

rem ---- 2) wait until child processes release our ports (up to ~120s) ----
rem (if any process still holds our ports the installer's RestartManager will stall and abort)
set /a _n=0
:wait_ports
set "_busy="
for %%P in (%PORTS%) do (
  netstat -ano | findstr /R /C:":%%P " >nul && set "_busy=1"
)
if not defined _busy goto ports_free
set /a _n+=1
if %_n% GEQ 120 goto ports_timeout
ping -n 2 127.0.0.1 >nul
goto wait_ports
:ports_timeout
>>"%LOG%" echo [waiter] WARN: some ports still busy (%PORTS%), trying anyway
goto do_install
:ports_free
>>"%LOG%" echo [waiter] ports released (%PORTS%)

rem ---- 3) silent install (retry once) ----
:do_install
"%SETUP%" /SILENT /SUPPRESSMSGBOXES /NORESTART /DIR="%APPDIR%"
set "_rc=%ERRORLEVEL%"
>>"%LOG%" echo [waiter] installer attempt 1 exit=%_rc%
if "%_rc%"=="0" goto restart_app
ping -n 6 127.0.0.1 >nul
"%SETUP%" /SILENT /SUPPRESSMSGBOXES /NORESTART /DIR="%APPDIR%"
set "_rc=%ERRORLEVEL%"
>>"%LOG%" echo [waiter] installer attempt 2 exit=%_rc%

rem ---- 4) relaunch the app either way (on failure at least the old build works) ----
:restart_app
start "" "%APPEXE%"
>>"%LOG%" echo [waiter] app relaunched
exit /b 0
"""
    return text.replace("\n", "\r\n")


def update_install() -> dict:
    """就地静默升级（R76 重做交接进程；1.0.40 修"交接进程住在安装目录"）。

    旧实现用自带运行时 `<app>\\runtime\\python.exe` 起等待进程，有两个实锤问题：
      · 安装器撞上还在跑的宿主（固定等 3 秒赌退出速度）→ 静默放弃；
      · 更致命的是 1.0.39 用户实测：交接进程自己在安装目录里 ⇒ Inno 的
        RestartManager 把它当成"占着待覆盖文件的应用"，关不掉 → 静默安装中止回滚
        （界面表现："正在关闭应用程序…"卡 30 秒 → "正在撤销修改…"）。
    现在交接进程是系统自带的 `cmd.exe` + 一份写在 `var\\data\\update\\` 里的 .cmd：
    安装目录里不再有任何属于我们的活进程，且会**先等端口释放**再装。
    """
    with _UPDATE_LOCK:
        st = dict(_UPDATE)
    if st.get("state") != "ready" or not st.get("file"):
        return {"ok": False, "error": "安装包还没下载完成"}
    if not getattr(sys, "frozen", False):
        return {"ok": False, "error": "开发副本不支持就地安装，请直接运行 artifacts/installer 里的安装包"}
    app_exe = Path(sys.executable)
    if not app_exe.is_file():
        return {"ok": False, "error": "找不到应用可执行文件"}
    setup = Path(st["file"])
    if not setup.is_file():
        return {"ok": False, "error": f"安装包不在磁盘上：{setup}"}
    updir = DATA_DIR / "update"
    try:
        updir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": f"无法创建 {updir}：{e}"}
    log_path = updir / "install.log"
    cmd_path = updir / "_apply_update.cmd"
    try:
        # 中文头由应用写（UTF-8）；批处理只追加 ASCII，避免代码页问题
        log_path.write_text(
            "开始就地更新（应用内「立即安装」）\n"
            f"  安装包：{setup}\n  安装目录：{APP_DIR}\n  宿主 PID：{os.getpid()}\n"
            "  说明：本进程是系统 cmd.exe，不在安装目录里 —— 这一点很关键：\n"
            "  若交接进程跑在 <安装目录>\\runtime\\python.exe，安装器的 RestartManager\n"
            "  会把它当成“占着待覆盖文件的应用”并因关不掉而中止安装（1.0.39 的 bug）。\n",
            encoding="utf-8")
        cmd_path.write_text(
            _build_update_waiter(APP_DIR, setup, app_exe, log_path, os.getpid()),
            encoding="ascii", errors="replace")
    except Exception as e:
        return {"ok": False, "error": f"无法写出交接脚本：{type(e).__name__}: {e}"}
    no_window = 0x08000000                  # CREATE_NO_WINDOW：绝不闪命令行窗口
    try:
        subprocess.Popen(["cmd.exe", "/c", str(cmd_path)],
                         creationflags=no_window, cwd=str(APP_DIR),
                         stdin=subprocess.DEVNULL, close_fds=True)
    except Exception as e:
        return {"ok": False, "error": f"无法启动交接进程：{type(e).__name__}: {e}"}
    RT.add_log("更新安装器已接管（cmd.exe 交接进程，等待进程与端口释放），应用即将退出…",
               "warn")
    request_quit()
    return {"ok": True}


# ================================================================ 托盘
class TrayController:
    """系统托盘：左键双击显示主窗口，右键菜单「显示 / 退出」。

    复用 vendor/dlna/tray_icon.py（纯 ctypes，零依赖）。托盘消息循环在自己的
    守护线程里跑，事件通过 queue 传回主线程处理——避免跨线程直接操作窗口。
    """

    def __init__(self) -> None:
        self.q: "queue.Queue" = queue.Queue()
        self.icon = None
        self.window = None
        self.started = False
        self._stop = False
        self._quitting = False

    @property
    def quitting(self) -> bool:
        """真正退出中：closing 处理器据此放行，不再拦截为「最小化到托盘」。"""
        return self._quitting

    def begin_quit(self) -> None:
        """标记退出并停止托盘消息泵。"""
        self._stop = True
        self._quitting = True

    def start(self, window, tip: str = "FunScriptCast-Nexus") -> bool:
        self.window = window
        try:
            sys.path.insert(0, str(VRDLNA_DIR))
            from tray_icon import TrayIcon  # noqa: E402
        except Exception as e:
            RT.add_log(f"托盘不可用（{type(e).__name__}），改为最小化到任务栏", "warn")
            return False
        ico = APP_DIR / "tools" / "icon.ico"
        self.icon = TrayIcon(self.q, str(ico) if ico.exists() else None,
                             on_quit=self.quit_app)
        ok = self.icon.start(tip)
        self.started = ok
        if ok:
            threading.Thread(target=self._pump, daemon=True, name="tray-pump").start()
            RT.add_log("托盘图标已就绪", "ok")
        else:
            RT.add_log("托盘图标启动失败，改为最小化到任务栏", "warn")
        return ok

    def _pump(self) -> None:
        """消费托盘事件（守护线程）。"""
        while not self._stop:
            try:
                evt = self.q.get(timeout=0.3)
            except queue.Empty:
                continue
            except Exception:
                break
            try:
                if evt[0] == "show":
                    self.show_window()
                elif evt[0] == "menu":
                    self._popup_menu(int(evt[1]), int(evt[2]))
            except Exception as e:
                log.warning("托盘事件处理失败：%s", e)

    def _popup_menu(self, x: int, y: int) -> None:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        m = tk.Menu(root, tearoff=0)
        m.add_command(label="显示 FunScriptCast-Nexus", command=self.show_window)
        m.add_separator()
        m.add_command(label="退出", command=self.quit_app)
        try:
            m.tk_popup(x, y)
        finally:
            try:
                m.grab_release()
            except Exception:
                pass
            root.destroy()

    def show_window(self) -> None:
        if self.window is None:
            return
        try:
            self.window.restore()
            self.window.show()
        except Exception as e:
            log.warning("恢复窗口失败：%s", e)

    def hide_window(self) -> None:
        if self.window is None:
            return
        try:
            self.window.hide()
            RT.add_log("已最小化到托盘", "info")
        except Exception as e:
            log.warning("隐藏窗口失败：%s", e)

    def quit_app(self) -> None:
        request_quit()

    def stop(self) -> None:
        self._stop = True
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None


TRAY = TrayController()


def request_quit() -> None:
    """统一退出入口（UI 按钮 / 托盘菜单 / 无窗口模式）。

    窗口模式下必须销毁 pywebview 窗口——只 shutdown HTTP 服务的话事件循环
    仍在跑，进程不会退出。销毁动作放到独立线程，避免在窗口事件回调里重入。
    """
    RT.add_log("正在退出…", "warn")
    TRAY.begin_quit()

    def _do() -> None:
        win = TRAY.window
        if win is not None:
            try:
                win.destroy()
                return             # 窗口模式：主线程 run() 的 finally 会做收尾
            except Exception as e:
                log.warning("销毁窗口失败：%s", e)
        # 无窗口模式（或销毁失败）走到这里。os._exit 会**跳过** run() 的 finally，
        # 所以必须自己把设备会话和 DLNA 带走，否则会留下孤儿进程。
        def _device_cleanup() -> None:
            d = _DEV.get("obj")
            if not d:
                return
            try:
                d["arbiter"].stop_all()          # 停四个运动会话
            except Exception:
                pass
            try:
                d["ch"].submit(d["ch"].disconnect(), timeout=5)   # 断 BLE（短超时，别赖着不退）
            except Exception:
                pass
        for _step in (_device_cleanup, TRAY.stop, dlna_stop):
            try:
                _step()
            except Exception:
                pass
        os._exit(0)

    threading.Thread(target=_do, daemon=True, name="quit").start()


# ================================================================ 无边框窗口微调
def tune_frameless_window(window, rounded: bool = True) -> dict:
    """无边框窗口的边角处理：找回原生缩放边框 + 圆角 + 阴影。

    pywebview 的 frameless 会把 FormBorderStyle 设成 None，缩放边框一并丢失。
    这里在窗体句柄就绪后重新加上 WS_THICKFRAME（只给缩放热区，不画标题栏），
    并用 DWM 打开圆角与投影，保持原生观感。
    """
    import ctypes

    out: dict = {}
    try:
        hwnd = int(window.native.Handle.ToInt64())
    except Exception as e:
        return {"ok": False, "error": repr(e)}
    GWL_STYLE = -16
    WS_THICKFRAME = 0x00040000
    WS_MAXIMIZEBOX = 0x00010000
    try:
        st = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_STYLE)
        new = (st | WS_THICKFRAME | WS_MAXIMIZEBOX) & ~0x00C00000  # 清 WS_CAPTION
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, new)
        # 改样式位后需要重设一次尺寸，让非客户区重新计算
        SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SWP_FRAMECHANGED = 0x0002, 0x0001, 0x0004, 0x0020
        ctypes.windll.user32.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED
        )
        out["style"] = hex(new)
        out["thickframe"] = bool(new & WS_THICKFRAME)
    except Exception as e:
        out["style_error"] = repr(e)
    if rounded:
        try:
            from webview.platforms.winforms import DwmSetWindowAttribute

            # 33 = DWMWA_WINDOW_CORNER_PREFERENCE, 2 = DWMWCP_ROUND
            DwmSetWindowAttribute(hwnd, 33, 2)
            out["rounded"] = True
        except Exception as e:
            out["rounded_error"] = repr(e)
    try:
        # 34 = DWMWA_BORDER_COLOR，0xFFFFFFFE = DWMWA_COLOR_NONE：去掉 Windows 11
        # 给顶层窗口画的系统描边（跟随主题/强调色，实测显示为蓝边）。Win10 不支持
        # 该属性会失败，静默忽略即可。
        bc = ctypes.c_uint(0xFFFFFFFE)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 34, ctypes.byref(bc), ctypes.sizeof(bc))
        out["border_none"] = True
    except Exception as e:
        out["border_error"] = repr(e)
    out["ok"] = bool(out.get("thickframe"))
    return out


# ================================================================ 前端 JS 桥
class NexusApi:
    """暴露给前端 JS 的窗口控制（无边框窗口需要自绘标题栏按钮）。

    注意：窗口引用必须放在**下划线开头**的属性里。pywebview 的 get_functions()
    会递归展开 js_api 对象的所有公开属性，直接挂 `self.window = window` 会导致
    `window.native.AccessibilityObject.…` 无限递归（RecursionError）。
    """

    def __init__(self) -> None:
        self._win = None

    def bind(self, window) -> None:
        self._win = window

    def win_minimize(self) -> dict:
        try:
            self._win.minimize()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def win_maximize(self) -> dict:
        """最大化/还原切换（标题栏按钮）。

        ⚠ 历史 bug：原实现用 ctypes.wintypes.WINDOWPLACEMENT —— 该结构体在
        ctypes.wintypes 里**并不存在**（那里只有基础类型），调用必然抛
        AttributeError，于是按钮点了完全没反应（前端还把返回值吞了）。
        这里自己定义 POINT/RECT/WINDOWPLACEMENT；句柄也不再靠窗口标题，
        改成枚举本进程的可见顶层窗（标题可能随页面变化）。
        """
        try:
            import ctypes
            import os
            from ctypes import wintypes

            class POINT(ctypes.Structure):
                _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

            class RECT(ctypes.Structure):
                _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                            ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

            class WINDOWPLACEMENT(ctypes.Structure):
                _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT),
                            ("showCmd", wintypes.UINT), ("ptMinPosition", POINT),
                            ("ptMaxPosition", POINT), ("rcNormalPosition", RECT)]

            user32 = ctypes.windll.user32
            hwnd = 0
            my_pid = os.getpid()
            found: list[int] = []
            proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def _cb(h, _l):  # noqa: ANN001
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
                if pid.value == my_pid and user32.IsWindowVisible(h) and user32.GetWindowTextLengthW(h):
                    found.append(h)
                return True

            user32.EnumWindows(proc(_cb), 0)
            if found:
                hwnd = found[0]
            if not hwnd:
                hwnd = user32.FindWindowW(None, "FunScriptCast-Nexus")
            if not hwnd:
                return {"ok": False, "error": "window not found"}

            placement = WINDOWPLACEMENT()
            placement.length = ctypes.sizeof(WINDOWPLACEMENT)
            if not user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
                return {"ok": False, "error": "GetWindowPlacement failed"}
            # showCmd: 1=SW_NORMAL 2=SW_SHOWMINIMIZED 3=SW_SHOWMAXIMIZED
            maximized = placement.showCmd == 3
            user32.ShowWindow(hwnd, 1 if maximized else 3)   # SW_RESTORE / SW_MAXIMIZE
            return {"ok": True, "maximized": not maximized}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def win_hide(self) -> dict:
        """隐藏到托盘。"""
        try:
            self._win.hide()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def win_close(self) -> dict:
        """自绘标题栏的关闭按钮。

        无边框窗口下不能让 FormClosing 拦截来「关闭到托盘」——pywebview 在
        窗体关闭流程里会走 Application.Exit()，即使 args.Cancel 也会结束事件
        循环。所以这里按设置显式二选一：隐藏到托盘，或直接销毁退出。
        """
        try:
            if bool(load_settings().get("close_to_tray", True)):
                self._win.hide()
            else:
                self._win.destroy()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def pick_folder(self, current: str = "", multiple: bool = False) -> dict:
        """系统「选择文件夹」对话框；取消返回 ok=False。

        ⚠ **文件夹选择不支持多选**：pywebview 的 winforms 后端是用
        ``OpenFileDialog`` + ``FOS_PICKFOLDERS`` 实现文件夹选择的（见
        webview.platforms.winforms.OpenFolderDialog）。Vista 原生对话框在
        "只选文件夹"模式下**没有多选语义**——``Multiselect=True`` 时
        ``FileNames`` 往往返回空元组，前端拿到 ``paths: []`` 就会认为
        "用户没选"，表现为"点了添加目录完全没反应"（用户实际踩到）。

        所以这里强制单选：多选参数只为兼容旧调用保留，实际不生效。
        调用方要添加多个目录，就多点几次。
        """
        try:
            import webview

            # 新版 pywebview 弃用了 webview.FOLDER_DIALOG（Proxy 对象），
            # 用 FileDialog.FOLDER 枚举；旧版没有 FileDialog 时回退。
            try:
                dialog_type = webview.FileDialog.FOLDER
            except AttributeError:
                dialog_type = webview.FOLDER_DIALOG

            res = self._win.create_file_dialog(
                dialog_type,
                directory=current or "",
                allow_multiple=False,       # 见 docstring：文件夹多选在 winforms 上不工作
            )
            if not res:
                return {"ok": False, "cancelled": True}
            paths = [str(p) for p in res if str(p).strip()]
            if not paths:
                # 对话框返回了空序列（多选模式的典型症状）：明确告诉用户，
                # 而不是让前端静默什么都不做。
                return {"ok": False, "error": "没有选中任何文件夹，请重新选择"}
            return {"ok": True, "path": paths[0], "paths": paths}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def pick_file(self, mode: str = "open", filename: str = "", file_types: tuple = ()) -> dict:
        """系统文件对话框：mode=open 选文件，mode=save 选保存位置。"""
        try:
            import webview

            if mode == "save":
                res = self._win.create_file_dialog(
                    webview.SAVE_DIALOG,
                    save_filename=filename or "",
                    file_types=file_types or (),
                )
            else:
                res = self._win.create_file_dialog(
                    webview.OPEN_DIALOG,
                    allow_multiple=False,
                    file_types=file_types or (),
                )
            if not res:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": res[0] if isinstance(res, (list, tuple)) else res}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


JSAPI = NexusApi()


# ================================================================ 启动
def _create_app_mutex() -> None:
    """命名互斥量：给 Inno 安装器的 [Setup] AppMutex 用。

    托盘常驻进程在"运行中升级"时，没有这个标记用户只会看到"文件被占用"的
    裸错误；有了它安装器能识别程序在跑并提示先关闭。句柄有意不关闭——
    进程存活期间互斥量必须存在，进程退出由 OS 回收。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "FunScriptCastNexusMutex")
    except Exception:
        pass


def _setup_file_logging() -> None:
    """把宿主日志同时落到 `<安装目录>\\var\\logs\\host.log`。

    打包版是 GUI 子系统程序（`build/nexus.spec`: `console=False`）——没有控制台，
    而 `logging` 此前只装了 stderr handler ⇒ `log.warning/error` **全部被丢弃**。
    这正是"设置文件解析失败""taskkill 失败"这类问题长期无声的直接原因：
    它们只写 log，用户看不见，事后也无从排查。
    """
    try:
        d = LOGS_DIR
        d.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(d / "host.log", maxBytes=2 * 1024 * 1024,
                                 backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s"))
        logging.getLogger().addHandler(fh)
    except Exception as e:
        log.warning("宿主文件日志不可用（忽略）：%s", e)


# ---------------------------------------------------------------- 媒体库与桌面播放器（M1）
LIB = None



# ---------------- 设备通道（M2） ----------------
_DEV: dict = {"obj": None, "lock": threading.Lock()}


def _bleak_ok() -> bool:
    try:
        import bleak  # noqa: F401
        return True
    except Exception:
        return False


def _remember_preset_speed(v: int) -> None:
    """预设速度落盘（手机端 persistDebounced("presetSpeed") 同义）。"""
    try:
        dev = dict(load_settings().get("device") or {})
        if int(dev.get("preset_speed") or 0) != int(v):
            dev["preset_speed"] = int(v)
            save_settings({"device": dev})
    except Exception as e:
        log.warning("预设速度落盘失败：%s", e)


def _apply_device_settings() -> None:
    """settings → 设备层（行程范围/限速取视频联动页那张卡，快捷动作/预设取 device 段）。"""
    d = _DEV.get("obj")
    if not d:
        return
    s = load_settings()
    vl = s.get("video_link") or {}
    dev = s.get("device") or {}
    try:
        d["ch"].apply_motion(range_lo=vl.get("range_min", 0), range_hi=vl.get("range_max", 100),
                             max_speed=vl.get("max_speed", 500))
        # 行程/限速没变就不重复下发 0x42（I3）：拖任意联动滑轨都会走到这里，每次一个
        # submit(timeout=10) 的 BLE 往返既卡 HTTP 线程又与运动帧交错
        _sig = (round(float(vl.get("range_min", 0)), 3), round(float(vl.get("range_max", 100)), 3),
                int(vl.get("max_speed", 500) or 0))
        if _sig != getattr(d["ch"], "_last_motion_sig", None):
            d["ch"]._last_motion_sig = _sig
            d["ch"].submit(d["ch"].apply_limits(), timeout=10)
        # 视频联动页那两张卡（待机缓动 / 一键爆发）才是这两个动作的主设置 ——
        # 以前它们只写进 video_link，设备层读的是 device.*，等于**完全没接上**。
        vl_cards = {
            "slow": {"min_percent": vl.get("idle_min"), "max_percent": vl.get("idle_max"),
                     "max_speed": vl.get("idle_speed"), "link_percent": vl.get("idle_link")},
            "orgasm": {"min_percent": vl.get("burst_min"), "max_percent": vl.get("burst_max"),
                       "max_speed": vl.get("burst_speed"), "link_percent": vl.get("burst_link"),
                       "link_speed": vl.get("burst_speed_link")},
        }
        d["quick"].apply({k: v for k, v in vl_cards["orgasm"].items() if v is not None},
                         {k: v for k, v in vl_cards["slow"].items() if v is not None})
        # 设置页只管"空闲判定秒数"，单独补上，不被卡片覆盖；
        # 有效上限夹紧 1-60（手机端 QuickMoves.kt:368 coerceIn(1,60)——UI 能填 600，实际生效 60）
        if dev.get("slow", {}).get("idle_detect_seconds") is not None:
            d["quick"].slow.idle_detect_seconds = max(1, min(60, int(dev["slow"]["idle_detect_seconds"])))
        # 设备侧偏好：重连后由 channel.connect 自动补发
        d["ch"].oc_mode = bool(dev.get("oc_mode"))
        d["ch"].reversed = bool(dev.get("reversed"))
        if dev.get("a10_mode") is not None:
            # 权威表 ServeU=0 / VorzePiston=1（DeviceProtocols.kt / protocols.py）——
            # 旧版写成 ("vorze","serveu") 是反的：开伪装下发的是 ServeU 协议
            try:
                # 打包版 vendor 不是顶层包（sys.path 里是 vendor 目录本身，device 才是包）。
                # 旧写法 __import__("vendor.device.protocols") 抛 ModuleNotFoundError，
                # 被外层 except 吞掉 → 从这里往后的**全部设置**（伪装档案/mode_override/
                # 跳过无动作/预设速度）静默不应用——D 盘日志整片"应用设备设置失败"的根因。
                from device.protocols import TOYS as _TOYS   # noqa: PLC0415
                _tp = ("serveu", "vorze")[int(dev["a10_mode"])] if int(dev["a10_mode"]) in (0, 1) else None
                d["ch"]._forced_toy = next((t for t in _TOYS if t.id == _tp), None) if _tp else None
            except Exception as e:
                log.warning("伪装设备档案应用失败（不影响其余设置）：%s", e)
        if dev.get("skip_idle") is not None:
            d["sync"].skip_idle = bool(dev["skip_idle"])
        if dev.get("idle_threshold") is not None:
            d["sync"].idle_threshold = float(dev["idle_threshold"])
        if dev.get("a10_mode") is not None:
            d["ch"].mode_override = int(dev["a10_mode"])
        if dev.get("preset_speed"):
            d["preset"].set_speed(int(dev["preset_speed"]))
    except Exception as e:
        log.warning("应用设备设置失败：%s", e)


def _get_device() -> dict:
    """懒加载设备通道（bleak 缺失时也返回对象，只是 connect/scan 会报错）。"""
    with _DEV["lock"]:
        if _DEV["obj"] is None:
            import sys as _sys
            _sys.path.insert(0, str(APP_DIR / "vendor"))
            from device import get_channel                      # noqa: PLC0415
            from device.quick_moves import QuickMoves           # noqa: PLC0415
            from device.preset_player import PresetPlayer       # noqa: PLC0415
            from device.sync_engine import SyncEngine           # noqa: PLC0415
            ch = get_channel()
            _DEV["obj"] = {
                "ch": ch,
                "quick": QuickMoves(ch, ch._loop),
                "preset": PresetPlayer(ch, ch._loop, APP_DIR / "ui-legacy" / "presets.json"),
                "sync": SyncEngine(ch, ch._loop),
            }
            from device.arbiter import DeviceArbiter             # noqa: PLC0415
            _DEV["obj"]["arbiter"] = DeviceArbiter(
                ch, _DEV["obj"]["quick"], _DEV["obj"]["preset"], _DEV["obj"]["sync"])
            _apply_device_settings()
        return _DEV["obj"]


# 外挂 mpv 播放器（MpvPlayer / /api/player/* / mpv-sync-ticker）已整套删除：
# 播放早已全部走内置 WebView <video>（/api/library/stream + 前端 reportProgress）。
# libmpv 本身保留——媒体库的时长/缩略图探测仍走它（vendor/player/library.py）。


_LIB_LOCK = threading.Lock()


def _get_library():
    """媒体库懒加载。加锁（R125 修复）：并发首调会构造两个
    Library 互相覆盖——扫描状态分裂 + library_index.json 跨实例并发写。"""
    global LIB
    if LIB is None:
        with _LIB_LOCK:
            if LIB is None:
                sys.path.insert(0, str(APP_DIR / "vendor" / "player"))
                from library import Library   # noqa: PLC0415

                LIB = Library(DATA_DIR / "library_index.json",
                              DATA_DIR / "library_thumbs")
    return LIB


def _library_scan_bg() -> None:
    try:
        roots = [r for r in (load_settings().get("library_roots") or []) if r]
        if roots:
            r = _get_library().rescan(roots)
            RT.add_log(f"媒体库扫描完成：{r.get('files', 0)} 个视频 / {r.get('cards', 0)} 张卡片"
                       f"（{r.get('sec', 0)}s）", "ok")
    except Exception as e:
        RT.add_log(f"媒体库扫描失败：{e}", "err")


def run(open_window: bool = True) -> None:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s", datefmt="%H:%M:%S")
    _setup_file_logging()
    _create_app_mutex()
    # 启动后台查一次新版本（R73）：不阻塞启动，结果经 /api/state 轮询推给 UI 弹窗
    def _startup_update_check() -> None:
        time.sleep(4)          # 让启动流程先走完，别让网络检查抢在窗口前面
        try:
            update_check()
        except Exception as e:
            log.warning("启动检查更新失败（忽略）：%s", e)
    threading.Thread(target=_startup_update_check, daemon=True).start()
    _migrate_settings_location()  # 设置先搬进安装目录 var\data\，再谈读它
    _migrate_settings()          # 先把历史设置里带引号的路径修掉，再读
    s = load_settings()
    # 用户数据目录（旧 data/logs/run/backup → var\ 的迁移在 user_paths 首次访问时自动完成）
    log.info("用户数据目录：%s", DATA_DIR)
    log.info("日志目录：%s", LOGS_DIR)

    # 单实例：已经在跑就唤起它的窗口并退出，不再起第二个进程。
    #
    # 为什么需要：托盘图标有可能被 Windows 收进溢出面板（用户反馈"最小化后托盘没有、
    # 不知道去哪重新打开"），此时双击启动是唯一直觉入口。若这里不做处理，
    # 第二次启动只会静默失败在端口占用上，用户更无路可走。
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.6)
        running = probe.connect_ex(("127.0.0.1", UI_API_PORT)) == 0
        probe.close()
    except Exception:
        running = False
    if running:
        log.info("检测到已有实例在运行（端口 %d），改为唤起它的窗口", UI_API_PORT)
        try:
            # **必须绕过系统代理**：urllib 默认继承 http_proxy/系统代理设置，
            # 本机请求被送去代理就会失败 —— 那样这里会误判成"没有实例在跑"，
            # 于是继续启动并撞上端口占用而报错（"打开软件打开不了还报错"）。
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(
                f"http://127.0.0.1:{UI_API_PORT}/api/win/show",
                data=b"{}",
                timeout=3,
            ).read()
            log.info("已请求已有实例显示窗口，本进程退出")
            return
        except Exception as e:
            # 走到这里说明"端口有监听但唤不起窗口"，属于异常状态：
            # 与其继续启动（必然在端口占用上失败、还留下更难懂的报错），
            # 不如明确告知用户。
            log.error("已有实例在运行但无法唤起其窗口：%s", e)
            log.error("请先在任务管理器结束旧的 FunScriptCast-Nexus 进程，再重新启动。")
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    None,
                    "检测到 FunScriptCast-Nexus 已在运行，但无法把它的窗口叫出来。\n\n"
                    "请在任务管理器里结束所有 FunScriptCast-Nexus / python 进程后再启动。",
                    "FunScriptCast-Nexus",
                    0x30,  # MB_ICONWARNING
                )
            except Exception:
                pass
            return

    RT.add_log(f"FunScriptCast-Nexus 启动（{lan_ip()}）", "ok")
    # 新底座（app/）：把只读数据源注入给 /api/v2 路由（P1）
    try:
        from app.api import services as _app_services
        _app_services.bind(
            state=state_payload,
            logs=lambda: list(RT.logs[-300:]),
            library_state=library_state_payload,
        )
    except ImportError:
        pass

    httpd = ExclusiveHTTPServer(("127.0.0.1", UI_API_PORT), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name="ui-api").start()
    log.info("UI/API: http://127.0.0.1:%d", UI_API_PORT)

    # 按设置自动启动
    if s.get("dlna_auto_start") and s.get("dlna_roots"):
        dlna_start()
    # 媒体库后台首扫（有配置根目录才扫）
    if [r for r in (s.get("library_roots") or []) if r]:
        threading.Thread(target=_library_scan_bg, daemon=True, name="library-scan").start()

    if not open_window:
        # 无窗口模式（调试/被外部托管）：保持进程存活
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        return

    import webview  # 延迟导入，便于无窗口调试

    window = webview.create_window(
        "FunScriptCast-Nexus",
        f"http://127.0.0.1:{UI_API_PORT}/",
        width=1240,
        height=820,
        min_size=(960, 640),
        background_color="#07090f",
        text_select=False,
        frameless=True,          # 自绘标题栏（HTML），配合 .pywebview-drag-region 拖动
        easy_drag=False,
        js_api=JSAPI,
        hidden=bool(s.get("start_minimized", False)),
    )
    JSAPI.bind(window)

    # 关闭按钮 → 最小化到托盘（可在设置里关掉）
    def on_closing():
        if TRAY.quitting:
            return True            # 托盘「退出」放行
        # 必须现读设置：闭包捕获的启动时值是旧的——用户在设置页切换"关闭到托盘"
        # 之后，Alt+F4 走的仍是老行为（自绘关闭按钮 win_close 是现读的，两者曾不一致）
        if bool(load_settings().get("close_to_tray", True)) and TRAY.started:
            TRAY.hide_window()
            return False           # 拦截关闭
        return True

    try:
        window.events.closing += on_closing
    except Exception as e:
        log.warning("注册关闭事件失败：%s", e)

    def on_loaded():
        # 托盘已在 webview.start() 之前于**主线程**创建（见下方注释）。
        # 这里只做窗口相关的收尾。
        # 无边框窗口补回原生缩放边框 + 圆角
        try:
            r = tune_frameless_window(window)
            if not r.get("ok"):
                log.warning("无边框窗口微调失败：%s", r)
        except Exception as e:
            log.warning("无边框窗口微调异常：%s", e)
        if s.get("start_minimized"):
            try:
                window.hide()
            except Exception:
                pass

    try:
        window.events.loaded += on_loaded
    except Exception as e:
        log.warning("注册加载事件失败：%s", e)

    # 托盘必须在**主线程**创建（这里），不能放在 on_loaded 里 —— 实测根因：
    # on_loaded 由 pywebview 在它的 GUI 线程上回调，托盘宿主窗口就建在了那个线程上，
    # 而 TrayIcon 的消息循环又跑在第三个线程里，三者不一致 → Shell_NotifyIcon 注册
    # 返回成功、但图标始终不显示（日志可比对：独立脚本里建窗口的线程 == 主线程，图标正常）。
    # 旧项目 VR-DLNA 能用，也是因为它在 tkinter mainloop() 之前就把托盘建好了。
    if TRAY.start(window):
        log.info("托盘已就绪")
    else:
        log.warning("托盘启动失败，关闭窗口时将降级为最小化到任务栏")

    # storage_path：**必须显式给**，不能让 pywebview 用它的默认值。WebView2 的用户数据
    # 目录（profile：缓存/Cookie/LocalStorage）由它决定，默认推导出来是在系统盘的
    # `%LOCALAPPDATA%\pywebview`（见 pywebview winforms 的
    # `cache_dir = storage_path or os.path.join(data_folder, 'pywebview')`）——装到 D 盘
    # 也照样往 C 盘写，而且落点随库版本变。指到安装目录下就与其它数据同一处寿命。
    try:
        webview.start(debug=False, storage_path=str(DATA_DIR / "webview"))
    except Exception as e:
        log.error("webview.start 失败：%s", e)
        raise
    finally:
        # 窗口模式的统一收尾：先停运动会话再断 BLE，与 request_quit 无窗口路径同款
        _d = _DEV.get("obj")
        if _d:
            try:
                _d["arbiter"].stop_all()
            except Exception:
                pass
            try:
                _d["ch"].submit(_d["ch"].disconnect(), timeout=5)
            except Exception:
                pass
        TRAY.stop()
        dlna_stop()


if __name__ == "__main__":
    run(open_window="--no-window" not in sys.argv)

# -*- coding: utf-8 -*-
"""管线单元冒烟测试（不依赖 GPU / 后端进程，秒级完成）。

  .venv/Scripts/python.exe tests/test_pipeline_unit.py

三模块（AI 字幕 / adb 设备同步 / 视频 AI 识别）剥离后保留的回归项：
  1. F02 设置缓存的 key/data 必须成对（不得错配命中）。
  2. F25 DLNA 单根模式的 key 往返（不误剥同名前缀）。
  3. F26 .strm 代理短读必须关闭连接（不让客户端死等）。
  4. F27 .strm 代理的 SSRF 对端核对（DNS 重绑定 / IPv6）。
  5. 就地更新交接脚本（cmd.exe 载体 / 纯 ASCII / CRLF / 端口等待）。
"""
import os
import sys
import tempfile
from pathlib import Path

# 整个套件把用户数据目录指到临时目录 —— 必须在 import 任何服务模块**之前**设。
# 不设的话，凡是被测代码走到 user_paths 的路径都会落到真实安装目录 data\ 下：
# 测试里改 dlna_port 等设置会直接改坏用户设置。单个测试内部可以再改，但默认值必须隔离。
_USER_TMP = tempfile.mkdtemp(prefix="nexus-unittest-user-")
os.environ["NEXUS_USER_DIR"] = _USER_TMP
# 跑完自己收尾（R92 顺手清理）：mkdtemp 只管建不管删，本机就这么攒下了 160+ 个
# `nexus-unittest-user-*` 空壳目录（每个都小，但都在系统盘的 %TEMP% 里）。
# 不放在 finally 里是因为入口是模块级的 `sys.exit(1)`，atexit 两种路径都会走到。
import atexit  # noqa: E402
import shutil  # noqa: E402


@atexit.register
def _cleanup_user_tmp():
    shutil.rmtree(_USER_TMP, ignore_errors=True)

FAILED = []


def check(name, fn):
    try:
        fn()
        print(f"  OK   {name}")
    except Exception as e:
        FAILED.append(name)
        print(f"  FAIL {name}: {type(e).__name__}: {e}")


# 1 ------------- F02：设置缓存的 key/data 必须成对（不得错配命中）
def t_settings_cache_pair():
    """评审 F02：`_SETTINGS_CACHE` 的 key（文件 stat）与 data（内容）必须**成对**读写。

    错配（key=新 stat、data=旧内容）一旦形成，此后每次轮询都**命中**它 ⇒ UI 永远显示旧
    设置；而 save_settings 又以 load_settings() 的结果作整文件写盘基底 ⇒ 并发保存被静默回滚。
    旧实现是锁外两条独立语句 + 锁外命中判定。

    做法：把 switchinterval 调到极小放大线程切换，一边反复改文件、一边多线程读，并有一个
    检查线程专门找"key 与文件当前 stat 相符、但 data 与文件内容不符"的状态。
    修复后该状态**由构造保证不可能出现**，所以这条断言不会偶发失败。
    """
    import json as _json
    import threading
    import time as _time

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import host_server as H

    f = H.SETTINGS_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    violations = []

    def _write(v):
        # 走**生产路径**（save_settings）：直接写文件不是生产行为，而且会让缓存键
        # (mtime_ns, size) 因为"同长度 + 同刻度"碰撞，测出的是缓存键的固有粒度而非竞态。
        H.save_settings({"dlna_port": v})

    _write(1000)
    H.load_settings()

    def _checker():
        while not stop.is_set():
            with H._SETTINGS_LOCK:
                k, d = H._SETTINGS_CACHE["key"], H._SETTINGS_CACHE["data"]
            if k is None or d is None:
                continue
            try:
                st = f.stat()
                if k != (st.st_mtime_ns, st.st_size):
                    continue                      # key 与文件不符 = 正常的过期缓存
                real = _json.loads(f.read_text(encoding="utf-8")).get("dlna_port")
            except OSError:
                continue
            if d.get("dlna_port") != real:
                violations.append((k, d.get("dlna_port"), real))

    def _reader():
        while not stop.is_set():
            H.load_settings()

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)          # 放大线程交错概率
    threads = [threading.Thread(target=_checker, daemon=True)] + \
              [threading.Thread(target=_reader, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for i in range(200):
            _write(2000 + i)
            H.load_settings()
            _time.sleep(0.001)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=2)
        sys.setswitchinterval(old_interval)

    assert not violations, \
        f"出现 key/data 错配缓存（命中却返回旧内容，UI 会永远显示旧设置）：{violations[:3]}"
    # 收尾一致性：文件与读回值必须一致
    _write(4242)
    assert H.load_settings().get("dlna_port") == 4242, "文件变了以后必须能读到新值"


# 2 ------------- F25：DLNA 单根模式的 key 往返
def t_dlna_single_root_key_roundtrip():
    """评审 F25：单根模式下 `path_to_key` 返回**不含 label** 的纯相对路径，而
    `key_to_path` 却**无条件**剥离与 label 同名的前缀 ⇒ 往返不一致，两种真实故障：

      · 根 basename 与子目录同名 → 解析到根下**另一个同名文件**（不是 404，是**播错内容**）；
      · 盘符根（label 兜底 "Videos"）→ `D:\\Videos\\movie.mp4` 解析成 `D:\\movie.mp4`，
        该子树点播/脚本索引全 404（浏览列表正常，所以很难查）。

    修法：先按"不含 label"解释，只有该路径**不存在**时才回退到剥离（保住旧 URL 兼容）。
    """
    import tempfile

    dlna_dir = Path(__file__).resolve().parents[1] / "vendor" / "dlna"
    if str(dlna_dir) not in sys.path:
        sys.path.insert(0, str(dlna_dir))
    import vr_dlna as dl

    tmp = Path(tempfile.mkdtemp(prefix="nexus-dlna-"))

    def _same(a, b):
        return a is not None and os.path.normcase(str(a)) == os.path.normcase(str(b))

    # ---- 场景 A：根 basename 与子目录同名，两个文件都存在（旧代码会播错） ----
    root_dir = tmp / "Videos"
    (root_dir / "Videos").mkdir(parents=True)
    inner = root_dir / "Videos" / "clip.mp4"      # 真正该播的那个
    outer = root_dir / "clip.mp4"                 # 同名的另一个（旧代码会解析到这里）
    inner.write_bytes(b"inner")
    outer.write_bytes(b"outer")
    lib = dl.MediaLibrary([dl.MediaRoot(path=str(root_dir), label="Videos")])

    key = lib.path_to_key(inner)
    assert key == "Videos/clip.mp4", f"path_to_key 单根应当返回纯相对路径：{key}"
    got = lib.key_to_path(key)
    assert _same(got, inner), f"往返解析错了：{got}（期望 {inner}）——旧代码会解析到 {outer}"
    assert not _same(got, outer), "解析到了根下同名的另一个文件（播错内容）"

    # ---- 场景 B：陈旧多根风格 key 仍要能用（兼容性不能被修坏） ----
    legacy_target = root_dir / "only-here.mp4"
    legacy_target.write_bytes(b"legacy")
    got_b = lib.key_to_path("Videos/only-here.mp4")
    assert _same(got_b, legacy_target), \
        f"旧风格 key（label/rel，而 label 下没有该文件）应当回退剥离后解析：{got_b}"

    # ---- 场景 C：盘符根 + label 兜底（真实目录名不是 label） ----
    drive_like = tmp / "drive"
    (drive_like / "Videos").mkdir(parents=True)
    movie = drive_like / "Videos" / "movie.mp4"
    movie.write_bytes(b"m")
    lib2 = dl.MediaLibrary([dl.MediaRoot(path=str(drive_like), label="Videos")])
    key2 = lib2.path_to_key(movie)
    assert key2 == "Videos/movie.mp4", key2
    got_c = lib2.key_to_path(key2)
    assert _same(got_c, movie), f"盘符根场景 404（旧代码解析成 {drive_like / 'movie.mp4'}）：{got_c}"

    # ---- 场景 D：两边都不存在 → 回不含 label 的那个（与 path_to_key 同口径，交给调用方 404） ----
    got_d = lib.key_to_path("Videos/nope.mp4")
    assert got_d is not None and _same(got_d, root_dir / "Videos" / "nope.mp4"), got_d

    # ---- 场景 E：穿越防护不能被破坏 ----
    assert lib.key_to_path("../../evil.mp4") is None, "路径穿越必须仍然被拒"
    assert lib.key_to_path("Videos/../../evil.mp4") is None, "带子目录的穿越也必须被拒"


# 3 ------------- F26：.strm 代理短读必须关闭连接
def t_dlna_strm_proxy_truncation():
    """评审 F26：.strm 代理把上游的 Content-Length **原样转发**出去，而上游提前 EOF 时
    转发循环只是 `break` —— keep-alive 下客户端按声明长度继续等剩余字节，**永久挂死**
    （DeoVR 等播放器点云盘源传输中断时就是这个表现）。

    同文件对**本地文件**路径早有同样处理（"发送字节少于 Content-Length，必须关闭连接让
    客户端感知截断"），代理路径一直漏了。
    """
    import http.server
    import io
    import tempfile
    import threading

    dlna_dir = Path(__file__).resolve().parents[1] / "vendor" / "dlna"
    if str(dlna_dir) not in sys.path:
        sys.path.insert(0, str(dlna_dir))
    import vr_dlna as dl

    class Up(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "1000")   # 声明 1000
            self.end_headers()
            self.wfile.write(b"A" * 100)                 # 只发 100 就断
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    tmp = Path(tempfile.mkdtemp(prefix="nexus-strm-"))
    strm = tmp / "m.strm"
    strm.write_text(f"http://127.0.0.1:{port}/v.mp4\n", encoding="utf-8")

    class Stub:
        def __init__(self):
            self.close_connection = False
            self.out = io.BytesIO()
            self.wfile = self.out
            self.errored = None

        def send_response(self, *a, **k):
            pass

        def send_header(self, *a, **k):
            pass

        def end_headers(self):
            pass

        def _send_error_text(self, code, msg, want_body=True):
            self.errored = (code, msg)

    orig_public = dl._is_public_http_target
    # F27 才有 _peer_is_public：老代码里没有这个函数，用 getattr 兼容，
    # 否则这条测试会在旧代码上以 AttributeError 结束、掩盖它真正要证明的短读行为。
    orig_peer = getattr(dl, "_peer_is_public", None)
    # 测试目标是本机：既要绕过事前解析的 SSRF 校验，也要绕过**对端核对**（F27 新加）。
    # 这两条在生产里对真实公网目标才会放行；这里测的是"短读是否关连接"这个独立行为。
    dl._is_public_http_target = lambda h: True
    if orig_peer is not None:
        dl._peer_is_public = lambda conn: True
    try:
        st = Stub()
        dl.DlnaHandler._proxy_strm(st, strm, None, True)
    finally:
        dl._is_public_http_target = orig_public
        if orig_peer is not None:
            dl._peer_is_public = orig_peer
        srv.shutdown()

    assert st.errored is None, f"不该报错：{st.errored}"
    assert st.out.getvalue() == b"A" * 100, "转发的内容应当就是上游给的那 100 字节"
    assert st.close_connection is True, (
        "上游声明 1000 字节却只给了 100 —— 必须关闭连接；"
        "否则 keep-alive 客户端会按声明长度死等（F26）")


# 4 ------------- F27：.strm 代理的 SSRF 对端核对（DNS 重绑定）
def t_dlna_strm_peer_check():
    """评审 F27：`_is_public_http_target()` 与 `http.client` **各解析一次** DNS，
    攻击者控制权威 DNS 时可让第一次返回公网 IP、第二次返回 127.0.0.1/192.168.x
    （DNS 重绑定 TOCTOU），把 PC 上的 DLNA 服务当跳板访问内网与回环（8790 宿主 API、
    8081/8082 等）；而且原来只查 `AF_INET`，IPv6 的 ULA/回环完全不受检。

    修法：①解析改 `AF_UNSPEC`（IPv6 一起查）；②连接建立后核对**真实对端地址**
    （`conn.sock.getpeername()`）——查真实对端才关得掉 TOCTOU 窗口。
    """
    dlna_dir = Path(__file__).resolve().parents[1] / "vendor" / "dlna"
    if str(dlna_dir) not in sys.path:
        sys.path.insert(0, str(dlna_dir))
    import vr_dlna as dl

    # ① **先做策略断言**（不依赖新函数，所以对修复前的代码也能给出行为级失败）：
    #    解析必须是 AF_UNSPEC（原来只查 AF_INET ⇒ IPv6 ULA/回环不受检），
    #    且代理路径必须在建连后核对真实对端（主路径 + HEAD 回退路径，两处都要）。
    import inspect
    src_resolve = inspect.getsource(dl._is_public_http_target)
    assert "AF_UNSPEC" in src_resolve, \
        "解析仍是 AF_INET —— IPv6 的 ULA/回环不受检（F27 的另一半没修）"
    src_mod = (dlna_dir / "vr_dlna.py").read_text(encoding="utf-8")
    assert src_mod.count("_peer_is_public(conn)") >= 2, \
        "主路径与 HEAD 回退路径都要核对真实对端（回退会新建一条连接）"

    # ② IPv4/IPv6 的公网判定（IPv6 那条正是原来漏掉的）
    assert dl._is_public_ip("8.8.8.8") is True
    assert dl._is_public_ip("127.0.0.1") is False
    assert dl._is_public_ip("192.168.2.9") is False
    assert dl._is_public_ip("169.254.1.1") is False
    assert dl._is_public_ip("::1") is False, "IPv6 回环必须被拒（原来完全不受检）"
    assert dl._is_public_ip("fd00::1") is False, "IPv6 ULA 必须被拒"
    assert dl._is_public_ip("fe80::1%eth0") is False, "带 scope 的 IPv6 链路本地必须被拒"
    assert dl._is_public_ip("2001:4860:4860::8888") is True, "公网 IPv6 不该被误拒"
    assert dl._is_public_ip("not-an-ip") is False

    # ② 真实对端核对：假连接对象模拟"DNS 重绑定后连到了回环"
    class _Sock:
        def __init__(self, peer):
            self._peer = peer

        def getpeername(self):
            return (self._peer, 12345)

    class _Conn:
        def __init__(self, peer=None):
            self.sock = _Sock(peer) if peer else None

    assert dl._peer_is_public(_Conn("93.184.216.34")) is True, "公网对端应放行"
    assert dl._peer_is_public(_Conn("127.0.0.1")) is False, \
        "连到回环必须拒绝——这正是 DNS 重绑定后的形态"
    assert dl._peer_is_public(_Conn("192.168.2.1")) is False
    assert dl._peer_is_public(_Conn("::1")) is False
    assert dl._peer_is_public(_Conn(None)) is False, "拿不到对端时必须 fail-closed"


# 5 ------------- 就地更新的交接脚本（1.0.39 用户实测：应用内安装卡住回滚）
def t_update_waiter_script():
    """用户实测 1.0.39：应用内「立即安装」卡在"正在关闭应用程序…"→"正在撤销修改…"，
    手动双击同一个安装包却正常。Inno 日志给出根因：

        RestartManager found an application using one of our files: Python
        Shutting down applications using our files.
        Some applications could not be shut down.      ← 30 秒后
        User canceled the installation process. Rolling back changes.

    那个 "Python" 就是老实现的交接进程 —— 它自己跑在 `<app>\\runtime\\python.exe`，
    于是被 RestartManager 当成"占着待覆盖文件的应用"，而它又是安装器的父进程，
    关不掉 ⇒ 静默安装中止回滚。

    修法不是换参数而是**换载体**：交接进程改用系统 `cmd.exe` 跑一份写在
    `data\\update\\` 的 .cmd（data\\ 不在安装器覆盖范围内），并先等映像名消失、
    再等端口释放，最后才装。这里把生成器的关键约定钉死。
    """
    import host_server as hs

    appdir = Path(r"E:\fake app\install")
    exe = appdir / "FunScriptCast-Nexus.exe"
    txt = hs._build_update_waiter(appdir, Path(r"E:\fake app\setup.exe"), exe,
                                  appdir / "data" / "update" / "install.log", 4321)
    assert "runtime\\python.exe" not in txt, "交接脚本又用回安装目录里的 python 了（老 bug）"
    assert txt.isascii(), "生成的批处理不是纯 ASCII（写盘时按 ascii 编码会变问号）"
    assert txt.count("\r\n") == txt.count("\n"), "批处理行尾必须是 CRLF（LF-only 会静默走错）"
    assert 'set "EXENAME=FunScriptCast-Nexus.exe"' in txt, "要按映像名等宿主退出"
    assert "IMAGENAME eq %EXENAME%" in txt, "等待宿主必须按映像名（onefile 有两个同名进程）"
    assert "netstat -ano" in txt and 'set "PORTS=' in txt, "必须先等端口释放再安装"
    assert txt.index("IMAGENAME") < txt.index("netstat -ano"), "顺序：先等进程、再等端口"
    assert txt.index("netstat -ano") < txt.index("/SILENT"), "顺序：等干净了才装"
    assert 'start "" "%APPEXE%"' in txt, "装完要把应用拉起来（静默安装不会自动拉起）"
    assert "SUPPRESSMSGBOXES" in txt and "/NORESTART" in txt, "静默与不重启参数不能丢"
    ports = hs._update_wait_ports()
    assert hs.UI_API_PORT in ports, ports
    # 含 % 的路径要转义成 %%（否则批处理会当变量展开）
    txt2 = hs._build_update_waiter(Path(r"E:\pct%20dir"), Path(r"E:\pct%20dir\s.exe"),
                                   Path(r"E:\pct%20dir\a.exe"),
                                   Path(r"E:\pct%20dir\l.log"), 1)
    assert 'set "SETUP=E:\\pct%%20dir\\s.exe"' in txt2, txt2.splitlines()[4]


if __name__ == "__main__":
    print("== 管线单元冒烟（三模块剥离后保留项）==")
    check("F02 设置缓存 key/data 成对（杜绝错配命中）", t_settings_cache_pair)
    check("F25 DLNA 单根 key 往返（不误剥同名前缀）", t_dlna_single_root_key_roundtrip)
    check("F26 .strm 代理短读关闭连接（不让客户端死等）", t_dlna_strm_proxy_truncation)
    check("F27 .strm 代理对端核对（DNS 重绑定/ IPv6）", t_dlna_strm_peer_check)
    check("就地更新交接脚本（cmd.exe 而非安装目录里的 python + CRLF + 端口等待）", t_update_waiter_script)
    if FAILED:
        print(f"\n{len(FAILED)} 项失败：{FAILED}")
        sys.exit(1)
    print("\n全部通过")

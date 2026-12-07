"""Windows System Tray + Popup App for Gemini Web Bridge."""
from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wt
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
import faulthandler as _fh
try:
    _CRASH_F = open(Path(__file__).with_name("crash.log"), "a", buffering=1, encoding="utf-8")
    _fh.enable(file=_CRASH_F, all_threads=True)
except Exception:
    _CRASH_F = None


def _crash_log(msg: str):
    try:
        if _CRASH_F:
            _CRASH_F.write(str(msg)[:20000])
            _CRASH_F.flush()
    except Exception:
        pass


def _exit_note(why: str):
    try:
        import traceback
        _crash_log(f"[{time.strftime('%H:%M:%S')}] EXIT: {why}\n" + "".join(traceback.format_stack(limit=8)) + "\n")
    except Exception:
        pass


_self_restart_started = [False]


def _self_restart(why: str) -> None:
    """Relaunch the whole app cleanly instead of dying when its UI can't recover (e.g. the popup's WebView2
    browser process crashed and the control can't be re-initialised). Marked as an intentional restart so
    crashguard doesn't count it as a sudden crash. A detached helper waits for this PID to exit (single-instance
    mutex released) and then starts tray_app.py again, the same way the updater does."""
    if _self_restart_started[0]:
        return
    _self_restart_started[0] = True
    _exit_note(f"self-restart: {why}")
    try:
        import crashguard
        crashguard._write_state(exit_reason=f"self-restart: {why}", doctor=True)
    except Exception:
        pass
    try:
        app_dir = str(Path(__file__).resolve().parent)
        pyw = os.path.join(app_dir, ".venv", "Scripts", "pythonw.exe")
        if not os.path.exists(pyw):
            pyw = sys.executable
        tray_py = os.path.join(app_dir, "tray_app.py")
        ps = (
            f"$p={os.getpid()}; for($i=0;$i -lt 60 -and (Get-Process -Id $p -ErrorAction SilentlyContinue);$i++)"
            "{ Start-Sleep -Milliseconds 500 }; Start-Sleep -Milliseconds 800; "
            f"Start-Process -FilePath '{pyw}' -ArgumentList '\"{tray_py}\"' -WorkingDirectory '{app_dir}'"
        )
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=0x08000000 | 0x00000200, close_fds=True,
        )
    except Exception as e:
        _crash_log(f"[{time.strftime('%H:%M:%S')}] self-restart spawn failed: {e!r}\n")
        return
    threading.Timer(1.5, lambda: os._exit(0)).start()


def _install_exception_hooks():
    """Record uncaught Python/threading exceptions into crash.log with immediate flush."""
    import traceback

    _orig_sys = sys.excepthook
    _orig_thr = getattr(threading, "excepthook", None)

    def _sys_hook(exc_type, exc_val, exc_tb):
        try:
            tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
            _crash_log(f"[{time.strftime('%H:%M:%S')}] UNCAUGHT sys.excepthook:\n{tb}\n")
        except Exception:
            pass
        if _orig_sys:
            _orig_sys(exc_type, exc_val, exc_tb)

    def _thr_hook(args):
        try:
            tname = getattr(getattr(args, "thread", None), "name", "?")
            tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            _crash_log(f"[{time.strftime('%H:%M:%S')}] UNCAUGHT thread '{tname}':\n{tb}\n")
        except Exception:
            pass
        if _orig_thr:
            _orig_thr(args)

    sys.excepthook = _sys_hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thr_hook


_install_exception_hooks()

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

LOG_FILE = HERE / "bridge.log"
if sys.stdout is None or sys.stderr is None or "pythonw" in Path(sys.executable).name.lower():
    try:
        _log_fh = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    except OSError:
        _log_fh = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = _log_fh
    sys.stderr = _log_fh

from PIL import Image
import pystray
import uvicorn
import webview

import autobrave
import server
import wvengine

WEBVIEW_DATA = HERE / "webview-data"
ICON_PNG = HERE / "extension" / "icons" / "icon-48.png"
ICON_128 = HERE / "extension" / "icons" / "icon-128.png"
ICON_ICO = HERE / "extension" / "icons" / "icon.ico"

WIN_W = 384
WIN_H = 650
MUTEX_NAME = "Local\\GeminiWebBridgeTrayMutex"
SHOW_EVENT_NAME = "Local\\GeminiWebBridgeShowEvent"


def _ensure_stdio():
    """Ensure stdout/stderr are writable when running under pythonw.exe."""
    if sys.stdout is None or sys.stderr is None:
        f = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f


def _single_instance_or_signal(start_hidden: bool) -> tuple[int, int] | None:
    """Acquire single-instance mutex; if already running, signal existing instance to show popup."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    k32.CreateMutexW.restype = wt.HANDLE
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    k32.CreateEventW.restype = wt.HANDLE
    k32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k32.OpenEventW.restype = wt.HANDLE
    k32.SetEvent.argtypes = [wt.HANDLE]

    mutex = k32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        if not start_hidden:
            ev = k32.OpenEventW(0x0002, False, SHOW_EVENT_NAME)  # EVENT_MODIFY_STATE
            if ev:
                k32.SetEvent(ev)
                k32.CloseHandle(ev)
        if mutex:
            k32.CloseHandle(mutex)
        return None
    ev = k32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    return mutex, ev


def _health_ok() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.PORT}/health", timeout=0.6) as r:
            return getattr(r, "status", 0) == 200
    except Exception:
        return False


_uvicorn_srv: list[uvicorn.Server | None] = [None]
_uvicorn_thread: list[threading.Thread | None] = [None]
_wv_engine: list[wvengine.WebViewEngine | None] = [None]
_rebind_lock = threading.Lock()


def _cleanup_on_exit():
    try:
        server.S.sleeping = True
    except Exception:
        pass
    try:
        if _wv_engine[0] is not None:
            _wv_engine[0].shutdown()
    except Exception:
        pass
    try:
        srv = _uvicorn_srv[0]
        if srv is not None:
            srv.should_exit = True
    except Exception:
        pass
    try:
        autobrave.stop_bot_brave(log=lambda *a: None)
    except Exception:
        pass


def _server_host() -> str:
    try:
        return "0.0.0.0" if server.S.settings.get("lan_access", False) else "127.0.0.1"
    except Exception:
        return "127.0.0.1"


def _start_uvicorn(host: str):
    if host not in ("0.0.0.0", "127.0.0.1"):
        host = "127.0.0.1"
    cfg = uvicorn.Config(server.app, host=host, port=server.PORT, log_level="warning")
    srv = uvicorn.Server(cfg)
    _uvicorn_srv[0] = srv
    th = threading.Thread(target=srv.run, daemon=True, name="gwb-uvicorn")
    _uvicorn_thread[0] = th
    th.start()


def _rebind_server():
    with _rebind_lock:
        srv = _uvicorn_srv[0]
        th = _uvicorn_thread[0]
        if srv is not None:
            srv.should_exit = True
        if th is not None and th.is_alive():
            th.join(timeout=3.5)
        time.sleep(0.15)
        try:
            _start_uvicorn(_server_host())
        except Exception as e:
            print(f"tray: rebind server gagal: {type(e).__name__}: {e}", flush=True)
            return
        for _ in range(30):
            if _health_ok():
                return
            time.sleep(0.15)
        print("tray: server belum sehat setelah rebind", flush=True)


server._rebind_callback = lambda: threading.Thread(target=_rebind_server, daemon=True, name="gwb-rebind").start()


def _ensure_server():
    if _health_ok():
        return
    _start_uvicorn(_server_host())
    for _ in range(40):
        if _health_ok():
            return
        time.sleep(0.15)
    print("tray: server belum sehat setelah dijalankan", flush=True)


def _popup_pos() -> tuple[int, int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    rect = wt.RECT()
    if user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
        x = max(rect.left + 8, rect.right - WIN_W - 12)
        y = max(rect.top + 8, rect.bottom - WIN_H - 12)
        return x, y
    return 1500, 380


def _enable_dark_menus(*hwnds: int | None):
    """Enable Windows 10/11 dark theme for Win32 tray context menus via uxtheme ordinals."""
    try:
        k32 = ctypes.WinDLL("kernel32")
        ux = ctypes.WinDLL("uxtheme")
        k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.GetProcAddress.restype = ctypes.c_void_p

        def _proc(ordinal: int, restype, *argtypes):
            addr = k32.GetProcAddress(ux._handle, ordinal)
            return ctypes.WINFUNCTYPE(restype, *argtypes)(addr) if addr else None

        refresh_policy = _proc(104, None)
        set_app_mode = _proc(135, ctypes.c_int, ctypes.c_int)
        flush_menus = _proc(136, None)
        allow_dark_win = _proc(133, wt.BOOL, wt.HWND, wt.BOOL)

        if set_app_mode:
            set_app_mode(2)  # ForceDark
        if refresh_policy:
            refresh_policy()
        if allow_dark_win:
            for hwnd in hwnds:
                if hwnd:
                    allow_dark_win(wt.HWND(hwnd), True)
        if flush_menus:
            flush_menus()
    except Exception:
        pass


_ICON_HANDLE_CACHE: dict[int, int] = {}


def _get_icon_handle(size: int) -> int:
    """Load and cache HICON handles for ICON_ICO so repeated styling never leaks GDI handles."""
    if not isinstance(size, int) or size <= 0:
        return 0
    h = _ICON_HANDLE_CACHE.get(size)
    if h:
        return h
    if not ICON_ICO.exists():
        return 0
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        h = int(u32.LoadImageW(None, str(ICON_ICO), 1, size, size, 0x00000010) or 0)
        if h:
            _ICON_HANDLE_CACHE[size] = h
        return h
    except Exception:
        return 0


def _run_on_ui(win, fn):
    """Run fn on the WinForms UI thread of win (or directly if already on it)."""
    native = getattr(win, "native", None)
    if native is None:
        return
    if getattr(native, "InvokeRequired", False):
        from System import Action
        try:
            native.Invoke(Action(fn))
        except Exception as e:
            _crash_log(f"[{time.strftime('%H:%M:%S')}] _run_on_ui Invoke gagal: {type(e).__name__}: {e}\n")
    else:
        fn()


def _prestyle_window(win: webview.Window):
    """Apply app icon before Show() so the taskbar/window button shows the Gemini Web Bridge icon."""
    try:
        native = getattr(win, "native", None)
        if native is None:
            return

        def _apply():
            hwnd = int(native.Handle.ToInt64())
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            hicon_sm = _get_icon_handle(16)
            hicon_lg = _get_icon_handle(48)
            if hicon_sm:
                u32.SendMessageW(wt.HWND(hwnd), 0x0080, 0, hicon_sm)
            if hicon_lg:
                u32.SendMessageW(wt.HWND(hwnd), 0x0080, 1, hicon_lg)

        _run_on_ui(win, _apply)
    except Exception:
        pass


def _style_window(win: webview.Window):
    """Apply frameless Win11 dark rounded style while keeping WS_MINIMIZEBOX so taskbar click minimizes/restores."""
    try:
        native = getattr(win, "native", None)
        if native is None:
            return

        def _apply():
            hwnd = int(native.Handle.ToInt64())
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            st = u32.GetWindowLongW(wt.HWND(hwnd), -16)  # GWL_STYLE
            # Keep WS_MINIMIZEBOX (0x00020000) & WS_SYSMENU (0x00080000) so clicking the taskbar icon minimizes/restores
            u32.SetWindowLongW(wt.HWND(hwnd), -16, (st & ~0x00C00000) | 0x000A0000)  # ~WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX
            hicon_sm = _get_icon_handle(16)
            hicon_lg = _get_icon_handle(32)
            if hicon_sm:
                u32.SendMessageW(wt.HWND(hwnd), 0x0080, 0, hicon_sm)  # WM_SETICON ICON_SMALL
            if hicon_lg:
                u32.SendMessageW(wt.HWND(hwnd), 0x0080, 1, hicon_lg)  # WM_SETICON ICON_BIG
            dwmapi = ctypes.WinDLL("dwmapi")
            dark = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(20), ctypes.byref(dark), ctypes.sizeof(dark))
            pref = ctypes.c_int(2)  # DWMWCP_ROUND
            dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(33), ctypes.byref(pref), ctypes.sizeof(pref))
            bdr = ctypes.c_int(0x00402F2A)  # COLORREF BGR for #2a2f40
            dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(34), ctypes.byref(bdr), ctypes.sizeof(bdr))
            cap = ctypes.c_int(0x0017110F)  # COLORREF BGR for #0f1117
            dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(35), ctypes.byref(cap), ctypes.sizeof(cap))
            u32.SetWindowPos(wt.HWND(hwnd), 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)  # SWP_NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def _allow_local_mic(win: webview.Window):
    """Auto-grant Microphone permission & attach ProcessFailed/NavigationCompleted self-heal on popup WebView2."""
    try:
        native = getattr(win, "native", None)
        wv = getattr(native, "webview", None)
        if native is None or wv is None:
            return

        def _heal_navigation(target_core):
            def _retry():
                try:
                    _ensure_server()
                    time.sleep(0.25)
                    def _nav():
                        try:
                            cur_src = str(getattr(wv, "Source", "") or "")
                            if not cur_src or cur_src.startswith(("chrome-error://", "about:blank")):
                                target_core.Navigate(f"http://127.0.0.1:{server.PORT}/ui")
                        except Exception:
                            pass
                    _run_on_ui(win, _nav)
                except Exception:
                    pass
            threading.Thread(target=_retry, daemon=True, name="gwb-popup-nav-heal").start()

        def _hook():
            core = getattr(wv, "CoreWebView2", None)
            if core is None:
                if not getattr(native, "_gwb_init_hooked", False):
                    def _on_init(_sender, args):
                        try:
                            if not getattr(args, "IsSuccess", True):
                                _crash_log(f"[{time.strftime('%H:%M:%S')}] POPUP WebView2 InitFailed: {getattr(args, 'InitializationException', '')}\n")
                                return
                            _hook()
                            try:
                                c2 = getattr(wv, "CoreWebView2", None)
                                src2 = str(getattr(wv, "Source", "") or "")
                                if c2 is not None and ((not src2) or src2.startswith(("chrome-error://", "about:blank"))):
                                    c2.Navigate(f"http://127.0.0.1:{server.PORT}/ui")
                                wv.PerformLayout()
                                wv.Invalidate(True)
                            except Exception:
                                pass
                        except Exception:
                            pass
                    wv.CoreWebView2InitializationCompleted += _on_init
                    native._gwb_init_hooked = True
                return
            if not getattr(native, "_gwb_mic_hooked", False):
                from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState

                def _on_perm(_sender, args):
                    try:
                        uri = str(args.Uri or "")
                        if uri.startswith(("http://127.0.0.1", "http://localhost")) and (
                            args.PermissionKind == CoreWebView2PermissionKind.Microphone
                            or "microphone" in str(args.PermissionKind).lower()
                        ):
                            args.State = CoreWebView2PermissionState.Allow
                            args.Handled = True
                    except Exception:
                        pass

                core.PermissionRequested += _on_perm
                native._gwb_mic_hooked = True

            if not getattr(native, "_gwb_nav_hooked", False):
                def _on_nav_done(_sender, args):
                    try:
                        src = str(getattr(wv, "Source", "") or "")
                        ok = bool(getattr(args, "IsSuccess", True))
                        if (not ok) or src.startswith(("chrome-error://", "about:blank")):
                            err_st = getattr(args, "WebErrorStatus", "")
                            tries = int(getattr(native, "_gwb_nav_retries", 0))
                            if tries < 4:
                                native._gwb_nav_retries = tries + 1
                                _crash_log(f"[{time.strftime('%H:%M:%S')}] POPUP Navigation failed ({err_st}, src={src!r}) -> retrying #{tries + 1}\n")
                                _heal_navigation(core)
                        else:
                            native._gwb_nav_retries = 0
                    except Exception:
                        pass

                core.NavigationCompleted += _on_nav_done
                native._gwb_nav_hooked = True

            if not getattr(native, "_gwb_pf_hooked", False):
                def _on_pf(_sender, args):
                    try:
                        kind = str(getattr(args, "ProcessFailedKind", "unknown"))
                        _crash_log(f"[{time.strftime('%H:%M:%S')}] POPUP WebView2 ProcessFailed: {kind}\n")
                        if "BrowserProcessExited" in kind:
                            def _reinit_wv():
                                try:
                                    _ensure_server()
                                    wv.EnsureCoreWebView2Async(None)
                                except Exception as ex:
                                    # a WebView2 control whose browser process exited can't be re-initialised;
                                    # restart the app instead of leaving a dead popup (which then closed the app)
                                    _crash_log(f"[{time.strftime('%H:%M:%S')}] POPUP reinit error: {ex!r}\n")
                                    _self_restart("popup WebView2 browser process crashed")
                            _run_on_ui(win, _reinit_wv)
                            return
                        core.Reload()
                    except Exception as e:
                        _crash_log(f"[{time.strftime('%H:%M:%S')}] POPUP ProcessFailed handler error: {e!r}\n")

                core.ProcessFailed += _on_pf
                native._gwb_pf_hooked = True

        _run_on_ui(win, _hook)
    except Exception:
        pass


class PopupApi:
    def __init__(self, hide_cb, drag_begin_cb=None, drag_move_cb=None, drag_end_cb=None):
        self._hide_cb = hide_cb
        self._drag_begin_cb = drag_begin_cb
        self._drag_move_cb = drag_move_cb
        self._drag_end_cb = drag_end_cb

    def hide(self):
        self._hide_cb()

    def drag_begin(self):
        if self._drag_begin_cb:
            self._drag_begin_cb()

    def drag_move(self):
        if self._drag_move_cb:
            return self._drag_move_cb()
        return False

    def drag_end(self):
        if self._drag_end_cb:
            self._drag_end_cb()


def _call_action(action: str, body: dict | None = None):
    payload = json.dumps({"action": action, **(body or {})}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.PORT}/ext/action",
        data=payload,
        headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{server.PORT}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else None
    except Exception:
        return None


def _call_settings(patch: dict):
    payload = json.dumps(patch).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.PORT}/ext/settings",
        data=payload,
        headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{server.PORT}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception:
        pass


def _fetch_status() -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.PORT}/status", timeout=0.6) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _make_tray_menu_renderer():
    import clr
    clr.AddReference("System.Drawing")
    clr.AddReference("System.Windows.Forms")
    import System.Drawing as sd
    import System.Drawing.Drawing2D as sd2
    import System.Windows.Forms as wf

    BG = sd.Color.FromArgb(15, 17, 23)         # #0f1117 (matches popup --bg)
    BG_TOP = sd.Color.FromArgb(24, 28, 44)     # subtle top indigo tint
    CARD = sd.Color.FromArgb(24, 28, 40)
    BORDER = sd.Color.FromArgb(46, 52, 74)
    FG = sd.Color.FromArgb(232, 234, 242)      # #e8eaf2
    MUTED = sd.Color.FromArgb(139, 145, 167)   # #8b91a7
    SEP = sd.Color.FromArgb(36, 41, 56)
    BLUE = sd.Color.FromArgb(66, 133, 244)     # #4285f4
    VIOLET = sd.Color.FromArgb(155, 114, 203)  # #9b72cb
    RED = sd.Color.FromArgb(239, 91, 107)      # #ef5b6b
    GREEN = sd.Color.FromArgb(52, 195, 143)    # #34c38f
    AMBER = sd.Color.FromArgb(245, 177, 76)    # #f5b14c

    def _round_path(rect, radius: float):
        p = sd2.GraphicsPath()
        d = radius * 2.0
        p.AddArc(float(rect.X), float(rect.Y), d, d, 180.0, 90.0)
        p.AddArc(float(rect.Right) - d, float(rect.Y), d, d, 270.0, 90.0)
        p.AddArc(float(rect.Right) - d, float(rect.Bottom) - d, d, d, 0.0, 90.0)
        p.AddArc(float(rect.X), float(rect.Bottom) - d, d, d, 90.0, 90.0)
        p.CloseFigure()
        return p

    def _draw_icon(g, kind: str, cx: int, cy: int, color):
        pen = sd.Pen(color, 1.5)
        pen.StartCap = sd2.LineCap.Round
        pen.EndCap = sd2.LineCap.Round
        pen.LineJoin = sd2.LineJoin.Round
        if kind == "popup":
            g.DrawRectangle(pen, cx - 5, cy - 5, 10, 10)
            g.DrawLine(pen, cx - 5, cy - 2, cx + 5, cy - 2)
        elif kind == "bridge":
            # sparkle / bolt
            g.DrawPolygon(pen, [
                sd.Point(cx, cy - 6), sd.Point(cx + 2, cy - 2), sd.Point(cx + 6, cy),
                sd.Point(cx + 2, cy + 2), sd.Point(cx, cy + 6), sd.Point(cx - 2, cy + 2),
                sd.Point(cx - 6, cy), sd.Point(cx - 2, cy - 2),
            ])
        elif kind == "ram":
            # gauge/chip
            g.DrawRectangle(pen, cx - 5, cy - 4, 10, 8)
            g.DrawLine(pen, cx - 2, cy - 6, cx - 2, cy - 4)
            g.DrawLine(pen, cx + 2, cy - 6, cx + 2, cy - 4)
            g.DrawLine(pen, cx - 2, cy + 4, cx - 2, cy + 6)
            g.DrawLine(pen, cx + 2, cy + 4, cx + 2, cy + 6)
        elif kind == "browser":
            g.DrawEllipse(pen, cx - 6, cy - 4, 12, 8)
            g.DrawEllipse(pen, cx - 2, cy - 2, 4, 4)
        elif kind == "sleep":
            # clean crescent moon
            p = sd2.GraphicsPath()
            p.AddArc(cx - 5, cy - 5, 10, 10, 35, 250)
            p.AddArc(cx - 2, cy - 5, 7, 8, 260, -195)
            p.CloseFigure()
            g.DrawPath(pen, p)
            p.Dispose()
        elif kind == "update":
            # download/update arrow into tray
            g.DrawLine(pen, cx, cy - 5, cx, cy + 2)
            g.DrawLine(pen, cx - 3, cy - 1, cx, cy + 2)
            g.DrawLine(pen, cx + 3, cy - 1, cx, cy + 2)
            g.DrawLine(pen, cx - 5, cy + 2, cx - 5, cy + 5)
            g.DrawLine(pen, cx - 5, cy + 5, cx + 5, cy + 5)
            g.DrawLine(pen, cx + 5, cy + 5, cx + 5, cy + 2)
        elif kind == "folder":
            g.DrawPolygon(pen, [
                sd.Point(cx - 6, cy - 4), sd.Point(cx - 2, cy - 4), sd.Point(cx, cy - 2),
                sd.Point(cx + 6, cy - 2), sd.Point(cx + 6, cy + 5), sd.Point(cx - 6, cy + 5),
            ])
        elif kind == "quit":
            g.DrawArc(pen, cx - 5, cy - 4, 10, 10, -45, 270)
            g.DrawLine(pen, cx, cy - 6, cx, cy)
        pen.Dispose()

    def _draw_switch(g, x: int, y: int, on: bool):
        w, h = 28, 15
        rect = sd.Rectangle(x, y, w, h)
        path = _round_path(rect, h / 2.0)
        if on:
            br = sd2.LinearGradientBrush(rect, BLUE, VIOLET, 0.0)
        else:
            br = sd.SolidBrush(sd.Color.FromArgb(56, 61, 80))
        g.FillPath(br, path)
        br.Dispose()
        path.Dispose()
        knob_d = 11
        kx = x + w - knob_d - 2 if on else x + 2
        ky = y + 2
        kbr = sd.SolidBrush(sd.Color.White)
        g.FillEllipse(kbr, kx, ky, knob_d, knob_d)
        kbr.Dispose()

    r = wf.ToolStripProfessionalRenderer()
    r.RoundedEdges = False

    def on_bg(_s, e):
        bounds = e.AffectedBounds
        if bounds.Width > 0 and bounds.Height > 0:
            br = sd2.LinearGradientBrush(
                sd.Rectangle(0, 0, bounds.Width, max(1, bounds.Height)),
                BG_TOP, BG, 90.0,
            )
            e.Graphics.FillRectangle(br, bounds)
            br.Dispose()
        else:
            e.Graphics.Clear(BG)

    def on_margin(_s, e):
        pass

    def on_border(_s, e):
        g = e.Graphics
        g.SmoothingMode = sd2.SmoothingMode.AntiAlias
        rect = sd.Rectangle(0, 0, e.AffectedBounds.Width - 1, e.AffectedBounds.Height - 1)
        path = _round_path(rect, 8)
        pen = sd.Pen(BORDER, 1)
        g.DrawPath(pen, path)
        pen.Dispose()
        path.Dispose()

    def on_sep(_s, e):
        y = e.Item.Height // 2
        br = sd.SolidBrush(BG)
        e.Graphics.FillRectangle(br, 2, 0, max(0, e.Item.Width - 4), e.Item.Height)
        br.Dispose()
        pen = sd.Pen(SEP, 1)
        e.Graphics.DrawLine(pen, 12, y, e.Item.Width - 12, y)
        pen.Dispose()

    def on_item_bg(_s, e):
        item = e.Item
        tag = str(item.Tag or "")
        g = e.Graphics
        g.SmoothingMode = sd2.SmoothingMode.AntiAlias
        # Wipe WinForms' default bright-blue selection rectangle first
        wipe = sd.SolidBrush(BG)
        g.FillRectangle(wipe, 1, 0, max(0, item.Width - 2), item.Height)
        wipe.Dispose()
        if tag.startswith("status:"):
            # subtle header card pill
            rect = sd.Rectangle(6, 3, max(10, item.Width - 12), max(10, item.Height - 6))
            path = _round_path(rect, 8)
            br = sd.SolidBrush(CARD)
            pen = sd.Pen(sd.Color.FromArgb(42, 48, 68), 1)
            g.FillPath(br, path)
            g.DrawPath(pen, path)
            br.Dispose()
            pen.Dispose()
            path.Dispose()
            return
        if not item.Enabled or not item.Selected:
            return
        rect = sd.Rectangle(6, 2, max(10, item.Width - 12), max(10, item.Height - 4))
        path = _round_path(rect, 8)
        if tag == "quit":
            br = sd.SolidBrush(sd.Color.FromArgb(46, 26, 34))
            pen = sd.Pen(sd.Color.FromArgb(115, 239, 91, 107), 1)
        else:
            # Subtle dark violet hover matching popup.css (rgba(155,114,203,.22) over dark card)
            br = sd.SolidBrush(sd.Color.FromArgb(35, 36, 56))
            pen = sd.Pen(sd.Color.FromArgb(72, 64, 104), 1)
        g.FillPath(br, path)
        g.DrawPath(pen, path)
        br.Dispose()
        pen.Dispose()
        path.Dispose()

    def on_check(_s, e):
        # We render a sleek toggle switch on the right inside on_text instead of a checkbox
        pass

    def on_text(_s, e):
        item = e.Item
        tag = str(item.Tag or "")
        g = e.Graphics
        g.SmoothingMode = sd2.SmoothingMode.AntiAlias
        g.TextRenderingHint = sd.Text.TextRenderingHint.ClearTypeGridFit
        cy = item.Height // 2

        if tag.startswith("status:"):
            mode_key, pill_txt = tag.split(":", 2)[1:]
            dot_c = {"on": GREEN, "sleep": AMBER, "off": RED}.get(mode_key, MUTED)
            br = sd.SolidBrush(dot_c)
            g.FillEllipse(br, 15, cy - 4, 8, 8)
            br.Dispose()
            f_title = sd.Font("Segoe UI", 9.0, sd.FontStyle.Bold)
            sf = sd.StringFormat()
            sf.LineAlignment = sd.StringAlignment.Center
            tbr = sd.SolidBrush(FG)
            g.DrawString("AI Web Bridge", f_title, tbr, sd.RectangleF(28, 0, item.Width - 110, item.Height), sf)
            tbr.Dispose()
            f_title.Dispose()
            # status pill on right
            f_pill = sd.Font("Segoe UI", 7.8, sd.FontStyle.Bold)
            psz = g.MeasureString(pill_txt, f_pill)
            pw = int(psz.Width) + 14
            ph = 18
            pr = sd.Rectangle(item.Width - pw - 13, cy - ph // 2, pw, ph)
            ppath = _round_path(pr, ph / 2.0)
            pbg = sd.SolidBrush(sd.Color.FromArgb(40, dot_c.R, dot_c.G, dot_c.B))
            g.FillPath(pbg, ppath)
            pbr = sd.SolidBrush(dot_c)
            sf_c = sd.StringFormat()
            sf_c.Alignment = sd.StringAlignment.Center
            sf_c.LineAlignment = sd.StringAlignment.Center
            g.DrawString(pill_txt, f_pill, pbr, sd.RectangleF(pr.X, pr.Y, pr.Width, pr.Height), sf_c)
            pbg.Dispose(); pbr.Dispose(); ppath.Dispose(); f_pill.Dispose(); sf.Dispose(); sf_c.Dispose()
            return

        kind = tag.split(":", 1)[0]
        ic_color = RED if kind == "quit" else (VIOLET if item.Selected else MUTED)
        _draw_icon(g, kind, 21, cy, ic_color)

        txt_color = RED if kind == "quit" else FG
        sf = sd.StringFormat()
        sf.LineAlignment = sd.StringAlignment.Center
        tbr = sd.SolidBrush(txt_color)
        is_toggle = kind in ("bridge", "ram")
        right_pad = 48 if is_toggle else 14
        g.DrawString(item.Text, item.Font, tbr, sd.RectangleF(36, 0, item.Width - 36 - right_pad, item.Height), sf)
        tbr.Dispose()
        sf.Dispose()

        if is_toggle:
            _draw_switch(g, item.Width - 42, cy - 7, bool(item.Checked))

    r.RenderToolStripBackground += on_bg
    r.RenderImageMargin += on_margin
    r.RenderToolStripBorder += on_border
    r.RenderSeparator += on_sep
    r.RenderMenuItemBackground += on_item_bg
    r.RenderItemCheck += on_check
    r.RenderItemText += on_text
    r._handlers = (on_bg, on_margin, on_border, on_sep, on_item_bg, on_check, on_text)
    return r, BG, FG, MUTED, RED


def _register_app_user_model_id():
    """Daftarkan AppUserModelID di HKCU agar notifikasi Windows 11 menampilkan ikon & nama aplikasi."""
    try:
        import winreg
        icon_path = ICON_128 if ICON_128.exists() else ICON_PNG
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\AppUserModelId\Gaza.GeminiWebBridge") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "AI Web Bridge")
            if icon_path.exists():
                winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, str(icon_path))
            winreg.SetValueEx(k, "IconBackgroundColor", 0, winreg.REG_SZ, "00000000")
    except Exception:
        pass


def _install_dotnet_exception_hooks():
    """Catch & log .NET WinForms UI-thread and AppDomain exceptions instead of silent app death."""
    try:
        import clr
        clr.AddReference("System.Windows.Forms")
        import System
        from System.Windows.Forms import Application, UnhandledExceptionMode

        try:
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException)
        except Exception:
            pass

        def _on_ui_exc(_sender, args):
            try:
                exc = getattr(args, "Exception", None)
                _crash_log(f"[{time.strftime('%H:%M:%S')}] .NET WinForms ThreadException:\n{exc}\n\n")
            except Exception:
                pass

        def _on_domain_exc(_sender, args):
            try:
                exc = getattr(args, "ExceptionObject", None)
                term = getattr(args, "IsTerminating", None)
                _crash_log(
                    f"[{time.strftime('%H:%M:%S')}] .NET AppDomain UnhandledException "
                    f"(terminating={term}):\n{exc}\n\n"
                )
            except Exception:
                pass

        Application.ThreadException += _on_ui_exc
        System.AppDomain.CurrentDomain.UnhandledException += _on_domain_exc
    except Exception as e:
        _crash_log(f"[{time.strftime('%H:%M:%S')}] WARN: _install_dotnet_exception_hooks failed: {e!r}\n")


def main():
    try:
        ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID("Gaza.GeminiWebBridge")
    except Exception:
        pass
    _register_app_user_model_id()
    _enable_dark_menus()
    start_hidden = "--tray" in sys.argv[1:] or "--minimized" in sys.argv[1:]
    handles = _single_instance_or_signal(start_hidden)
    if handles is None:
        return 3  # instance lain sudah jalan -> supervisor VBS tidak perlu restart
    _crash_log(f"\n==== start {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} tray={start_hidden}\n")
    _install_dotnet_exception_hooks()
    _mutex, show_event = handles

    # crash guard: deteksi sesi lalu yang keluar mendadak + perbaiki file JSON rusak
    crash_event = None
    try:
        import crashguard
        crash_event = crashguard.begin_session(server.log)
    except Exception as _e:
        server.log("crashguard gagal:", repr(_e))
    server.RESTART_HOOK = _self_restart  # /ext/action restart_app -> clean relaunch

    _ensure_stdio()
    eng = wvengine.WebViewEngine(HERE / "extension" / "content.js", ICON_ICO, server.log, server)
    _wv_engine[0] = eng
    server.set_engine(eng)
    _ensure_server()

    win_holder: list[webview.Window | None] = [None]
    visible_flag = [not start_hidden]
    played_open_splash = [not start_hidden]
    quitting = [False]
    anim_seq = [0]

    def _set_opacity(w, val: float):
        try:
            native = getattr(w, "native", None)
            if native is None:
                return
            if getattr(native, "InvokeRequired", False):
                from System import Action
                native.Invoke(Action(lambda: setattr(native, "Opacity", float(val))))
            else:
                native.Opacity = float(val)
        except Exception:
            pass

    def _suspend_hidden_popup(seq: int, delay: float = 0.9):
        def _job():
            time.sleep(delay)
            w = win_holder[0]
            if w is not None and anim_seq[0] == seq and not visible_flag[0] and not quitting[0]:
                # Keep popup WebView2 at Normal memory target so Chromium never evicts its GPU compositor surface while hidden.
                wvengine.set_wv_mem_state(w, low=False, suspend=False)
        threading.Thread(target=_job, daemon=True).start()

    def _is_popup_visible() -> bool:
        w = win_holder[0]
        native = getattr(w, "native", None) if w else None
        if native is None:
            return bool(visible_flag[0])
        try:
            hwnd = wt.HWND(int(native.Handle.ToInt64()))
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            return bool(u32.IsWindowVisible(hwnd)) and not bool(u32.IsIconic(hwnd))
        except Exception:
            return bool(visible_flag[0])

    def show_popup():
        w = win_holder[0]
        if w is None:
            return
        anim_seq[0] += 1
        visible_flag[0] = True
        _ensure_server()
        wvengine.set_wv_mem_state(w, low=False, suspend=False)
        _set_opacity(w, 1.0)
        try:
            def _restore_if_iconic(hwnd):
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                if u32.IsIconic(wt.HWND(hwnd)):
                    u32.ShowWindow(wt.HWND(hwnd), 9)  # SW_RESTORE

            _run_ui(_restore_if_iconic)
        except Exception:
            pass
        px, py = _popup_pos()
        try:
            w.move(px, py)
        except Exception:
            pass
        w.show()
        _style_window(w)
        _allow_local_mic(w)
        try:
            def _focus_and_repaint(hwnd):
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                u32.SetForegroundWindow(wt.HWND(hwnd))
                native = getattr(w, "native", None)
                if native is not None:
                    try:
                        import System.Windows.Forms as wf
                        native.Opacity = 1.0
                        if not native.Visible:
                            native.Show()
                        wv = getattr(native, "webview", None)
                        if wv is not None:
                            wv.Dock = wf.DockStyle.Fill
                            wv.Visible = False
                            wv.Visible = True
                            wv.BringToFront()
                            # Force WebView2 CoreWebView2Controller to re-commit compositor surface after hidden startup
                            try:
                                cur_w = int(wv.Width)
                                if cur_w > 2:
                                    wv.Width = cur_w - 1
                                    wv.Width = cur_w
                            except Exception:
                                pass
                            core = getattr(wv, "CoreWebView2", None)
                            if core is not None:
                                src = str(getattr(wv, "Source", "") or "")
                                if (not src) or src.startswith(("chrome-error://", "about:blank")):
                                    core.Navigate(f"http://127.0.0.1:{server.PORT}/ui")
                                else:
                                    core.ExecuteScriptAsync("window.dispatchEvent(new Event('resize'));requestAnimationFrame(()=>{document.body.style.opacity='1';document.body.offsetHeight;});")
                            else:
                                try:
                                    wv.EnsureCoreWebView2Async(None)
                                except Exception:
                                    pass
                            wv.PerformLayout()
                            wv.Invalidate(True)
                            wv.Update()
                            wv.Refresh()
                        native.PerformLayout()
                        native.Invalidate(True)
                        native.Update()
                        native.Refresh()
                        # RDW_INVALIDATE (0x1) | RDW_ERASE (0x4) | RDW_UPDATENOW (0x100) | RDW_ALLCHILDREN (0x80)
                        u32.RedrawWindow(wt.HWND(hwnd), None, 0, 0x0001 | 0x0004 | 0x0100 | 0x0080)
                    except Exception:
                        pass

            _run_ui(_focus_and_repaint)
        except Exception:
            pass
        try:
            played_open_splash[0] = True
            w.evaluate_js("window.__gwbPlayOpen && window.__gwbPlayOpen(false, true); typeof refresh === 'function' && refresh();")
        except Exception:
            pass

    def hide_popup(animate: bool = True):
        w = win_holder[0]
        if w is None:
            visible_flag[0] = False
            return
        anim_seq[0] += 1
        seq = anim_seq[0]
        visible_flag[0] = False
        if not animate or quitting[0]:
            w.hide()
            _set_opacity(w, 1.0)
            try:
                w.evaluate_js("window.__gwbResetClose && window.__gwbResetClose()")
            except Exception:
                pass
            if not quitting[0]:
                _suspend_hidden_popup(seq, 0.4)
            return

        def _fade_out():
            try:
                w.evaluate_js("window.__gwbStartClose && window.__gwbStartClose()")
            except Exception:
                pass
            for op in (0.94, 0.80, 0.58, 0.32, 0.10):
                time.sleep(0.055)
                if anim_seq[0] != seq:
                    return
                _set_opacity(w, op)
            time.sleep(0.04)
            if anim_seq[0] != seq:
                return
            w.hide()
            _set_opacity(w, 1.0)
            try:
                w.evaluate_js("window.__gwbResetClose && window.__gwbResetClose()")
            except Exception:
                pass
            if not quitting[0]:
                _suspend_hidden_popup(seq, 0.8)

        threading.Thread(target=_fade_out, daemon=True).start()

    def toggle_popup(_icon=None, _item=None):
        if _is_popup_visible():
            hide_popup(True)
        else:
            show_popup()

    drag_state: dict[str, int] | None = None

    def _run_ui(fn):
        w = win_holder[0]
        native = getattr(w, "native", None) if w else None
        if native is None:
            return
        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(lambda: fn(int(native.Handle.ToInt64()))))
        else:
            fn(int(native.Handle.ToInt64()))

    def drag_begin():
        nonlocal drag_state
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        vk = 0x02 if u32.GetSystemMetrics(23) else 0x01
        if not (u32.GetAsyncKeyState(vk) & 0x8000):
            drag_state = None
            return
        pt = wt.POINT()
        rect = wt.RECT()
        if not u32.GetCursorPos(ctypes.byref(pt)):
            return
        def _cap(hwnd):
            if u32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
                nonlocal drag_state
                drag_state = {"cx": pt.x, "cy": pt.y, "wx": rect.left, "wy": rect.top}
        _run_ui(_cap)

    def drag_move() -> bool:
        nonlocal drag_state
        st = drag_state
        if not st:
            return False
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        vk = 0x02 if u32.GetSystemMetrics(23) else 0x01  # SM_SWAPBUTTON
        if not (u32.GetAsyncKeyState(vk) & 0x8000):
            drag_state = None
            return False
        pt = wt.POINT()
        if not u32.GetCursorPos(ctypes.byref(pt)):
            return False
        nx = st["wx"] + (pt.x - st["cx"])
        ny = st["wy"] + (pt.y - st["cy"])
        _run_ui(lambda hwnd: u32.SetWindowPos(wt.HWND(hwnd), 0, nx, ny, 0, 0, 0x0015))  # SWP_NOSIZE|NOZORDER|NOACTIVATE
        return True

    def drag_end():
        nonlocal drag_state
        drag_state = None

    x, y = (-32000, -32000) if start_hidden else _popup_pos()
    api = PopupApi(hide_popup, drag_begin, drag_move, drag_end)
    win = webview.create_window(
        "AI Web Bridge",
        url=f"http://127.0.0.1:{server.PORT}/ui{'?tray=1' if start_hidden else ''}",
        js_api=api,
        width=WIN_W,
        height=WIN_H,
        x=x,
        y=y,
        resizable=False,
        frameless=False,
        easy_drag=False,
        text_select=True,
        shadow=True,
        on_top=True,
        hidden=False,
        background_color="#0f1117",
    )
    win_holder[0] = win

    def on_closing():
        if quitting[0]:
            return True
        hide_popup()
        return False

    def on_loaded():
        _style_window(win)
        _allow_local_mic(win)
        px, py = _popup_pos()
        try:
            def _layout():
                native = getattr(win, "native", None)
                wv = getattr(native, "webview", None) if native else None
                if wv is not None:
                    wv.Visible = True
                    wv.PerformLayout()
                if native is not None:
                    native.PerformLayout()
            _run_on_ui(win, _layout)
        except Exception:
            pass
        if start_hidden and not visible_flag[0]:
            try:
                win.hide()
                win.move(px, py)
                _set_opacity(win, 1.0)
            except Exception:
                pass
        else:
            try:
                win.move(px, py)
            except Exception:
                pass

    def on_minimized():
        visible_flag[0] = False
        anim_seq[0] += 1
        if not quitting[0]:
            _suspend_hidden_popup(anim_seq[0], 0.9)

    def on_restored():
        anim_seq[0] += 1
        visible_flag[0] = True
        wvengine.set_wv_mem_state(win, low=False, suspend=False)
        _set_opacity(win, 1.0)

    def on_closed():
        if not quitting[0]:
            _exit_note("main window closed while quitting=False")
            _self_restart("main window closed unexpectedly")

    win.events.before_show += lambda: (_set_opacity(win, 0.0) if (start_hidden and not visible_flag[0]) else None, _prestyle_window(win), _allow_local_mic(win))
    win.events.closing += on_closing
    win.events.closed += on_closed
    win.events.loaded += on_loaded
    win.events.minimized += on_minimized
    win.events.restored += on_restored

    def watch_show_event():
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        while not quitting[0]:
            res = k32.WaitForSingleObject(show_event, 500)
            if res == 0 and not quitting[0]:
                toggle_popup()

    def do_show_browser(_icon=None, _item=None):
        threading.Thread(
            target=_call_action,
            args=("show_browser", {"url": "https://accounts.google.com/AddSession?continue=https%3A%2F%2Fgemini.google.com%2Fapp"}),
            daemon=True,
        ).start()

    def do_hide_browser(_icon=None, _item=None):
        threading.Thread(target=_call_action, args=("hide_browser",), daemon=True).start()

    def do_sleep_browser(_icon=None, _item=None):
        threading.Thread(target=_call_action, args=("sleep_browser",), daemon=True).start()

    def do_open_folder(_icon=None, _item=None):
        subprocess.Popen(["explorer", str(HERE)])

    # set once the pystray icon exists; update menu items use it for balloon notifications
    tray_holder: list = [None]

    def do_check_update(_icon=None, _item=None):
        def _run():
            try:
                r = _call_action("check_update") or {}
                upd = r.get("update") or {}
                if upd.get("available"):
                    sha = (upd.get("remote_sha") or "")[:7]
                    msg = (upd.get("commit_message") or "").splitlines()[0][:80]
                    if tray_holder[0]:
                        tray_holder[0].notify(f"Versi baru tersedia ({sha}): {msg}", "Update AI Web Bridge")
                elif tray_holder[0]:
                    ver = upd.get("current_version") or ""
                    sha = (upd.get("current_sha") or "")[:7]
                    tray_holder[0].notify(f"Aplikasi sudah versi terbaru (v{ver} {sha}).", "AI Web Bridge")
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def do_apply_update(_icon=None, _item=None):
        def _run():
            try:
                if tray_holder[0]:
                    tray_holder[0].notify("Mengunduh & memasang pembaruan dari GitHub…", "Update AI Web Bridge")
                _call_action("apply_update")
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def do_quit(icon=None, _item=None, _why="menu/tray Keluar"):
        _exit_note(_why)
        try:
            import crashguard
            crashguard.mark_clean_exit(_why)
        except Exception:
            pass
        quitting[0] = True
        try:
            if active_menu[0] is not None:
                active_menu[0].Close()
        except Exception:
            pass
        try:
            win.hide()
        except Exception:
            pass
        try:
            if icon:
                icon.visible = False
        except Exception:
            pass

        def _finish_quit():
            _cleanup_on_exit()
            try:
                if icon:
                    icon.stop()
            except Exception:
                pass
            os._exit(0)

        threading.Thread(target=_finish_quit, daemon=True, name="gwb-quit").start()
        threading.Timer(3.0, lambda: os._exit(0)).start()

    menu_renderer_holder = [None]
    active_menu = [None]

    def show_tray_menu(cx: int, cy: int):
        st = _fetch_status()
        def _open_on_ui():
            import System.Drawing as sd
            import System.Windows.Forms as wf
            if active_menu[0] is not None:
                try:
                    active_menu[0].Close()
                    active_menu[0].Dispose()
                except Exception:
                    pass
            if menu_renderer_holder[0] is None:
                menu_renderer_holder[0] = _make_tray_menu_renderer()
            rnd, BG, FG, MUTED, RED = menu_renderer_holder[0]
            m = wf.ContextMenuStrip()
            m.Renderer = rnd
            m.BackColor = BG
            m.ForeColor = sd.Color.Transparent  # custom drawn in on_text
            m.ShowImageMargin = False
            m.ShowCheckMargin = False
            m.Font = sd.Font("Segoe UI", 9.5)
            m.Padding = wf.Padding(0, 5, 0, 5)
            m.AutoSize = False
            MENU_W = 266

            if not st:
                st_key, pill_txt = "off", "mati"
            elif st.get("browser_sleeping"):
                st_key, pill_txt = "sleep", "tidur"
            elif st.get("settings", {}).get("paused"):
                st_key, pill_txt = "sleep", "pause"
            elif st.get("extension_online"):
                st_key, pill_txt = "on", "terhubung"
            else:
                st_key, pill_txt = "off", "menunggu"

            def _add_item(text: str, tag: str, h: int = 31, bold: bool = False, checked: bool = False, on_click=None):
                it = wf.ToolStripMenuItem(text)
                it.Tag = tag
                it.AutoSize = False
                it.Width = MENU_W
                it.Height = h
                it.ForeColor = sd.Color.Transparent
                it.Checked = checked
                if bold:
                    it.Font = sd.Font("Segoe UI", 9.5, sd.FontStyle.Bold)
                if on_click:
                    it.Click += on_click
                m.Items.Add(it)
                return it

            def _add_sep():
                sep = wf.ToolStripSeparator()
                sep.AutoSize = False
                sep.Width = MENU_W
                sep.Height = 9
                m.Items.Add(sep)

            ram_mb = float((st or {}).get("ram_mb") or 0)
            hdr_txt = f"AI Web Bridge · {ram_mb:.0f} MB" if ram_mb > 0 else "AI Web Bridge"
            _add_item(hdr_txt, f"status:{st_key}:{pill_txt}", h=34)
            _add_item("Sembunyikan Popup" if visible_flag[0] else "Buka Popup", "popup", h=32, bold=True, on_click=lambda _s, _e: toggle_popup())
            _add_sep()

            paused = bool((st or {}).get("settings", {}).get("paused"))
            _add_item("Bridge aktif", "bridge", checked=not paused,
                      on_click=lambda _s, _e: threading.Thread(target=_call_settings, args=({"paused": not paused},), daemon=True).start())

            def _do_trim_ram():
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{server.PORT}/ram/trim", data=b"{}",
                        headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{server.PORT}"}, method="POST")
                    with urllib.request.urlopen(req, timeout=15):
                        pass
                except Exception:
                    pass

            low_ram = (st or {}).get("settings", {}).get("low_ram", True) is not False
            _add_item("Mode hemat RAM (1 tab)", "ram", checked=low_ram,
                      on_click=lambda _s, _e: threading.Thread(target=_call_settings, args=({"low_ram": not low_ram},), daemon=True).start())
            _add_item("Bebaskan RAM Sekarang", "ram_trim",
                      on_click=lambda _s, _e: threading.Thread(target=_do_trim_ram, daemon=True).start())

            bmode = (st or {}).get("browser_mode", "stopped")
            if bmode == "visible":
                _add_item("Tutup Jendela Akun", "browser", on_click=lambda _s, _e: do_hide_browser())
            else:
                _add_item("Login / Akun Google", "browser", on_click=lambda _s, _e: do_show_browser())

            sleeping = bool((st or {}).get("browser_sleeping"))
            if sleeping:
                _add_item("Bangunkan Worker", "sleep", on_click=lambda _s, _e: do_hide_browser())
            else:
                _add_item("Tidurkan Worker (0 MB)", "sleep", on_click=lambda _s, _e: do_sleep_browser())

            _add_sep()
            upd = (st or {}).get("update") or {}
            if upd.get("available"):
                _add_item("Pasang Update Baru", "update", bold=True, on_click=lambda _s, _e: do_apply_update())
            else:
                _add_item("Cek Update", "update", on_click=lambda _s, _e: do_check_update())
            _add_item("Buka Folder App", "folder", on_click=lambda _s, _e: do_open_folder())
            _add_item("Keluar", "quit", on_click=lambda _s, _e: do_quit(tray))

            total_h = sum(it.Height for it in m.Items) + 10
            m.Size = sd.Size(MENU_W, total_h)
            active_menu[0] = m
            m.Show(sd.Point(cx, cy), wf.ToolStripDropDownDirection.AboveLeft)
            try:
                hwnd = int(m.Handle.ToInt64())
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                u32.SetWindowLongW(wt.HWND(hwnd), -20, (ex & ~0x00040000) | 0x00000080)
                dwmapi = ctypes.WinDLL("dwmapi")
                pref = ctypes.c_int(2)
                dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(33), ctypes.byref(pref), ctypes.sizeof(pref))
                bdr = ctypes.c_int(0x00402F2A)
                dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(34), ctypes.byref(bdr), ctypes.sizeof(bdr))
                u32.SetForegroundWindow(wt.HWND(hwnd))
            except Exception:
                pass

        w = win_holder[0]
        native = getattr(w, "native", None) if w else None
        if native is not None and getattr(native, "InvokeRequired", False):
            from System import Action
            native.BeginInvoke(Action(_open_on_ui))
        elif native is not None:
            _open_on_ui()

    img = Image.open(ICON_PNG)
    tray = pystray.Icon("gemini-web-bridge", img, "AI Web Bridge", pystray.Menu(
        pystray.MenuItem("Buka Popup", toggle_popup, default=True),
    ))
    tray_holder[0] = tray

    def _setup_tray(ic):
        import pystray._win32 as w32
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.LoadImageW.restype = wt.HANDLE
        u32.DestroyIcon.argtypes = [wt.HANDLE]
        u32.DestroyIcon.restype = wt.BOOL
        orig_notify = ic._notify

        def _notify_with_icon(message, title=None):
            """Tampilkan notifikasi Windows dengan ikon aplikasi (hBalloonIcon + NIIF_USER)."""
            msg = str(message or "")[:255]
            ttl = str(title or ic.title or "AI Web Bridge")[:63]
            hbal = 0
            try:
                if ICON_ICO.exists():
                    hbal = u32.LoadImageW(None, str(ICON_ICO), 1, 64, 64, 0x00000010) or 0
                balloon_icon = hbal or getattr(ic, "_icon_handle", 0) or 0
                flags = w32.win32.NIF_INFO
                if getattr(ic, "_icon_handle", None):
                    flags |= w32.win32.NIF_ICON
                try:
                    play_snd = bool(server.S.settings.get("done_sound", True))
                    # When popup is visible, WebAudio chime handles sound cleanly without double-dinging.
                    silent_balloon = (not play_snd) or bool(visible_flag[0])
                except Exception:
                    silent_balloon = False
                info_flags = (0x00000004 | 0x00000020) if balloon_icon else 0  # NIIF_USER | NIIF_LARGE_ICON
                if silent_balloon:
                    info_flags |= 0x00000010  # NIIF_NOSOUND
                nid = w32.win32.NOTIFYICONDATAW(
                    cbSize=ctypes.sizeof(w32.win32.NOTIFYICONDATAW),
                    hWnd=ic._hwnd,
                    uID=0,
                    uFlags=flags,
                    hIcon=getattr(ic, "_icon_handle", 0) or 0,
                    szInfo=msg,
                    szInfoTitle=ttl,
                    dwInfoFlags=info_flags,
                    hBalloonIcon=balloon_icon,
                )
                if not w32.win32.Shell_NotifyIcon(w32.win32.NIM_MODIFY, nid):
                    orig_notify(msg, ttl)
            except Exception:
                try:
                    orig_notify(msg, ttl)
                except Exception:
                    pass
            finally:
                if hbal:
                    try:
                        u32.DestroyIcon(hbal)
                    except Exception:
                        pass

        ic._notify = _notify_with_icon

        def _custom_notify(_wparam, lparam):
            if lparam == w32.win32.WM_LBUTTONUP:
                toggle_popup()
            elif lparam == w32.win32.WM_RBUTTONUP:
                pt = wt.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                show_tray_menu(pt.x, pt.y)
            elif lparam == 0x0405:  # NIN_BALLOONUSERCLICK
                show_popup()

        ic._message_handlers[w32.win32.WM_NOTIFY] = _custom_notify

        # shutdown / restart / logoff Windows yang NORMAL -> bukan "keluar mendadak"
        def _on_query_end(_wparam, _lparam):
            try:
                import crashguard
                crashguard.mark_clean_exit("Windows shutdown/restart/logoff normal")
            except Exception:
                pass
            return 1

        def _on_end_session(wparam, _lparam):
            if wparam:
                _on_query_end(0, 0)
                try:
                    _cleanup_on_exit()
                except Exception:
                    pass
            return 0

        ic._message_handlers[0x0011] = _on_query_end   # WM_QUERYENDSESSION
        ic._message_handlers[0x0016] = _on_end_session  # WM_ENDSESSION
        ic.visible = True
        try:
            import updater
            updater.set_notify_callback(lambda t, b: ic.notify(b, t))
        except Exception:
            pass
        try:
            import brain
            brain.set_notify_callback(lambda t, b: ic.notify(b, t))
        except Exception:
            pass
        try:
            import local_tools
            local_tools.set_notify_callback(lambda t, b: ic.notify(b, t))
        except Exception:
            pass
        if crash_event:
            def _notify_crash():
                time.sleep(2.5)
                try:
                    when = time.strftime("%d/%m %H:%M", time.localtime(crash_event.get("last_alive") or time.time()))
                    ic.notify(f"{crash_event.get('reason_text')} (terakhir hidup {when}). "
                              "Bridge sudah dipulihkan otomatis.", "AI Web Bridge pulih")
                except Exception:
                    pass
            threading.Thread(target=_notify_crash, daemon=True, name="gwb-crash-notify").start()

    atexit.register(_cleanup_on_exit)
    atexit.register(lambda: _exit_note("atexit (main loop selesai / semua jendela tertutup?)"))
    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda *_a, _n=sig_name: do_quit(tray, None, f"sinyal {_n}"))
            except Exception:
                pass

    threading.Thread(target=watch_show_event, daemon=True, name="gwb-show-watch").start()
    tray.run_detached(setup=_setup_tray)

    WEBVIEW_DATA.mkdir(parents=True, exist_ok=True)
    low_ram_boot = bool(server.S.settings.get("low_ram", True))
    extra_ram_args = (
        " --disable-gpu-shader-disk-cache --disable-component-update --disable-breakpad"
        if low_ram_boot else ""
    )
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--autoplay-policy=no-user-gesture-required --disable-background-networking --disable-sync "
        "--disable-renderer-backgrounding --disable-background-timer-throttling "
        "--disable-features=BackForwardCache,Translate,OptimizationHints,MediaRouter,"
        "CalculateNativeWinOcclusion,msEdgeSidebarV2Feature" + extra_ram_args,
    )
    try:
        wvengine.patch_pywebview_login_popups()
    except Exception:
        pass
    try:
        webview.start(eng.start, gui="edgechromium", debug=False, storage_path=str(WEBVIEW_DATA), private_mode=False)
        if not quitting[0]:
            try:
                from webview.platforms.winforms import BrowserView
                inst_n = len(BrowserView.instances)
            except Exception:
                inst_n = -1
            _exit_note(f"webview.start() returned unexpectedly while quitting=False (BrowserView.instances={inst_n})")
    except Exception:
        import traceback
        _crash_log(f"[{time.strftime('%H:%M:%S')}] webview.start() raised:\n{traceback.format_exc()}\n")
        raise
    finally:
        _cleanup_on_exit()


if __name__ == "__main__":
    sys.exit(main() or 0)

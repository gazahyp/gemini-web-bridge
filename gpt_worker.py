"""Isolated WebView2 worker process for web-AI accounts (ChatGPT slot >= 1, every Claude slot)."""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import webview

_LOGIN_POPUP_HOSTS = (
    "accounts.google.com", "accounts.youtube.com", "appleid.apple.com", "idmsa.apple.com",
    "login.microsoftonline.com", "login.live.com", "account.live.com",
    "auth.openai.com", "auth0.openai.com",
)


def _is_login_popup(uri: str) -> bool:
    """True for OAuth/sign-in popups that must be allowed to open (window.open from 'Continue with Google')."""
    if (uri or "").startswith("about:blank"):
        return True  # Google Identity Services opens about:blank first, then navigates to accounts.google.com
    try:
        p = urllib.parse.urlsplit(uri or "")
    except Exception:
        return False
    host = (p.hostname or "").lower()
    return p.scheme == "https" and any(host == h or host.endswith("." + h) for h in _LOGIN_POPUP_HOSTS)


def _patch_pywebview_login_popups() -> None:
    """pywebview's EdgeChrome.on_new_window_request marks every popup Handled and sends it to the system
    browser, so 'Continue with Google' left the WebView (and the OAuth result never came back). For sign-in
    popups we leave the event unhandled so WebView2 opens its own popup window in this same profile, keeping
    window.opener intact; every other link keeps pywebview's original behaviour."""
    try:
        from webview.platforms import edgechromium as _ec
    except Exception:
        return
    cls = getattr(_ec, "EdgeChrome", None)
    orig = getattr(cls, "on_new_window_request", None)
    if cls is None or orig is None or getattr(orig, "_gwb_login_patch", False):
        return

    def on_new_window_request(self, sender, args):
        try:
            if _is_login_popup(str(args.Uri or "")):
                return
        except Exception:
            pass
        return orig(self, sender, args)

    on_new_window_request._gwb_login_patch = True
    cls.on_new_window_request = on_new_window_request


HERE = Path(__file__).resolve().parent
PROVIDERS = {
    "chatgpt": {
        "label": "ChatGPT",
        "url": "https://chatgpt.com/",
        "new_url": "https://chatgpt.com/",
        "chat_marker": "/c/",
        "js": "chatgpt_content.js",
        "ico": "gpt.ico",
        "storage": "webview-data-gpt-",
        "login_hints": ("auth.openai.com", "/auth/login"),
    },
    "claude": {
        "label": "Claude",
        "url": "https://claude.ai/new",
        "new_url": "https://claude.ai/new",
        "chat_marker": "/chat/",
        "js": "claude_content.js",
        "ico": "claude.ico",
        "storage": "webview-data-claude-",
        "login_hints": ("claude.ai/login", "/magic-link", "accounts.google.com"),
    },
}
PROV = PROVIDERS["chatgpt"]
CONTENT_JS = HERE / "extension" / PROV["js"]
GPT_ICO = HERE / "extension" / "icons" / PROV["ico"]


def _set_provider(name: str):
    global PROV, CONTENT_JS, GPT_ICO
    PROV = PROVIDERS.get(name) or PROVIDERS["chatgpt"]
    CONTENT_JS = HERE / "extension" / PROV["js"]
    ico = HERE / "extension" / "icons" / PROV["ico"]
    GPT_ICO = ico if ico.exists() else HERE / "extension" / "icons" / "gpt.ico"


def apply_dark_chrome(win: webview.Window, icon_ico: Path | None = None):
    try:
        native = getattr(win, "native", None)
        if native is None:
            return

        def _apply():
            try:
                hwnd = int(native.Handle.ToInt64())
                dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                val = ctypes.c_int(1)
                dwm.DwmSetWindowAttribute(wt.HWND(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val))
                if icon_ico and icon_ico.exists():
                    h_sm = u32.LoadImageW(None, str(icon_ico), 1, 16, 16, 0x00000010)
                    h_lg = u32.LoadImageW(None, str(icon_ico), 1, 48, 48, 0x00000010)
                    if h_sm:
                        u32.SendMessageW(wt.HWND(hwnd), 0x0080, 0, h_sm)
                    if h_lg:
                        u32.SendMessageW(wt.HWND(hwnd), 0x0080, 1, h_lg)
            except Exception:
                pass

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def park_offscreen(win: webview.Window, soft: bool = False):
    """No taskbar button, never activates, invisible & stays at -32000 (WebView2 keeps rendering)."""
    try:
        native = getattr(win, "native", None)
        if native is None:
            return

        def _apply():
            try:
                from System.Drawing import Point
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                native.Opacity = 0.0
                native.Location = Point(-32000, -32000)
                if soft:
                    return
                hwnd = int(native.Handle.ToInt64())
                u32.ShowWindow(wt.HWND(hwnd), 0)  # SW_HIDE before style change so taskbar button never sticks
                try:
                    native.ShowInTaskbar = False  # may recreate WinForms Handle; never run before CoreWebView2 init
                except Exception:
                    pass
                hwnd = int(native.Handle.ToInt64())
                ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                u32.SetWindowLongW(wt.HWND(hwnd), -20, (ex & ~0x00040000) | 0x00000080 | 0x08000000 | 0x00000020)
                u32.SetWindowPos(wt.HWND(hwnd), None, -32000, -32000, 0, 0, 0x0001 | 0x0004 | 0x0010 | 0x0020)
                u32.ShowWindow(wt.HWND(hwnd), 8)  # SW_SHOWNA (compositor active, no focus, no taskbar)
            except Exception:
                pass

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


class _WorkerApi:
    def __init__(self, worker: "GptSlotWorker"):
        self._w = worker  # private: pywebview must not walk worker -> win -> .NET objects

    def gwb_sleep(self, ms: int) -> bool:
        time.sleep(max(0.01, min(10.0, float(ms) / 1000.0)))
        return True

    def gwb_trace(self, job_id: str, step: str) -> bool:
        return True

    def gwb_finish(self, job_id: str, payload_json: str) -> bool:
        self._w.complete_pending(job_id, payload_json)
        return True


class GptSlotWorker:
    def __init__(self, slot: int, token: str, show: bool = False):
        self.slot = slot
        self.token = token
        self.want_show = show
        self.win: webview.Window | None = None
        self.loaded = threading.Event()
        self.started = threading.Event()
        self.quitting = False
        self._pending: dict[str, tuple[threading.Event, dict]] = {}
        self._pending_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._eval_sem = threading.Semaphore(4)
        self.started_at = time.time()
        self.jobs_ok = 0
        self.jobs_fail = 0
        self.last_error = ""
        self._api = _WorkerApi(self)

    def complete_pending(self, job_id: str, payload_json: str):
        try:
            data = json.loads(payload_json)
        except Exception:
            data = {"ok": False, "error": "invalid worker JSON"}
        with self._pending_lock:
            entry = self._pending.get(job_id)
        if entry:
            ev, box = entry
            box["data"] = data
            ev.set()

    def _inject(self):
        if self.win is None:
            return
        try:
            src = CONTENT_JS.read_text(encoding="utf-8")
            self.win.evaluate_js(src)
        except Exception:
            pass

    @staticmethod
    def _is_chatgpt_host(url: str) -> bool:
        try:
            host = urllib.parse.urlsplit(str(url or "")).netloc.lower()
            if PROV is PROVIDERS["claude"]:
                return host == "claude.ai" or host.endswith(".claude.ai")
            return host == "chatgpt.com" or host.endswith(".chatgpt.com") or host == "chat.openai.com"
        except Exception:
            return False

    def _wait_ready(self, timeout: float = 35.0) -> dict:
        t0 = time.time()
        deadline = t0 + timeout
        while time.time() < deadline and not self.quitting:
            url = ""
            try:
                url = self.win.get_current_url() or ""
            except Exception:
                pass
            if self._is_chatgpt_host(url):
                self._inject()
                try:
                    info = self.win.evaluate_js("window.__gwbWvHandle ? window.__gwbWvHandle({type:'GWB_PING'}) : null")
                    if isinstance(info, dict):
                        if info.get("challenge"):
                            raise RuntimeError(f"Akun {PROV['label']} #{self.slot + 1} meminta verifikasi Cloudflare — buka tab akun")
                        if info.get("hasInput") or (info.get("ready") and not info.get("signedOut") and (deadline - time.time() < 2.0)):
                            return info
                        if info.get("signedOut") and (time.time() - t0 > 4.0):
                            raise RuntimeError(f"Akun {PROV['label']} #{self.slot + 1} belum login — klik Buka Tab / Login")
                except RuntimeError:
                    raise
                except Exception:
                    pass
            elif any(h in url.lower() for h in PROV["login_hints"]) and (time.time() - t0 > 3.0):
                raise RuntimeError(f"Akun {PROV['label']} #{self.slot + 1} belum login — klik Buka Tab / Login")
            time.sleep(0.18)
        raise RuntimeError(f"halaman {PROV['label']} #{self.slot + 1} belum siap")

    def call_js(self, msg: dict, timeout: float = 300.0) -> dict:
        jid = msg.get("id") or uuid.uuid4().hex
        msg["id"] = jid
        ev = threading.Event()
        box: dict = {}
        with self._pending_lock:
            self._pending[jid] = (ev, box)
        try:
            with self._eval_sem:
                self._inject()
                payload = json.dumps(msg, ensure_ascii=False)
                try:
                    ok = self.win.evaluate_js(f"window.__gwbWvHandle && window.__gwbWvHandle({payload})")
                except Exception as e:
                    self.last_error = str(e)[:120]
                    return {"ok": False, "error": f"gagal panggil script {PROV['label']}: {e}"}
            if not ok:
                return {"ok": False, "error": f"script {PROV['label']} tidak aktif"}
            if not ev.wait(timeout=timeout):
                try:
                    self.win.evaluate_js("window.__gwbWvHandle && window.__gwbWvHandle({type:'GWB_STOP'})")
                except Exception:
                    pass
                self.jobs_fail += 1
                self.last_error = f"timeout menunggu {PROV['label']}"
                return {"ok": False, "error": self.last_error}
            res = box.get("data") or {"ok": False, "error": "hasil kosong"}
            if res.get("ok"):
                self.jobs_ok += 1
            else:
                self.jobs_fail += 1
                self.last_error = str(res.get("error") or "")[:120]
            return res
        finally:
            with self._pending_lock:
                self._pending.pop(jid, None)

    def handle_cmd(self, body: dict) -> dict:
        cmd = body.get("cmd")
        if cmd == "ping":
            return {
                "ok": True,
                "ready": self.loaded.is_set() and self.started.is_set(),
                "shown": self.want_show,
                "uptime_s": round(time.time() - self.started_at, 1),
                "jobs_ok": self.jobs_ok,
                "jobs_fail": self.jobs_fail,
                "last_error": self.last_error,
            }
        if cmd == "reload":
            try:
                self.loaded.clear()
                if self.win is not None:
                    self.win.load_url(PROV["url"])
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        if cmd == "show":
            self.want_show = True
            self.started.wait(timeout=15)
            try:
                native = getattr(self.win, "native", None)
                if native is not None:
                    def _do():
                        try:
                            u32 = ctypes.WinDLL("user32", use_last_error=True)
                            try:
                                native.ShowInTaskbar = True
                            except Exception:
                                pass
                            hwnd = int(native.Handle.ToInt64())
                            ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                            u32.SetWindowLongW(wt.HWND(hwnd), -20, (ex & ~(0x00000080 | 0x08000000 | 0x00000020)) | 0x00040000)
                            native.Opacity = 1.0
                            native.Left = 140 + (self.slot % 4) * 30
                            native.Top = 100 + (self.slot % 4) * 25
                            u32.SetWindowPos(wt.HWND(hwnd), None, int(native.Left), int(native.Top), 0, 0, 0x0001 | 0x0004 | 0x0020)
                            native.Show()
                            native.BringToFront()
                            native.Activate()
                        except Exception:
                            pass
                    if getattr(native, "InvokeRequired", False):
                        from System import Action
                        native.Invoke(Action(_do))
                    else:
                        _do()
                self.win.show()
            except Exception:
                pass
            return {"ok": True}
        if cmd == "hide":
            self.want_show = False
            try:
                park_offscreen(self.win)
            except Exception:
                pass
            return {"ok": True}
        if cmd == "trim":
            if self.want_show:
                return {"ok": True, "skipped": "shown", "shown": True}
            self.want_show = False
            try:
                park_offscreen(self.win)
                nat = getattr(self.win, "native", None)
                if nat is not None:
                    def _trim_wv():
                        try:
                            from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel
                            cw = getattr(getattr(nat, "webview", None), "CoreWebView2", None)
                            if cw is not None:
                                cw.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Low
                        except Exception:
                            pass
                    if getattr(nat, "InvokeRequired", False):
                        from System import Action
                        nat.Invoke(Action(_trim_wv))
                    else:
                        _trim_wv()
                import gc as _gc
                _gc.collect()
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                k32.GetCurrentProcess.restype = wt.HANDLE
                psapi.EmptyWorkingSet.argtypes = [wt.HANDLE]
                psapi.EmptyWorkingSet(k32.GetCurrentProcess())
            except Exception:
                pass
            return {"ok": True}
        if cmd == "quit":
            self.quitting = True
            try:
                self.win.destroy()
            except Exception:
                pass
            return {"ok": True}

        with self._run_lock:
            self.started.wait(timeout=15)
            self.loaded.wait(timeout=35)
            if cmd == "modes":
                try:
                    self._wait_ready(timeout=30.0)
                    return self.call_js({"type": "GWB_MODES"}, timeout=20.0)
                except Exception as e:
                    return {"ok": False, "error": str(e)}
            if cmd == "usage":
                try:
                    self._wait_ready(timeout=30.0)
                    return self.call_js({"type": "GWB_USAGE", "raw": bool(body.get("raw"))}, timeout=20.0)
                except Exception as e:
                    return {"ok": False, "error": str(e)}
            if cmd == "run":
                try:
                    target_url = body.get("chatUrl")
                    new_chat = bool(body.get("newChat"))
                    cur = (self.win.get_current_url() or "").split("?")[0]
                    if new_chat and (PROV["chat_marker"] in cur or not self._is_chatgpt_host(cur)):
                        self.loaded.clear()
                        self.win.load_url(PROV["new_url"])
                        self.loaded.wait(timeout=25)
                    elif target_url and cur.rstrip("/") != target_url.split("?")[0].rstrip("/"):
                        self.loaded.clear()
                        self.win.load_url(target_url)
                        self.loaded.wait(timeout=25)
                    self._wait_ready(timeout=35.0)
                    return self.call_js({
                        "id": body.get("id"),
                        "type": "GWB_RUN",
                        "text": body.get("text") or "",
                        "mode": body.get("mode"),
                        "images": body.get("images") or [],
                        "noThoughtMs": body.get("noThoughtMs") or 65000,
                    }, timeout=float(body.get("timeout") or 300.0))
                except Exception as e:
                    return {"ok": False, "error": str(e)}
            if cmd == "stop":
                return self.call_js({"type": "GWB_STOP"}, timeout=4.0)
            if cmd == "chats":
                try:
                    self._wait_ready(timeout=30.0)
                    return self.call_js({"type": "GWB_CHATS", "limit": body.get("limit") or 200}, timeout=20.0)
                except Exception as e:
                    return {"ok": False, "error": str(e)}
            if cmd == "delchats":
                try:
                    self._wait_ready(timeout=30.0)
                    return self.call_js({"type": "GWB_DELCHATS", "cids": body.get("cids") or []}, timeout=float(body.get("timeout") or 60.0))
                except Exception as e:
                    return {"ok": False, "error": str(e)}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def start_http(self) -> int:
        worker = self

        class ReuseThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/health":
                    out = json.dumps({
                        "ok": True,
                        "slot": worker.slot,
                        "provider": PROV["label"].lower(),
                        "shown": worker.want_show,
                        "ready": worker.loaded.is_set() and worker.started.is_set(),
                        "uptime_s": round(time.time() - worker.started_at, 1),
                        "jobs_ok": worker.jobs_ok,
                        "jobs_fail": worker.jobs_fail,
                        "last_error": worker.last_error,
                    }, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.headers.get("X-Gwb-Token") != worker.token:
                    self.send_response(403)
                    self.end_headers()
                    return
                n = min(32 * 1024 * 1024, max(0, int(self.headers.get("Content-Length") or 0)))
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {}
                res = worker.handle_cmd(body)
                out = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = ReuseThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return port


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", type=int, required=True)
    ap.add_argument("--token", type=str, required=True)
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--provider", type=str, default="chatgpt")
    args = ap.parse_args()
    _set_provider(args.provider)

    storage = HERE / f"{PROV['storage']}{args.slot}"
    storage.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--disable-features=msWebOOUI,msPdfOOUI,Translate,OptimizationHints,MediaRouter "
        "--disable-gpu-shader-disk-cache --disable-renderer-backgrounding --disable-background-timer-throttling "
        "--disable-background-networking --disable-component-update --disable-breakpad",
    )

    worker = GptSlotWorker(args.slot, args.token, show=args.show)
    port = worker.start_http()

    _patch_pywebview_login_popups()
    win = webview.create_window(
        f"AI Web Bridge · {PROV['label']} #{args.slot + 1}",
        url=PROV["url"],
        width=1020,
        height=740,
        x=140 + (args.slot % 4) * 30 if args.show else -32000,
        y=100 + (args.slot % 4) * 25 if args.show else -32000,
        resizable=True,
        # A *hidden* first window never initialises WebView2 on Windows, so `loaded` never fires and every
        # evaluate_js() blocks forever (slot >= 1 timed out). Keep it "shown" but parked off-screen instead.
        hidden=False,
        focus=bool(args.show),
        js_api=worker._api,
        background_color="#0c0f12",
    )
    worker.win = win

    def _init_webview_safety():
        try:
            nat = getattr(win, "native", None)
            if nat is None:
                return
            def _apply():
                cw = getattr(getattr(nat, "webview", None), "CoreWebView2", None)
                if cw is None:
                    return
                try:
                    cw.IsMuted = True
                    st = getattr(cw, "Settings", None)
                    if st is not None:
                        for prop, val in (
                            ("IsStatusBarEnabled", False),
                            ("IsSwipeNavigationEnabled", False),
                            ("AreDefaultScriptDialogsEnabled", False),
                            ("IsBuiltInErrorPageEnabled", False),
                            ("IsPinchZoomEnabled", False),
                            ("AreBrowserAcceleratorKeysEnabled", False),
                        ):
                            try:
                                setattr(st, prop, val)
                            except Exception:
                                pass
                except Exception:
                    pass
                if not getattr(nat, "_gwb_safe_hooked", False):
                    try:
                        def _on_new_win(_s, args):
                            # Let sign-in popups (Google/Apple/Microsoft OAuth) open normally: claude.ai and
                            # chatgpt.com use window.open() for "Continue with Google", and blocking it shows
                            # "Google tidak terbuka". Everything else stays blocked.
                            try:
                                if _is_login_popup(str(getattr(args, "Uri", "") or "")):
                                    return
                            except Exception:
                                pass
                            try: args.Handled = True
                            except Exception: pass
                        def _on_pf(_s, _args):
                            worker.quitting = True
                            try: win.destroy()
                            except Exception: pass
                        cw.NewWindowRequested += _on_new_win
                        cw.ProcessFailed += _on_pf
                        nat._gwb_safe_hooked = True
                    except Exception:
                        pass
            if getattr(nat, "InvokeRequired", False):
                from System import Action
                nat.Invoke(Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def _on_loaded():
        apply_dark_chrome(win, GPT_ICO)
        _init_webview_safety()
        if not worker.want_show:
            park_offscreen(win)
        worker._inject()
        worker.loaded.set()

    def _on_closing():
        if worker.quitting:
            return True
        worker.want_show = False
        try:
            win.hide()
            park_offscreen(win)
        except Exception:
            pass
        return False

    win.events.loaded += _on_loaded
    def _on_before_show():
        apply_dark_chrome(win, GPT_ICO)
        if not worker.want_show:
            park_offscreen(win, soft=True)
    win.events.before_show += _on_before_show
    win.events.closing += _on_closing

    def _on_start():
        apply_dark_chrome(win, GPT_ICO)
        if not args.show:
            park_offscreen(win, soft=True)
        worker.started.set()
        print(json.dumps({"ready": True, "port": port, "slot": args.slot}), flush=True)

    webview.start(_on_start, gui="edgechromium", debug=False, storage_path=str(storage), private_mode=False)


if __name__ == "__main__":
    main()

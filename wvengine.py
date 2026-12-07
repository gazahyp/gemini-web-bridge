"""In-app Edge WebView2 worker & Google Login manager (zero external browser required)."""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import gc
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import webview

_LOGIN_POPUP_HOSTS = (
    "accounts.google.com", "accounts.youtube.com", "appleid.apple.com", "idmsa.apple.com",
    "login.microsoftonline.com", "login.live.com", "account.live.com",
)


def _is_login_popup(uri: str) -> bool:
    """True for OAuth/sign-in popups that must be allowed to open instead of being swallowed."""
    try:
        p = urllib.parse.urlsplit(uri or "")
    except Exception:
        return False
    if (uri or "").startswith("about:blank"):
        return True
    host = (p.hostname or "").lower()
    return p.scheme == "https" and any(host == h or host.endswith("." + h) for h in _LOGIN_POPUP_HOSTS)


def patch_pywebview_login_popups() -> None:
    """Keep OAuth sign-in popups inside WebView2 instead of pywebview sending them to the system browser."""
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


def trim_process_ws(include_wv2: bool = False) -> float:
    """Trim unused physical RAM (working set) from pythonw and optionally WebView2/worker child processes. Returns approx MB freed."""
    freed_bytes = 0
    try:
        gc.collect()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.SetProcessWorkingSetSize.argtypes = [wt.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
        k32.SetProcessWorkingSetSize.restype = wt.BOOL
        psapi.EmptyWorkingSet.argtypes = [wt.HANDLE]
        psapi.EmptyWorkingSet.restype = wt.BOOL
        empty = ctypes.c_size_t(-1).value
        cur_h = k32.GetCurrentProcess()
        psapi.EmptyWorkingSet(cur_h)
        k32.SetProcessWorkingSetSize(cur_h, empty, empty)
        if include_wv2:
            import psutil
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            k32.CloseHandle.argtypes = [wt.HANDLE]
            for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
                nm = (p.info.get("name") or "").lower()
                cl = " ".join(p.info.get("cmdline") or []).lower()
                is_wv2 = nm == "msedgewebview2.exe" and any(k in cl for k in ("webview-data", "gpt-worker-", "claude-worker-"))
                is_py_worker = nm in ("python.exe", "pythonw.exe") and "gpt_worker.py" in cl
                if not (is_wv2 or is_py_worker):
                    continue
                before_rss = getattr(p.info.get("memory_info"), "rss", 0) or 0
                h = k32.OpenProcess(0x0100 | 0x0400 | 0x0010, False, int(p.info["pid"]))
                if h:
                    try:
                        psapi.EmptyWorkingSet(h)
                        k32.SetProcessWorkingSetSize(h, empty, empty)
                        if before_rss:
                            try:
                                after_rss = psutil.Process(int(p.info["pid"])).memory_info().rss
                                if before_rss > after_rss:
                                    freed_bytes += (before_rss - after_rss)
                            except Exception:
                                pass
                    finally:
                        k32.CloseHandle(h)
    except Exception:
        pass
    return round(freed_bytes / (1024 * 1024), 1)


def prune_webview_caches(base_dir: Path, deep: bool = False) -> float:
    """Safely prune disposable WebView2 cache folders (never touching Cookies/Local Storage/IndexedDB). Returns MB freed."""
    import shutil
    freed = 0
    targets = ("Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache", "Crashpad")
    if deep:
        targets = targets + ("Cache", "Service Worker\\CacheStorage", "blob_storage")
    try:
        for d in base_dir.glob("webview-data*"):
            if not d.is_dir():
                continue
            for root in (d, d / "EBWebView", d / "EBWebView" / "Default"):
                if not root.is_dir():
                    continue
                for rel in targets:
                    p = root / rel
                    if p.exists() and p.is_dir():
                        try:
                            for f in p.rglob("*"):
                                if f.is_file():
                                    try:
                                        freed += f.stat().st_size
                                    except Exception:
                                        pass
                            shutil.rmtree(p, ignore_errors=True)
                        except Exception:
                            pass
    except Exception:
        pass
    return round(freed / (1024 * 1024), 1)


def js_mem_relief(win: webview.Window | None):
    """Trigger lightweight in-page JS memory relief before suspending a WebView2 worker."""
    if win is None:
        return
    try:
        win.evaluate_js(
            "(() => { try { if (window.__gwbBlobUrls) { window.__gwbBlobUrls.forEach(u => { try { URL.revokeObjectURL(u); } catch(_){} }); window.__gwbBlobUrls = []; } "
            "if (console && console.clear) console.clear(); if (typeof window.gc === 'function') window.gc(); } catch(_) {} })()"
        )
    except Exception:
        pass


def set_wv_mem_state(win: webview.Window | None, low: bool = True, suspend: bool | None = None):
    """Adjust CoreWebView2.MemoryUsageTargetLevel and optionally TrySuspendAsync/Resume on the UI thread."""
    if win is None:
        return
    try:
        native = getattr(win, "native", None)
        if native is None or getattr(native, "IsDisposed", False) or getattr(native, "Disposing", False):
            return

        def _apply():
            try:
                from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel
            except Exception:
                CoreWebView2MemoryUsageTargetLevel = None
            form_hidden = not bool(getattr(native, "Visible", True))
            stack = [native]
            while stack:
                ctrl = stack.pop()
                cw = getattr(ctrl, "CoreWebView2", None)
                if cw is not None:
                    try:
                        if CoreWebView2MemoryUsageTargetLevel is not None:
                            cw.MemoryUsageTargetLevel = (
                                CoreWebView2MemoryUsageTargetLevel.Low
                                if low
                                else CoreWebView2MemoryUsageTargetLevel.Normal
                            )
                        if suspend is False:
                            if getattr(cw, "IsSuspended", False):
                                cw.Resume()
                        elif suspend is True:
                            if form_hidden and not getattr(cw, "IsSuspended", False):
                                cw.TrySuspendAsync()
                    except Exception:
                        pass
                try:
                    for ch in ctrl.Controls:
                        stack.append(ch)
                except Exception:
                    pass

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def _content_js_source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def apply_dark_chrome(win: webview.Window, icon_ico: Path | None = None, toolwindow: bool = False):
    """Apply dark Win11 titlebar + Gemini icon to a WebView2 WinForms window."""
    try:
        native = getattr(win, "native", None)
        if native is None or getattr(native, "IsDisposed", False) or getattr(native, "Disposing", False):
            return

        def _apply():
            hwnd = int(native.Handle.ToInt64())
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            if toolwindow:
                try:
                    native.ShowInTaskbar = False
                except Exception:
                    pass
                ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                u32.SetWindowLongW(wt.HWND(hwnd), -20, (ex & ~0x00040000) | 0x00000080)
            if icon_ico and icon_ico.exists():
                h_sm = u32.LoadImageW(None, str(icon_ico), 1, 16, 16, 0x00000010)
                h_lg = u32.LoadImageW(None, str(icon_ico), 1, 48, 48, 0x00000010)
                if h_sm:
                    u32.SendMessageW(wt.HWND(hwnd), 0x0080, 0, h_sm)
                if h_lg:
                    u32.SendMessageW(wt.HWND(hwnd), 0x0080, 1, h_lg)
            dwm = ctypes.WinDLL("dwmapi")
            dark = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(20), ctypes.byref(dark), ctypes.sizeof(dark))
            cap = ctypes.c_int(0x0017110F)
            dwm.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(35), ctypes.byref(cap), ctypes.sizeof(cap))
            bdr = ctypes.c_int(0x00402F2A)
            dwm.DwmSetWindowAttribute(wt.HWND(hwnd), ctypes.c_uint(34), ctypes.byref(bdr), ctypes.sizeof(bdr))

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def set_wv_stealth(win: webview.Window | None, active: bool):
    """Toggle invisible off-screen Chromium compositor wake mode without stealing focus or flashing onscreen.

    Never uses pywebview's ``w.move()`` / ``w.show()`` because ``w.move()`` forces ``SWP_SHOWWINDOW``
    (e.g. popping back onto ``(100, 100)`` after ``w.hide()``) and ``w.show()`` calls ``Form.Activate()``.
    """
    if win is None:
        return
    try:
        native = getattr(win, "native", None)
        if native is None or getattr(native, "IsDisposed", False) or getattr(native, "Disposing", False):
            return

        def _apply():
            from System.Drawing import Point
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            hwnd = int(native.Handle.ToInt64())
            if active:
                # Hide first so ShowInTaskbar/GWL_EXSTYLE changes never register a taskbar button
                u32.ShowWindow(wt.HWND(hwnd), 0)  # SW_HIDE
                native.Opacity = 0.0
                native.Location = Point(-32000, -32000)
                try:
                    native.ShowInTaskbar = False  # may recreate WinForms Handle
                except Exception:
                    pass
                hwnd = int(native.Handle.ToInt64())
                ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                ex_tool = (ex & ~0x00040000) | 0x00000080
                u32.SetWindowLongW(wt.HWND(hwnd), -20, ex_tool | 0x08000000 | 0x00000020)  # + WS_EX_NOACTIVATE + WS_EX_TRANSPARENT
                u32.SetWindowPos(wt.HWND(hwnd), None, -32000, -32000, 0, 0, 0x0001 | 0x0004 | 0x0010 | 0x0020)
                u32.ShowWindow(wt.HWND(hwnd), 8)  # SW_SHOWNA (compositor active, no focus, no taskbar)
            else:
                u32.ShowWindow(wt.HWND(hwnd), 0)  # SW_HIDE
                native.Visible = False
                native.Hide()
                try:
                    native.ShowInTaskbar = False
                except Exception:
                    pass
                hwnd = int(native.Handle.ToInt64())
                ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
                ex_tool = (ex & ~0x00040000) | 0x00000080
                u32.SetWindowLongW(wt.HWND(hwnd), -20, ex_tool & ~(0x08000000 | 0x00000020))
                u32.SetWindowPos(wt.HWND(hwnd), None, -32000, -32000, 0, 0, 0x0001 | 0x0004 | 0x0010 | 0x0020 | 0x0080)

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def restore_wv_onscreen(win: webview.Window | None, x: int = 100, y: int = 100):
    """Restore a worker window onscreen with full opacity only when explicitly requested by user."""
    if win is None:
        return
    try:
        native = getattr(win, "native", None)
        if native is None or getattr(native, "IsDisposed", False) or getattr(native, "Disposing", False):
            return

        def _apply():
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            try:
                native.ShowInTaskbar = True
            except Exception:
                pass
            hwnd = int(native.Handle.ToInt64())
            ex = u32.GetWindowLongW(wt.HWND(hwnd), -20)
            u32.SetWindowLongW(wt.HWND(hwnd), -20, (ex & ~(0x08000000 | 0x00000020 | 0x00000080)) | 0x00040000)
            native.Opacity = 1.0
            u32.SetWindowPos(wt.HWND(hwnd), None, int(x), int(y), 0, 0, 0x0001 | 0x0004 | 0x0020 | 0x0040)

        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


class _WorkerApi:
    """JS bridge exposed inside hidden Gemini workers and the in-app login window."""

    def __init__(self, engine: "WebViewEngine"):
        self._eng = engine

    def gwb_sleep(self, ms: int) -> bool:
        time.sleep(max(0, min(int(ms or 0), 30000)) / 1000.0)
        return True

    def gwb_trace(self, job_id: str, step: str) -> bool:
        if job_id:
            s = str(step or "")
            if not s.startswith("__GWB_THOUGHT__:"):
                self._eng.log(f"  trace {str(job_id)[:6]} [wv2] {s}")
            try:
                self._eng.server.progress_from_trace(str(job_id), s)
            except Exception:
                pass
        return True

    def gwb_finish(self, job_id: str, payload_json: str) -> bool:
        self._eng._complete_pending(str(job_id or ""), str(payload_json or "{}"))
        return True

    def gwb_tab_event(self, payload_json: str) -> bool:
        """Record interactive Gemini Web tab activity (start/finish/cancel) into Bridge state."""
        try:
            data = payload_json if isinstance(payload_json, dict) else json.loads(str(payload_json or "{}"))
            return bool(self._eng.server.record_tab_event(data))
        except Exception:
            return False

    def gwb_tab_preflight(self, acct: int, prompt_text: str = "", lite: bool = False) -> dict:
        """Run fast local device + memory + host context snapshot so interactive Gemini Web tabs start already grounded."""
        srv = self._eng.server
        mem_ctx = ""
        try:
            if bool(srv.S.settings.get("memory_bridge", True)) and hasattr(srv, "memory_bridge"):
                srv.memory_bridge.maybe_auto_remember(prompt_text, source="tab")
                mem_ctx = srv.memory_bridge.build_prompt_context(prompt_text, max_chars=950)
        except Exception:
            pass
        if not srv.local_tools or not bool(srv.S.settings.get("local_tools", True)):
            if mem_ctx:
                return {"ok": True, "tool": "memory_bridge", "lite": True, "block": f"[GWB_MEMORY_BRIDGE]\n{mem_ctx}"}
            return {"ok": False}
        if lite:
            banner = srv._host_env_banner()
            blk = f"[GWB_HOST_ENV]\n{banner}" + (f"\n\n{mem_ctx}" if mem_ctx else "")
            return {"ok": True, "tool": "host_env", "lite": True, "block": blk}
        t0 = time.perf_counter()
        try:
            snap = srv._run_bridge_skill_tool("gwb_bridge_status", {})
        except Exception as exc:
            snap = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        ms = (time.perf_counter() - t0) * 1000.0
        try:
            dev_out = snap.get("device") if isinstance(snap, dict) and isinstance(snap.get("device"), dict) else snap
            srv._log_tool_exec(int(acct or 0), "gwb_read_device", {}, dev_out if isinstance(dev_out, dict) else {"result": dev_out}, ms)
            srv.record_tab_event({"phase": "tool", "acct": int(acct or 0), "tool": "gwb_read_device"})
        except Exception:
            pass
        raw = json.dumps(snap, ensure_ascii=False, default=str)
        if len(raw) > 5000:
            raw = raw[:5000] + "\n...[dipotong]"
        blk = f"[HASIL TOOL BRIDGE - PC LOKAL (gwb_read_device)]\n{raw}" + (f"\n\n{mem_ctx}" if mem_ctx else "")
        return {
            "ok": True,
            "tool": "gwb_read_device",
            "block": blk,
        }

    def gwb_exec_tools(self, acct: int, response_text: str) -> dict:
        """Execute local gwb_* tool_call blocks emitted inside an interactive Gemini Web window."""
        srv = self._eng.server
        if not srv.local_tools or not bool(srv.S.settings.get("local_tools", True)):
            return {"has_calls": False}
        txt = str(response_text or "")
        allowed_names = srv.local_tools.LOCAL_TOOL_NAMES | {"gwb_bridge_status"}
        calls, _clean = srv.parse_tool_calls(txt, allowed_names)
        if not calls:
            return {"has_calls": False}
        parts = ["[HASIL TOOL BRIDGE - PC LOKAL]"]
        names = []
        for c in calls[:8]:
            fn = c.get("function") or {}
            name = str(fn.get("name") or "")
            if not name:
                continue
            names.append(name)
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            try:
                srv.record_tab_event({"phase": "tool", "acct": int(acct or 0), "tool": name})
            except Exception:
                pass
            t0 = time.perf_counter()
            try:
                out = srv._run_bridge_skill_tool(name, args)
            except Exception as exc:
                out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            ms = (time.perf_counter() - t0) * 1000.0
            try:
                srv._log_tool_exec(int(acct or 0), name, args, out if isinstance(out, dict) else {"result": out}, ms)
            except Exception:
                pass
            raw = json.dumps(out, ensure_ascii=False, default=str)
            if len(raw) > 16000:
                raw = raw[:16000] + "\n...[dipotong]"
            parts.append(f"[TOOL RESULT {name}]\n{raw}")
        parts.append("Gunakan hasil nyata dari PC lokal di atas untuk langsung menjawab pengguna secara jelas. Jangan keluarkan tool_call lagi kecuali masih perlu info PC tambahan.")
        followup = "\n\n".join(parts)
        if len(followup) > 34000:
            followup = followup[:34000] + "\n...[dipotong]"
        return {"has_calls": True, "count": len(names), "names": names, "followup": followup}


class WebViewEngine:
    """Runs Gemini Web tabs inside hidden WebView2 windows + an in-app Google Login window."""

    def __init__(self, content_js_path: Path, icon_ico: Path | None, log_fn, server_mod):
        self.content_js_path = content_js_path
        self.chatgpt_content_js_path = content_js_path.parent / "chatgpt_content.js"
        self.icon_ico = icon_ico
        self.gemini_icon_ico = content_js_path.parent / "icons" / "gemini.ico"
        self.gpt_icon_ico = content_js_path.parent / "icons" / "gpt.ico"
        self.claude_icon_ico = content_js_path.parent / "icons" / "claude.ico"
        self.log = log_fn
        self.server = server_mod

        self.started = threading.Event()
        self._started_at = time.time()
        self.quitting = False
        self.sleeping = False

        self._api = _WorkerApi(self)
        self._global_lock = threading.Lock()
        self._acct_locks: dict[int, threading.Lock] = {}
        self.workers: dict[int, webview.Window] = {}
        self.worker_loaded: dict[int, threading.Event] = {}
        self.busy_accts: set[int] = set()
        self._gpt_locks: dict[int, threading.Lock] = {}
        self.gpt_workers: dict[int, webview.Window] = {}
        self.gpt_worker_loaded: dict[int, threading.Event] = {}
        self.gpt_procs: dict[int, dict] = {}
        self.gpt_busy_accts: set[int] = set()
        self.gpt_needs_login = False
        self.gpt_needs_captcha = False
        # Claude Web: every slot runs in its own worker process (own WebView2 profile)
        self._claude_locks: dict[int, threading.Lock] = {}
        self.claude_procs: dict[int, dict] = {}
        self.claude_busy_accts: set[int] = set()
        self.claude_needs_login = False
        self.claude_needs_captcha = False

        self.login_win: webview.Window | None = None
        self.login_loaded = threading.Event()
        self.login_visible = False
        self.view_wins: dict[str, webview.Window] = {}
        self.view_visible: dict[str, bool] = {}
        self._view_lock = threading.Lock()
        self.needs_login = False
        self.needs_captcha = False
        self._sorry_until = 0.0

        self._pending: dict[str, tuple[threading.Event, dict]] = {}
        self._pending_lock = threading.Lock()
        self._active_runs: dict[int, str] = {}
        self._quota_cache: dict[int, tuple[float, dict]] = {}
        self._quota_retry_at: dict[int, float] = {}

        self._cache_file = self.content_js_path.parent.parent / "accounts_cache.json"
        self.last_worker_use = 0.0
        self._cache_loaded_at = 0.0
        self._last_reg_ok = 0.0
        self._photo_backfilled = False
        self._load_accounts_cache()

    def _load_accounts_cache(self):
        try:
            if not self._cache_file.exists():
                return
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            ts = float(data.get("saved_at") or 0)
            tier_ver = int(data.get("tier_ver") or 0)
            glist = data.get("google_accounts") or []
            accts = data.get("accounts") or {}
            if isinstance(glist, list) and glist:
                if tier_ver < 4:
                    glist = [{**g, "tier": "", "tier_source": ""} if isinstance(g, dict) else g for g in glist]
                self.server.S.google_accounts = glist
                self.needs_login = False
            if isinstance(accts, dict):
                for k, v in accts.items():
                    try:
                        idx = int(k)
                        if isinstance(v, dict):
                            item = {**v, "last_seen": time.time()}
                            if tier_ver < 4:
                                item["tier"] = ""
                            self.server.S.accounts[idx] = item
                            if isinstance(v.get("quota"), dict):
                                self._quota_cache[idx] = (ts or time.time(), v["quota"])
                    except Exception:
                        pass
            self._cache_loaded_at = ts
            if self.server.S.google_accounts and tier_ver >= 4:
                self._last_reg_ok = ts
            gpt_acc = data.get("gpt_account")
            if isinstance(gpt_acc, dict):
                self.server.S.gpt_account.update(gpt_acc)
                self.server.S.gpt_accounts[0] = dict(self.server.S.gpt_account)
            gpt_accts = data.get("gpt_accounts")
            if isinstance(gpt_accts, dict):
                for k, v in gpt_accts.items():
                    try:
                        if isinstance(v, dict):
                            self.server.S.gpt_accounts[int(k)] = dict(v)
                    except Exception:
                        pass
            cl_accts = data.get("claude_accounts")
            if isinstance(cl_accts, dict) and hasattr(self.server.S, "claude_accounts"):
                for k, v in cl_accts.items():
                    try:
                        if isinstance(v, dict):
                            self.server.S.claude_accounts[int(k)] = dict(v)
                    except Exception:
                        pass
        except Exception:
            pass

    def _save_accounts_cache(self):
        try:
            payload = {
                "saved_at": time.time(),
                "tier_ver": 4,
                "google_accounts": self.server.S.google_accounts,
                "accounts": {str(k): v for k, v in self.server.S.accounts.items()},
                "gpt_account": self.server.S.gpt_account,
                "gpt_accounts": {str(k): v for k, v in self.server.S.gpt_accounts.items()},
                "claude_accounts": {str(k): v for k, v in getattr(self.server.S, "claude_accounts", {}).items()},
            }
            import crashguard
            crashguard.atomic_write_json(self._cache_file, payload, indent=None)
        except Exception:
            pass

    def _lock_for(self, acct: int) -> threading.Lock:
        with self._global_lock:
            if acct not in self._acct_locks:
                self._acct_locks[acct] = threading.Lock()
            return self._acct_locks[acct]

    def _complete_pending(self, job_id: str, payload_json: str):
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

    def _on_worker_dead(self, acct: int, win: webview.Window | None, reason: str):
        """Release a crashed worker: fail its active job now instead of waiting out the full timeout."""
        with self._pending_lock:
            run_jid = self._active_runs.pop(acct, None)
            if run_jid:
                entry = self._pending.get(run_jid)
                err = {"id": run_jid, "ok": False, "error": f"worker u{acct} mati ({reason}), coba ulang"}
                if entry is not None:
                    ev, box = entry
                    box["data"] = err
                    ev.set()
        if win is not None and self.workers.get(acct) is win:
            self.workers.pop(acct, None)
            self.worker_loaded.pop(acct, None)
            self.busy_accts.discard(acct)
            threading.Thread(target=self._destroy_win, args=(win,), daemon=True).start()
        self.log(f"wvengine: worker u{acct} dilepas ({reason}), akan dibuat ulang saat request berikutnya")

    def _worker_alive(self, win: webview.Window) -> bool:
        return any(w is win for w in [*self.workers.values(), *self.gpt_workers.values()])

    def _call_any_js(self, win: webview.Window, msg: dict, timeout: float = 900.0, provider: str | None = None):
        jid = msg.get("id") or uuid.uuid4().hex
        msg["id"] = jid
        ev = threading.Event()
        box: dict = {}
        with self._pending_lock:
            self._pending[jid] = (ev, box)
        try:
            set_wv_mem_state(win, low=False, suspend=False)
            is_gpt = (provider == "chatgpt") or any(w is win for w in list(self.gpt_workers.values()))
            if is_gpt:
                self._inject_gpt(win)
            else:
                self._inject(win)
            payload = json.dumps(msg, ensure_ascii=False)
            try:
                ok = win.evaluate_js(f"window.__gwbWvHandle && window.__gwbWvHandle({payload})")
            except Exception as e:
                return {"ok": False, "error": f"gagal evaluasi script WebView2: {e}"}
            if not ok:
                return {"ok": False, "error": "worker script tidak aktif"}
            # Wait in short slices so a worker that died mid-call is noticed quickly.
            deadline = time.time() + timeout
            while not ev.wait(timeout=1.0):
                if time.time() >= deadline:
                    try:
                        win.evaluate_js("window.__gwbWvHandle && window.__gwbWvHandle({type:'GWB_STOP'})")
                    except Exception:
                        pass
                    return {"ok": False, "error": "timeout menunggu WebView2 worker"}
                if not self._worker_alive(win) and not ev.is_set():
                    return {"ok": False, "error": "worker WebView2 mati di tengah proses"}
            return box.get("data")
        finally:
            with self._pending_lock:
                self._pending.pop(jid, None)

    def is_ready(self) -> bool:
        return self.started.is_set() and not self.sleeping

    def browser_mode(self) -> str:
        if self.login_visible or any(self.view_visible.values()):
            return "visible"
        if self.sleeping:
            return "stopped"
        if self.workers and not self.server.S.settings.get("hidden_browser", True):
            return "visible"
        return "hidden"

    def start(self):
        """Called by pywebview once the GUI loop is live."""
        self.started.set()
        if self.server.S.settings.get("engine_mode", "webview2") == "brave":
            self.sleeping = True
            self.log("wvengine: standby (engine aktif: Brave headless)")
        else:
            self.log("wvengine: Edge WebView2 worker aktif (tanpa Brave, hemat RAM)")
        if self.server.S.google_accounts:
            try:
                self.server.hermes_sync.sync(self.server._slot_prefixes(), self.server.PORT, self.log, self.server.base_model_ids(), False)
            except Exception:
                pass
        threading.Thread(target=self._heartbeat_loop, daemon=True, name="gwb-wv-hb").start()

    def _init_worker_webview(self, win: webview.Window, acct: int):
        """Mute worker audio and hook CoreWebView2.ProcessFailed on the WinForms UI thread."""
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
                        props = [
                            ("IsStatusBarEnabled", False),
                            ("IsSwipeNavigationEnabled", False),
                            ("IsPinchZoomEnabled", False),
                            ("AreDefaultScriptDialogsEnabled", False),
                        ]
                        if self.server.S.settings.get("low_ram", True):
                            props.extend([
                                ("IsGeneralAutofillEnabled", False),
                                ("IsBuiltInErrorPageEnabled", False),
                            ])
                        for prop, val in props:
                            try:
                                setattr(st, prop, val)
                            except Exception:
                                pass
                except Exception:
                    pass
                if not getattr(nat, "_gwb_popup_hooked", False):
                    try:
                        def _on_new_win(_sender, args):
                            try:
                                if _is_login_popup(str(getattr(args, "Uri", "") or "")):
                                    return  # allow Google/Apple/Microsoft sign-in popups
                            except Exception:
                                pass
                            try:
                                args.Handled = True
                            except Exception:
                                pass
                        def _on_perm(_sender, args):
                            try:
                                # Deny permission prompts (mic/cam/geo/notif) silently on hidden workers
                                args.Handled = True
                            except Exception:
                                pass
                        cw.NewWindowRequested += _on_new_win
                        cw.PermissionRequested += _on_perm
                        nat._gwb_popup_hooked = True
                    except Exception:
                        pass
                if not getattr(nat, "_gwb_pf_hooked", False):
                    def _on_pf(_sender, args):
                        try:
                            kind = str(getattr(args, "ProcessFailedKind", "unknown"))
                            self.log(f"wvengine: CoreWebView2 worker u{acct} ProcessFailed: {kind}")
                        except Exception:
                            pass
                        # Worker is dead: drop it, fail its waiting job fast, and let the next request rebuild it.
                        try:
                            self._on_worker_dead(acct, win, "browser WebView2 mati")
                            if hasattr(self.server, "S"):
                                self.server.S.running.pop(acct, None)
                        except Exception as e:
                            self.log(f"wvengine: _on_worker_dead u{acct} error: {e!r}")
                    try:
                        cw.ProcessFailed += _on_pf
                        nat._gwb_pf_hooked = True
                    except Exception:
                        pass

            if getattr(nat, "InvokeRequired", False):
                from System import Action
                nat.Invoke(Action(_apply))
            else:
                _apply()
        except Exception as e:
            self.log(f"wvengine: _init_worker_webview u{acct} error: {e!r}")

    def _inject(self, win: webview.Window) -> bool:
        for attempt in range(2):
            try:
                src = _content_js_source(self.content_js_path)
                win.evaluate_js(src)
                return True
            except Exception as e:
                if attempt == 0:
                    time.sleep(0.3)
                    continue
                self.log("wvengine: gagal inject content.js:", repr(e))
                return False

    def _inject_gpt(self, win: webview.Window) -> bool:
        for attempt in range(2):
            try:
                src = _content_js_source(self.chatgpt_content_js_path)
                win.evaluate_js(src)
                return True
            except Exception as e:
                if attempt == 0:
                    time.sleep(0.3)
                    continue
                self.log("wvengine: gagal inject chatgpt_content.js:", repr(e))
                return False

    @staticmethod
    def _is_chatgpt_host(url: str) -> bool:
        try:
            host = urllib.parse.urlsplit(str(url or "")).netloc.lower()
            return host == "chatgpt.com" or host.endswith(".chatgpt.com") or host == "chat.openai.com"
        except Exception:
            return False

    def _gpt_lock_for(self, acct: int) -> threading.Lock:
        with self._global_lock:
            if acct not in self._gpt_locks:
                self._gpt_locks[acct] = threading.Lock()
            return self._gpt_locks[acct]

    def _wait_ready_gpt_tab(self, win: webview.Window, acct: int, timeout: float = 30.0) -> dict:
        t0 = time.time()
        deadline = t0 + timeout
        while time.time() < deadline and not self.quitting:
            url = ""
            try:
                url = win.get_current_url() or ""
            except Exception:
                pass
            if self._is_chatgpt_host(url):
                self._inject_gpt(win)
                try:
                    info = win.evaluate_js("window.__gwbWvHandle ? window.__gwbWvHandle({type:'GWB_PING'}) : null")
                    if isinstance(info, dict):
                        if info.get("challenge"):
                            self.gpt_needs_captcha = True
                            self.gpt_needs_login = False
                            raise RuntimeError("ChatGPT meminta verifikasi Cloudflare — buka tab ChatGPT di aplikasi")
                        if info.get("hasInput") or (info.get("ready") and not info.get("signedOut") and (deadline - time.time() < 2.0)):
                            self.gpt_needs_login = False
                            self.gpt_needs_captcha = False
                            if info.get("hasInput"):
                                self.server.S.gpt_account["logged_in"] = True
                                self.server.S.gpt_account["error"] = ""
                                self.server.S.gpt_account["last_seen"] = time.time()
                                if info.get("tier"):
                                    self.server.S.gpt_account["tier"] = info["tier"]
                                if info.get("currentModel"):
                                    self.server.S.gpt_account["current_model"] = info["currentModel"]
                            return info
                        if info.get("signedOut") and (time.time() - t0 > 4.0):
                            self.gpt_needs_login = True
                            raise RuntimeError("Belum login akun ChatGPT — buka tab ChatGPT di aplikasi untuk login")
                except RuntimeError:
                    raise
                except Exception:
                    pass
            elif ("auth.openai.com" in url or "/auth/login" in url.lower()) and (time.time() - t0 > 3.0):
                self.gpt_needs_login = True
                raise RuntimeError("Belum login akun ChatGPT — buka tab ChatGPT di aplikasi untuk login")
            time.sleep(0.18)
        raise RuntimeError("halaman ChatGPT di WebView2 lambat / belum siap")

    def _ensure_gpt_worker(self, acct: int = 0, target_url: str | None = None, new_chat: bool = False, show: bool = False) -> webview.Window:
        self.started.wait(timeout=15)
        self.last_worker_use = time.time()
        desired = target_url or "https://chatgpt.com/"
        w = self.gpt_workers.get(acct)
        ev = self.gpt_worker_loaded.get(acct)
        created = False

        if w is None:
            ev = threading.Event()
            self.gpt_worker_loaded[acct] = ev
            want_hidden = not show and bool(self.server.S.settings.get("hidden_browser", True))
            w = webview.create_window(
                f"AI Web Bridge · ChatGPT #{acct + 1}",
                url=desired,
                width=1160,
                height=780,
                x=-32000 if want_hidden else 120,
                y=-32000 if want_hidden else 120,
                resizable=True,
                frameless=False,
                on_top=False,
                hidden=want_hidden,
                js_api=self._api,
                background_color="#0c0f12",
            )

            def _on_close(_a=acct, _w=w):
                if self.quitting or getattr(_w, "_gwb_destroying", False):
                    return True
                try:
                    _w.hide()
                    set_wv_mem_state(_w, low=True, suspend=True)
                except Exception:
                    pass
                return False

            def _on_loaded(_a=acct, _w=w, _ev=ev):
                apply_dark_chrome(_w, self.gpt_icon_ico if self.gpt_icon_ico.exists() else self.icon_ico, toolwindow=True)
                self._init_worker_webview(_w, 900 + _a)
                self._inject_gpt(_w)
                _ev.set()

            w.events.before_show += lambda _w=w: (apply_dark_chrome(_w, self.gpt_icon_ico if self.gpt_icon_ico.exists() else self.icon_ico, toolwindow=True), set_wv_mem_state(_w, low=False, suspend=False))
            w.events.closing += _on_close
            w.events.loaded += _on_loaded
            self.gpt_workers[acct] = w
            created = True

        if not created:
            set_wv_mem_state(w, low=False, suspend=False)
            try:
                cur = (w.get_current_url() or "").split("?")[0]
            except Exception:
                cur = ""
            same_base = cur.rstrip("/") == desired.split("?")[0].rstrip("/")
            if new_chat and ("/c/" in cur or not same_base):
                ev.clear()
                w.load_url("https://chatgpt.com/")
            elif (target_url and not same_base) or not self._is_chatgpt_host(cur):
                ev.clear()
                w.load_url(desired)
            if show or not self.server.S.settings.get("hidden_browser", True):
                try:
                    restore_wv_onscreen(w)
                    w.show()
                except Exception:
                    pass
            else:
                try:
                    w.hide()
                except Exception:
                    pass

        ev.wait(timeout=60 if created else 25)
        self._wait_ready_gpt_tab(w, acct, timeout=60 if created else 25)
        return w

    def _procs_for(self, provider: str) -> dict:
        return self.claude_procs if provider == "claude" else self.gpt_procs

    def _reap_orphan_workers(self, provider: str | None = None, slot: int | None = None) -> int:
        """Kill gpt_worker.py processes left over from an earlier bridge session.

        An orphan keeps its WebView2 user-data folder locked, so a fresh worker for the same
        provider/slot fails with 0x8007139F ("Main window failed to start")."""
        try:
            import psutil
        except Exception:
            return 0
        live_tokens = set()
        for pmap in (getattr(self, "gpt_procs", {}) or {}, getattr(self, "claude_procs", {}) or {}):
            for inf in pmap.values():
                if inf and inf.get("token") and inf.get("proc") and inf["proc"].poll() is None:
                    live_tokens.add(str(inf["token"]))
        killed = 0
        me = os.getpid()
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if p.info["pid"] == me:
                    continue
                cl = p.info.get("cmdline") or []
                if not any(str(a).lower().endswith("gpt_worker.py") for a in cl):
                    continue
                def _arg(flag, default=None):
                    return cl[cl.index(flag) + 1] if flag in cl and cl.index(flag) + 1 < len(cl) else default
                if _arg("--token") in live_tokens:
                    continue
                if provider is not None and (_arg("--provider", "chatgpt") != provider):
                    continue
                if slot is not None and str(_arg("--slot")) != str(slot):
                    continue
                for ch in p.children(recursive=True):
                    try:
                        ch.kill()
                    except Exception:
                        pass
                p.kill()
                killed += 1
            except Exception:
                continue
        if killed:
            self.log(f"wvengine: {killed} worker yatim dibersihkan (provider={provider or 'semua'} slot={slot if slot is not None else 'semua'})")
            time.sleep(1.0)
        return killed

    def _ensure_gpt_proc(self, acct: int, show: bool = False, provider: str = "chatgpt") -> dict:
        procs = self._procs_for(provider)
        label = "Claude" if provider == "claude" else "ChatGPT"
        info = procs.get(acct)
        if info and info.get("proc") and info["proc"].poll() is None:
            return info
        if not getattr(self, "_orphans_reaped", False):
            self._orphans_reaped = True
            self._reap_orphan_workers()
        else:
            self._reap_orphan_workers(provider=provider, slot=acct)
        import subprocess
        tok = uuid.uuid4().hex
        worker_py = self.content_js_path.parent.parent / "gpt_worker.py"
        # sys.executable is the "Gemini Web Bridge.exe" launcher in the installed app (it would start a
        # second tray app); always run the worker with the real interpreter from the app's .venv.
        py_exe = sys.executable
        for cand in (worker_py.parent / ".venv" / "Scripts" / "pythonw.exe",
                     worker_py.parent / ".venv" / "Scripts" / "python.exe",
                     Path(getattr(sys, "_base_executable", "") or sys.executable)):
            if cand.is_file() and cand.name.lower().startswith("python"):
                py_exe = str(cand)
                break
        cmd = [py_exe, str(worker_py), "--slot", str(acct), "--token", tok, "--provider", provider]
        if show:
            cmd.append("--show")
        creationflags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=str(worker_py.parent),
            creationflags=creationflags,
        )
        port = 0
        deadline = time.time() + 25.0
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"worker {label} #{acct + 1} gagal dijalankan")
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            try:
                msg = json.loads(line.strip())
                if msg.get("ready") and msg.get("port"):
                    port = int(msg["port"])
                    break
            except Exception:
                pass
        if not port:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise RuntimeError(f"worker {label} #{acct + 1} tidak merespons")
        info = {"proc": proc, "port": port, "token": tok, "shown": bool(show), "last_used": time.time()}
        procs[acct] = info
        return info

    def _call_gpt_proc(self, acct: int, body: dict, timeout: float = 300.0, show: bool = False, provider: str = "chatgpt") -> dict:
        import urllib.request
        cmd_name = body.get("cmd")
        for attempt in range(2):
            info = self._ensure_gpt_proc(acct, show=show, provider=provider)
            info["last_used"] = time.time()
            if cmd_name == "show":
                info["shown"] = True
            elif cmd_name == "hide":
                info["shown"] = False
            req = urllib.request.Request(
                f"http://127.0.0.1:{info['port']}/",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Gwb-Token": info["token"]},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as e:
                if cmd_name != "quit":
                    self.drop_gpt_slot(acct, provider=provider)
                if attempt == 0 and cmd_name not in ("quit", "trim") and isinstance(e, (ConnectionRefusedError, ConnectionResetError, OSError)) and "timed out" not in str(e).lower():
                    self.worker_respawns = int(getattr(self, "worker_respawns", 0)) + 1
                    continue
                return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "worker tidak merespons"}

    def drop_gpt_slot(self, acct: int, provider: str = "chatgpt"):
        info = self._procs_for(provider).pop(acct, None)
        proc = info.get("proc") if info else None
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _start_login_watch(self, provider: str, acct: int, max_s: float = 900.0) -> None:
        """After the user opens a ChatGPT/Claude account window (to sign in), re-probe that slot in the
        background until it reports logged in, so the popup card flips from "Belum login" by itself
        instead of waiting for a manual "Cek"."""
        acct = int(acct)
        key = (provider, acct)
        watching = getattr(self, "_login_watch", None)
        if watching is None:
            watching = self._login_watch = set()
        S = self.server.S
        accounts = S.claude_accounts if provider == "claude" else S.gpt_accounts
        rec = accounts.get(acct) or {}
        if key in watching or (rec.get("logged_in") and (rec.get("email") or rec.get("name"))):
            return
        watching.add(key)

        def _loop():
            try:
                deadline = time.time() + max_s
                time.sleep(8.0)
                while time.time() < deadline and not self.quitting:
                    busy = self.claude_busy_accts if provider == "claude" else self.gpt_busy_accts
                    procs = self._procs_for(provider)
                    # never spawn a worker the user already closed/dropped; slot 0 ChatGPT lives in-process
                    alive = (provider == "chatgpt" and acct <= 0) or acct in procs
                    if not alive:
                        return
                    if acct not in busy:
                        fn = self.refresh_claude_account if provider == "claude" else self.refresh_gpt_account
                        try:
                            res = fn(acct=acct, show=False)
                        except Exception:
                            res = {}
                        if isinstance(res, dict) and res.get("ok") and res.get("logged_in"):
                            try:
                                self.server.log(f"{'Claude' if provider == 'claude' else 'ChatGPT'} #{acct + 1} terdeteksi sudah login: {res.get('email') or res.get('name') or 'ok'}")
                            except Exception:
                                pass
                            return
                    time.sleep(10.0)
            finally:
                watching.discard(key)

        threading.Thread(target=_loop, daemon=True, name=f"gwb-login-watch-{provider}{acct}").start()

    def open_gpt_win(self, acct: int = 0, url: str | None = None):
        acct = int(acct)
        if acct <= 0:
            desired = url or "https://chatgpt.com/"
            self._open_view_window("gpt0", desired, x=140, y=100, reload_if_same=False)
            self._start_login_watch("chatgpt", acct)
            return
        with self._gpt_lock_for(acct):
            self._call_gpt_proc(acct, {"cmd": "show"}, timeout=30.0, show=True)
        self._start_login_watch("chatgpt", acct)

    # ---------------- real plan usage (ChatGPT limits_progress / Claude message_limit) ----------------
    def _store_usage(self, provider: str, acct: int, usage: dict) -> None:
        S = self.server.S
        accounts = S.claude_accounts if provider == "claude" else S.gpt_accounts
        cur = accounts.setdefault(int(acct), {"index": int(acct), "logged_in": True})
        merged = dict(cur.get("usage") or {})
        merged.update({k: v for k, v in usage.items() if v not in (None, "")})
        merged["ts"] = time.time()
        cur["usage"] = merged
        if provider == "chatgpt" and int(acct) == 0 and isinstance(getattr(S, "gpt_account", None), dict):
            S.gpt_account["usage"] = merged
        self._save_accounts_cache()  # quota survives restarts -> account picker stays usage-aware

    def _fetch_usage(self, provider: str, acct: int) -> dict | None:
        """Caller must hold that slot's lock. Never spawns a worker that is not running."""
        acct = int(acct)
        try:
            if provider == "chatgpt" and acct <= 0:
                w = self.gpt_workers.get(0)
                if w is None:
                    return None
                res = self._call_any_js(w, {"type": "GWB_USAGE"}, timeout=25.0, provider="chatgpt")
            else:
                if acct not in self._procs_for(provider):
                    return None
                res = self._call_gpt_proc(acct, {"cmd": "usage"}, timeout=60.0, provider=provider)
            if not (isinstance(res, dict) and res.get("ok")):
                return None
            if provider == "claude":
                u = {"plan_windows": res.get("windows") or []}
                if res.get("live"):
                    u["live"] = res["live"]
            else:
                u = {"features": res.get("features") or [], "blocked": res.get("blocked") or []}
            self._store_usage(provider, acct, u)
            self._usage_at[(provider, acct)] = time.time()
            return u
        except Exception:
            return None

    @property
    def _usage_at(self) -> dict:
        d = getattr(self, "_usage_at_d", None)
        if d is None:
            d = self._usage_at_d = {}
        return d

    def refresh_gpt_account(self, acct: int = 0, show: bool = False) -> dict:
        acct = int(acct)
        with self._gpt_lock_for(acct):
            try:
                if acct <= 0:
                    w = self._ensure_gpt_worker(0, show=show)
                    res = self._call_any_js(w, {"type": "GWB_MODES"}, timeout=20.0, provider="chatgpt")
                else:
                    # worker budget: start 15s + page load ≤35s + ready ≤30s + modes ≤20s
                    res = self._call_gpt_proc(acct, {"cmd": "modes"}, timeout=105.0, show=show)
                if isinstance(res, dict) and res.get("ok"):
                    rec = {
                        "index": acct,
                        "logged_in": bool(res.get("loggedIn")),
                        "email": res.get("email") or "",
                        "name": res.get("name") or "",
                        "tier": res.get("tier") or "",
                        "current_model": res.get("currentModel") or "",
                        "models": res.get("models") or [],
                        "last_seen": time.time(),
                        "error": "",
                    }
                    prev_usage = (self.server.S.gpt_accounts.get(acct) or {}).get("usage")
                    if prev_usage:
                        rec["usage"] = prev_usage
                    self.server.S.gpt_accounts[acct] = rec
                    if acct == 0:
                        self.server.S.gpt_account = dict(rec)
                        self.gpt_needs_login = not bool(res.get("loggedIn"))
                        self.gpt_needs_captcha = False
                    if rec["logged_in"]:
                        self._fetch_usage("chatgpt", acct)
                    self._save_accounts_cache()
                    return {"ok": True, **self.server.S.gpt_accounts.get(acct, rec)}
                err = (res or {}).get("error") or "Gagal memeriksa akun ChatGPT"
                cur = self.server.S.gpt_accounts.setdefault(acct, {"index": acct, "logged_in": False})
                cur["error"] = err
                cur["last_seen"] = time.time()
                if acct == 0:
                    self.server.S.gpt_account["error"] = err
                return {"ok": False, "error": err}
            except Exception as e:
                err = str(e)
                cur = self.server.S.gpt_accounts.setdefault(acct, {"index": acct, "logged_in": False})
                cur["error"] = err
                cur["last_seen"] = time.time()
                if acct == 0:
                    self.server.S.gpt_account["error"] = err
                    self.server.S.gpt_account["last_seen"] = time.time()
                return {"ok": False, "error": err}

    # ---------------- Claude Web (claude.ai) ----------------
    def _claude_lock_for(self, acct: int) -> threading.Lock:
        with self._global_lock:
            if acct not in self._claude_locks:
                self._claude_locks[acct] = threading.Lock()
            return self._claude_locks[acct]

    def open_claude_win(self, acct: int = 0, url: str | None = None):
        # no lock: showing the login window must work while a job runs on that slot
        self._call_gpt_proc(int(acct), {"cmd": "show"}, timeout=30.0, show=True, provider="claude")
        self._start_login_watch("claude", int(acct))

    def refresh_claude_account(self, acct: int = 0, show: bool = False) -> dict:
        acct = int(acct)
        S = self.server.S
        with self._claude_lock_for(acct):
            try:
                res = self._call_gpt_proc(acct, {"cmd": "modes"}, timeout=105.0, show=show, provider="claude")
                if isinstance(res, dict) and res.get("ok"):
                    rec = {
                        "index": acct,
                        "logged_in": bool(res.get("loggedIn")),
                        "email": res.get("email") or "",
                        "name": res.get("name") or "",
                        "tier": res.get("tier") or "",
                        "current_model": res.get("currentModel") or "",
                        "models": res.get("models") or [],
                        "last_seen": time.time(),
                        "error": "",
                    }
                    if not rec["models"] and res.get("menuDbg"):
                        rec["models_dbg"] = res.get("menuDbg")
                    prev_usage = (S.claude_accounts.get(acct) or {}).get("usage")
                    if prev_usage:
                        rec["usage"] = prev_usage
                    S.claude_accounts[acct] = rec
                    self.claude_needs_login = not any(bool(a.get("logged_in")) for a in S.claude_accounts.values())
                    self.claude_needs_captcha = False
                    if rec["logged_in"]:
                        self._fetch_usage("claude", acct)
                    self._save_accounts_cache()
                    return {"ok": True, **S.claude_accounts.get(acct, rec)}
                err = (res or {}).get("error") or "Gagal memeriksa akun Claude"
            except Exception as e:
                err = str(e)
            cur = S.claude_accounts.setdefault(acct, {"index": acct, "logged_in": False})
            cur["error"] = err
            cur["last_seen"] = time.time()
            if "belum login" in err.lower():
                cur["logged_in"] = False
                self.claude_needs_login = True
            if "cloudflare" in err.lower():
                self.claude_needs_captcha = True
            return {"ok": False, "error": err}

    def _submit_claude_job(self, job: dict, timeout: float = 900.0) -> dict:
        kind = job.get("kind", "run")
        acct = int(job.get("account", 0))
        self.sleeping = False
        self.server.S.sleeping = False
        self.claude_busy_accts.add(acct)
        try:
            with self._claude_lock_for(acct):
                show = not bool(self.server.S.settings.get("hidden_browser", True))
                cmd = {"modes": "modes", "chats": "chats", "delchats": "delchats"}.get(kind, "run")
                res = self._call_gpt_proc(acct, {
                    "id": job.get("id"),
                    "cmd": cmd,
                    "chatUrl": job.get("chatUrl"),
                    "newChat": bool(job.get("newChat")),
                    "text": job.get("text") or "",
                    "mode": job.get("mode"),
                    "images": job.get("images") or [],
                    "cids": job.get("cids") or [],
                    "limit": job.get("limit") or 200,
                    "noThoughtMs": job.get("noThoughtMs") or 65000,
                    "timeout": timeout,
                }, timeout=timeout + 15.0, show=show, provider="claude")
                if not isinstance(res, dict):
                    res = {"ok": False, "error": "respons worker Claude tidak valid"}
                if res.get("signedOut"):
                    self.claude_needs_login = True
                    self.server.S.claude_accounts.setdefault(acct, {"index": acct})["logged_in"] = False
                if res.get("challenge"):
                    self.claude_needs_captcha = True
                if isinstance(res.get("msgLimit"), dict):
                    self._store_usage("claude", acct, {"live": res["msgLimit"]})
                res["id"] = job.get("id")
                return res
        except Exception as e:
            return {"id": job.get("id"), "ok": False, "error": str(e)}
        finally:
            self.claude_busy_accts.discard(acct)
            self.last_worker_use = time.time()
            self.server.S.last_poll = self.last_worker_use
            if kind == "run" and self.server.S.settings.get("low_ram", True):
                if self._ram_profile() == "ultra":
                    self.drop_gpt_slot(acct, provider="claude")
                elif not self.claude_busy_accts:
                    threading.Timer(2.0, lambda: (not self.claude_busy_accts) and trim_process_ws(include_wv2=True)).start()

    @staticmethod
    def _is_gemini_host(url: str) -> bool:
        try:
            host = urllib.parse.urlsplit(str(url or "")).netloc.lower()
            return host == "gemini.google.com" or host.endswith(".gemini.google.com")
        except Exception:
            return False

    @staticmethod
    def _is_sorry_url(url: str) -> bool:
        low = str(url or "").lower()
        return "google.com/sorry" in low

    def _wait_ready_tab(self, win: webview.Window, acct: int, timeout: float = 25.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline and not self.quitting:
            url = ""
            try:
                url = win.get_current_url() or ""
            except Exception:
                pass
            if self._is_sorry_url(url):
                self.needs_captcha = True
                self.needs_login = False
                self._sorry_until = time.time() + 180
                raise RuntimeError("Google meminta verifikasi CAPTCHA (google.com/sorry) — buka tab Gemini di aplikasi untuk menyelesaikan")
            if "accounts.google.com" in url:
                self.needs_login = True
                raise RuntimeError(f"akun u{acct} belum login — klik Login Akun di aplikasi")
            if self._is_gemini_host(url):
                self._inject(win)
                try:
                    info = win.evaluate_js("window.__gwbWvHandle ? window.__gwbWvHandle({type:'GWB_PING'}) : null")
                    if isinstance(info, dict) and info.get("ready"):
                        if info.get("signedOut"):
                            self.needs_login = True
                            raise RuntimeError(f"akun u{acct} belum login di Gemini")
                        if info.get("hasInput") or (deadline - time.time() < 6.0):
                            self.needs_login = False
                            self.needs_captcha = False
                            self._sorry_until = 0.0
                            dom_tier = str(info.get("tier") or "").lower().strip()
                            if dom_tier in ("ultra", "pro", "plus", "free"):
                                a_rec = self.server.S.accounts.get(acct)
                                if isinstance(a_rec, dict):
                                    a_rec["tier"] = dom_tier
                                for g_rec in self.server.S.google_accounts or []:
                                    if isinstance(g_rec, dict) and int(g_rec.get("index", -1)) == int(acct):
                                        g_rec["tier"] = dom_tier
                                        g_rec["tier_source"] = "dom"
                            return info
                except RuntimeError:
                    raise
                except Exception:
                    pass
            time.sleep(0.12)
        raise RuntimeError("halaman Gemini di WebView2 lambat / belum siap")

    def _destroy_win(self, w: webview.Window | None):
        if w is None:
            return
        try:
            setattr(w, "_gwb_destroying", True)
        except Exception:
            pass
        try:
            w.hide()
        except Exception:
            pass
        try:
            w.destroy()
        except Exception:
            pass

    def _ensure_worker(self, acct: int, target_url: str | None = None, new_chat: bool = False, show: bool = False, has_images: bool = False) -> webview.Window:
        # one creator per account: startup account-refresh and a job used to build two windows at once
        locks = self.__dict__.setdefault("_worker_locks", {})
        lk = locks.setdefault(acct, threading.RLock())
        with lk:
            return self._ensure_worker_locked(acct, target_url, new_chat, show, has_images)

    def _ensure_worker_locked(self, acct: int, target_url: str | None = None, new_chat: bool = False, show: bool = False, has_images: bool = False) -> webview.Window:
        self.started.wait(timeout=15)
        self.last_worker_use = time.time()
        desired = target_url or f"https://gemini.google.com/u/{acct}/app"
        w = self.workers.get(acct)
        ev = self.worker_loaded.get(acct)
        created = False

        if w is None:
            ev = threading.Event()
            self.worker_loaded[acct] = ev
            want_hidden = not show and bool(self.server.S.settings.get("hidden_browser", True))
            w = webview.create_window(
                f"Gemini Worker u{acct}",
                url=desired,
                width=1160,
                height=780,
                x=-32000 if want_hidden else 100,
                y=-32000 if want_hidden else 100,
                resizable=True,
                frameless=False,
                on_top=False,
                hidden=want_hidden,
                js_api=self._api,
                background_color="#0f1117",
            )

            def _on_close(_a=acct, _w=w):
                if self.quitting or getattr(_w, "_gwb_destroying", False):
                    return True
                try:
                    _w.hide()
                    set_wv_mem_state(_w, low=True, suspend=True)
                except Exception:
                    pass
                return False

            def _on_loaded(_a=acct, _w=w, _ev=ev):
                gem_ico = self.gemini_icon_ico if self.gemini_icon_ico.exists() else self.icon_ico
                apply_dark_chrome(_w, gem_ico, toolwindow=True)
                self._init_worker_webview(_w, _a)
                self._inject(_w)
                _ev.set()

            w.events.before_show += lambda _w=w: (apply_dark_chrome(_w, self.gemini_icon_ico if self.gemini_icon_ico.exists() else self.icon_ico, toolwindow=True), set_wv_mem_state(_w, low=False, suspend=False))
            w.events.closing += _on_close
            w.events.loaded += _on_loaded
            self.workers[acct] = w
            created = True

        if not created:
            set_wv_mem_state(w, low=False, suspend=False)
            try:
                cur = (w.get_current_url() or "").split("?")[0]
            except Exception:
                cur = ""
            same_base = cur.rstrip("/") == desired.split("?")[0].rstrip("/")
            if new_chat:
                try:
                    resp_cnt = int(w.evaluate_js("document.querySelectorAll('model-response').length") or 0)
                except Exception:
                    resp_cnt = 1
                if (not same_base or resp_cnt > 0) and not getattr(self, "_recreating", False):
                    # Reused dirty chat tabs in WebView2 can drop clicks or retain stale Angular bindings.
                    self.workers.pop(acct, None)
                    self.worker_loaded.pop(acct, None)
                    self._destroy_win(w)
                    self._recreating = True
                    try:
                        return self._ensure_worker_locked(acct, target_url, new_chat, show, has_images)
                    finally:
                        self._recreating = False
            elif (target_url and not same_base) or ("gemini.google.com" not in cur):
                ev.clear()
                w.load_url(desired)
            if show or not self.server.S.settings.get("hidden_browser", True):
                try:
                    restore_wv_onscreen(w)
                    w.show()
                except Exception:
                    pass
            else:
                try:
                    w.hide()
                except Exception:
                    pass

        cold = created
        t0 = time.time()
        got = ev.wait(timeout=60 if cold else 25)
        ev_names = {n: getattr(w.events, n).is_set() for n in ("shown", "loaded", "_pywebviewready") if hasattr(w.events, n)}
        self.log(f"wvengine: worker u{acct} {'baru' if cold else 'lama'} loaded={got} {time.time()-t0:.1f}s events={ev_names}")
        try:
            self._wait_ready_tab(w, acct, timeout=60 if cold else 25)
        except Exception as e:
            el = str(e).lower()
            if any(k in el for k in ("belum login", "sorry", "captcha")) or getattr(self, "_recreating", False):
                raise
            # dead/half-started WebView2 window (e.g. "Main window failed to start"): rebuild once
            self.log(f"wvengine: worker u{acct} tidak siap ({e!r}) -> dibuat ulang")
            self.workers.pop(acct, None)
            self.worker_loaded.pop(acct, None)
            self._destroy_win(w)
            time.sleep(1.5)
            self._recreating = True
            try:
                return self._ensure_worker_locked(acct, target_url, new_chat, show)
            finally:
                self._recreating = False
        return w

    def _call_async_js(self, win: webview.Window, msg: dict, timeout: float = 900.0) -> dict:
        res = self._call_any_js(win, msg, timeout=timeout)
        return res if isinstance(res, dict) else {"ok": False, "error": "hasil worker kosong", "raw": res}

    def _resolve_media_with_cookies(self, win: webview.Window, items: list[dict]) -> list[dict]:
        import base64
        out = []
        cookie_hdr = ""
        try:
            cookies = win.get_cookies()
            pairs = []
            for c in cookies or []:
                for k, v in c.items():
                    pairs.append(f"{k}={v.value}")
            cookie_hdr = "; ".join(pairs)
        except Exception:
            pass
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get("data") or not it.get("url"):
                out.append(it)
                continue
            try:
                hdrs = {"User-Agent": "Mozilla/5.0"}
                if cookie_hdr:
                    hdrs["Cookie"] = cookie_hdr
                got = None
                for u in self._media_url_variants(win, it["url"]):
                    req = urllib.request.Request(u, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=60) as r:
                        raw = r.read(60 * 1024 * 1024)
                        ct = (r.headers.get("Content-Type") or "").split(";")[0].strip()
                    if raw and "html" not in ct.lower() and not raw[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
                        got = {**it, "mime": ct or it.get("mime") or "", "data": base64.b64encode(raw).decode("ascii")}
                        break
                    self.log(f"wvengine: media {u[:90]} -> {ct or '?'} (bukan file media, coba varian lain)")
                if got:
                    out.append(got)
                    continue
                self.log("wvengine: media hanya dapat halaman login:", str(it.get("url", ""))[:120])
            except Exception as e:
                self.log("wvengine: fetch media gagal:", str(it.get("url", ""))[:80], repr(e))
            out.append(it)
        return out

    def _media_url_variants(self, win, url: str) -> list[str]:
        """Same URL plus authuser=N of the worker's account (multi-login: default authuser=0 gets the wrong session)."""
        import re as _re
        acct = None
        try:
            m = _re.search(r"/u/(\d+)/", win.get_current_url() or "")
            acct = m.group(1) if m else None
        except Exception:
            pass
        out = [url]
        if acct is not None and "authuser=" not in url:
            out.append(url + ("&" if "?" in url else "?") + f"authuser={acct}")
        return out

    def health_snapshot(self) -> dict:
        return {
            "gemini_workers": len(self.workers),
            "gpt_workers": len(self.gpt_procs),
            "claude_workers": len(self.claude_procs),
            "busy_gemini": len(self.busy_accts),
            "busy_gpt": len(self.gpt_busy_accts),
            "busy_claude": len(self.claude_busy_accts),
            "respawns": int(getattr(self, "worker_respawns", 0)),
            "uptime_s": round(time.time() - getattr(self, "_started_at", time.time()), 1),
            "memory_mb": self.memory_mb(),
        }

    def memory_mb(self) -> float:
        now = time.time()
        cache = getattr(self, "_mem_cache", None)
        if cache and (now - cache[0]) < 2.0:
            return cache[1]
        try:
            _, cur_mb = self.server._wv_runtime_metrics(self)
            val = round(float(cur_mb or 0.0), 1)
        except Exception:
            val = 0.0
        self._mem_cache = (now, val)
        return val

    def _ram_profile(self) -> str:
        if not self.server.S.settings.get("low_ram", True):
            return "balanced"
        p = str(self.server.S.settings.get("ram_profile", "eco") or "eco").lower()
        return p if p in ("balanced", "eco", "ultra") else "eco"

    def _effective_park_after_s(self) -> int:
        prof = self._ram_profile()
        cfg = int(self.server.S.settings.get("park_after_s", 0) or 0)
        if cfg > 0:
            return cfg
        return {"balanced": 600, "eco": 180, "ultra": 45}.get(prof, 180)

    def _trim_idle_workers(self, keep_acct: int | None = None, force: bool = False):
        if not force and not self.server.S.settings.get("low_ram", True):
            return
        prof = self._ram_profile()
        removed = False
        for a in list(self.workers.keys()):
            if (keep_acct is None or a != keep_acct) and a not in self.busy_accts:
                w = self.workers.pop(a, None)
                self.worker_loaded.pop(a, None)
                if w is not None:
                    js_mem_relief(w)
                    self._destroy_win(w)
                    removed = True
        for a, w in list(self.gpt_workers.items()):
            if a not in self.gpt_busy_accts:
                if prof == "ultra" or force:
                    self.gpt_workers.pop(a, None)
                    self.gpt_worker_loaded.pop(a, None)
                    js_mem_relief(w)
                    self._destroy_win(w)
                    removed = True
                else:
                    try:
                        js_mem_relief(w)
                        w.hide()
                        set_wv_mem_state(w, low=True, suspend=True)
                    except Exception:
                        pass
        for prov, pool, busy in (("chatgpt", self.gpt_procs, self.gpt_busy_accts), ("claude", self.claude_procs, self.claude_busy_accts)):
            for a in list(pool.keys()):
                if a in busy:
                    continue
                if not force and pool.get(a, {}).get("shown"):
                    continue
                if prof == "ultra" or force:
                    self.drop_gpt_slot(a, provider=prov)
                    removed = True
                else:
                    try:
                        r_trim = self._call_gpt_proc(a, {"cmd": "trim"}, timeout=4.0, provider=prov)
                        if isinstance(r_trim, dict) and r_trim.get("shown") is False:
                            pool[a]["shown"] = False
                    except Exception:
                        pass
        if removed or force:
            trim_process_ws(include_wv2=True)

    def drop_worker(self, acct: int):
        """Close and release a removed account's WebView2 worker/view windows."""
        w = self.workers.pop(acct, None)
        self.worker_loaded.pop(acct, None)
        if w is not None:
            self._destroy_win(w)
        vw = self.view_wins.pop(acct, None)
        self.view_visible.pop(acct, None)
        if vw is not None:
            self._destroy_win(vw)
        if w is not None or vw is not None:
            trim_process_ws()

    def _window_title(self, url: str | None = None) -> str:
        import re as _re
        u = str(url or "")
        if self._is_chatgpt_host(u) or "auth.openai.com" in u.lower():
            return "AI Web Bridge · ChatGPT"
        m = _re.search(r"/u/(\d+)(?:/|$|\?)", u)
        if m:
            idx = int(m.group(1))
            em = (self.server.S.accounts.get(idx) or {}).get("email") or next(
                (g.get("email") for g in (self.server.S.google_accounts or []) if int(g.get("index", -1)) == idx),
                None,
            )
            if em:
                return f"AI Web Bridge · Gemini ({em})"
        return "AI Web Bridge"

    def _bring_front(self, w: webview.Window):
        try:
            native = getattr(w, "native", None)
            if native is None:
                return
            def _do():
                try:
                    import System.Windows.Forms as wf
                    if native.WindowState == wf.FormWindowState.Minimized:
                        native.WindowState = wf.FormWindowState.Normal
                    native.Show()
                    native.BringToFront()
                    native.Activate()
                except Exception:
                    pass
                try:
                    hwnd = int(native.Handle.ToInt64())
                    u32 = ctypes.WinDLL("user32", use_last_error=True)
                    u32.ShowWindow(wt.HWND(hwnd), 9)  # SW_RESTORE
                    u32.SetForegroundWindow(wt.HWND(hwnd))
                except Exception:
                    pass
            if getattr(native, "InvokeRequired", False):
                from System import Action
                native.Invoke(Action(_do))
            else:
                _do()
        except Exception:
            pass

    def _open_view_window(self, key: str, url: str, x: int | None = None, y: int | None = None, reload_if_same: bool = False):
        self.started.wait(timeout=15)
        self.sleeping = False
        self.server.S.sleeping = False
        title = self._window_title(url)
        with self._view_lock:
            w = self.view_wins.get(key)
            if w is None:
                kw = {}
                if x is not None and y is not None:
                    kw["x"] = int(x)
                    kw["y"] = int(y)
                w = webview.create_window(
                    title,
                    url=url,
                    width=980,
                    height=720,
                    resizable=True,
                    frameless=False,
                    on_top=False,
                    hidden=False,
                    js_api=self._api,
                    background_color="#0f1117",
                    **kw,
                )

                def _on_close(_w=w, _k=key):
                    if self.quitting or getattr(_w, "_gwb_destroying", False):
                        return True
                    self.view_visible[_k] = False
                    if _k == "login":
                        self.login_visible = False
                    elif _k.startswith("u"):
                        try:
                            self.server.S.tab_jobs.pop(int(_k[1:]), None)
                        except Exception:
                            pass
                    try:
                        _w.hide()
                        set_wv_mem_state(_w, low=True, suspend=True)
                    except Exception:
                        pass
                    def _after_view_close():
                        self.refresh_accounts(fresh=True)
                        if self.server.S.settings.get("low_ram", True) and not self.busy_accts:
                            self._trim_idle_workers(None)
                        trim_process_ws()
                    threading.Thread(target=_after_view_close, daemon=True).start()
                    return False

                def _ico_for_key(_k: str):
                    if _k.startswith("gpt") and self.gpt_icon_ico.exists():
                        return self.gpt_icon_ico
                    if _k.startswith("claude") and self.claude_icon_ico.exists():
                        return self.claude_icon_ico
                    return self.gemini_icon_ico if self.gemini_icon_ico.exists() else self.icon_ico

                def _on_loaded(_w=w, _k=key):
                    apply_dark_chrome(_w, _ico_for_key(_k), toolwindow=False)
                    self._bring_front(_w)
                    if _k == "login":
                        self.login_loaded.set()
                    try:
                        cur = _w.get_current_url() or ""
                    except Exception:
                        cur = ""
                    try:
                        _w.set_title(self._window_title(cur or url))
                    except Exception:
                        pass
                    if self._is_gemini_host(cur):
                        self.needs_captcha = False
                        self._sorry_until = 0.0
                        self._inject(_w)
                        if bool(self.server.S.settings.get("local_tools", True)):
                            try:
                                _w.evaluate_js("window.__gwbSetInteractive && window.__gwbSetInteractive(true)")
                            except Exception:
                                pass
                        threading.Thread(target=lambda: self.refresh_accounts(fresh=True, source_win=_w), daemon=True).start()

                w.events.before_show += lambda _w=w, _k=key: (apply_dark_chrome(_w, _ico_for_key(_k), toolwindow=False), set_wv_mem_state(_w, low=False, suspend=False))
                w.events.closing += _on_close
                w.events.loaded += _on_loaded
                self.view_wins[key] = w
                self.view_visible[key] = True
                if key == "login":
                    self.login_win = w
                    self.login_visible = True
                self._bring_front(w)
                return

            self.view_visible[key] = True
            if key == "login":
                self.login_visible = True
            set_wv_mem_state(w, low=False, suspend=False)
            try:
                w.set_title(title)
            except Exception:
                pass
            try:
                cur = (w.get_current_url() or "").split("?")[0]
            except Exception:
                cur = ""
            cur_clean = cur.rstrip("/")
            target_clean = url.split("?")[0].rstrip("/")
            has_chat_target = bool(re.search(r"/app/[0-9a-f]{8,}", target_clean, re.I))
            if reload_if_same or not cur_clean or (key != "login" and f"/{key}/" not in cur_clean) or (has_chat_target and cur_clean != target_clean):
                w.load_url(url)
            try:
                if x is not None and y is not None:
                    w.move(int(x), int(y))
                w.show()
                apply_dark_chrome(w, self.icon_ico, toolwindow=False)
                self._bring_front(w)
                if bool(self.server.S.settings.get("local_tools", True)):
                    try:
                        self._inject(w)
                        w.evaluate_js("window.__gwbSetInteractive && window.__gwbSetInteractive(true)")
                    except Exception:
                        pass
            except Exception:
                pass

    def open_account_win(self, acct: int, stagger_idx: int = 0, url: str | None = None):
        """Open/focus a dedicated WebView2 window for slot account *acct*, tracking its active/latest session."""
        a = int(acct)
        target = str(url or "").strip()
        w_work = self.workers.get(a)
        if w_work is not None:
            try:
                live = (w_work.get_current_url() or "").split("?")[0].strip()
                if re.search(r"/app/[0-9a-f]{8,}", live, re.I):
                    target = live
            except Exception:
                pass
        if not re.search(r"/app/[0-9a-f]{8,}", target, re.I):
            try:
                fn = getattr(self.server, "latest_chat_url", None)
                if callable(fn):
                    target = fn(a)
            except Exception:
                pass
        if not target:
            target = f"https://gemini.google.com/u/{a}/app"
        x = 70 + (stagger_idx % 5) * 44
        y = 40 + (stagger_idx % 5) * 34
        self._open_view_window(f"u{a}", target, x=x, y=y, reload_if_same=False)

    def open_login(self, url: str | None = None):
        """Show the in-app Gemini / Account window inside the app (no Brave)."""
        target = url or "https://accounts.google.com/AddSession?continue=https%3A%2F%2Fgemini.google.com%2Fapp"
        self._open_view_window("login", target, reload_if_same=True)

    def set_hidden_mode(self, hidden: bool):
        if hidden:
            for k, w in list(self.view_wins.items()):
                if self.view_visible.get(k):
                    try:
                        w.hide()
                        set_wv_mem_state(w, low=True, suspend=True)
                    except Exception:
                        pass
                    self.view_visible[k] = False
            self.login_visible = False
            for w in list(self.workers.values()):
                try:
                    w.hide()
                    set_wv_mem_state(w, low=True, suspend=True)
                except Exception:
                    pass
            for w in list(self.gpt_workers.values()):
                try:
                    w.hide()
                    set_wv_mem_state(w, low=True, suspend=True)
                except Exception:
                    pass
            for prov_name, procs_map in (("chatgpt", self.gpt_procs), ("claude", self.claude_procs)):
                for a, info in list(procs_map.items()):
                    if info and info.get("proc") and info["proc"].poll() is None:
                        try:
                            self._call_gpt_proc(a, {"cmd": "hide"}, timeout=5.0, show=False, provider=prov_name)
                        except Exception:
                            pass
            trim_process_ws()
        else:
            # Reveal active worker or open Gemini/Login window cleanly inside the app
            if self.workers:
                for w in list(self.workers.values()):
                    try:
                        set_wv_mem_state(w, low=False, suspend=False)
                        restore_wv_onscreen(w)
                        w.show()
                    except Exception:
                        pass
            elif self.view_wins:
                for k, w in list(self.view_wins.items()):
                    try:
                        set_wv_mem_state(w, low=False, suspend=False)
                        w.show()
                        self.view_visible[k] = True
                        if k == "login":
                            self.login_visible = True
                        self._bring_front(w)
                    except Exception:
                        pass
            else:
                self.open_login("https://gemini.google.com/u/0/app")

    def wake(self, show: bool = False):
        if self.server.S.settings.get("engine_mode", "webview2") == "brave":
            return
        self.sleeping = False
        self.server.S.sleeping = False
        self.server.S.last_poll = time.time()
        if show:
            self.set_hidden_mode(False)
        else:
            self.set_hidden_mode(True)
            threading.Thread(target=lambda: self.refresh_accounts(fresh=False), daemon=True).start()

    def sleep_all(self, reason: str = "manual"):
        self.sleeping = True
        self.server.S.sleeping = True
        for k in list(self.view_wins.keys()):
            self._destroy_win(self.view_wins.pop(k, None))
            self.view_visible.pop(k, None)
        if self.login_win is not None:
            self._destroy_win(self.login_win)
            self.login_win = None
            self.login_visible = False
        for a in list(self.workers.keys()):
            w = self.workers.pop(a, None)
            self.worker_loaded.pop(a, None)
            self._destroy_win(w)
        for a in list(self.gpt_workers.keys()):
            w = self.gpt_workers.pop(a, None)
            self.gpt_worker_loaded.pop(a, None)
            self._destroy_win(w)
        for a in list(self.gpt_procs.keys()):
            self.drop_gpt_slot(a)
        for a in list(self.claude_procs.keys()):
            if a not in self.claude_busy_accts:
                self.drop_gpt_slot(a, provider="claude")
        freed_cache = prune_webview_caches(self.content_js_path.parent.parent, deep=(self._ram_profile() == "ultra"))
        freed_ws = trim_process_ws(include_wv2=True)
        self.log(f"wvengine: worker ditidurkan ({reason}, cache -{freed_cache} MB, ws -{freed_ws} MB)")

    @staticmethod
    def _quota_reset_passed(q: dict | None, now: float | None = None) -> bool:
        """True if any quota item's reset timestamp has already passed."""
        if not isinstance(q, dict):
            return False
        ts_now = time.time() if now is None else now
        for it in q.get("items") or []:
            if isinstance(it, dict):
                rs = it.get("reset")
                if isinstance(rs, (int, float)) and rs > 0 and ts_now >= float(rs) + 5:
                    return True
        return False

    def _query_slot_quota(self, w_fallback: webview.Window | None, acct: int) -> dict | None:
        """Query qpEbW quota for *acct* using its own live worker or a fallback worker."""
        w_acct = self.workers.get(acct)
        if w_acct is not None and self.worker_loaded.get(acct):
            msg = {"type": "GWB_QUOTA"}
            target = w_acct
        elif w_fallback is not None:
            msg = {"type": "GWB_QUOTA", "account": int(acct)}
            target = w_fallback
        else:
            return None
        q_res = self._call_async_js(target, msg, timeout=15)
        if isinstance(q_res, dict) and ("items" in q_res or "ok" in q_res):
            return q_res
        return None

    def _refresh_slot_quotas(self, w_fallback: webview.Window | None, target_accts: list[int], fresh: bool = False) -> bool:
        """Refresh missing, stale, or reset-expired quotas for *target_accts*."""
        updated = False
        now = time.time()
        seen: set[int] = set()
        for raw_a in target_accts:
            a = int(raw_a)
            if a in seen:
                continue
            seen.add(a)
            if a in self.busy_accts:
                continue
            cached = self._quota_cache.get(a)
            prev_acct = self.server.S.accounts.get(a) or {}
            prev_q = prev_acct.get("quota") or (cached[1] if cached else None)
            expired = self._quota_reset_passed(prev_q, now)
            bad_prev = not (isinstance(prev_q, dict) and prev_q.get("items"))
            stale = (not cached) or bad_prev or (now - cached[0] > 600) or (fresh and now - cached[0] > 60)
            if not (expired or stale):
                continue
            if not fresh and now < self._quota_retry_at.get(a, 0.0):
                continue
            if updated:
                time.sleep(0.35)
            q_res = self._query_slot_quota(w_fallback, a)
            if isinstance(q_res, dict) and not q_res.get("items") and isinstance(prev_q, dict) and prev_q.get("items"):
                # a failed read must not wipe a good reading: keep the last real numbers, retry soon
                self.log(f"kuota u{a} gagal dibaca ({q_res.get('error') or 'kosong'}), pakai angka terakhir")
                self._quota_retry_at[a] = now + 45.0
                continue
            if q_res is not None:
                self._quota_cache[a] = (now, q_res)
                if self._quota_reset_passed(q_res, now):
                    # Gemini's backend hasn't rolled over the timestamp yet; back off 60s
                    self._quota_retry_at[a] = now + 60.0
                else:
                    self._quota_retry_at.pop(a, None)
                if q_res != prev_acct.get("quota"):
                    self.log(f"kuota u{a}:", json.dumps(q_res, ensure_ascii=False)[:500])
                if a in self.server.S.accounts:
                    self.server.S.accounts[a]["quota"] = q_res
                    self.server.S.accounts[a]["last_seen"] = now
                updated = True
            else:
                self._quota_retry_at[a] = now + 60.0
        return updated

    def refresh_expired_quotas(self):
        """Background check: refresh quotas for any slot whose reset time has passed or is missing."""
        if getattr(self, "_quota_refreshing", False):
            return
        if (
            self.sleeping
            or self.quitting
            or not self.started.is_set()
            or self.needs_login
            or self.needs_captcha
            or time.time() < self._sorry_until
            or self.server.S.settings.get("engine_mode", "webview2") == "brave"
            or not self.server.S.google_accounts
        ):
            return
        self._quota_refreshing = True
        try:
            self._refresh_expired_quotas_inner()
        finally:
            self._quota_refreshing = False

    def _refresh_expired_quotas_inner(self):
        now = time.time()
        slots = [int(a) for a in (self.server.slots() or [])]
        need: list[int] = []
        for a in slots:
            if a in self.busy_accts or now < self._quota_retry_at.get(a, 0.0):
                continue
            cached = self._quota_cache.get(a)
            q = (self.server.S.accounts.get(a) or {}).get("quota") or (cached[1] if cached else None)
            # also retry failed/empty readings ({"ok": false, ...}), not just missing ones
            if q is None or not (isinstance(q, dict) and q.get("items")) or self._quota_reset_passed(q, now):
                need.append(a)
        if not need:
            return
        spawned_here = False
        w = next((self.workers.get(a) for a in need if a in self.workers and self.worker_loaded.get(a)), None)
        if w is None:
            w = next((wk for a, wk in self.workers.items() if self.worker_loaded.get(a)), None)
        if w is None and self._ram_profile() == "ultra":
            return
        try:
            if w is None:
                spawned_here = True
                with self._lock_for(need[0]):
                    w = self._ensure_worker(need[0], show=not self.server.S.settings.get("hidden_browser", True))
                self._inject(w)
            if self._refresh_slot_quotas(w, need, fresh=True):
                self._save_accounts_cache()
        except Exception:
            for a in need:
                self._quota_retry_at[a] = time.time() + 60.0
        finally:
            if spawned_here and w is not None and self.server.S.settings.get("hidden_browser", True) and not self.busy_accts:
                try:
                    w.hide()
                    set_wv_mem_state(w, low=True, suspend=True)
                except Exception:
                    pass
                trim_process_ws()

    def refresh_accounts(self, fresh: bool = False, source_win: webview.Window | None = None):
        if self.sleeping or self.quitting or not self.started.is_set() or self.server.S.settings.get("engine_mode", "webview2") == "brave":
            return
        if source_win is None and time.time() < self._sorry_until:
            return
        if not fresh and source_win is None and not self.needs_login and not self.needs_captcha and self.server.S.google_accounts:
            if time.time() - self._last_reg_ok < 1800:
                return
        spawned_here = False
        try:
            slots = self.server.slots()
            primary = slots[0] if slots else 0
            w = source_win or self.workers.get(primary) or (next(iter(self.workers.values())) if self.workers else None)
            if w is None:
                spawned_here = True
                with self._lock_for(primary):
                    w = self._ensure_worker(primary, show=not self.server.S.settings.get("hidden_browser", True))
            cur = ""
            try:
                cur = w.get_current_url() or ""
            except Exception:
                pass
            if self._is_sorry_url(cur):
                self.needs_captcha = True
                self.needs_login = False
                self._sorry_until = time.time() + 180
                self.log(f"wvengine refresh: Google meminta CAPTCHA ({cur[:100]}) -> pertahankan cache akun")
                return
            if not self._is_gemini_host(cur):
                self.log(f"wvengine refresh: URL bukan gemini ({cur[:120]})")
                if "accounts.google.com" in cur:
                    self.needs_login = True
                return

            self.server.S.last_poll = time.time()
            self._inject(w)

            ping = w.evaluate_js("window.__gwbWvHandle ? window.__gwbWvHandle({type:'GWB_PING'}) : null")
            if isinstance(ping, dict) and ping.get("ready") and not ping.get("signedOut") and ping.get("email"):
                self.needs_login = False
                acct = int(ping.get("account", primary))
                prev = self.server.S.accounts.get(acct, {})
                em = ping.get("email") or prev.get("email")
                if em and em != prev.get("email"):
                    self.log(f"akun u{acct} terdeteksi: {em}")
                now = time.time()
                self.server.S.accounts[acct] = {
                    "email": em,
                    "url": cur,
                    "last_seen": now,
                    "tier": ping.get("tier") or prev.get("tier") or "",
                    "quota": prev.get("quota"),
                }
                self._refresh_slot_quotas(w, [acct], fresh=fresh)

            raw_list = self._call_any_js(w, {"type": "GWB_ACCOUNTS"}, timeout=20)
            if isinstance(raw_list, list) and raw_list:
                self.needs_login = False
                self._last_reg_ok = time.time()
                desc = [(g.get("index"), g.get("email"), g.get("key"), g.get("tier")) for g in raw_list if isinstance(g, dict)]
                if desc != getattr(self.server.S, "_last_gacc", None):
                    self.server.S._last_gacc = desc
                    self.log("akun Google di WebView2:", desc)
                prev_photos = {int(x.get("index", -1)): str(x.get("photo") or "") for x in (self.server.S.google_accounts or []) if isinstance(x, dict)}
                prev_tiers = {int(x.get("index", -1)): (str(x.get("tier") or ""), str(x.get("tier_source") or "")) for x in (self.server.S.google_accounts or []) if isinstance(x, dict)}
                live_ping_acct = int(ping.get("account", -1)) if isinstance(ping, dict) and ping.get("email") else -1
                live_ping_tier = str(ping.get("tier") or "").lower().strip() if live_ping_acct >= 0 else ""
                new_glist = []
                for g in raw_list:
                    if not isinstance(g, dict):
                        continue
                    idx = int(g.get("index", 0))
                    gt = str(g.get("tier") or "")
                    gsrc = str(g.get("tier_source") or "html")
                    if idx == live_ping_acct and live_ping_tier in ("ultra", "pro", "plus", "free"):
                        gt, gsrc = live_ping_tier, "dom"
                    elif gsrc != "dom" and prev_tiers.get(idx, ("", ""))[1] == "dom" and prev_tiers[idx][0]:
                        gt, gsrc = prev_tiers[idx]
                    new_glist.append({
                        "index": idx,
                        "email": str(g.get("email", "")),
                        "name": str(g.get("name") or ""),
                        "photo": str(g.get("photo") or prev_photos.get(idx, "")),
                        "tier": gt,
                        "tier_source": gsrc,
                    })
                self.server.S.google_accounts = new_glist
                self._photo_backfilled = True
                for g in self.server.S.google_accounts:
                    a = self.server.S.accounts.get(g["index"])
                    if a is not None and not a.get("email"):
                        a["email"] = g["email"]
                    elif a is None and g["email"]:
                        self.server.S.accounts[g["index"]] = {
                            "email": g["email"],
                            "url": f"https://gemini.google.com/u/{g['index']}/app",
                            "last_seen": time.time(),
                            "quota": (self._quota_cache.get(g["index"]) or (0, None))[1],
                        }
                # Resolve real rendered Angular DOM tiers for any slot missing live 'dom' detection
                if fresh or any(g.get("email") and g.get("tier_source") != "dom" for g in self.server.S.google_accounts):
                    for g in self.server.S.google_accounts:
                        idx = int(g.get("index", 0))
                        if not g.get("email") or g.get("tier_source") == "dom" or idx in self.busy_accts:
                            continue
                        try:
                            with self._lock_for(idx):
                                wi = self._ensure_worker(idx, show=not self.server.S.settings.get("hidden_browser", True))
                                pinfo = self._wait_ready_tab(wi, idx, timeout=14.0)
                            dtier = str((pinfo or {}).get("tier") or "").lower().strip()
                            if dtier in ("ultra", "pro", "plus", "free"):
                                g["tier"] = dtier
                                g["tier_source"] = "dom"
                                if idx in self.server.S.accounts:
                                    self.server.S.accounts[idx]["tier"] = dtier
                            if self.server.S.settings.get("low_ram", True) and len(self.workers) > 1 and idx != primary and idx not in self.busy_accts:
                                wk_rm = self.workers.pop(idx, None)
                                self.worker_loaded.pop(idx, None)
                                if wk_rm is not None:
                                    self._destroy_win(wk_rm)
                        except Exception:
                            pass
                self._refresh_slot_quotas(w, slots, fresh=fresh)
                self._save_accounts_cache()
                try:
                    self.server.sync_slots_to_detected()
                except Exception:
                    pass
                try:
                    self.server.hermes_sync.sync(self.server._slot_prefixes(), self.server.PORT, self.log, self.server.base_model_ids(), False)
                except Exception:
                    pass
            elif isinstance(raw_list, list):
                self.log(f"wvengine refresh: GWB_ACCOUNTS kosong (cur={cur[:90]}, ping={ping})")
                if not isinstance(ping, dict) or ping.get("signedOut") or not ping.get("email"):
                    self.needs_login = True
                    self.server.S.google_accounts = []
                    self.server.S.accounts.clear()
            else:
                self.log(f"wvengine refresh: GWB_ACCOUNTS gagal ({raw_list}) -> pertahankan cache")
        except Exception as e:
            if "sorry" in str(e).lower() or "captcha" in str(e).lower():
                self.log(f"wvengine refresh: {e}")
                self.needs_captcha = True
                self.needs_login = False
            elif "belum login" in str(e):
                self.log(f"wvengine refresh: {e}")
                self.needs_login = True
            else:
                self.log("wvengine refresh error:", repr(e))
        finally:
            if spawned_here and w is not None and self.server.S.settings.get("hidden_browser", True) and not self.busy_accts:
                try:
                    w.hide()
                    set_wv_mem_state(w, low=True, suspend=True)
                except Exception:
                    pass
                trim_process_ws()

    def _heartbeat_loop(self):
        time.sleep(1.2)
        cache_fresh = bool(self.server.S.google_accounts) and (time.time() - self._cache_loaded_at < 86400)
        last_reg = time.time() if cache_fresh else 0.0
        suspended_once = False
        prewarmed_once = False
        prewarm_after = time.time() + 2.5
        trim_process_ws()
        while not self.quitting:
            try:
                if not self.sleeping and self.server.S.settings.get("engine_mode", "webview2") != "brave":
                    now = time.time()
                    self.server.S.last_poll = now
                    if not self.server.S.google_accounts and not self.needs_captcha and not self.needs_login and (now - last_reg > 1800):
                        last_reg = now
                        self.refresh_accounts(fresh=False)
                        suspended_once = False
                    elif not self._photo_backfilled and self.server.S.google_accounts and any(not g.get("photo") for g in self.server.S.google_accounts) and not self.needs_captcha and not self.needs_login:
                        self._photo_backfilled = True
                        self.refresh_accounts(fresh=True)
                    else:
                        self.refresh_expired_quotas()
                    ram_now = self.memory_mb()
                    sys_low_now = False
                    try:
                        import psutil
                        vm = psutil.virtual_memory()
                        sys_low_now = (vm.available < 1.5 * 1024**3) or (vm.percent >= 85.0)
                    except Exception:
                        pass
                    lim_cfg = int(self.server.S.settings.get("ram_limit_mb", 600) or 0)
                    has_ram_headroom = (not sys_low_now) and (lim_cfg <= 0 or ram_now <= 0 or (ram_now + 160) < lim_cfg)
                    if (
                        not prewarmed_once
                        and now >= prewarm_after
                        and has_ram_headroom
                        and not self.workers
                        and not self.busy_accts
                        and self.server.S.google_accounts
                        and not self.needs_captcha
                        and not self.needs_login
                    ):
                        prewarmed_once = True
                        try:
                            cands = self.server.pick_account("gemini-pro", None)
                            warm_acct = int(cands[0]) if cands else 0
                        except Exception:
                            warm_acct = int(self.server.S.google_accounts[0].get("index", 0) or 0)
                        try:
                            self.log(f"wvengine: pre-warm worker u{warm_acct} (mode standby)")
                            self._ensure_worker(warm_acct)
                        except Exception as e:
                            self.log(f"wvengine: pre-warm u{warm_acct} dilewati: {e!r}")
                    park_s = self._effective_park_after_s()
                    for prov, pool, busy in (("chatgpt", self.gpt_procs, self.gpt_busy_accts), ("claude", self.claude_procs, self.claude_busy_accts)):
                        if self.server.S.settings.get("low_ram", True):
                            for a, rec in list(pool.items()):
                                if a not in busy and not rec.get("shown") and (now - float(rec.get("last_used") or now) > park_s):
                                    self.drop_gpt_slot(a, provider=prov)
                                    self.log(f"wvengine: worker {prov} #{a + 1} dilepas otomatis (idle >{park_s}d)")
                    if self.workers and not self.busy_accts and (now - self.last_worker_use > park_s):
                        if self.server.S.settings.get("low_ram", True):
                            self._trim_idle_workers(None)
                            self.log(f"wvengine: worker idle diparkir (>{park_s}d)")
                            suspended_once = True
                        elif not suspended_once:
                            for w in list(self.workers.values()):
                                try:
                                    js_mem_relief(w)
                                    w.hide()
                                    set_wv_mem_state(w, low=True, suspend=True)
                                except Exception:
                                    pass
                            trim_process_ws(include_wv2=True)
                            suspended_once = True
                    # Memory watchdog: auto-trim if total bridge+WV2 RAM exceeds ram_limit_mb or system RAM < 15%
                    if self.server.S.settings.get("low_ram", True) and not self.busy_accts and not self.gpt_busy_accts and not self.claude_busy_accts and (now - getattr(self, "_last_watchdog_ts", 0.0) > 30.0):
                        self._last_watchdog_ts = now
                        try:
                            lim_mb = int(self.server.S.settings.get("ram_limit_mb", 600) or 0)
                            if self._ram_profile() == "ultra" and lim_mb > 380:
                                lim_mb = 380
                            _, cur_mb = self.server._wv_runtime_metrics(self)
                            sys_low = False
                            try:
                                import psutil
                                vm = psutil.virtual_memory()
                                sys_low = (vm.available < 1.5 * 1024**3) or (vm.percent >= 85.0)
                            except Exception:
                                pass
                            if (lim_mb > 0 and cur_mb > lim_mb) or sys_low:
                                self._trim_idle_workers(None)
                                freed = trim_process_ws(include_wv2=True)
                                self.server._record_ram_trim(cur_mb, max(0.0, cur_mb - freed))
                                if freed > 1.0 or (now - getattr(self, "_last_watchdog_log_ts", 0.0) > 180.0):
                                    self._last_watchdog_log_ts = now
                                    self.log(f"wvengine: watchdog hemat RAM aktif ({cur_mb:.0f} MB, batas {lim_mb} MB / sys_low={sys_low})")
                        except Exception:
                            pass
                else:
                    time.sleep(1.0)
                    continue
            except Exception:
                pass
            time.sleep(5.0)

    def submit_job(self, job: dict, timeout: float = 900.0) -> dict:
        kind = job.get("kind", "run")
        provider = str(job.get("provider") or "gemini").lower()
        acct = int(job.get("account", 0))
        if kind == "cmd":
            cmd = str(job.get("cmd") or "")
            if cmd == "GWB_GPT_OPEN":
                self.open_gpt_win(acct=acct, url=job.get("url"))
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_GPT_REFRESH":
                return {"id": job.get("id"), **self.refresh_gpt_account(acct=acct, show=bool(job.get("show")))}
            if cmd == "GWB_GPT_STOP":
                self.gpt_busy_accts.discard(acct)
                if acct <= 0:
                    w = self.gpt_workers.get(acct)
                    if w is not None:
                        self._call_any_js(w, {"type": "GWB_STOP"}, timeout=4)
                else:
                    self._call_gpt_proc(acct, {"cmd": "stop"}, timeout=5.0)
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_GPT_DROP":
                self.drop_gpt_slot(acct)
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_CLAUDE_OPEN":
                self.open_claude_win(acct=acct, url=job.get("url"))
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_CLAUDE_REFRESH":
                return {"id": job.get("id"), **self.refresh_claude_account(acct=acct, show=bool(job.get("show")))}
            if cmd == "GWB_CLAUDE_STOP":
                self.claude_busy_accts.discard(acct)
                if acct in self.claude_procs:
                    self._call_gpt_proc(acct, {"cmd": "stop"}, timeout=5.0, provider="claude")
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_CLAUDE_DROP":
                self.drop_gpt_slot(acct, provider="claude")
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_REGISTER":
                self.refresh_accounts(fresh=bool(job.get("fresh")))
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_ADD_ACCOUNT":
                self.server.S.settings["removed_slots"] = []
                self.open_login("https://accounts.google.com/AddSession?continue=https%3A%2F%2Fgemini.google.com%2Fapp")
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_OPEN":
                if job.get("focus"):
                    self.open_account_win(acct, url=job.get("url"))
                else:
                    with self._lock_for(acct):
                        self._ensure_worker(acct, show=False)
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_SWAP":
                fr = job.get("from")
                if fr is not None and int(fr) in self.workers:
                    w_old = self.workers.pop(int(fr), None)
                    self.worker_loaded.pop(int(fr), None)
                    self._destroy_win(w_old)
                with self._lock_for(int(job.get("to") or 0)):
                    self._ensure_worker(int(job.get("to") or 0), show=False)
                threading.Thread(target=lambda: self.refresh_accounts(fresh=True), daemon=True).start()
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_STOP":
                w = self.workers.get(acct)
                with self._pending_lock:
                    run_jid = self._active_runs.pop(acct, None)
                    if run_jid:
                        ev = self._pending.get(run_jid)
                        self._results[run_jid] = {"id": run_jid, "ok": False, "cancelled": True, "error": "Dibatalkan manual oleh pengguna"}
                        if ev is not None:
                            ev.set()
                self.busy_accts.discard(acct)
                if w is not None:
                    self._call_any_js(w, {"type": "GWB_STOP"}, timeout=4)
                return {"id": job.get("id"), "ok": True}
            if cmd == "GWB_OPEN_ALL":
                slots = [int(a) for a in (self.server.slots() or [0, 1, 2])]
                def _open_all():
                    for idx, a in enumerate(slots):
                        if self.quitting:
                            return
                        self.open_account_win(a, stagger_idx=idx)
                        time.sleep(0.18)
                threading.Thread(target=_open_all, daemon=True, name="gwb-open-all").start()
                return {"id": job.get("id"), "ok": True, "count": len(slots)}
            return {"id": job.get("id"), "ok": False, "error": f"unknown cmd: {cmd}"}

        if kind == "reload":
            for w in list(self.workers.values()):
                self._inject(w)
            self.refresh_accounts(fresh=True)
            return {"id": job.get("id"), "ok": True}

        if provider == "chatgpt":
            return self._submit_gpt_job(job, timeout=timeout)
        if provider == "claude":
            return self._submit_claude_job(job, timeout=timeout)

        self.sleeping = False
        self.server.S.sleeping = False
        self.busy_accts.add(acct)
        if kind == "run":
            with self._pending_lock:
                self._active_runs[acct] = str(job.get("id") or "")
        try:
            with self._lock_for(acct):
                show = not bool(self.server.S.settings.get("hidden_browser", True))
                if kind == "run":
                    self.server.set_progress(acct, "Membuka Gemini", "Memuat halaman…", "prep")
                w = self._ensure_worker(
                    acct,
                    target_url=None if kind in ("chats", "delchats") else job.get("chatUrl"),
                    new_chat=False if kind in ("chats", "delchats") else bool(job.get("newChat")),
                    show=show,
                    has_images=bool(job.get("images")),
                )
                if kind in ("chats", "delchats"):
                    msg = {"id": job.get("id"), "type": "GWB_CHATS" if kind == "chats" else "GWB_DELCHATS",
                           "limit": job.get("limit") or 200, "cids": job.get("cids") or []}
                elif kind == "modes":
                    msg = {"id": job.get("id"), "type": "GWB_MODES"}
                else:
                    msg = {
                        "id": job.get("id"),
                        "type": "GWB_RUN",
                        "text": job.get("text") or "",
                        "mode": job.get("mode"),
                        "images": job.get("images") or [],
                        "noThoughtMs": job.get("noThoughtMs") or 65000,
                    }
                # Any attachment upload (image/PDF/TXT/ZIP/video/audio) relies on DOM upload timers and
                # preview hydration that Edge WebView2 throttles when hidden; use zero-opacity off-screen stealth.
                stealth = (not show) and bool(job.get("images"))
                if stealth:
                    try:
                        set_wv_stealth(w, True)
                        self.log(f"wvengine: worker u{acct} mode stealth transparan (lampiran)")
                    except Exception as e:
                        self.log("wvengine: gagal mode stealth:", repr(e))
                try:
                    # Gemini worker: must get content.js, never the ChatGPT adapter (it hijacks __gwbWvHandle)
                    res = self._call_any_js(w, msg, timeout=timeout, provider="gemini")
                finally:
                    if stealth:
                        try:
                            set_wv_stealth(w, False)
                        except Exception:
                            pass
                if not isinstance(res, dict):
                    res = {"ok": False, "error": "respons worker tidak valid"}
                err_l = str(res.get("error") or "").lower()
                if (kind == "run" and not res.get("ok") and not res.get("cancelled") and not stealth
                        and ("kotak ketik gemini tidak ditemukan" in err_l or "tombol kirim tidak aktif" in err_l)):
                    # the prompt was never sent (no input box / send disabled after a stopped reply): rebuild this
                    # worker on the same chat and retry once here instead of failing the account over
                    self.log(f"wvengine: u{acct} {err_l[:60]} -> worker dibuat ulang & dicoba lagi di akun yang sama")
                    self.server.set_progress(acct, "Memulihkan Gemini", "Halaman macet, memuat ulang & mencoba lagi…", "prep")
                    w_bad = self.workers.pop(acct, None)
                    self.worker_loaded.pop(acct, None)
                    self._destroy_win(w_bad)
                    w = self._ensure_worker(
                        acct, target_url=job.get("chatUrl"), new_chat=bool(job.get("newChat")),
                        show=show, has_images=False,
                    )
                    res = self._call_any_js(w, dict(msg, id=f"{msg.get('id')}r"), timeout=timeout, provider="gemini")
                    if not isinstance(res, dict):
                        res = {"ok": False, "error": "respons worker tidak valid"}
                    if res.get("ok"):
                        self.log(f"wvengine: u{acct} pulih setelah worker dibuat ulang")
                if isinstance(res.get("media"), list) and res["media"]:
                    self.server.set_progress(acct, "Mengunduh media hasil", "Menyimpan gambar / audio / file dari Gemini…", "media")
                    res["media"] = self._resolve_media_with_cookies(w, res["media"])
                if kind == "run" and res.get("ok"):
                    cu = str(res.get("chatUrl") or "").split("?")[0].strip()
                    if cu:
                        try:
                            fn = getattr(self.server, "note_bridge_chat", None)
                            if callable(fn):
                                fn(acct, cu)
                        except Exception:
                            pass
                        if re.search(r"/app/[0-9a-f]{8,}", cu, re.I) and self.view_visible.get(f"u{acct}"):
                            vw = self.view_wins.get(f"u{acct}")
                            if vw is not None:
                                try:
                                    vurl = (vw.get_current_url() or "").split("?")[0].strip()
                                    if not re.search(r"/app/[0-9a-f]{8,}", vurl, re.I):
                                        vw.load_url(cu)
                                except Exception:
                                    pass
                    try:
                        now_q = time.time()
                        c_q = self._quota_cache.get(acct)
                        prev_q = (self.server.S.accounts.get(acct) or {}).get("quota") or (c_q[1] if c_q else None)
                        # every finished run spends quota: re-read it so the ring stays accurate (20s debounce)
                        if not c_q or (now_q - c_q[0] > 20) or self._quota_reset_passed(prev_q, now_q):
                            def _bg_quota(_acct=acct, _w=w, _now=now_q):
                                try:
                                    with self._lock_for(_acct):
                                        if self.quitting or self.sleeping or self.workers.get(_acct) is not _w:
                                            return
                                        q_now = self._query_slot_quota(_w, _acct)
                                        old_q = (self.server.S.accounts.get(_acct) or {}).get("quota") or {}
                                        if isinstance(q_now, dict) and not q_now.get("items") and old_q.get("items"):
                                            q_now = None  # failed read: keep last good numbers
                                        if q_now is not None:
                                            self._quota_cache[_acct] = (_now, q_now)
                                            if _acct in self.server.S.accounts:
                                                self.server.S.accounts[_acct]["quota"] = q_now
                                                self.server.S.accounts[_acct]["last_seen"] = _now
                                            self._save_accounts_cache()
                                except Exception:
                                    pass
                            threading.Thread(target=_bg_quota, daemon=True, name=f"gwb-quota-u{acct}").start()
                    except Exception:
                        pass
                res["id"] = job.get("id")
                if kind == "run" and not res.get("ok"):
                    self.log(f"wvengine: reset worker u{acct} setelah gagal ({res.get('error', '')[:80]})")
                    w_bad = self.workers.pop(acct, None)
                    self.worker_loaded.pop(acct, None)
                    self._destroy_win(w_bad)
                return res
        except Exception as e:
            msg_err = str(e)
            if "no longer valid" in msg_err or "ProcessFailed" in msg_err:
                w_dead = self.workers.pop(acct, None)
                self.worker_loaded.pop(acct, None)
                self._destroy_win(w_dead)
            return {"id": job.get("id"), "ok": False, "error": msg_err}
        finally:
            self.busy_accts.discard(acct)
            self.last_worker_use = time.time()
            self.server.S.last_poll = self.last_worker_use
            if kind == "run":
                self._trim_idle_workers(acct)
                if self.server.S.settings.get("low_ram", True) and not self.busy_accts:
                    threading.Timer(2.0, lambda: (not self.busy_accts) and trim_process_ws(include_wv2=True)).start()

    def _submit_gpt_job(self, job: dict, timeout: float = 900.0) -> dict:
        kind = job.get("kind", "run")
        acct = int(job.get("account", 0))
        self.sleeping = False
        self.server.S.sleeping = False
        self.gpt_busy_accts.add(acct)
        try:
            with self._gpt_lock_for(acct):
                show = not bool(self.server.S.settings.get("hidden_browser", True))
                if acct >= 1:
                    res = self._call_gpt_proc(acct, {
                        "id": job.get("id"),
                        "cmd": {"modes": "modes", "chats": "chats", "delchats": "delchats"}.get(kind, "run"),
                        "chatUrl": job.get("chatUrl"),
                        "newChat": bool(job.get("newChat")),
                        "text": job.get("text") or "",
                        "mode": job.get("mode"),
                        "images": job.get("images") or [],
                        "cids": job.get("cids") or [],
                        "limit": job.get("limit") or 200,
                        "noThoughtMs": job.get("noThoughtMs") or 65000,
                        "timeout": timeout,
                    }, timeout=timeout + 15.0, show=show)
                    if not isinstance(res, dict):
                        res = {"ok": False, "error": "respons worker ChatGPT tidak valid"}
                    if kind == "run" and res.get("ok") and time.time() - self._usage_at.get(("chatgpt", acct), 0) > 120:
                        self._fetch_usage("chatgpt", acct)
                    res["id"] = job.get("id")
                    return res
                w = self._ensure_gpt_worker(
                    acct,
                    target_url=None if kind in ("chats", "modes", "delchats") else job.get("chatUrl"),
                    new_chat=False if kind in ("chats", "modes", "delchats") else bool(job.get("newChat")),
                    show=show,
                )
                if kind == "modes":
                    msg = {"id": job.get("id"), "type": "GWB_MODES"}
                elif kind == "chats":
                    msg = {"id": job.get("id"), "type": "GWB_CHATS", "limit": job.get("limit") or 200}
                elif kind == "delchats":
                    msg = {"id": job.get("id"), "type": "GWB_DELCHATS", "cids": job.get("cids") or []}
                else:
                    msg = {
                        "id": job.get("id"),
                        "type": "GWB_RUN",
                        "text": job.get("text") or "",
                        "mode": job.get("mode"),
                        "images": job.get("images") or [],
                        "noThoughtMs": job.get("noThoughtMs") or 65000,
                    }
                res = self._call_any_js(w, msg, timeout=timeout, provider="chatgpt")
                if not isinstance(res, dict):
                    res = {"ok": False, "error": "respons worker ChatGPT tidak valid"}
                if isinstance(res.get("media"), list) and res["media"]:
                    res["media"] = self._resolve_media_with_cookies(w, res["media"])
                if kind == "run" and res.get("ok") and time.time() - self._usage_at.get(("chatgpt", acct), 0) > 120:
                    self._fetch_usage("chatgpt", acct)
                res["id"] = job.get("id")
                return res
        except Exception as e:
            return {"id": job.get("id"), "ok": False, "error": str(e)}
        finally:
            self.gpt_busy_accts.discard(acct)
            self.last_worker_use = time.time()
            self.server.S.last_poll = self.last_worker_use
            if kind == "run" and self.server.S.settings.get("low_ram", True):
                if self._ram_profile() == "ultra" and acct >= 1:
                    self.drop_gpt_slot(acct, provider="chatgpt")
                elif not self.gpt_busy_accts:
                    threading.Timer(2.0, lambda: (not self.gpt_busy_accts) and trim_process_ws(include_wv2=True)).start()

    def shutdown(self):
        self.quitting = True
        self.sleeping = True
        for w in [self.login_win, *self.view_wins.values(), *self.workers.values(), *self.gpt_workers.values()]:
            self._destroy_win(w)
        self.workers.clear()
        self.gpt_workers.clear()
        for a in list(self.claude_procs.keys()):
            self.drop_gpt_slot(a, provider="claude")
        self.view_wins.clear()
        self.view_visible.clear()
        self.login_win = None

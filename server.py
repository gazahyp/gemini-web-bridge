"""AI Web Bridge v2 — OpenAI-compatible API that drives your real gemini.google.com tabs in Brave.

Hermes -> POST http://127.0.0.1:38480/v1/chat/completions
       -> job queue -> Brave extension (long-poll) -> Gemini tab for account /u/N/ -> types prompt, reads answer
       -> tool_call blocks parsed back into OpenAI tool_calls.

Models:  gemini-web (auto: sticky per conversation, round-robin + failover across logged-in accounts)
         gemini-web-u0 / gemini-web-u1 / gemini-web-u2 (pin to Google account index /u/N/)
Conversation continuity: each Hermes conversation is mapped to one Gemini chat; follow-up turns only send
the new messages (tool results / user turns). If history diverges, a fresh Gemini chat gets the full transcript.
"""
from __future__ import annotations

import asyncio
import contextvars
import atexit
import base64
import ctypes
import hashlib
import io
import json
import mimetypes
import zipfile
import os
import platform
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import autobrave
import brain
import connectivity
import crashguard
import hermes_sync
import local_tools
import memory_bridge
import skills_bridge
import updater
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse

HERE = Path(__file__).resolve().parent
PORT = int(os.getenv("GEMINI_BRIDGE_PORT", "38480"))
JOB_TIMEOUT = float(os.getenv("GEMINI_BRIDGE_JOB_TIMEOUT", "900"))
ACCOUNTS_MAX = 10  # Google authuser indices u0..u9
DEFAULT_ALIAS = "gemini-web"

app = FastAPI(title="AI Web Bridge v2")


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)
    try:
        brain.observe(" ".join(str(x) for x in a))
    except Exception:
        pass


# ============================================================== extension link state
class State:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.pending: dict[str, asyncio.Future] = {}
        self.accounts: dict[int, dict] = {}  # idx -> {email, url, last_seen}
        self.last_poll = 0.0
        self.busy: dict[int, asyncio.Lock] = {}
        self.cooldown: dict[int, float] = PersistCooldown("gemini")  # idx -> until ts (rate-limited), kept across restarts
        self.rr = 0
        self.convs: list[dict] = load_convs()  # {hashes, account, chat_url, ts}
        self.inflight: dict[int, int] = {}  # idx -> count of sessions currently claiming this account
        self.tab_jobs: dict[int, dict] = {}  # idx -> {stage, detail, phase, ts} from interactive Gemini tabs
        saved_act = _load_activity()
        self.activity: list[dict] = saved_act["activity"]  # newest last, max 60
        self.tool_logs: list[dict] = saved_act["tool_logs"]  # newest last, max 40 (gwb_* internal executions)
        self.stats: dict[int, dict] = saved_act["stats"]  # idx -> {ok, fail, tools, chars_in, chars_out, day}
        self.running: dict[int, float] = {}  # idx -> started ts
        self.progress: dict[int, dict] = {}  # idx -> {stage, detail, phase, ts}
        self.job_acct: dict[str, int] = {}  # job_id -> acct
        self.job_sinks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Queue, dict]] = {}  # job_id -> SSE sink
        self.stream_sinks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue, dict]] = {}  # acct -> SSE sink
        self.settings = load_settings()
        self.google_accounts: list[dict] = []  # all Google accounts signed in to Brave (ListAccounts)
        self.gpt_account: dict = {
            "logged_in": False, "email": "", "name": "", "tier": "",
            "current_model": "", "models": [], "last_seen": 0.0, "error": "",
        }
        self.gpt_accounts: dict[int, dict] = {0: dict(self.gpt_account)}
        self.gpt_cooldown: dict[int, float] = PersistCooldown("gpt")
        self.gpt_running: dict[int, float] = {}
        self.gpt_progress: dict[int, dict] = {}
        self.gpt_acct_stats: dict[int, dict] = {}
        self.gpt_rr = 0
        self.gpt_stats: dict = {"ok": 0, "fail": 0, "chars_in": 0, "chars_out": 0}
        # Claude Web (claude.ai): same shape as the ChatGPT state above (prefix "claude_")
        self.claude_account: dict = dict(self.gpt_account)
        self.claude_accounts: dict[int, dict] = {0: dict(self.gpt_account)}
        self.claude_cooldown: dict[int, float] = PersistCooldown("claude")
        self.claude_running: dict[int, float] = {}
        self.claude_progress: dict[int, dict] = {}
        self.claude_acct_stats: dict[int, dict] = {}
        self.claude_rr = 0
        self.claude_stats: dict = {"ok": 0, "fail": 0, "chars_in": 0, "chars_out": 0}
        self.last_activity = time.time()
        self.sleeping = False
        self.ram_stats: dict = {"peak_mb": 0.0, "last_freed_mb": 0.0, "total_freed_mb": 0.0, "trim_count": 0, "last_trim_ts": 0.0}


def _record_ram_trim(before_mb: float, after_mb: float) -> float:
    freed = max(0.0, round(before_mb - after_mb, 1))
    S.ram_stats["peak_mb"] = max(float(S.ram_stats.get("peak_mb") or 0.0), before_mb, after_mb)
    S.ram_stats["last_freed_mb"] = freed
    S.ram_stats["total_freed_mb"] = round(float(S.ram_stats.get("total_freed_mb") or 0.0) + freed, 1)
    S.ram_stats["trim_count"] = int(S.ram_stats.get("trim_count") or 0) + 1
    S.ram_stats["last_trim_ts"] = time.time()
    return freed


SETTINGS_FILE = HERE / "settings.json"
DEFAULT_SETTINGS = {"mode": "auto", "enabled": {"0": True, "1": True, "2": True}, "paused": False,
                    "account_efforts": {},
                    "preset_mode": "balanced", "compact_threshold": 14000, "no_thought_timeout_s": 45,
                    "cooldown_min": 30, "pin_tabs": True, "slots": [0], "gpt_slots": [0], "claude_slots": [0], "slots_manual": False,
                    "removed_slots": [], "hidden_browser": True, "auto_brave": True, "low_ram": True, "ram_profile": "eco",
                    "ram_limit_mb": 600, "park_after_s": 0, "idle_sleep_min": 5,
                    "engine_mode": "webview2",
                    "obsidian_skills": True, "memory_bridge": True, "lan_access": False, "lan_token": "",
                    "local_tools": True, "auto_recover": True, "auto_update": True, "boot_sound": True,
                    "done_notify": True, "done_sound": True, "brain": True, "brain_ai": True}
_browser_lock = asyncio.Lock()
_rebind_callback = None


def _is_loopback_host(host: str | None) -> bool:
    return (host or "") in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def _extract_bearer(req: Request) -> str:
    auth = (req.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (req.headers.get("x-api-key") or "").strip()


def _is_lan_api_path(path: str) -> bool:
    if path in ("/health", "/v1/models", "/v1/chat/completions"):
        return True
    if path.startswith("/a/") and (path.endswith("/v1/models") or path.endswith("/v1/chat/completions")):
        return True
    return False


@app.middleware("http")
async def _lan_and_cors_guard(req: Request, call_next):
    path = req.url.path
    cors = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, X-API-Key",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    }
    if req.method == "OPTIONS" and _is_lan_api_path(path):
        return Response(status_code=204, headers=cors)

    client_ip = req.client.host if req.client else ""
    if not _is_loopback_host(client_ip):
        if not S.settings.get("lan_access", False):
            return JSONResponse(status_code=403, content={"error": "LAN access disabled"})
        if not _is_lan_api_path(path):
            return JSONResponse(status_code=403, content={"error": "UI and control endpoints are localhost-only"})
        if path != "/health":
            token = str(S.settings.get("lan_token") or "")
            given = _extract_bearer(req)
            if not token or not given or not secrets.compare_digest(given, token):
                return JSONResponse(
                    status_code=401,
                    content={"error": {"message": "Invalid or missing API key for LAN access", "type": "auth_error"}},
                    headers=cors,
                )

    resp = await call_next(req)
    if _is_lan_api_path(path):
        for k, v in cors.items():
            resp.headers.setdefault(k, v)
    return resp


def _is_ui_or_ext(req: Request) -> bool:
    origin = req.headers.get("origin", "")
    if origin.startswith("chrome-extension://") or origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
        return True
    return origin == "" and req.headers.get("sec-fetch-site", "") != "cross-site"


def _slot_urls() -> list[str]:
    return [f"https://gemini.google.com/u/{i}/app" for i in slots()[:5]] or ["https://gemini.google.com/u/0/app"]


def _read_device_info() -> dict:
    """Read local Windows device specs/status quickly in-process for account testing."""
    ram_total = ram_avail = ram_pct = None
    battery = None
    uptime_min = None
    cpu_name = platform.processor() or "Unknown CPU"
    gpus: list[str] = []

    if os.name == "nt":
        try:
            class _MEMSTAT(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            class _POWERSTAT(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            k32 = ctypes.WinDLL("kernel32")
            ms = _MEMSTAT()
            ms.dwLength = ctypes.sizeof(_MEMSTAT)
            if k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                ram_total = round(ms.ullTotalPhys / (1024 ** 3), 1)
                ram_avail = round(ms.ullAvailPhys / (1024 ** 3), 1)
                ram_pct = int(ms.dwMemoryLoad)
            ps = _POWERSTAT()
            if k32.GetSystemPowerStatus(ctypes.byref(ps)) and ps.BatteryFlag != 128 and ps.BatteryLifePercent <= 100:
                ac = "AC/Charging" if ps.ACLineStatus == 1 else "Baterai"
                battery = f"{ps.BatteryLifePercent}% ({ac})"
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            uptime_min = int(k32.GetTickCount64() // 60000)
        except Exception:
            pass

        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                cpu_name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except Exception:
            pass

        try:
            import winreg
            cls_key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
            for idx in ("0000", "0001", "0002", "0003"):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{cls_key}\\{idx}") as k:
                        g = str(winreg.QueryValueEx(k, "DriverDesc")[0]).strip()
                        if g and "Basic Display" not in g and g not in gpus:
                            gpus.append(g)
                except OSError:
                    pass
        except Exception:
            pass

    if os.name == "nt":
        wv = sys.getwindowsversion()
        win_ver = "Windows 11" if wv.build >= 22000 else f"Windows {platform.release()}"
        os_str = f"{win_ver} (Build {wv.build}) {platform.machine()}"
        disk_root = os.environ.get("SystemDrive", "C:") + "\\"
    else:
        os_str = f"{platform.system()} {platform.release()} {platform.machine()}"
        disk_root = "/"

    du = shutil.disk_usage(disk_root)
    return {
        "host": socket.gethostname(),
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "os": os_str,
        "cpu": f"{cpu_name} ({os.cpu_count() or 1} thread)",
        "gpu": ", ".join(gpus) if gpus else None,
        "ram_total_gb": ram_total,
        "ram_avail_gb": ram_avail,
        "ram_pct": ram_pct,
        "disk_total_gb": round(du.total / (1024 ** 3), 1),
        "disk_free_gb": round(du.free / (1024 ** 3), 1),
        "battery": battery,
        "uptime_min": uptime_min,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


_HOST_ENV_CACHE: tuple[float, str] = (0.0, "")


def _host_env_banner(force: bool = False) -> str:
    """Fast cached 1-line runtime host snapshot so every new Gemini session starts grounded to this PC."""
    global _HOST_ENV_CACHE
    now = time.time()
    if not force and _HOST_ENV_CACHE[1] and (now - _HOST_ENV_CACHE[0] < 120):
        return _HOST_ENV_CACHE[1]
    dev = _read_device_info()
    home = Path.home()
    roots = []
    for cand in (home / "apps", home / "Projects", Path(r"C:\laragon\www"), home / "Desktop", home / "Documents"):
        try:
            if cand.is_dir():
                roots.append(str(cand))
        except OSError:
            pass
    vault = str(getattr(local_tools, "VAULT_DIR", "") or "")
    vault_ok = bool(vault and Path(vault).is_dir())
    parts = [
        f"OS={dev.get('os')}",
        f"Host={dev.get('host')}",
        f"User={dev.get('user')}",
        f"Home={home}",
    ]
    if dev.get("cpu"):
        parts.append(f"CPU={dev['cpu']}")
    if dev.get("gpu"):
        parts.append(f"GPU={dev['gpu']}")
    if dev.get("ram_total_gb") is not None:
        parts.append(f"RAM={dev.get('ram_avail_gb')}/{dev['ram_total_gb']}GB")
    if vault_ok:
        parts.append(f"ObsidianVault={vault}")
    if roots:
        parts.append("KnownDirs=" + "; ".join(roots[:5]))
    banner = " | ".join(parts)
    _HOST_ENV_CACHE = (now, banner)
    return banner


def _list_dir_tool(path: str = "C:\\", limit: int = 35) -> dict:
    """List directories and files in *path* (read-only) for tool_call testing."""
    raw = (path or "C:\\").strip() or "C:\\"
    if len(raw) == 2 and raw[1] == ":":
        raw += "\\"
    p = Path(raw)
    if not p.exists():
        return {"path": raw, "error": "path tidak ditemukan"}
    if not p.is_dir():
        return {"path": raw, "error": "bukan folder"}
    dirs, files = [], []
    for entry in p.iterdir():
        name = entry.name
        if entry.is_dir():
            dirs.append(name + "/")
        else:
            files.append(name)
    dirs.sort(key=str.lower)
    files.sort(key=str.lower)
    all_entries = dirs + files
    return {"path": str(p), "total": len(all_entries), "entries": all_entries[:limit]}


_TEST_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and folders inside a local Windows directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path, e.g. C:\\"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_device",
            "description": "Read local Windows PC specifications (host, OS, CPU, GPU, RAM, disk).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def _slot_prefixes() -> list[str]:
    prefixes: list[str] = []
    for i in slots():
        em = (S.accounts.get(i, {}) or {}).get("email") or next(
            (g["email"] for g in S.google_accounts if g["index"] == i), None)
        if em:
            prefixes.append(em.split("@")[0])
    return prefixes if prefixes and len(prefixes) == len(slots()) else []


async def sync_hermes(force: bool = False) -> dict:
    try:
        return await asyncio.to_thread(hermes_sync.sync, _slot_prefixes(), PORT, log, base_model_ids(), force)
    except Exception as e:  # pragma: no cover
        log("hermes_sync error:", repr(e))
        return hermes_sync.get_status()


async def ensure_bot_browser(hidden: bool | None = None, urls: list[str] | None = None, force_restart: bool = False) -> str:
    async with _browser_lock:
        S.sleeping = False
        S.last_activity = time.time()
        want_hidden = bool(S.settings.get("hidden_browser", True)) if hidden is None else bool(hidden)
        eng = active_engine()
        if eng is not None:
            if hidden is False:
                await asyncio.to_thread(eng.open_login, urls[0] if urls else None)
            else:
                await asyncio.to_thread(eng.wake, not want_hidden)
            return eng.browser_mode()
        low_ram = bool(S.settings.get("low_ram", True))
        mode = await asyncio.to_thread(autobrave.browser_mode)
        target_urls = urls or _slot_urls()
        if mode == "stopped":
            S.last_poll = 0
            await asyncio.to_thread(autobrave.launch, target_urls, want_hidden, low_ram, log)
        elif force_restart or (want_hidden and mode != "hidden") or (not want_hidden and mode != "visible"):
            S.last_poll = 0
            await asyncio.to_thread(autobrave.restart, target_urls, want_hidden, low_ram, log)
        return await asyncio.to_thread(autobrave.browser_mode)


async def wait_ext_online(timeout: int = 25) -> bool:
    for _ in range(timeout * 2):
        if ext_online():
            return True
        await asyncio.sleep(0.5)
    return ext_online()


def _ui_file(name: str) -> FileResponse:
    return FileResponse(HERE / "extension" / name, headers={"Cache-Control": "no-store"})


@app.get("/")
@app.get("/ui")
async def ui_index():
    return _ui_file("popup.html")


@app.get("/bot-hello")
async def bot_hello():
    return HTMLResponse("<!doctype html><title>AI Web Bridge Bot</title><body>Bot profile active.</body>")


@app.get("/popup.css")
async def ui_css():
    return _ui_file("popup.css")


@app.get("/popup.js")
async def ui_js():
    return _ui_file("popup.js")


@app.get("/icons.js")
async def ui_icons_js():
    return _ui_file("icons.js")


@app.get("/icons/{name}")
async def ui_icon_asset(name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(png|ico|svg)", name):
        return JSONResponse(status_code=404, content={})
    p = HERE / "extension" / "icons" / name
    if not p.exists():
        return JSONResponse(status_code=404, content={})
    return FileResponse(p, headers={"Cache-Control": "no-store"})


MEDIA_DIR = HERE / "media"
MEDIA_DIR.mkdir(exist_ok=True)
OPENBOT_MEDIA_DIR = Path.home() / "OpenBot" / "Shared" / "BridgeMedia"


def _is_openbot_client(messages: list[dict], tools: list[dict] | None = None) -> bool:
    for t in (tools or []):
        nm = str((t.get("function") or t).get("name") or "")
        if "attach_files_to_response" in nm or nm.startswith(("mcp_openbot_", "openbot_")):
            return True
    for m in (messages or [])[:4]:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            txt = _content_to_text(m.get("content"))[:4000]
            if "<openbot-developer-instructions>" in txt or "openbot.attach_files_to_response" in txt or "Agen OpenBot" in txt:
                return True
    return False


def _mirror_media_for_openbot(src_path: str) -> str | None:
    try:
        sp = Path(src_path)
        if not sp.is_file():
            return None
        shared_root = (Path.home() / "OpenBot" / "Shared").resolve()
        try:
            if sp.resolve().is_relative_to(shared_root) and " " not in sp.as_posix():
                return sp.resolve().as_posix()
        except Exception:
            pass
        OPENBOT_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", sp.name).strip("_") or f"media_{int(time.time())}{sp.suffix or '.bin'}"
        dest = OPENBOT_MEDIA_DIR / safe_name
        if not dest.exists() or dest.stat().st_size != sp.stat().st_size:
            shutil.copy2(sp, dest)
        try:
            files = sorted(OPENBOT_MEDIA_DIR.iterdir(), key=lambda x: x.stat().st_mtime)
            for old in files[:-200]:
                old.unlink(missing_ok=True)
        except Exception:
            pass
        return dest.as_posix()
    except Exception as e:
        log("gagal salin media OpenBot:", src_path, repr(e))
        return None


def _format_outbound_media(saved_media: list[str], clean: str, is_openbot: bool = False) -> str:
    extra_paths: list[str] = []
    if is_openbot and clean:
        for mm in _MEDIA_LINE_RE.finditer(clean):
            raw = mm.group(1).strip()
            if raw and Path(raw).is_file():
                extra_paths.append(raw)
        clean = re.sub(r"(?m)^[ \t]*MEDIA:[^\n]*\n?", "", clean)
        clean = re.sub(r"!\[[^\]]*\]\(https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/media/[^)]+\)\s*", "", clean)
    all_paths: list[str] = []
    seen: set[str] = set()
    for p_str in [*(saved_media or []), *extra_paths]:
        norm = str(p_str or "").strip()
        if norm and norm not in seen:
            seen.add(norm)
            all_paths.append(norm)
    if not all_paths:
        return clean
    if any(Path(p).suffix.lower() in (".mp4", ".webm", ".mov", ".mkv") for p in all_paths):
        if len(clean.strip()) < 320 and re.search(r"(?:sedang\s+membuat\s+video|creating\s+your\s+video|generating\s+(?:your\s+)?video|check\s+back\s+(?:soon\s+)?to\s+see\s+(?:if|when)\s+your\s+video\s+is\s+ready)", clean, re.I):
            clean = "Video selesai dibuat."
    tags: list[str] = []
    if is_openbot:
        for p_str in all_paths:
            mp = _mirror_media_for_openbot(p_str) or Path(p_str).as_posix()
            fn = Path(mp).name
            link = f"[{fn}](file:///{mp.lstrip('/')}) (`{mp}`)"
            if mp not in clean:
                tags.append(link)
    else:
        base_u = _REQ_BASE_URL.get() or f"http://127.0.0.1:{PORT}"
        for p_str in all_paths:
            fn = Path(p_str).name
            url = f"{base_u}/media/{fn}"
            ext = Path(p_str).suffix.lower()
            md = f"![{fn}]({url})" if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else f"[{fn}]({url})"
            if md not in clean:
                tags.append(md)
            if f"MEDIA:{p_str}" not in clean:
                tags.append(f"MEDIA:{p_str}")
    if tags:
        clean = (clean.rstrip() + "\n\n" if clean.strip() else "") + "\n".join(tags)
    return clean


def _polish_final_text(clean: str, is_openbot: bool = False) -> str:
    if not clean:
        return clean
    clean = clean.replace("\r\n", "\n").replace("\r", "\n")
    clean = re.sub(r"<thought>[\s\S]*?</thought>", "", clean, flags=re.I)
    clean = re.sub(r"</?(?:thought|tool_call|invoke)>", "", clean, flags=re.I)
    clean = clean.replace("\u200b", "").replace("\ufeff", "")
    if is_openbot:
        clean = re.sub(r"(?m)^[ \t]*MEDIA:[^\n]*$", "", clean)
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    if clean.count("```") % 2 == 1:
        clean += "\n```"
    return clean


@app.get("/media/{name}")
async def media_asset(name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        return JSONResponse(status_code=404, content={})
    p = MEDIA_DIR / name
    if not p.exists() or not p.is_file():
        return JSONResponse(status_code=404, content={})
    return FileResponse(p, headers={"Cache-Control": "no-store"})


@app.get("/media-local")
async def media_local_asset(req: Request, path: str = ""):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    raw = (path or "").strip().strip('"')
    if not raw:
        return JSONResponse(status_code=404, content={})
    p = Path(raw)
    allowed = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".ogg", ".m4a", ".pdf", ".txt"}
    if not p.is_file() or p.suffix.lower() not in allowed:
        return JSONResponse(status_code=404, content={})
    return FileResponse(p, headers={"Cache-Control": "no-store"})


def _extract_answer_media(text: str) -> list[dict]:
    out = []
    seen = set()
    img_ext = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
    vid_ext = {".mp4", ".webm", ".mov"}
    aud_ext = {".mp3", ".wav", ".ogg", ".m4a"}
    for mm in _MEDIA_LINE_RE.finditer(text or ""):
        raw = mm.group(1).strip()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        p = Path(raw)
        ext = p.suffix.lower()
        kind = "image" if ext in img_ext else "video" if ext in vid_ext else "audio" if ext in aud_ext else "file"
        try:
            in_media = p.resolve().parent == MEDIA_DIR.resolve() and re.fullmatch(r"[A-Za-z0-9_.-]+", p.name)
        except Exception:
            in_media = False
        url = f"/media/{p.name}" if in_media else f"/media-local?path={urllib.parse.quote(raw)}"
        out.append({"name": p.name, "path": raw.replace("\\", "/"), "url": url, "kind": kind})
    return out


def slots() -> list[int]:
    return list(S.settings.get("slots") or [0])


def sync_slots_to_detected():
    """Keep active slots aligned with signed-in Google accounts (auto-adding newly logged-in accounts up to 5 unless explicitly removed)."""
    if not S.google_accounts:
        return
    detected = [int(g["index"]) for g in S.google_accounts if isinstance(g, dict) and g.get("email")][:ACCOUNTS_MAX]
    if not detected:
        return
    cur = list(S.settings.get("slots") or [])
    removed = {int(x) for x in (S.settings.get("removed_slots") or []) if str(x).isdigit()}
    if S.settings.get("slots_manual"):
        # Even in manual slot mode, automatically surface brand-new signed-in Google accounts up to 5 total.
        added = [idx for idx in detected if idx not in cur and idx not in removed]
        if added and len(cur) < 5:
            new_slots = (cur + added)[:5]
            S.settings["slots"] = new_slots
            for idx in new_slots:
                S.settings.setdefault("enabled", {}).setdefault(str(idx), True)
            try:
                save_settings()
            except Exception:
                pass
        return
    target = [idx for idx in detected if idx not in removed][:5] or detected[:5]
    if cur != target:
        S.settings["slots"] = target
        for idx in target:
            S.settings.setdefault("enabled", {}).setdefault(str(idx), True)
        m = str(S.settings.get("mode", "auto"))
        if m != "auto" and m.startswith("u") and m[1:].isdigit() and int(m[1:]) not in target:
            S.settings["mode"] = "auto"
        try:
            save_settings()
        except Exception:
            pass


def _read_json_with_bak(path: Path):
    """Baca JSON; kalau rusak (mis. listrik putus saat menulis) pakai salinan .bak."""
    for cand in (path, path.with_name(path.name + ".bak")):
        try:
            return json.loads(cand.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


def load_settings() -> dict:
    s = json.loads(json.dumps(DEFAULT_SETTINGS))
    data = _read_json_with_bak(SETTINGS_FILE)
    if isinstance(data, dict):
        s.update(data)
    if not s.get("lan_token"):
        s["lan_token"] = "gwb-" + secrets.token_urlsafe(18)
        try:
            crashguard.atomic_write_json(SETTINGS_FILE, s)
        except Exception:
            pass
    return s


def save_settings():
    try:
        crashguard.atomic_write_json(SETTINGS_FILE, S.settings)
    except Exception as e:
        log("peringatan: gagal simpan settings:", repr(e))


EDIT_TEST_DIR = HERE / "edit_test"
_EDIT_TEST_SAMPLE = 'def greet(name):\n    return "Hello " + name\n'
_EDIT_TEST_TOOLS = [
    {"type": "function", "function": {"name": "read", "description": "Read a file", "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}}, "required": ["filePath"]}}},
    {"type": "function", "function": {"name": "edit", "description": "Replace oldString with newString in a file", "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}, "oldString": {"type": "string"}, "newString": {"type": "string"}}, "required": ["filePath", "oldString", "newString"]}}},
    {"type": "function", "function": {"name": "write", "description": "Write the whole file content", "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}, "content": {"type": "string"}}, "required": ["filePath", "content"]}}},
    {"type": "function", "function": {"name": "bash", "description": "Run a shell command", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "description": {"type": "string"}}, "required": ["command", "description"]}}},
]


def _run_edit_test(model: str) -> dict:
    """Panel "Tes edit": act like a coding agent (OpenCode) against this bridge — give the model read/edit/write/bash
    tools, let it change a sample file in a sandbox folder, run every tool call for real (bash limited to py_compile
    of that file), then import the file and check the result. Proves end to end that the model can edit files."""
    import subprocess
    safe = re.sub(r"[^\w.-]", "_", model)
    d = EDIT_TEST_DIR / safe
    d.mkdir(parents=True, exist_ok=True)
    target = d / "sample.py"
    target.write_text(_EDIT_TEST_SAMPLE, encoding="utf-8")
    py = sys.executable
    if py.lower().endswith("pythonw.exe") and os.path.exists(py[:-5] + ".exe"):
        py = py[:-5] + ".exe"
    msgs: list[dict] = [
        {"role": "system", "content": "You are a coding agent. Use the provided tools to act on the user's files directly."},
        {"role": "user", "content": (f"Edit file {target}: ubah greet(name) agar mengembalikan f\"Halo, {{name}}!\" dan tambahkan fungsi "
                                     f"add(a, b) yang mengembalikan a + b. Lalu jalankan `python -m py_compile {target}` lewat bash untuk verifikasi.")},
    ]

    def _tool(name: str, args: dict) -> str:
        p = Path(str(args.get("filePath") or args.get("file_path") or target))
        if name in ("read", "edit", "write"):
            try:
                if p.resolve() != target.resolve():
                    return f"Error: in this test only {target} may be used"
            except Exception:
                return "Error: invalid path"
        if name == "read":
            return target.read_text(encoding="utf-8")
        if name == "edit":
            s = target.read_text(encoding="utf-8")
            old = str(args.get("oldString") or "")
            if not old or old not in s:
                return "Error: oldString not found in file"
            target.write_text(s.replace(old, str(args.get("newString") or ""), 1), encoding="utf-8")
            return "Edit applied successfully."
        if name == "write":
            target.write_text(str(args.get("content") or ""), encoding="utf-8")
            return "File written."
        if name == "bash":
            if "py_compile" not in str(args.get("command") or ""):
                return "Error: in this test bash only runs py_compile on the sample file"
            r = subprocess.run([py, "-m", "py_compile", str(target)], capture_output=True, text=True, timeout=60, creationflags=0x08000000)
            return f"exit {r.returncode}\n{r.stdout}{r.stderr}"
        return f"Error: unknown tool {name}"

    t0 = time.time()
    used: list[str] = []
    final, err = "", ""
    try:
        for _ in range(10):
            req = urllib.request.Request(
                f"http://127.0.0.1:{PORT}/v1/chat/completions",
                data=json.dumps({"model": model, "messages": msgs, "tools": _EDIT_TEST_TOOLS}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=420) as r:
                body = json.loads(r.read().decode("utf-8"))
            m = ((body.get("choices") or [{}])[0].get("message") or {})
            calls = m.get("tool_calls") or []
            msgs.append({"role": "assistant", "content": m.get("content") or "", **({"tool_calls": calls} if calls else {})})
            if not calls:
                final = str(m.get("content") or "")[:300]
                break
            for c in calls:
                fn = c.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                used.append(str(fn.get("name") or "?"))
                msgs.append({"role": "tool", "tool_call_id": c.get("id"), "content": _tool(str(fn.get("name") or ""), args if isinstance(args, dict) else {})})
    except Exception as e:
        err = str(e)[:200]
    code = ("import importlib.util,sys;s=importlib.util.spec_from_file_location('m',sys.argv[1]);m=importlib.util.module_from_spec(s);"
            "s.loader.exec_module(m);assert m.greet('Ana')=='Halo, Ana!',repr(m.greet('Ana'));assert m.add(2,3)==5;print('OK')")
    try:
        vr = subprocess.run([py, "-c", code, str(target)], capture_output=True, text=True, timeout=60, creationflags=0x08000000)
        verify = (vr.stdout + vr.stderr).strip()[-200:]
    except Exception as e:
        verify = f"verifikasi gagal: {e}"
    acts = [a for a in S.activity if float(a.get("ts") or 0) >= t0 - 1]
    providers = sorted({str(a.get("provider") or "gemini") for a in acts if a.get("ok")})
    ok = verify.endswith("OK")
    res = {"ok": ok, "model": model, "secs": round(time.time() - t0), "tools": used, "providers": providers,
           "verify": verify, "final": final, "error": err}
    log(f"tes edit {model}: {'BERHASIL' if ok else 'GAGAL'} {res['secs']}s tools={','.join(used) or '-'} oleh={','.join(providers) or '-'}")
    return res


COOLDOWN_FILE = HERE / "cooldowns.json"
_cooldown_registry: dict[str, "PersistCooldown"] = {}
_cooldown_save_lock = threading.Lock()


def _save_cooldowns() -> None:
    now = time.time()
    data = {name: {str(k): round(float(v), 1) for k, v in dict(d).items() if float(v) > now}
            for name, d in _cooldown_registry.items()}
    try:
        with _cooldown_save_lock:
            crashguard.atomic_write_json(COOLDOWN_FILE, data)
    except Exception:
        pass


class PersistCooldown(dict):
    """acct -> until-epoch. Survives restarts, so an account that hit "batas pesan, reset 15.00" is not
    retried (and failed again) right after the bridge restarts."""

    def __init__(self, name: str):
        super().__init__()
        self.name = name
        _cooldown_registry[name] = self
        now = time.time()
        saved = _read_json_with_bak(COOLDOWN_FILE)
        for k, v in ((saved or {}).get(name) or {}).items() if isinstance(saved, dict) else []:
            try:
                if float(v) > now:
                    super().__setitem__(int(k), float(v))
            except Exception:
                pass

    def __setitem__(self, k, v):
        changed = abs(float(self.get(k, 0)) - float(v)) >= 1.0
        super().__setitem__(k, v)
        if changed:
            _save_cooldowns()

    def __delitem__(self, k):
        super().__delitem__(k)
        _save_cooldowns()

    def pop(self, k, *default):
        had = k in self
        r = super().pop(k, *default)
        if had:
            _save_cooldowns()
        return r


CONVS_FILE = HERE / "convs.json"


def load_convs() -> list[dict]:
    data = _read_json_with_bak(CONVS_FILE)
    return data[-200:] if isinstance(data, list) else []


BRIDGE_CHATS_FILE = HERE / "bridge-chats.json"


def _load_bridge_chats() -> dict:
    try:
        return json.loads(BRIDGE_CHATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def note_bridge_chat(acct: int, chat_url: str | None):
    """Remember chat ids the bridge itself created, so the UI can offer 'hapus chat buatan bridge'."""
    m = re.search(r"/app/([0-9a-f]{8,})", chat_url or "")
    if not m:
        return
    last_urls = getattr(S, "last_chat_urls", None)
    if last_urls is None:
        last_urls = S.last_chat_urls = {}
    last_urls[int(acct)] = str(chat_url).split("?")[0].strip()
    d = getattr(S, "bridge_chats", None)
    if d is None:
        d = S.bridge_chats = _load_bridge_chats()
    lst = d.setdefault(str(acct), [])
    cid = "c_" + m.group(1)
    if cid not in lst:
        lst.append(cid)
        d[str(acct)] = lst[-3000:]
        try:
            crashguard.atomic_write_json(BRIDGE_CHATS_FILE, d, indent=None)
        except Exception:
            pass


def latest_chat_url(acct: int) -> str:
    """Return the most recent or currently active chat URL for *acct* (or base /u/N/app)."""
    pat = re.compile(r"/app/[0-9a-f]{8,}", re.I)
    eng = active_engine()
    if eng is not None:
        w = eng.workers.get(int(acct))
        if w is not None:
            try:
                cur = (w.get_current_url() or "").split("?")[0].strip()
                if pat.search(cur):
                    return cur
            except Exception:
                pass
    for j in reversed(list(getattr(S, "jobs", {}).values())):
        if int(j.get("account", -1)) == int(acct):
            cu = str(j.get("chatUrl") or "").split("?")[0].strip()
            if pat.search(cu):
                return cu
    cached = str((getattr(S, "last_chat_urls", None) or {}).get(int(acct)) or "").split("?")[0].strip()
    if pat.search(cached):
        return cached
    convs = [c for c in (S.convs or []) if c.get("account") == int(acct) and pat.search(str(c.get("chat_url") or ""))]
    if convs:
        newest = max(convs, key=lambda c: float(c.get("ts") or 0))
        cu = str(newest.get("chat_url") or "").split("?")[0].strip()
        if pat.search(cu):
            return cu
    return f"https://gemini.google.com/u/{int(acct)}/app"


_LOG_IDS_CACHE: dict = {"key": None, "ids": set()}


def _log_chat_ids() -> set:
    """Chat ids the bridge opened before bridge-chats.json existed (Gemini chat ids are globally unique)."""
    ids: set = set()
    files = sorted(HERE.glob("bridge.log*"))
    key = tuple((f.name, f.stat().st_mtime) for f in files if f.exists())
    if _LOG_IDS_CACHE["key"] == key:
        return _LOG_IDS_CACHE["ids"]
    for f in files:
        try:
            ids |= {"c_" + m for m in re.findall(r"/app/([0-9a-f]{12,})", f.read_text(encoding="utf-8", errors="ignore"))}
        except Exception:
            pass
    _LOG_IDS_CACHE.update(key=key, ids=ids)
    return ids


def forget_bridge_chats(acct: int, cids: list[str]):
    d = getattr(S, "bridge_chats", None)
    if d is None:
        d = S.bridge_chats = _load_bridge_chats()
    gone = set(cids)
    d[str(acct)] = [c for c in d.get(str(acct), []) if c not in gone]
    ids = {c[2:] for c in gone}
    S.convs = [c for c in S.convs if not (c.get("account") == acct and
               (re.search(r"/app/([0-9a-f]+)", c.get("chat_url") or "") or [None, None])[1] in ids)]
    last_urls = getattr(S, "last_chat_urls", None)
    if isinstance(last_urls, dict):
        u = str(last_urls.get(acct) or "")
        m_last = re.search(r"/app/([0-9a-f]+)", u)
        if m_last and m_last.group(1) in ids:
            last_urls.pop(acct, None)
    save_convs()
    try:
        crashguard.atomic_write_json(BRIDGE_CHATS_FILE, d, indent=None)
    except Exception:
        pass


def save_convs():
    try:
        cutoff = time.time() - 7 * 86400
        if len(S.convs) > 200:
            S.convs = [c for c in S.convs if float(c.get("ts") or 0) >= cutoff][-200:]
        crashguard.atomic_write_json(CONVS_FILE, S.convs[-200:], indent=None)
    except Exception:
        pass


def acct_enabled(i: int) -> bool:
    return bool(S.settings.get("enabled", {}).get(str(i), True))


HEALTH_FILE = HERE / "acct_health.json"


def _load_health() -> dict[int, list]:
    data = _read_json_with_bak(HEALTH_FILE)
    out: dict[int, list] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            try:
                out[int(k)] = [list(x) for x in v][-20:]
            except Exception:
                continue
    return out


ACCT_HEALTH: dict[int, list] = _load_health()  # akun -> [[ts, ok], ...] (bertahan setelah restart)
ACTIVITY_FILE = HERE / "activity_log.json"


def _load_activity() -> dict:
    """Load persisted daily activity, tool logs, and counters if present."""
    day = time.strftime("%Y-%m-%d")
    empty = {"activity": [], "tool_logs": [], "stats": {}}
    data = _read_json_with_bak(ACTIVITY_FILE)
    if not isinstance(data, dict):
        return empty
    act = [x for x in (data.get("activity") or []) if isinstance(x, dict)][-60:]
    tlog = [x for x in (data.get("tool_logs") or []) if isinstance(x, dict)][-40:]
    stats: dict[int, dict] = {}
    raw_stats = data.get("stats") or {}
    if isinstance(raw_stats, dict):
        for k, v in raw_stats.items():
            if not isinstance(v, dict) or v.get("day") != day:
                continue
            try:
                stats[int(k)] = {
                    "ok": int(v.get("ok") or 0),
                    "fail": int(v.get("fail") or 0),
                    "tools": int(v.get("tools") or 0),
                    "chars_in": int(v.get("chars_in") or 0),
                    "chars_out": int(v.get("chars_out") or 0),
                    "day": day,
                }
            except Exception:
                continue
    return {"activity": act, "tool_logs": tlog, "stats": stats}


def _save_activity() -> None:
    """Persist activity list, tool logs, and today's stats atomically."""
    try:
        crashguard.atomic_write_json(
            ACTIVITY_FILE,
            {
                "activity": S.activity[-60:],
                "tool_logs": S.tool_logs[-40:],
                "stats": {str(k): v for k, v in S.stats.items()},
            },
            indent=None,
        )
    except Exception:
        pass


def _note_health(acct: int, ok: bool) -> None:
    h = ACCT_HEALTH.setdefault(int(acct), [])
    h.append([time.time(), bool(ok)])
    del h[:-20]
    try:
        crashguard.atomic_write_json(HEALTH_FILE, {str(k): v for k, v in ACCT_HEALTH.items()}, indent=None)
    except Exception:
        pass


def _touch_stat(acct: int) -> dict:
    day = time.strftime("%Y-%m-%d")
    st = S.stats.setdefault(int(acct), {"ok": 0, "fail": 0, "tools": 0, "chars_in": 0, "chars_out": 0, "day": day})
    if st["day"] != day:
        st.update({"ok": 0, "fail": 0, "tools": 0, "chars_in": 0, "chars_out": 0, "day": day})
    return st


def record(acct: int, ok: bool, dt: float, n_in: int, n_out: int, tools: int, kind: str, note: str = ""):
    if int(acct) >= 0:
        _note_health(acct, ok)
    st = _touch_stat(acct)
    st["ok" if ok else "fail"] += 1
    st["tools"] += max(0, int(tools or 0))
    st["chars_in"] += max(0, int(n_in or 0))
    st["chars_out"] += max(0, int(n_out or 0))
    if ok and dt and dt > 0:
        st["lat_sum"] = round(float(st.get("lat_sum") or 0.0) + float(dt), 2)
        st["lat_n"] = int(st.get("lat_n") or 0) + 1
    if note:
        clean_note = _clean_error_note(note)
        st["last_note"] = clean_note[:100]
    elif ok:
        clean_note = ""
        st.pop("last_note", None)
    else:
        clean_note = ""
    S.activity.append({"ts": time.time(), "account": int(acct), "ok": bool(ok), "secs": round(max(0.0, float(dt or 0.0)), 1),
                       "in": int(n_in or 0), "out": int(n_out or 0), "tools": int(tools or 0),
                       "kind": kind, "note": clean_note[:160]})
    S.activity = S.activity[-60:]
    _save_activity()


def record_mcp_activity(tool: str, args: dict | None, out: dict | None, ms: float, out_len: int = 0, source: str = "hermes-mcp"):
    """Record tool invocations triggered by Hermes MCP server into Bridge logs, stats, and activity feed."""
    tname = str(tool or "gwb_tool").strip()
    out_d = out if isinstance(out, dict) else {"ok": True}
    _log_tool_exec(-1, tname, args or {}, out_d, float(ms or 0.0))
    ok = bool(out_d.get("ok", not bool(out_d.get("error"))))
    st = _touch_stat(-1)
    st["tools"] += 1
    st["chars_out"] += max(0, int(out_len or 0))
    last_log = S.tool_logs[-1] if S.tool_logs else {}
    summary = str(last_log.get("summary") or "").strip()
    err = str(last_log.get("err") or "").strip()
    short_tool = tname.removeprefix("gwb_")
    note = f"{short_tool}: {summary or err}" if (summary or err) else short_tool
    S.activity.append({
        "ts": time.time(),
        "account": -1,
        "ok": ok,
        "secs": round(max(0.0, float(ms or 0.0) / 1000.0), 1),
        "in": len(summary),
        "out": max(0, int(out_len or 0)),
        "tools": 1,
        "kind": source,
        "note": note[:160],
    })
    S.activity = S.activity[-60:]
    S.tool_logs = S.tool_logs[-120:]
    S.last_activity = time.time()
    _save_activity()


def record_tab_event(data: dict) -> bool:
    """Record lifecycle events (start/finish/cancel) from interactive Gemini Web tabs."""
    if not isinstance(data, dict):
        return False
    phase = str(data.get("phase") or "").strip().lower()
    try:
        acct = int(data.get("acct", 0) or 0)
    except Exception:
        acct = 0
    chat_url = str(data.get("chat_url") or "").split("?")[0].strip()
    if chat_url:
        note_bridge_chat(acct, chat_url)
    S.last_activity = time.time()
    if phase == "start":
        prompt = " ".join(str(data.get("prompt") or "").split())[:90]
        try:
            if S.settings.get("memory_bridge", True):
                memory_bridge.maybe_auto_remember(str(data.get("prompt") or ""), source="tab")
        except Exception:
            pass
        S.tab_jobs[acct] = {
            "stage": "Tab Gemini memproses…",
            "detail": prompt,
            "phase": "tab",
            "ts": time.time(),
        }
        return True
    if phase == "tool":
        tname = str(data.get("tool") or "").strip()
        S.tab_jobs[acct] = {
            "stage": f"Tab: menjalankan {tname}" if tname else "Tab: menjalankan tool PC…",
            "detail": "Bridge mengeksekusi tool lokal dari tab Gemini…",
            "phase": "tool",
            "ts": time.time(),
        }
        return True
    if phase == "cancel":
        S.tab_jobs.pop(acct, None)
        return True
    if phase == "finish":
        S.tab_jobs.pop(acct, None)
        prompt = " ".join(str(data.get("prompt") or "").split())
        reply = " ".join(str(data.get("response") or "").split())
        ok = bool(data.get("ok", True))
        try:
            tools_cnt = max(0, int(data.get("tools") or 0))
        except Exception:
            tools_cnt = 0
        try:
            dt_s = max(0.1, float(data.get("dt_ms") or 0) / 1000.0)
        except Exception:
            dt_s = 1.0
        tool_names = [str(x).removeprefix("gwb_") for x in (data.get("tool_names") or []) if x]
        p_clip = prompt[:45] + ("…" if len(prompt) > 45 else "")
        r_clip = reply[:75] + ("…" if len(reply) > 75 else "")
        if tool_names:
            t_txt = ", ".join(dict.fromkeys(tool_names))[:45]
            note = f"[{t_txt}] {p_clip} -> {r_clip}" if p_clip else f"[{t_txt}] {r_clip}"
        elif p_clip and r_clip:
            note = f"{p_clip} -> {r_clip}"
        else:
            note = r_clip or p_clip or "chat tab"
        log(f"u{acct} tab {'ok' if ok else 'err'} {dt_s:.1f}s in={len(prompt)} out={len(reply)} tools={tools_cnt} {p_clip[:40]}")
        record(acct, ok, dt_s, len(prompt), len(reply), tools_cnt, "tab", note)
        return True
    return False


S = State()
ENGINE = None


def set_engine(eng):
    global ENGINE
    ENGINE = eng


def active_engine():
    if ENGINE is not None and S.settings.get("engine_mode", "webview2") != "brave":
        return ENGINE
    return None


_REQ_STREAM_SINK: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("gwb_req_stream_sink", default=None)
_REQ_BASE_URL: contextvars.ContextVar[str] = contextvars.ContextVar("gwb_req_base_url", default="")


_TOOL_FENCE_RE = re.compile(
    r"```[ \t]*(?:tool_call|tool_code|tool_use|function_call)\b[^\n`]*\n[\s\S]*?```|"
    r"```[ \t]*(?:json|cuplikan|snippet)?[ \t]*\n\s*\[?\s*\{\s*\"(?:name|tool)\"\s*:\s*\"[\w.:-]+\"\s*,\s*\"(?:arguments|args|parameters)\"[\s\S]*?```",
    re.I,
)
_TOOL_FENCE_OPEN_RE = re.compile(r"```[ \t]*(?:tool_call|tool_code|tool_use|function_call)\b[\s\S]*$", re.I)
_TOOL_XML_RE = re.compile(r"<(tool_call|function_call|tool_use|invoke)\b[^>]*>[\s\S]*?</\1>", re.I)
_TOOL_JSON_LINE_RE = re.compile(r"^\s*\{\s*\"(?:name|tool)\"\s*:\s*\"[\w.:-]+\"\s*,\s*\"(?:arguments|args|parameters)\"[\s\S]*?\}\s*$", re.M)
_ROLE_TAG_RE = re.compile(r"^\s*\[(?:TOOL RESULT[^\]]*|USER|ASSISTANT|SYSTEM)\]\s*$\n?", re.M | re.I)


def _strip_tool_markup(text: str) -> str:
    """Remove raw tool-call blocks/JSON and internal role tags so chat text stays readable."""
    if not text or not any(k in text for k in ("```", "<", "\"name\"", "\"tool\"", "[TOOL", "[USER", "[ASSISTANT", "[SYSTEM")):
        return text
    t = _TOOL_FENCE_RE.sub("", text)
    t = _TOOL_XML_RE.sub("", t)
    t = _TOOL_JSON_LINE_RE.sub("", t)
    t = _ROLE_TAG_RE.sub("", t)
    t = _TOOL_FENCE_OPEN_RE.sub("", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t


def _clean_visible_text(text: str | None, calls: list | None = None) -> str:
    """Final assistant text without leftover tool-call markup; keeps the original if nothing readable remains."""
    if not text:
        return text or ""
    cleaned = _strip_tool_markup(text).strip()
    if cleaned or calls:
        return cleaned
    return text


_TOOL_VERBS = (
    (("read_file", "read", "obsidian_read", "skill_read"), "Membaca"),
    (("edit_file", "edit", "multiedit", "patch", "apply_patch", "str_replace"), "Mengedit"),
    (("write_file", "write", "obsidian_write"), "Menulis"),
    (("run_cmd", "run_command", "bash", "shell", "terminal", "python"), "Menjalankan perintah"),
    (("list_dir", "list", "ls"), "Melihat isi folder"),
    (("search_files", "grep", "glob", "obsidian_search", "skill_search"), "Mencari"),
    (("web_search", "search_web"), "Mencari di web"),
    (("web_fetch", "webfetch"), "Membuka halaman web"),
    (("screenshot",), "Mengambil tangkapan layar"),
    (("bridge_status", "read_device"), "Memeriksa status perangkat"),
)


def _friendly_tool_step(name: str, summary: str = "", ok: bool = True) -> str:
    """Plain-language progress line for a tool step (no backticks, ids, timings or full paths)."""
    nl = str(name or "").lower()
    base = re.sub(r"^(?:gemini_web_bridge_|mcp_\w+?_)?gwb_", "", nl)
    verb = ""
    for keys, v in _TOOL_VERBS:
        if base in keys or any(base.endswith("_" + k) for k in keys):
            verb = v
            break
    if not verb:
        verb = "Menjalankan " + (base.replace("_", " ").strip() or "alat")
    target = ""
    s = str(summary or "").strip().strip("\"'")
    if s and verb not in ("Menjalankan perintah", "Memeriksa status perangkat", "Mengambil tangkapan layar"):
        target = re.split(r"[\\/]", s.split("  ")[0])[-1][:60]
    line = f"{verb} {target}".strip() + "…"
    return line if ok else line[:-1] + " (gagal)"


def _push_stream_reasoning(sink, text: str, stage_key: str = ""):
    """Thread-safe push of live progress/thinking delta into active OpenAI SSE reasoning stream."""
    if not sink or not text:
        return
    if not stage_key:
        try:
            meta0 = sink[2]
        except Exception:
            meta0 = {}
        if meta0.get("in_tool_fence"):
            # inside a tool_call block that started in an earlier chunk: drop until its closing fence
            close = text.find("```")
            if close < 0:
                return
            meta0["in_tool_fence"] = False
            text = text[close + 3:]
        m_open = re.search(r"```[ \t]*(?:tool_call|tool_code|tool_use|function_call)\b", text, re.I)
        if m_open and "```" not in text[m_open.end():]:
            meta0["in_tool_fence"] = True
            text = text[:m_open.start()]
        text = _strip_tool_markup(text)
        if not text.strip():
            return
    try:
        loop, q, meta = sink
        norm_t = " ".join(text.split())
        if stage_key:
            if meta.get("last_stage") == stage_key:
                return
            meta["last_stage"] = stage_key
            if not meta.get("in_status") and meta.get("had_thought"):
                text = "\n" + text
            meta["in_status"] = True
        else:
            if norm_t and meta.get("last_thought") == norm_t:
                return
            if norm_t:
                meta["last_thought"] = norm_t
            if meta.get("in_status") or not meta.get("had_thought"):
                text = "\n" + text.lstrip("\n")
            meta["in_status"] = False
            meta["had_thought"] = True
        loop.call_soon_threadsafe(q.put_nowait, ("reasoning", text))
    except Exception:
        pass


def set_progress(acct: int, stage: str, detail: str = "", phase: str = "run"):
    """Record live human-readable processing stage for account *acct*."""
    S.progress[int(acct)] = {"stage": stage, "detail": detail, "phase": phase, "ts": time.time()}


def clear_progress(acct: int):
    """Clear running timestamp & live progress stage for account *acct*."""
    S.running.pop(int(acct), None)
    S.progress.pop(int(acct), None)


def progress_from_trace(job_id: str, step: str):
    """Translate raw content/background/wv2 trace lines into clear Indonesian UI progress."""
    jid = str(job_id or "")
    s = str(step or "")
    if s.startswith("__GWB_THOUGHT__:"):
        thought_delta = s[len("__GWB_THOUGHT__:"):]
        if thought_delta:
            acct_t = S.job_acct.get(jid)
            sink = S.job_sinks.get(jid) or (S.stream_sinks.get(int(acct_t)) if acct_t is not None else None)
            _push_stream_reasoning(sink, thought_delta)
        return
    acct = S.job_acct.get(jid)
    if acct is None:
        return
    sl = s.lower()
    if "preparetab" in sl or "menyiapkan worker" in sl:
        set_progress(acct, "Membuka Gemini", "Menyiapkan sesi…", "prep")
    elif "mulai " in sl:
        m = re.search(r"imgs=(\d+)", s)
        n = int(m.group(1)) if m else 0
        det = f"{n} lampiran siap…" if n > 0 else "Kotak ketik siap…"
        set_progress(acct, "Siap", det, "prep")
    elif "pilih model" in sl:
        set_progress(acct, "Pilih model", "Mengatur model & effort…", "mode")
    elif "prompt diketik" in sl:
        m = re.search(r"len=\d+/(\d+)", s)
        ln = f"{int(m.group(1)):,}".replace(",", ".") if m else ""
        set_progress(acct, "Mengirim", f"{ln} karakter…".strip(), "type")
    elif "lampirkan" in sl or "attach " in sl or "preview:" in sl:
        set_progress(acct, "Mengunggah", "Menyiapkan lampiran…", "upload")
    elif "wait " in sl:
        mc = re.search(r"cur=(\d+)", s)
        cur = int(mc.group(1)) if mc else 0
        strm = "strm=true" in sl
        mload = "mload=true" in sl
        hasm = "hasm=true" in sl
        if mload or hasm:
            det = f"Memproses media ({cur} kar)…" if cur else "Menunggu gambar/media…"
            set_progress(acct, "Membuat media", det, "media")
        elif cur > 0:
            c_fmt = f"{cur:,}".replace(",", ".")
            stage = "Menulis…" if strm else "Menyelesaikan…"
            det = f"{c_fmt} karakter…"
            set_progress(acct, stage, det, "stream")
        else:
            set_progress(acct, "Berpikir…", "Menunggu balasan…", "think")
    elif "media ditemukan" in sl:
        set_progress(acct, "Mengambil media", "Menyiapkan file…", "media")
    elif "jawab len=" in sl:
        set_progress(acct, "Merapikan", "Menyiapkan jawaban…", "finish")


def acct_lock(i: int) -> asyncio.Lock:
    if i not in S.busy:
        S.busy[i] = asyncio.Lock()
    return S.busy[i]


def ext_online() -> bool:
    eng = active_engine()
    if eng is not None:
        return eng.is_ready()
    return time.time() - S.last_poll < 60


def live_accounts() -> list[int]:
    now = time.time()
    live = {i for i, a in S.accounts.items() if now - a.get("last_seen", 0) < 300}
    if active_engine() is not None or S.settings.get("low_ram", True) or S.sleeping:
        live |= {g["index"] for g in S.google_accounts if g.get("email")}
        live |= {i for i, a in S.accounts.items() if a.get("email")}
    return sorted(live)


def note_boot(boot):
    """A new extension service-worker instance appeared: resend jobs the old one had started."""
    if not boot or boot == getattr(S, "ext_boot", None):
        return
    old = getattr(S, "ext_boot", None)
    S.ext_boot = boot
    if not old or not S.pending:
        return
    jobs = getattr(S, "jobs", {})
    n = 0
    for jid, fut in list(S.pending.items()):
        job = jobs.get(jid)
        if fut.done() or not job or job.get("kind", "run") != "run":
            continue
        if job.get("acked") and job.get("boot") == old and job.get("resent", 0) < 4:
            job["resent"] = job.get("resent", 0) + 1
            job["acked"] = False
            job["dispatched"] = None
            S.queue.put_nowait(job)
            n += 1
    log(f"ekstensi restart -> {n} job dikirim ulang")


@app.post("/ext/trace")
async def ext_trace(req: Request):
    if not req.headers.get("origin", "").startswith("chrome-extension://"):
        return JSONResponse(status_code=403, content={})
    d = await req.json()
    log(f"  trace {d.get('id', '')[:6]} [{d.get('boot')}] {d.get('step')}")
    progress_from_trace(str(d.get("id") or ""), str(d.get("step") or ""))
    return {"ok": True}


@app.get("/ext/poll")
async def ext_poll(req: Request):
    if req.query_params.get("bot") != "1":
        # Old extension instance running in daily Brave -> tell it to reload so it picks up the idle guard
        await asyncio.sleep(1.0)
        return {"job": {"id": "reload-old", "kind": "reload"}}
    S.last_poll = time.time()
    note_boot(req.query_params.get("boot"))
    job = None
    deadline = time.time() + 20
    while time.time() < deadline:
        if await req.is_disconnected():  # poll from a killed/reloaded Brave: never take a job
            return {"job": None}
        try:
            job = await asyncio.wait_for(S.queue.get(), 1)
            break
        except asyncio.TimeoutError:
            continue
    if job is None:
        return {"job": None}
    if await req.is_disconnected():
        S.queue.put_nowait(job)
        return {"job": None}
    S.last_poll = time.time()
    if job.get("id") not in S.pending:  # already finished/cancelled
        return {"job": None}
    job["dispatched"] = time.time()
    job["acked"] = False
    if not (job.get("kind") == "cmd" and job.get("cmd") == "GWB_REGISTER"):
        log(f"dispatch u{job.get('account')} {job.get('kind')} imgs={len(job.get('images') or [])} -> {req.headers.get('origin')} {req.client}")
    return {"job": job}


@app.post("/ext/ack")
async def ext_ack(req: Request):
    if not req.headers.get("origin", "").startswith("chrome-extension://"):
        return JSONResponse(status_code=403, content={})
    if req.query_params.get("bot") != "1":
        return {"ok": True}
    S.last_poll = time.time()
    data = await req.json()
    job = getattr(S, "jobs", {}).get(data.get("id", ""))
    note_boot(data.get("boot"))
    log(f"ack {data.get('id','')[:6]} found={bool(job)}")
    if job:
        job["acked"] = True
        job["boot"] = data.get("boot")
    return {"ok": True}


async def _ack_watchdog():
    """A job handed to a dead long-poll (Brave killed) is lost -> resend if not acked within 12s."""
    while True:
        await asyncio.sleep(3)
        now = time.time()
        for jid, job in list(getattr(S, "jobs", {}).items()):
            if job.get("kind", "run") == "run" and job.get("dispatched") and not job.get("acked") and now - job["dispatched"] > 12                     and jid in S.pending and not S.pending[jid].done():
                job["dispatched"] = None
                job["resent"] = job.get("resent", 0) + 1
                if job["resent"] > 4:
                    S.pending[jid].set_result({"id": jid, "ok": False, "error": "ekstensi tidak menerima job"})
                    continue
                log(f"job u{job.get('account')} tidak di-ack ekstensi -> kirim ulang ({job['resent']})")
                S.queue.put_nowait(job)


async def _autobrave_loop():
    """Keep the dedicated bot Brave profile alive in background, and sleep on idle if configured."""
    await asyncio.sleep(1.5)
    while True:
        try:
            await asyncio.to_thread(connectivity.probe_network, False, 30.0)
            eng = active_engine()
            if eng is not None:
                if not S.sleeping:
                    idle_m = int(S.settings.get("idle_sleep_min", 5) or 0)
                    if idle_m > 0 and not S.running and not eng.busy_accts and (time.time() - S.last_activity > idle_m * 60):
                        await asyncio.to_thread(eng.sleep_all, f"idle {idle_m}m")
            elif S.settings.get("auto_brave", True) and not S.sleeping:
                pids = await asyncio.to_thread(autobrave.bot_brave_pids)
                if not pids:
                    await ensure_bot_browser()
                elif (
                    S.settings.get("auto_recover", True)
                    and S.last_poll
                    and (time.time() - S.last_poll > 55)
                    and (time.time() - getattr(S, "_last_recover", 0) > 60)
                ):
                    S._last_recover = time.time()
                    log("connectivity: ekstensi tidak merespons >55s -> auto-recover browser")
                    await ensure_bot_browser(force_restart=True)
                else:
                    idle_m = int(S.settings.get("idle_sleep_min", 5) or 0)
                    if idle_m > 0 and not S.running and S.queue.empty() and (time.time() - S.last_activity > idle_m * 60):
                        mode = await asyncio.to_thread(autobrave.browser_mode)
                        if mode == "hidden":
                            S.sleeping = True
                            S.last_poll = 0
                            await asyncio.to_thread(autobrave.stop_bot_brave, log)
                            log(f"autobrave: idle {idle_m}m -> browser tidur (0 MB RAM)")
        except Exception as e:  # pragma: no cover
            log("autobrave error:", repr(e))
        await sync_hermes(force=False)
        await asyncio.sleep(15)


@app.on_event("startup")
async def _start_ack_watchdog():
    crashguard.begin_session(log)  # idempotent (tray_app biasanya sudah memanggil lebih dulu)
    # Clean up any orphaned Brave tabs/processes from an abrupt prior exit so startup opens fresh
    await asyncio.to_thread(autobrave.stop_bot_brave, log)
    asyncio.create_task(asyncio.to_thread(connectivity.probe_network, True, 0.0))
    asyncio.create_task(sync_hermes(force=True))
    asyncio.create_task(asyncio.to_thread(skills_bridge.reload, True))
    asyncio.create_task(asyncio.to_thread(_host_env_banner, True))
    updater.init(HERE, log, settings_fn=lambda: S.settings)
    updater.start_loop()
    asyncio.create_task(_ack_watchdog())
    asyncio.create_task(_autobrave_loop())
    brain.start(sys.modules[__name__], log, PORT)


@app.on_event("shutdown")
async def _shutdown_cleanup():
    S.sleeping = True
    await asyncio.to_thread(autobrave.stop_bot_brave, log)


@app.post("/ext/register")
async def ext_register(req: Request):
    if not req.headers.get("origin", "").startswith("chrome-extension://"):
        return JSONResponse(status_code=403, content={})
    if req.query_params.get("bot") != "1":
        return {"ok": True}
    S.last_poll = time.time()
    data = await req.json()
    note_boot(data.get("boot"))
    for t in data.get("tabs", []):
        i = int(t.get("account", 0))
        prev = S.accounts.get(i, {})
        if t.get("email") and t.get("email") != prev.get("email"):
            log(f"akun u{i} terdeteksi: {t.get('email')}")
        S.accounts[i] = {"email": t.get("email") or prev.get("email"), "url": t.get("url"), "last_seen": time.time(),
                         "tier": t.get("tier") or prev.get("tier") or "",
                         "quota": t.get("quota") or prev.get("quota")}
        q = t.get("quota")
        if q and q != prev.get("quota"):
            log(f"kuota u{i}:", json.dumps(q, ensure_ascii=False)[:600])
    if isinstance(data.get("google_accounts"), list) and data["google_accounts"]:
        desc = [(g.get("index"), g.get("email"), g.get("key"), g.get("tier")) for g in data["google_accounts"] if isinstance(g, dict)]
        if desc != getattr(S, "_last_gacc", None):
            S._last_gacc = desc
            log("akun Google di Brave:", desc)
        S.google_accounts = [{"index": int(g.get("index", 0)), "email": str(g.get("email", "")),
                              "name": str(g.get("name", "")), "photo": str(g.get("photo", "")),
                              "tier": str(g.get("tier") or ""),
                              "tier_source": str(g.get("tier_source") or "html")}
                             for g in data["google_accounts"] if isinstance(g, dict)]
        for g in S.google_accounts:  # fill email for slots whose tab hasn't reported one
            a = S.accounts.get(g["index"])
            if a is not None and not a.get("email"):
                a["email"] = g["email"]
        sync_slots_to_detected()
    await sync_hermes(force=False)
    return {"ok": True}


@app.post("/ext/result")
async def ext_result(req: Request):
    if not req.headers.get("origin", "").startswith("chrome-extension://"):
        return JSONResponse(status_code=403, content={})
    S.last_poll = time.time()
    data = await req.json()
    fut = S.pending.pop(data.get("id", ""), None)
    if fut and not fut.done():
        fut.set_result(data)
    return {"ok": True}


TIER_RANK = {"ultra": 4, "pro": 3, "plus": 2, "free": 1, "": 0}


def _infer_tier(acct_info: dict | None, g_info: dict | None) -> str:
    """Resolve Gemini plan tier ('ultra' | 'pro' | 'plus' | 'free' | '') prioritizing live DOM tier and quota brackets."""
    valid = ("ultra", "pro", "plus", "free")
    q = (acct_info or {}).get("quota") or {}
    q_tot = None
    for it in (q.get("items") or []):
        tot = it.get("total")
        if isinstance(tot, (int, float)) and tot > 0:
            q_tot = max(q_tot or 0, float(tot))
    acct_t = str((acct_info or {}).get("tier") or "").lower().strip()
    if acct_t in valid and not (acct_t == "free" and q_tot is not None and q_tot >= 1000):
        return acct_t
    g_t = str((g_info or {}).get("tier") or "").lower().strip()
    g_src = str((g_info or {}).get("tier_source") or "").lower().strip()
    if g_src == "dom" and g_t in valid and not (g_t == "free" and q_tot is not None and q_tot >= 1000):
        return g_t
    if g_t in ("ultra", "plus"):
        return g_t
    if g_t == "free" and not (q_tot is not None and q_tot >= 1000):
        return "free"
    if q_tot is not None:
        if 1000 <= q_tot < 2000:
            return "plus"
        if q_tot >= 2000:
            return "pro"
        if 0 < q_tot < 1000 and not g_t:
            return "free"
    if g_t in valid:
        return g_t
    return ""


_WV_METRICS_CACHE: dict[str, Any] = {"ts": 0.0, "ram_mb": 0.0, "breakdown": {}}


def _wv_ram_breakdown(eng: Any = None, force: bool = False) -> dict[str, Any]:
    now = time.time()
    if not force and now - _WV_METRICS_CACHE["ts"] < 4.0 and _WV_METRICS_CACHE.get("breakdown"):
        return dict(_WV_METRICS_CACHE["breakdown"])
    bd = {"python_mb": 0.0, "webview2_mb": 0.0, "gpt_worker_mb": 0.0, "claude_worker_mb": 0.0, "brave_mb": 0.0, "total_mb": 0.0, "sys_pct": 0.0, "sys_avail_gb": 0.0}
    try:
        import psutil
        vm = psutil.virtual_memory()
        bd["sys_pct"] = round(float(vm.percent), 1)
        bd["sys_avail_gb"] = round(float(vm.available) / (1024 ** 3), 2)
        my_pid = os.getpid()
        gpt_pids = {int(rec["proc"].pid) for rec in (getattr(eng, "gpt_procs", None) or {}).values() if isinstance(rec, dict) and rec.get("proc") and rec["proc"].poll() is None}
        claude_pids = {int(rec["proc"].pid) for rec in (getattr(eng, "claude_procs", None) or {}).values() if isinstance(rec, dict) and rec.get("proc") and rec["proc"].poll() is None}
        brave_pids = set(autobrave.bot_brave_pids() or [])
        py_b = wv2_b = gpt_b = claude_b = brave_b = 0
        for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
            pid = int(p.info["pid"])
            nm = (p.info.get("name") or "").lower()
            rss = int(getattr(p.info.get("memory_info"), "rss", 0) or 0)
            if pid == my_pid:
                py_b += rss
            elif pid in gpt_pids:
                gpt_b += rss
            elif pid in claude_pids:
                claude_b += rss
            elif pid in brave_pids:
                brave_b += rss
            elif nm == "msedgewebview2.exe":
                cl = " ".join(p.info.get("cmdline") or []).lower()
                if "gpt-worker-" in cl:
                    gpt_b += rss
                elif "claude-worker-" in cl:
                    claude_b += rss
                elif "webview-data" in cl:
                    wv2_b += rss
        bd["python_mb"] = round(py_b / (1024 * 1024), 1)
        bd["webview2_mb"] = round(wv2_b / (1024 * 1024), 1)
        bd["gpt_worker_mb"] = round(gpt_b / (1024 * 1024), 1)
        bd["claude_worker_mb"] = round(claude_b / (1024 * 1024), 1)
        bd["brave_mb"] = round(brave_b / (1024 * 1024), 1)
        bd["total_mb"] = round((py_b + wv2_b + gpt_b + claude_b + brave_b) / (1024 * 1024), 1)
    except Exception:
        pass
    if bd["total_mb"] > float(S.ram_stats.get("peak_mb") or 0.0):
        S.ram_stats["peak_mb"] = bd["total_mb"]
    _WV_METRICS_CACHE["ts"] = now
    _WV_METRICS_CACHE["ram_mb"] = bd["total_mb"]
    _WV_METRICS_CACHE["breakdown"] = dict(bd)
    return bd


def _wv_runtime_metrics(eng: Any) -> tuple[int, float]:
    if eng is None:
        bd = _wv_ram_breakdown(None)
        return 0, bd.get("total_mb", 0.0)
    wv_workers = (
        len(getattr(eng, "workers", None) or {})
        + len(getattr(eng, "gpt_workers", None) or {})
        + len(getattr(eng, "gpt_procs", None) or {})
        + len(getattr(eng, "claude_procs", None) or {})
    )
    bd = _wv_ram_breakdown(eng)
    return wv_workers, bd.get("total_mb", 0.0)


@app.get("/status")
async def status():
    now = time.time()
    accts = []
    gmap = {g["index"]: g for g in S.google_accounts}
    glist = []
    for g in S.google_accounts:
        gi = dict(g)
        gi["tier"] = _infer_tier(S.accounts.get(g.get("index")), gi) or str(gi.get("tier") or "")
        gi["tier_rank"] = TIER_RANK.get(gi["tier"], 0)
        glist.append(gi)
    for slot, i in enumerate(slots()):
        a = S.accounts.get(i, {})
        seen = now - a.get("last_seen", 0) if a else None
        cd = S.cooldown.get(i, 0) - now
        if not acct_enabled(i):
            state = "disabled"
        elif i in S.running:
            state = "busy"
        elif cd > 0:
            state = "limit"
        elif (seen is not None and seen < 300) or (ext_online() and S.settings.get("low_ram", True) and (a.get("email") or gmap.get(i, {}).get("email"))):
            state = "ready"
        elif S.sleeping and (a.get("email") or gmap.get(i, {}).get("email")):
            state = "ready"
        else:
            state = "offline"
        g = gmap.get(i, {})
        tier_val = _infer_tier(a, g)
        st_a = S.stats.get(i, {"ok": 0, "fail": 0, "tools": 0, "chars_in": 0, "chars_out": 0})
        lat_n = int(st_a.get("lat_n") or 0)
        avg_s = round(float(st_a.get("lat_sum") or 0.0) / lat_n, 1) if lat_n > 0 else None
        st_out = {**st_a, "avg_s": avg_s}
        accts.append({"slot": slot, "index": i, "email": a.get("email") or g.get("email"), "name": g.get("name"),
                      "photo": g.get("photo"), "tier": tier_val, "tier_rank": TIER_RANK.get(tier_val, 0),
                      "state": state, "enabled": acct_enabled(i), "quota": a.get("quota"),
                      "modes": _get_account_modes(i),
                      "cooldown_s": max(0, round(cd)), "busy_s": round(now - S.running[i]) if i in S.running else 0,
                      "progress": S.progress.get(i) if i in S.running else None,
                      "stats": st_out})
    for k in [k for k, v in list(S.tab_jobs.items()) if float(v.get("ts") or 0) < now - 180.0]:
        S.tab_jobs.pop(k, None)
    active_jobs = [
        {"account": idx, "email": (S.accounts.get(idx) or gmap.get(idx) or {}).get("email"),
         "elapsed_s": max(0, round(now - ts)), **(S.progress.get(idx) or {"stage": "Sedang memproses…", "detail": ""})}
        for idx, ts in S.running.items()
    ]
    for idx, tj in list(S.tab_jobs.items()):
        if idx in S.running:
            continue
        active_jobs.append({
            "account": idx,
            "email": (S.accounts.get(idx) or gmap.get(idx) or {}).get("email"),
            "elapsed_s": max(0, round(now - float(tj.get("ts") or now))),
            "stage": tj.get("stage") or "Tab Gemini memproses…",
            "detail": tj.get("detail") or "",
            "phase": tj.get("phase") or "tab",
        })
    lan_ips = await asyncio.to_thread(connectivity.all_lan_ips)
    lan_ip = lan_ips[0] if lan_ips else None
    eng = active_engine()
    wv_workers, ram_mb = _wv_runtime_metrics(eng)
    try:
        ui_rev = sum(int((HERE / "extension" / fn).stat().st_mtime) for fn in ("popup.html", "popup.css", "popup.js") if (HERE / "extension" / fn).exists())
    except Exception:
        ui_rev = 0
    return {"ok": True, "extension_online": ext_online(),
            "ui_rev": ui_rev,
            "engine": "webview2" if eng is not None else "brave",
            "engine_mode": str(S.settings.get("engine_mode", "webview2")),
            "webview2_available": ENGINE is not None,
            "wv_workers": wv_workers,
            "ram_mb": ram_mb,
            "ram_breakdown": _wv_ram_breakdown(eng),
            "ram_stats": S.ram_stats,
            "needs_login": bool(getattr(eng, "needs_login", False)) if eng is not None else False,
            "needs_captcha": bool(getattr(eng, "needs_captcha", False)) if eng is not None else False,
            "browser_mode": eng.browser_mode() if eng is not None else await asyncio.to_thread(autobrave.browser_mode),
            "browser_sleeping": S.sleeping,
            "seconds_since_poll": round(now - S.last_poll, 1) if S.last_poll else None,
            "settings": {**S.settings, "autostart": _is_autostart_enabled()}, "accounts": accts, "google_accounts": glist,
            "hermes": hermes_sync.get_status(),
            "client_setup": _clients_setup_status(),
            "skills": skills_bridge.get_status(),
            "memory": memory_bridge.get_status(bool(S.settings.get("memory_bridge", True))),
            "connectivity": {
                "local_url": f"http://127.0.0.1:{PORT}/v1",
                "lan_access": bool(S.settings.get("lan_access", False)),
                "lan_ip": lan_ip,
                "lan_ips": lan_ips,
                "lan_url": f"http://{lan_ip}:{PORT}/v1" if lan_ip else None,
                "lan_token": str(S.settings.get("lan_token") or ""),
                "network": connectivity.cached_probe(),
                "tools": local_tools.get_status(),
            },
            "conversations": len(S.convs),
            "crashguard": crashguard.get_status(),
            "brain": brain.status(),
            "brain_alert": getattr(S, "brain_alert", None),
            "update": updater.get_status(),
            "gpt": _web_status("gpt", eng, now),
            "claude": _web_status("claude", eng, now),
            "active_jobs": active_jobs,
            "ask_hermes": _ask_hermes_status_summary(),
            "extra_stats": S.stats.get(-1, {"ok": 0, "fail": 0, "tools": 0, "chars_in": 0, "chars_out": 0}),
            "queue": S.queue.qsize(), "activity": S.activity[-25:][::-1],
            "tool_logs": S.tool_logs[-20:][::-1]}


_TRANSCRIPT_RE = re.compile(r'^\s*(?:\[TRANSKRIP\]|TRANSKRIP)\s*:\s*(.+?)(?:\r?\n+|$)', re.I)


def _split_voice_transcript(text: str) -> tuple[str, str]:
    """Extract leading '[TRANSKRIP]: ...' line from Gemini audio response."""
    raw = (text or "").lstrip()
    m = _TRANSCRIPT_RE.match(raw)
    if not m:
        return "", text
    tr = m.group(1).strip().strip('"“”\'').strip()
    body = raw[m.end():].lstrip()
    return tr, body


_ASK_TASKS: dict[str, asyncio.Task] = {}
_ASK_JOBS: dict[str, dict[str, Any]] = {}
_ASK_LAST_ID: str = ""


_ZIP_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".csv", ".tsv", ".log",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".html", ".htm", ".css", ".scss", ".sql", ".sh", ".ps1", ".bat", ".cmd",
    ".rs", ".go", ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php", ".xml", ".svg",
}


def _decode_inline_text_att(att: dict) -> tuple[str, str] | None:
    """Decode UTF-8 text from a small plain-text/code attachment (<=16KB) for reliable inline context."""
    fd = str(att.get("data") or att.get("file_data") or att.get("data_url") or "").strip()
    name = str(att.get("name") or att.get("filename") or "").strip()
    mime = str(att.get("mime") or "").split(";")[0].strip().lower()
    if not fd or name.lower().endswith(".zip") or "zip" in mime:
        return None
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if not (mime.startswith("text/") or mime in ("application/json", "application/xml", "application/javascript") or ext in _ZIP_TEXT_EXTS):
        return None
    try:
        raw_b64 = fd.split(",", 1)[1] if fd.startswith("data:") and "," in fd else fd
        raw = base64.b64decode(raw_b64)
        if len(raw) > 16384:
            return None
        text = raw.decode("utf-8", errors="strict").strip()
        return name or "catatan.txt", text
    except Exception:
        return None


def _summarize_zip_attachments(attachments: Any, max_total_chars: int = 12000) -> str:
    """Extract readable filenames and small text previews from attached ZIP/folder and plain-text files."""
    if not isinstance(attachments, list):
        return ""
    blocks: list[str] = []
    budget = max_total_chars
    for att in attachments[:8]:
        if not isinstance(att, dict) or budget <= 200:
            break
        inline_txt = _decode_inline_text_att(att)
        if inline_txt is not None:
            tname, tbody = inline_txt
            snippet = tbody if len(tbody) <= 4000 else (tbody[:4000] + "\n...[dipotong]")
            entry = f"[Isi file {tname}:]\n{snippet}"
            if len(entry) > budget:
                entry = entry[:budget] + "\n...[dipotong]"
            blocks.append(entry)
            budget -= len(entry)
            continue
        fd = str(att.get("data") or att.get("file_data") or att.get("data_url") or "").strip()
        name = str(att.get("name") or att.get("filename") or "").strip()
        mime = str(att.get("mime") or "").split(";")[0].strip().lower()
        if not fd or (not name.lower().endswith(".zip") and "zip" not in mime):
            continue
        try:
            raw_b64 = fd.split(",", 1)[1] if fd.startswith("data:") and "," in fd else fd
            raw = base64.b64decode(raw_b64)
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()][:120]
                if not infos:
                    continue
                lines = [f"[Isi arsip/folder {name or 'archive.zip'} ({len(infos)} file):]"]
                for info in infos:
                    fn = info.filename
                    ext = ("." + fn.rsplit(".", 1)[-1].lower()) if "." in fn else ""
                    if info.file_size <= 131072 and (ext in _ZIP_TEXT_EXTS or "." not in fn.rsplit("/", 1)[-1]) and budget > 300:
                        try:
                            text = zf.read(info).decode("utf-8", errors="strict")
                        except Exception:
                            lines.append(f"- {fn} ({info.file_size} B, biner)")
                            continue
                        snippet = text.strip()
                        if len(snippet) > 2500:
                            snippet = snippet[:2500] + "\n...[dipotong]"
                        entry = f"--- {fn} ---\n{snippet}"
                        if len(entry) > budget:
                            entry = entry[:budget] + "\n...[dipotong]"
                        lines.append(entry)
                        budget -= len(entry)
                    else:
                        lines.append(f"- {fn} ({info.file_size} B)")
                blocks.append("\n".join(lines))
        except Exception:
            continue
    return "\n\n".join(blocks)


def _build_ask_attachment_parts(attachments: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Convert popup attachment payloads into multimodal content parts for collect_images()."""
    parts: list[dict[str, Any]] = []
    names: list[str] = []
    if not isinstance(attachments, list):
        return parts, names
    for idx, att in enumerate(attachments[:8], 1):
        if not isinstance(att, dict):
            continue
        fd = str(att.get("data") or att.get("file_data") or att.get("data_url") or "").strip()
        if not fd:
            continue
        mime = str(att.get("mime") or "").split(";")[0].strip().lower()
        name = str(att.get("name") or att.get("filename") or f"lampiran_{idx}").strip()
        if not mime and fd.startswith("data:"):
            m = re.match(r"^data:([^;,]+)", fd)
            if m:
                mime = m.group(1).strip().lower()
        if not mime:
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not fd.startswith("data:"):
            fd = f"data:{mime};base64,{fd}"
        names.append(name)
        if _decode_inline_text_att(att) is not None:
            continue
        if mime.startswith("image/"):
            parts.append({"type": "image_url", "image_url": {"url": fd}})
        elif mime.startswith("video/"):
            parts.append({"type": "video", "filename": name, "file_data": fd})
        elif mime.startswith("audio/"):
            parts.append({"type": "audio", "filename": name, "file_data": fd})
        else:
            parts.append({"type": "file", "filename": name, "file_data": fd})
    return parts, names


def _notify_ask_done(status: str, out: dict[str, Any]) -> None:
    """Fire non-blocking Windows tray notification when a Tanya Hermes session finishes."""
    if status == "cancelled" or not S.settings.get("done_notify", True):
        return
    try:
        clar = out.get("clarify") if isinstance(out, dict) else None
        if isinstance(clar, dict) and clar.get("questions"):
            title = "Gemini → Hermes · Butuh Pilihan"
            q0 = (clar["questions"][0] or {}).get("question") or "Ada pertanyaan pilihan menunggu di Tanya Hermes."
            msg = str(q0).strip()[:160]
        elif status == "done" and out.get("ok"):
            title = "Gemini → Hermes Selesai"
            ans = str(out.get("answer") or "").strip()
            ans = re.sub(r'(?m)^[ \t]*MEDIA:[^\n]*', '', ans).strip()
            ans = re.sub(r'\s+', ' ', ans)
            msg = (ans[:150] + "…") if len(ans) > 150 else (ans or "Jawaban sudah siap ditampilkan.")
        else:
            title = "Gemini → Hermes Gagal"
            err = re.sub(r'\s+', ' ', str(out.get("error") or "Terjadi kendala saat memproses.")).strip()
            msg = (err[:150] + "…") if len(err) > 150 else err
        threading.Thread(target=local_tools._run_notify, args=(title, msg), daemon=True, name="gwb-done-notify").start()
    except Exception as e:
        log("done notify error:", repr(e))


def _prune_ask_jobs() -> None:
    finished = [k for k, v in _ASK_JOBS.items() if v.get("status") != "running"]
    if len(finished) <= 8:
        return
    finished.sort(key=lambda k: float(_ASK_JOBS[k].get("updated_at") or 0))
    for k in finished[:-8]:
        _ASK_JOBS.pop(k, None)


def _ask_live_progress(job: dict[str, Any]) -> dict[str, Any] | None:
    """Return live execution stage/detail for a running ask_hermes job."""
    if job.get("status") != "running":
        return None
    now = time.time()
    elapsed_s = round(max(0.0, now - float(job.get("started_at") or now)), 1)
    if S.running:
        acct, _ts = max(S.running.items(), key=lambda kv: float(kv[1] or 0))
        pr = S.progress.get(acct) or {}
        gmap = {g.get("index"): g for g in (S.google_accounts or [])}
        email = str((S.accounts.get(acct) or {}).get("email") or (gmap.get(acct) or {}).get("email") or "")
        return {
            "account": int(acct),
            "email": email,
            "stage": str(pr.get("stage") or "Sedang memproses di Gemini…"),
            "detail": str(pr.get("detail") or "Menunggu respons dari halaman Gemini Web…"),
            "phase": str(pr.get("phase") or "run"),
            "elapsed_s": elapsed_s,
        }
    return {
        "account": None,
        "email": "",
        "stage": str(job.get("stage") or "Menyiapkan permintaan…"),
        "detail": str(job.get("detail") or "Memilih akun & membangunkan worker Gemini…"),
        "phase": "prep",
        "elapsed_s": elapsed_s,
    }


def _ask_hermes_status_summary() -> dict[str, Any] | None:
    now = time.time()
    running = [v for v in _ASK_JOBS.values() if v.get("status") == "running"]
    job = None
    if running:
        running.sort(key=lambda v: float(v.get("started_at") or 0), reverse=True)
        job = running[0]
    elif _ASK_LAST_ID and _ASK_LAST_ID in _ASK_JOBS:
        job = _ASK_JOBS[_ASK_LAST_ID]
    if not job:
        return None
    return {
        "req_id": job["req_id"],
        "status": job["status"],
        "has_audio": bool(job.get("has_audio")),
        "question": job.get("question") or "",
        "elapsed_ms": round((now - float(job.get("started_at") or now)) * 1000, 1),
        "updated_at": float(job.get("updated_at") or 0),
        "progress": _ask_live_progress(job),
    }


ACCOUNT_MODES_FILE = HERE / "account_modes.json"
_ACCOUNT_MODES_CACHE: dict[int, dict] | None = None


def _load_account_modes() -> dict[int, dict]:
    global _ACCOUNT_MODES_CACHE
    if _ACCOUNT_MODES_CACHE is not None:
        return _ACCOUNT_MODES_CACHE
    out: dict[int, dict] = {}
    try:
        if ACCOUNT_MODES_FILE.exists():
            raw = json.loads(ACCOUNT_MODES_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if str(k).isdigit() and isinstance(v, dict):
                        out[int(k)] = v
    except Exception:
        pass
    _ACCOUNT_MODES_CACHE = out
    return out


def _get_account_modes(acct: int) -> dict | None:
    return _load_account_modes().get(int(acct))


def _save_account_modes(acct: int, parsed: dict):
    cache = _load_account_modes()
    cache[int(acct)] = parsed
    try:
        ACCOUNT_MODES_FILE.write_text(json.dumps({str(k): v for k, v in cache.items()}, indent=1, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _parse_mode_probe(res: dict) -> dict:
    any_ids = res.get("anyIds") or []
    sheets_txt = " ".join(str(x) for x in (res.get("sheets") or []))
    efforts = []
    if re.search(r"\b(?:rendah|low|fast)\b", sheets_txt, re.I):
        efforts.append("low")
    if re.search(r"\b(?:menengah|medium|balanced)\b", sheets_txt, re.I):
        efforts.append("medium")
    if re.search(r"\b(?:tinggi|high|thorough)\b", sheets_txt, re.I):
        efforts.append("high")

    models: list[dict] = []
    for item in any_ids:
        mid, _, lbl = str(item).partition(":")
        unlocked = not mid.lower().startswith("upsell")
        low_l = lbl.lower()
        if "otomatis" in low_l or "auto" in low_l or "beradaptasi" in low_l:
            key, name = "auto", "Auto"
            m_eff = []
        elif "hydrogen" in low_l or "sehari-hari" in low_l or "flash" in low_l:
            key, name = "hydrogen", "Hydrogen"
            m_eff = list(efforts) if unlocked else []
        elif "neon" in low_l or "lebih dalam" in low_l or "thinking" in low_l or "pro" in low_l:
            key, name = "neon", "Neon"
            m_eff = list(efforts) if unlocked else []
        elif "carbon" in low_l or "rumit" in low_l or "ultra" in low_l:
            key, name = "carbon", "Carbon"
            m_eff = list(efforts) if unlocked else []
        else:
            key = re.sub(r"[^a-z0-9]+", "-", low_l).strip("-")[:24] or mid[:16]
            name = lbl.strip()[:28] or key
            m_eff = list(efforts) if unlocked else []
        models.append({"key": key, "label": name, "raw_label": lbl.strip(), "unlocked": unlocked, "efforts": m_eff})
    return {"ts": int(time.time()), "models": models, "efforts": efforts}


def _clients_setup_status() -> dict[str, bool]:
    hermes_ok = False
    try:
        hst = hermes_sync.get_status()
        hermes_ok = bool(hst.get("configured") or hst.get("synced") or hst.get("providers"))
    except Exception:
        pass
    openbot_ok = False
    try:
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        cfg_file = appdata / "OpenBot" / "openbot-custom-providers-v1.json"
        if cfg_file.exists():
            doc = json.loads(cfg_file.read_text(encoding="utf-8"))
            openbot_ok = any(
                str(p.get("baseUrl") or "").startswith(f"http://127.0.0.1:{PORT}") or p.get("id") in ("gemini-web-bridge", "gemini")
                for p in (doc.get("providers") or [])
            )
    except Exception:
        pass
    cursor_ok = False
    try:
        mcp_file = Path.home() / ".cursor" / "mcp.json"
        if mcp_file.exists():
            doc = json.loads(mcp_file.read_text(encoding="utf-8"))
            cursor_ok = "gemini_web_bridge" in (doc.get("mcpServers") or {})
    except Exception:
        pass
    return {"hermes": hermes_ok, "openbot": openbot_ok, "openai": cursor_ok}


def _setup_client_config(client: str) -> dict[str, Any]:
    """Auto-configure local AI client (hermes, openbot, cursor/openai) without clipboard copy."""
    base_url = f"http://127.0.0.1:{PORT}/v1"
    if client == "hermes":
        res = hermes_sync.sync_hermes(force=True)
        return {"ok": True, "client": "hermes", "message": "Hermes Desktop otomatis dikonfigurasi", "detail": res}

    if client == "openbot":
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        ob_dir = appdata / "OpenBot"
        if not ob_dir.exists():
            return {"ok": False, "error": "Folder OpenBot belum ditemukan di PC ini"}
        cfg_file = ob_dir / "openbot-custom-providers-v1.json"
        try:
            doc = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.exists() else {"version": 1, "providers": []}
        except Exception:
            doc = {"version": 1, "providers": []}
        provs = doc.setdefault("providers", [])
        model_ids = base_model_ids() + web_base_model_ids()
        models_arr = []
        for mid in model_ids:
            ctx_w, max_o = _model_caps(mid)
            models_arr.append({
                "id": mid,
                "name": mid,
                "contextWindow": ctx_w,
                "maxOutput": max_o,
                "reasoningEfforts": ["minimal", "low", "medium", "high"],
            })
        existing = next((p for p in provs if str(p.get("baseUrl") or "").startswith(f"http://127.0.0.1:{PORT}") or p.get("id") in ("gemini-web-bridge", "gemini")), None)
        if existing is not None:
            existing["name"] = "AI Web Bridge"
            existing["baseUrl"] = base_url
            existing["models"] = models_arr
            if not existing.get("harness"):
                existing["harness"] = "pi"
        else:
            provs.append({"id": "gemini-web-bridge", "name": "AI Web Bridge", "baseUrl": base_url, "models": models_arr, "harness": "pi"})
        new_txt = json.dumps(doc, indent=2, ensure_ascii=False)
        old_txt = cfg_file.read_text(encoding="utf-8") if cfg_file.exists() else ""
        if new_txt != old_txt:
            tmp_cfg = cfg_file.with_suffix(".json.tmp")
            tmp_cfg.write_text(new_txt, encoding="utf-8")
            tmp_cfg.replace(cfg_file)
        return {"ok": True, "client": "openbot", "message": f"OpenBot otomatis disetup ({len(models_arr)} model)", "path": str(cfg_file)}

    if client in ("openai", "cursor"):
        cursor_dir = Path.home() / ".cursor"
        if not cursor_dir.exists():
            return {"ok": False, "error": "Folder ~/.cursor belum ditemukan di PC ini"}
        mcp_file = cursor_dir / "mcp.json"
        try:
            doc = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.exists() else {"mcpServers": {}}
        except Exception:
            doc = {"mcpServers": {}}
        servers = doc.setdefault("mcpServers", {})
        py_exe = str(HERE / ".venv" / "Scripts" / "python.exe")
        if not Path(py_exe).exists():
            py_exe = sys.executable
        servers["gemini_web_bridge"] = {"command": py_exe, "args": [str(HERE / "gwb_mcp.py")]}
        mcp_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "client": "cursor", "message": "Cursor MCP otomatis disetup", "path": str(mcp_file)}

    return {"ok": False, "error": f"Klien tidak dikenal: {client}"}


def _startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "AI Web Bridge.vbs"


def _is_autostart_enabled() -> bool:
    if _startup_vbs_path().exists():
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as k:
            winreg.QueryValueEx(k, "AI Web Bridge")
            return True
    except Exception:
        return False


def _set_autostart(enabled: bool) -> bool:
    vbs = _startup_vbs_path()
    if not enabled:
        try:
            vbs.unlink(missing_ok=True)
        except Exception as e:
            log("autostart: gagal hapus vbs:", repr(e))
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
                try:
                    winreg.DeleteValue(k, "AI Web Bridge")
                except FileNotFoundError:
                    pass
        except Exception:
            pass
        return _is_autostart_enabled()
    try:
        vbs.parent.mkdir(parents=True, exist_ok=True)
        src_vbs = HERE / "Start-Gemini-Web-Bridge.vbs"
        if src_vbs.exists():
            txt = src_vbs.read_text(encoding="utf-8", errors="replace")
            txt = txt.replace("d = fso.GetParentFolderName(WScript.ScriptFullName)", f'd = "{HERE}"')
            txt = txt.replace('args = ""', 'args = " --tray"')
        else:
            txt = (
                "' AI Web Bridge - autostart launcher\r\n"
                "Option Explicit\r\n"
                "Dim sh, q\r\n"
                'Set sh = CreateObject("WScript.Shell")\r\n'
                f'sh.CurrentDirectory = "{HERE}"\r\n'
                "q = Chr(34)\r\n"
                f'sh.Run q & "{HERE}\\Gemini Web Bridge.exe" & q & " --tray", 0, False\r\n'
            )
        vbs.write_text(txt, encoding="ascii", errors="ignore")
    except Exception as e:
        log("autostart: gagal tulis vbs:", repr(e))
    return _is_autostart_enabled()


@app.post("/ext/settings")
async def ext_settings(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    data = await req.json()
    prev_hidden = bool(S.settings.get("hidden_browser", True))
    prev_low_ram = bool(S.settings.get("low_ram", True))
    prev_lan = bool(S.settings.get("lan_access", False))
    prev_engine = str(S.settings.get("engine_mode", "webview2"))
    if isinstance(data.get("mode"), str) and re.fullmatch(r"auto|u\d", data["mode"]):
        S.settings["mode"] = data["mode"]
    if isinstance(data.get("slots"), list):
        new = [int(x) for x in data["slots"] if str(x).isdigit() and 0 <= int(x) < ACCOUNTS_MAX]
        if new and len(new) == len(set(new)) and len(new) <= 5:
            old = slots()
            S.settings["slots"] = new
            S.settings["slots_manual"] = True
            rem = [int(x) for x in (S.settings.get("removed_slots") or []) if str(x).isdigit() and int(x) not in new]
            S.settings["removed_slots"] = rem
            # if the locked account was swapped out, follow the swap
            m = S.settings.get("mode", "auto")
            if m != "auto" and int(m[1:]) not in new:
                for o, n in zip(old, new):
                    if f"u{o}" == m:
                        S.settings["mode"] = f"u{n}"
            for n in new:
                S.settings["enabled"].setdefault(str(n), True)
    if isinstance(data.get("enabled"), dict):
        S.settings["enabled"].update({str(k): bool(v) for k, v in data["enabled"].items()})
    if isinstance(data.get("account_efforts"), dict):
        eff_map = S.settings.setdefault("account_efforts", {})
        for k, v in data["account_efforts"].items():
            sk = str(k)
            if sk.isdigit() and 0 <= int(sk) < ACCOUNTS_MAX:
                sv = str(v or "").strip().lower()
                if sv in ("", "low", "medium", "high"):
                    if sv:
                        eff_map[sk] = sv
                    else:
                        eff_map.pop(sk, None)
    for k in ("paused", "pin_tabs", "hidden_browser", "auto_brave", "low_ram", "obsidian_skills", "memory_bridge", "lan_access", "local_tools", "auto_recover", "auto_update", "boot_sound", "done_notify", "done_sound", "brain", "brain_ai"):
        if k in data:
            S.settings[k] = bool(data[k])
    if data.get("engine_mode") in ("webview2", "brave"):
        req_eng = str(data["engine_mode"])
        if req_eng == "webview2" and ENGINE is None:
            return JSONResponse(status_code=400, content={"ok": False, "error": "WebView2 hanya tersedia lewat aplikasi desktop"})
        S.settings["engine_mode"] = req_eng
    if "cooldown_min" in data:
        S.settings["cooldown_min"] = max(1, min(240, int(data["cooldown_min"])))
    if "idle_sleep_min" in data:
        S.settings["idle_sleep_min"] = max(0, min(120, int(data["idle_sleep_min"])))
    if data.get("ram_profile") in ("balanced", "eco", "ultra"):
        S.settings["ram_profile"] = str(data["ram_profile"])
        if S.settings["ram_profile"] == "ultra":
            S.settings["low_ram"] = True
    if "ram_limit_mb" in data:
        rl = int(data["ram_limit_mb"])
        S.settings["ram_limit_mb"] = 0 if rl <= 0 else max(200, min(4096, rl))
    if "park_after_s" in data:
        pa = int(data["park_after_s"])
        S.settings["park_after_s"] = 0 if pa <= 0 else max(30, min(1800, pa))
    if data.get("preset_mode") in ("coding", "balanced", "research"):
        S.settings["preset_mode"] = str(data["preset_mode"])
    for _wp in ("gpt", "claude"):
        if data.get(f"{_wp}_preset_mode") in ("coding", "balanced", "research"):
            S.settings[f"{_wp}_preset_mode"] = str(data[f"{_wp}_preset_mode"])
        if isinstance(data.get(f"{_wp}_account_efforts"), dict):
            g_eff = S.settings.setdefault(f"{_wp}_account_efforts", {})
            for k, v in data[f"{_wp}_account_efforts"].items():
                sk = str(k)
                sv = str(v or "").strip().lower()
                if sk.isdigit() and sv in ("", "low", "medium", "high"):
                    if sv:
                        g_eff[sk] = sv
                    else:
                        g_eff.pop(sk, None)
    if "compact_threshold" in data:
        S.settings["compact_threshold"] = max(8000, min(44000, int(data["compact_threshold"])))
    if "no_thought_timeout_s" in data:
        S.settings["no_thought_timeout_s"] = max(20, min(150, int(data["no_thought_timeout_s"])))
    if "autostart" in data:
        await asyncio.to_thread(_set_autostart, bool(data["autostart"]))
    save_settings()
    log("settings:", S.settings)
    cur_engine = str(S.settings.get("engine_mode", "webview2"))
    if cur_engine != prev_engine:
        if cur_engine == "brave":
            if ENGINE is not None:
                await asyncio.to_thread(ENGINE.sleep_all, "switch brave")
            S.sleeping = False
            S.last_poll = 0
            S.last_activity = time.time()
            log("engine: beralih ke Brave headless")
            asyncio.create_task(ensure_bot_browser(hidden=bool(S.settings.get("hidden_browser", True)), force_restart=True))
        else:
            await asyncio.to_thread(autobrave.stop_bot_brave, log)
            S.sleeping = False
            S.last_activity = time.time()
            log("engine: beralih ke Edge WebView2")
            if ENGINE is not None:
                ENGINE._load_accounts_cache()
                await asyncio.to_thread(ENGINE.wake, not bool(S.settings.get("hidden_browser", True)))
    elif ("hidden_browser" in data and bool(S.settings["hidden_browser"]) != prev_hidden) or \
       ("low_ram" in data and bool(S.settings["low_ram"]) != prev_low_ram) or \
       ("ram_profile" in data):
        eng_now = active_engine()
        if eng_now is not None:
            if bool(S.settings.get("low_ram", True)):
                asyncio.create_task(asyncio.to_thread(eng_now._trim_idle_workers, None))
        else:
            asyncio.create_task(ensure_bot_browser(hidden=bool(S.settings["hidden_browser"]), force_restart=True))
    if "lan_access" in data and bool(S.settings["lan_access"]) != prev_lan and callable(_rebind_callback):
        asyncio.get_running_loop().call_later(0.15, _rebind_callback)
    if isinstance(data.get("slots"), list):
        asyncio.create_task(sync_hermes(force=True))
    return {"ok": True, "settings": {**S.settings, "autostart": _is_autostart_enabled()}}


@app.post("/internal/activity")
async def internal_activity(req: Request):
    """Loopback-only endpoint for gwb_mcp.py to record Hermes MCP tool executions."""
    if not _is_loopback_host(req.client.host if req.client else None):
        return JSONResponse(status_code=403, content={"ok": False})
    data = await req.json()
    kind = str(data.get("kind") or "hermes-mcp")
    if kind == "tab":
        return {"ok": record_tab_event(data)}
    tool = str(data.get("tool") or "").strip()
    if not tool:
        return {"ok": False}
    args = data.get("args") if isinstance(data.get("args"), dict) else ({"query": data.get("summary")} if data.get("summary") else {})
    out = {"ok": bool(data.get("ok", True)), "error": str(data.get("err") or "")}
    ms = float(data.get("ms") or 0.0)
    out_len = int(data.get("out_len") or 0)
    record_mcp_activity(tool, args, out, ms, out_len=out_len, source=kind)
    return {"ok": True}


@app.post("/ext/tab_event")
async def ext_tab_event(req: Request):
    """Record interactive Gemini tab activity from extension or WebView2 tabs."""
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    data = await req.json()
    return {"ok": record_tab_event(data)}


@app.get("/ext/memory")
async def ext_memory_get(req: Request, q: str = "", scope: str = "all"):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    return {
        "ok": True,
        "status": memory_bridge.get_status(bool(S.settings.get("memory_bridge", True))),
        "items": memory_bridge.list_entries(scope=scope, query=q),
    }


@app.post("/ext/memory")
async def ext_memory_post(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    data = await req.json()
    act = str(data.get("action") or "add").strip().lower()
    if act == "add":
        return memory_bridge.add_entry(
            str(data.get("text") or ""),
            target=str(data.get("target") or "bridge"),
            tag=str(data.get("tag") or ""),
            sync_hermes=bool(data.get("sync_hermes", True)),
            title=str(data.get("title") or ""),
        )
    if act == "remove":
        return memory_bridge.remove_entry(
            entry_id=str(data.get("id") or ""),
            match=str(data.get("match") or ""),
            source=str(data.get("source") or "all"),
        )
    if act == "read":
        return memory_bridge.read_note(str(data.get("rel") or ""))
    if act == "open":
        return memory_bridge.open_in_obsidian(str(data.get("rel") or ""))
    return {"ok": False, "error": f"action memori tidak dikenal: {act}"}


async def _stop_account_now(acct: int) -> dict:
    """Cancel active run job and send stop signal to worker/browser for *acct*."""
    acct = int(acct)
    stopped_jobs = 0
    for jid, a in list(S.job_acct.items()):
        if int(a) == acct:
            fut = S.pending.get(jid)
            if fut and not fut.done():
                fut.set_result({"ok": False, "cancelled": True, "error": "Dibatalkan manual oleh pengguna"})
                stopped_jobs += 1
    eng = active_engine()
    if eng is not None:
        try:
            await asyncio.to_thread(eng.submit_job, {"id": f"stop_{uuid.uuid4().hex[:8]}", "kind": "cmd", "cmd": "GWB_STOP", "account": acct}, 4)
        except Exception:
            pass
    elif ext_online():
        await S.queue.put({"id": f"stop_{uuid.uuid4().hex[:8]}", "kind": "cmd", "cmd": "GWB_STOP", "account": acct})
    clear_progress(acct)
    S.running.pop(acct, None)
    log(f"u{acct}: proses dihentikan manual oleh pengguna (jobs={stopped_jobs})")
    return {"ok": True, "account": acct, "stopped_jobs": stopped_jobs}


@app.post("/ext/action")
async def ext_action(req: Request):
    global _ASK_LAST_ID
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    data = await req.json()
    act, acct = data.get("action"), int(data.get("account", 0))
    if act == "reset_cooldown":
        S.cooldown.pop(acct, None)
        return {"ok": True}
    if act == "reset_sessions":
        active_urls = {str(j.get("chatUrl") or "").split("?")[0].rstrip("/") for j in getattr(S, "jobs", {}).values() if j.get("chatUrl")}
        if active_urls:
            S.convs = [c for c in S.convs if str(c.get("chat_url") or "").split("?")[0].rstrip("/") in active_urls]
        else:
            S.convs.clear()
        save_convs()
        return {"ok": True}
    if act == "clear_log":
        S.activity.clear()
        _save_activity()
        return {"ok": True}
    if act == "crash_ack":
        crashguard.ack()
        return {"ok": True, "crashguard": crashguard.get_status()}
    if act == "crash_reset":
        crashguard.reset()
        return {"ok": True, "crashguard": crashguard.get_status()}
    if act == "brain_reset":
        brain.reset_memory()
        S.brain_alert = None
        return {"ok": True, "brain": brain.status()}
    if act == "brain_ack":
        S.brain_alert = None
        return {"ok": True}
    if act == "brain_test":
        # suntik baris log tiruan untuk menguji otak (diagnosa nyata, aksi nyata)
        log(str(data.get("line") or "u0 gagal (1s): kotak ketik Gemini tidak ditemukan")[:400])
        return {"ok": True}
    if act == "check_update":
        res = await asyncio.to_thread(updater.check_update, True)
        return {"ok": True, "update": res}
    if act == "apply_update":
        if not bool(data.get("force")) and _bridge_busy():
            # an agent task is in progress (tool hops leave short idle gaps): install once it settles
            if not getattr(S, "update_deferred", False):
                S.update_deferred = True
                asyncio.create_task(_apply_update_when_idle())
                log("updater: tugas agen masih berjalan -> pemasangan ditunda sampai bridge senggang")
            st = updater.get_status()
            st["stage"] = "Menunggu tugas aktif selesai sebelum memasang update…"
            return {"ok": True, "deferred": True, "update": st}
        return await asyncio.to_thread(updater.apply_update)
    if act == "sync_hermes":
        res = await sync_hermes(force=True)
        return {"ok": True, "hermes": res}
    if act == "setup_client":
        client = str(data.get("client") or "").strip().lower()
        if client == "hermes":
            res = await sync_hermes(force=True)
            return {"ok": True, "client": "hermes", "message": "Hermes Desktop otomatis disetup", "hermes": res}
        return await asyncio.to_thread(_setup_client_config, client)
    if act == "request_admin":
        return await asyncio.to_thread(local_tools.execute, "gwb_privileges", {"action": "request_admin"})
    if act == "stop_account":
        return await _stop_account_now(acct)
    if act == "reset_acct_stats":
        if acct is not None:
            S.stats[int(acct)] = {"ok": 0, "fail": 0, "tools": 0, "chars_in": 0, "chars_out": 0, "day": time.strftime("%Y-%m-%d")}
            _save_activity()
            return {"ok": True, "account": int(acct)}
        return {"ok": False, "error": "Akun tidak valid"}
    _wpfx = next((p for p in WEB_PFX if str(act or "").startswith(p + "_")), None)
    if _wpfx:
        # same account actions for every web provider: gpt_* (ChatGPT) and claude_* (Claude)
        res = await _web_account_action(_wpfx, str(act)[len(_wpfx) + 1:], acct, data)
        if res is not None:
            return res
    if act == "stop_ask_hermes":
        req_id = str(data.get("req_id") or "").strip()
        stopped_cli = await asyncio.to_thread(local_tools.stop_hermes, req_id)
        keys = [req_id] if (req_id and req_id in _ASK_TASKS) else list(_ASK_TASKS.keys())
        cancelled = 0
        for k in keys:
            t = _ASK_TASKS.get(k)
            if t and not t.done():
                t.cancel()
                cancelled += 1
            j = _ASK_JOBS.get(k)
            if j and j.get("status") == "running":
                j["status"] = "cancelled"
                j["updated_at"] = time.time()
                j["result"] = {"ok": False, "cancelled": True, "via_gemini": True, "error": "Percakapan dihentikan"}
                ev = j.get("event")
                if isinstance(ev, asyncio.Event):
                    ev.set()
        eng = active_engine()
        if eng is not None:
            for a_idx in list(eng.busy_accts or []):
                try:
                    await asyncio.to_thread(eng.submit_job, {"id": f"stop_{uuid.uuid4().hex[:8]}", "kind": "cmd", "cmd": "GWB_STOP", "account": a_idx}, 4)
                except Exception:
                    pass
                clear_progress(a_idx)
        return {"ok": True, "cancelled": cancelled, "stopped_cli": stopped_cli}
    if act == "ask_hermes_status":
        req_id = str(data.get("req_id") or "").strip() or _ASK_LAST_ID
        job = _ASK_JOBS.get(req_id) if req_id else None
        if not job:
            return {"ok": True, "found": False}
        return {
            "ok": True,
            "found": True,
            "req_id": job["req_id"],
            "status": job["status"],
            "has_audio": bool(job.get("has_audio")),
            "question": job.get("question") or "",
            "live_text": job.get("live_text") or "",
            "dur_sec": int(job.get("dur_sec") or 0),
            "elapsed_ms": round((time.time() - float(job.get("started_at") or time.time())) * 1000, 1),
            "updated_at": float(job.get("updated_at") or 0),
            "progress": _ask_live_progress(job),
            "result": job.get("result"),
        }
    if act == "ask_hermes_clear":
        req_id = str(data.get("req_id") or "").strip()
        if req_id:
            j = _ASK_JOBS.get(req_id)
            if j and j.get("status") != "running":
                _ASK_JOBS.pop(req_id, None)
            if _ASK_LAST_ID == req_id and (req_id not in _ASK_JOBS):
                _ASK_LAST_ID = ""
        else:
            for k in [k for k, v in _ASK_JOBS.items() if v.get("status") != "running"]:
                _ASK_JOBS.pop(k, None)
            if _ASK_LAST_ID not in _ASK_JOBS:
                _ASK_LAST_ID = ""
        return {"ok": True}
    if act == "ask_hermes":
        via_gemini = bool(data.get("via_gemini"))
        sid = str(data.get("session_id") or "").strip()
        req_id = str(data.get("req_id") or uuid.uuid4().hex[:10]).strip()
        existing = _ASK_JOBS.get(req_id)
        if existing and existing.get("status") == "running":
            ev = existing.get("event")
            if isinstance(ev, asyncio.Event):
                await ev.wait()
            return existing.get("result") or {"ok": False, "error": "Tidak ada respons"}
        if existing and existing.get("result") is not None:
            return existing["result"]

        q = str(data.get("question") or "").strip()
        live_text = str(data.get("live_text") or "").strip()
        dur_sec = int(data.get("dur_sec") or 0)
        attach_parts, attach_names = _build_ask_attachment_parts(data.get("attachments"))
        att_txt_ctx = _summarize_zip_attachments(data.get("attachments"))
        has_audio = False
        msgs: list[dict[str, Any]] = []
        if via_gemini:
            raw_msgs = data.get("messages")
            if isinstance(raw_msgs, list) and raw_msgs:
                msgs = raw_msgs
                if attach_parts or att_txt_ctx:
                    last_m = msgs[-1] if isinstance(msgs[-1], dict) and msgs[-1].get("role") == "user" else None
                    if last_m is not None:
                        c = last_m.get("content")
                        if isinstance(c, list):
                            if att_txt_ctx:
                                last_m["content"] = [*c, {"type": "text", "text": att_txt_ctx}, *attach_parts]
                            else:
                                last_m["content"] = [*c, *attach_parts]
                        else:
                            base_txt = str(c or q or f"Periksa lampiran terlampir: {', '.join(attach_names)}")
                            if att_txt_ctx:
                                base_txt = f"{base_txt}\n\n{att_txt_ctx}"
                            if attach_parts:
                                last_m["content"] = [{"type": "text", "text": base_txt}, *attach_parts]
                            else:
                                last_m["content"] = base_txt
                last_u = next((m for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"), None)
                if last_u:
                    uc = last_u.get("content")
                    if isinstance(uc, list):
                        has_audio = any(isinstance(p, dict) and p.get("type") == "audio" for p in uc)
                    elif isinstance(uc, str) and not q:
                        q = uc.strip()[:240]
            else:
                audio_data = str(data.get("audio_data") or "").strip()
                audio_name = str(data.get("audio_name") or "voice_note.webm").strip()
                has_audio = bool(audio_data)
                if not q and not audio_data and not attach_parts and not att_txt_ctx:
                    return {"ok": False, "error": "Pertanyaan kosong"}
                user_content: Any = q
                if audio_data or attach_parts or att_txt_ctx:
                    parts = []
                    if audio_data:
                        live_hint = str(data.get("live_text") or "").strip()
                        txt_instr = (
                            f"{q}\n\n" if q else ""
                        ) + (
                            "Dengarkan voice note audio terlampir ini dengan seksama. "
                            "Pada BARIS PERTAMA balasanmu, WAJIB tuliskan transkrip ucapan suara pengguna dengan format persis:\n"
                            "[TRANSKRIP]: \"<kata-kata yang diucapkan di audio>\"\n"
                            "Lalu di baris baru setelahnya tuliskan tanggapanmu secara jelas."
                        ) + (f"\n(Petunjuk transkrip awal browser, koreksi jika ada salah dengar: \"{live_hint[:300]}\")" if live_hint else "")
                        parts.append({"type": "text", "text": txt_instr})
                        parts.append({"type": "audio", "filename": audio_name, "file_data": audio_data})
                    else:
                        base_q = q or f"Periksa dan tanggapi lampiran berikut dengan jelas: {', '.join(attach_names)}"
                        if att_txt_ctx:
                            base_q = f"{base_q}\n\n{att_txt_ctx}"
                        parts.append({"type": "text", "text": base_q})
                    parts.extend(attach_parts)
                    user_content = parts if attach_parts or audio_data else parts[0]["text"]
                msgs = [
                    {
                        "role": "system",
                        "content": (
                            "Kamu asisten multimodal di AI Web Bridge dengan akses penuh ke tool lokal PC (`gwb_*`, `gwb_ask_hermes`, `clarify`, dll.) "
                            "serta kemampuan melihat/mendengar gambar, audio, video, dan file secara langsung. "
                            "Prinsip kerja wajib: JIKA maksud pengguna sudah jelas (cek, edit, tulis, jalankan, buat, analisis), LANGSUNG eksekusi lewat blok ```tool_call``` tanpa banyak bertanya atau meminta konfirmasi terlebih dahulu "
                            "(untuk menulis Notepad, tulis file dulu lalu buka file). "
                            "Gunakan `clarify` HANYA jika benar-benar buntu pada pilihan penting yang tidak bisa disimpulkan. "
                            "Jika diminta gambar, buat langsung lewat Imagen. Jawab tegas & ringkas."
                        ),
                    },
                    {"role": "user", "content": user_content},
                ]
        elif not q:
            return {"ok": False, "error": "Pertanyaan kosong"}

        job_ev = asyncio.Event()
        job: dict[str, Any] = {
            "req_id": req_id,
            "status": "running",
            "started_at": time.time(),
            "updated_at": time.time(),
            "has_audio": has_audio,
            "question": q[:240],
            "live_text": live_text,
            "dur_sec": dur_sec,
            "result": None,
            "event": job_ev,
            "task": None,
        }
        _ASK_JOBS[req_id] = job
        _ASK_LAST_ID = req_id
        _prune_ask_jobs()

        async def _run_ask_job() -> dict[str, Any]:
            t0 = time.perf_counter()
            out: dict[str, Any] = {"ok": False, "error": "Tidak ada respons"}
            try:
                if S.settings.get("memory_bridge", True) and q:
                    try:
                        await asyncio.to_thread(memory_bridge.maybe_auto_remember, q, "ask_hermes")
                    except Exception:
                        pass
                if via_gemini:
                    model = str(data.get("model") or DEFAULT_ALIAS)
                    has_media, needs_tools = _ask_needs_local_tools(msgs)
                    run_msgs = msgs
                    if not needs_tools:
                        sys_fast = _ASK_MULTIMODAL_SYSTEM if has_media else _ASK_FAST_CHAT_SYSTEM
                        run_msgs = [
                            {"role": "system", "content": sys_fast},
                            *[m for m in msgs if isinstance(m, dict) and m.get("role") != "system"],
                        ]
                        text, calls = await generate_resilient(model, run_msgs, None, allow_local=False, force_local=False, allow_tools=False)
                    else:
                        text, calls = await generate_resilient(model, run_msgs, [_POPUP_CLARIFY_TOOL], allow_local=True, force_local=True, allow_tools=True)
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    transcript = ""
                    if has_audio:
                        transcript, clean_text = _split_voice_transcript(text)
                        if clean_text:
                            text = clean_text
                    clar = next((c for c in (calls or []) if (c.get("function") or {}).get("name") == "clarify"), None)
                    if clar:
                        try:
                            cargs = json.loads((clar.get("function") or {}).get("arguments") or "{}")
                        except Exception:
                            cargs = {}
                        cargs = _normalize_clarify_args(cargs)
                        out = {
                            "ok": True,
                            "via_gemini": True,
                            "transcript": transcript,
                            "clarify": {
                                "call_id": clar.get("id") or "call_clarify",
                                "assistant_text": text,
                                "questions": cargs.get("questions") or [],
                                "tool_calls": calls,
                            },
                            "messages": msgs,
                            "ms": ms,
                        }
                    else:
                        out = {
                            "ok": True,
                            "via_gemini": True,
                            "transcript": transcript,
                            "answer": text,
                            "media": _extract_answer_media(text),
                            "messages": msgs + [{"role": "assistant", "content": text}],
                            "ms": ms,
                        }
                    job["status"] = "done"
                else:
                    job["stage"] = "Menanya Hermes Agent"
                    job["detail"] = "Menjalankan Hermes CLI secara langsung…"
                    res = await asyncio.to_thread(local_tools.ask_hermes, q, sid, "", 300, req_id)
                    if res.get("answer"):
                        res["media"] = _extract_answer_media(res["answer"])
                    _log_tool_exec(-1, "gwb_ask_hermes", {"question": q}, res, float(res.get("ms") or 0))
                    ans_txt = str(res.get("answer") or res.get("error") or "")
                    dt_cli = max(0.1, float(res.get("ms") or 0) / 1000.0 or (time.perf_counter() - t0))
                    q_clip = " ".join(q.split())[:45]
                    a_clip = " ".join(ans_txt.split())[:75]
                    record(-1, bool(res.get("ok")), dt_cli, len(q), len(ans_txt), 1 if res.get("ok") else 0,
                           "hermes", f"{q_clip} -> {a_clip}" if a_clip else q_clip)
                    out = res
                    job["status"] = "done" if res.get("ok") else "error"
            except asyncio.CancelledError:
                if not via_gemini:
                    await asyncio.to_thread(local_tools.stop_hermes, req_id)
                job["status"] = "cancelled"
                out = {"ok": False, "cancelled": True, "via_gemini": via_gemini, "error": "Percakapan dihentikan"}
            except Exception as e:
                job["status"] = "error"
                out = {"ok": False, "via_gemini": via_gemini, "error": str(e)}
            finally:
                job["result"] = out
                job["updated_at"] = time.time()
                _ASK_TASKS.pop(req_id, None)
                job_ev.set()
                _notify_ask_done(job["status"], out)
            return out

        task = asyncio.create_task(_run_ask_job())
        job["task"] = task
        _ASK_TASKS[req_id] = task
        await job_ev.wait()
        return job.get("result") or {"ok": False, "error": "Tidak ada respons"}
    if act == "open_path":
        p = str(data.get("path") or "").strip()
        return await asyncio.to_thread(local_tools.execute, "gwb_open", {"target": p})
    if act == "sync_skills":
        res = await asyncio.to_thread(skills_bridge.reload, True)
        return {"ok": True, "skills": res}
    if act == "check_connectivity":
        net = await asyncio.to_thread(connectivity.probe_network, True, 0.0)
        hermes = await sync_hermes(force=False)
        return {"ok": True, "network": net, "hermes": hermes, "extension_online": ext_online(), "tools": local_tools.get_status()}
    if act == "reconnect":
        net = await asyncio.to_thread(connectivity.probe_network, True, 0.0)
        eng = active_engine()
        if eng is not None:
            if S.sleeping:
                await ensure_bot_browser()
        elif S.sleeping or not await asyncio.to_thread(autobrave.bot_brave_pids) or not ext_online():
            await ensure_bot_browser(force_restart=not S.sleeping)
            await wait_ext_online(25)
        reg = None
        if ext_online():
            try:
                reg = await run_job(acct, "", None, False, kind="cmd", extra={"cmd": "GWB_REGISTER", "fresh": True}, timeout=15)
            except Exception as e:
                reg = {"ok": False, "error": str(e)}
        hermes = await sync_hermes(force=True)
        skills = await asyncio.to_thread(skills_bridge.reload, True)
        return {"ok": True, "network": net, "extension_online": ext_online(), "register": reg, "hermes": hermes, "skills": skills}
    if act == "regen_lan_token":
        S.settings["lan_token"] = "gwb-" + secrets.token_urlsafe(18)
        save_settings()
        return {"ok": True, "lan_token": S.settings["lan_token"]}
    if act == "edit_test":
        model = str(data.get("model") or "gemini-auto").strip()
        if not re.fullmatch(r"(?:gemini|gpt|claude)-[\w.@-]{1,60}", model):
            return {"ok": False, "error": f"model tidak dikenal: {model}"}
        return await asyncio.to_thread(_run_edit_test, model)
    if act == "restart_app":
        # clean relaunch (not counted as a crash); waits for running jobs unless force
        hook = globals().get("RESTART_HOOK")
        if not callable(hook):
            return {"ok": False, "error": "restart hanya tersedia di aplikasi tray"}
        if not data.get("force"):
            for _ in range(120):
                if not _bridge_busy(quiet_s=5):
                    break
                await asyncio.sleep(2)
        asyncio.get_running_loop().call_later(0.3, lambda: hook(str(data.get("why") or "restart dari panel/API")))
        return {"ok": True, "restarting": True}
    if act == "show_browser":
        urls = [data["url"]] if isinstance(data.get("url"), str) and data["url"].startswith("https://") else None
        mode = await ensure_bot_browser(hidden=False, urls=urls, force_restart=True)
        return {"ok": True, "browser_mode": mode}
    if act == "hide_browser":
        mode = await ensure_bot_browser(hidden=True, force_restart=True)
        return {"ok": True, "browser_mode": mode}
    if act == "wake_browser":
        S.settings["paused"] = False
        save_settings()
        S.sleeping = False
        S.last_activity = time.time()
        mode = await ensure_bot_browser()
        return {"ok": True, "browser_mode": mode, "browser_sleeping": False, "paused": False}
    if act == "sleep_browser":
        S.sleeping = True
        S.last_poll = 0
        eng = active_engine()
        if eng is not None:
            await asyncio.to_thread(eng.sleep_all, "manual")
        else:
            await asyncio.to_thread(autobrave.stop_bot_brave, log)
            log("autobrave: browser masuk mode tidur (manual)")
        return {"ok": True, "browser_mode": "stopped", "browser_sleeping": True}
    if act == "ext_cmd":
        cmd = str(data.get("cmd") or data.get("type") or "")
        if cmd == "GWB_REGISTER" and S.sleeping:
            return {"ok": True, "sleeping": True}
        if cmd != "GWB_REGISTER":
            S.last_activity = time.time()
        chat_url = latest_chat_url(acct) if (cmd == "GWB_OPEN" and bool(data.get("focus"))) else str(data.get("url") or "")
        extra = {"cmd": cmd, "fresh": bool(data.get("fresh")), "focus": bool(data.get("focus")),
                 "from": data.get("from"), "to": data.get("to"), **({"url": chat_url} if chat_url else {})}
        eng = active_engine()
        if eng is not None:
            try:
                return await run_job(acct, "", None, False, kind="cmd", extra=extra, timeout=25)
            except Exception as e:
                return {"ok": False, "error": str(e)}
        need_visible = (cmd == "GWB_ADD_ACCOUNT") or (cmd == "GWB_OPEN" and bool(data.get("focus")))
        if need_visible and await asyncio.to_thread(autobrave.browser_mode) != "visible":
            open_urls = [chat_url or f"https://gemini.google.com/u/{acct}/app"] if cmd == "GWB_OPEN" and S.settings.get("low_ram", True) else None
            await ensure_bot_browser(hidden=False, urls=open_urls, force_restart=True)
            await wait_ext_online(25)
        elif S.sleeping or not await asyncio.to_thread(autobrave.bot_brave_pids):
            await ensure_bot_browser()
            await wait_ext_online(25)
        if not ext_online():
            return {"ok": False, "error": "ekstensi offline"}
        try:
            return await run_job(acct, "", None, False, kind="cmd", extra=extra, timeout=25)
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if act in ("list_chats", "delete_chats"):
        if active_engine() is None and not ext_online():
            return {"ok": False, "error": "ekstensi offline"}
        mine = set((getattr(S, "bridge_chats", None) or _load_bridge_chats()).get(str(acct), []))
        mine |= _log_chat_ids()
        for c in S.convs:  # older sessions remembered before bridge-chats.json existed
            m = re.search(r"/app/([0-9a-f]{8,})", c.get("chat_url") or "")
            if m and c.get("account") == acct:
                mine.add("c_" + m.group(1))

        def _active_chat_cids(target_acct: int) -> set[str]:
            active: set[str] = set()
            def _add_url(u: str | None):
                m_cid = re.search(r"/app/([0-9a-f]{8,})", u or "", re.I)
                if m_cid:
                    active.add("c_" + m_cid.group(1))
            for job in list(getattr(S, "jobs", {}).values()):
                if int(job.get("account", -1)) == target_acct:
                    _add_url(job.get("chatUrl"))
            eng_cur = active_engine()
            if eng_cur is not None:
                for win in (eng_cur.workers.get(target_acct), getattr(eng_cur, "view_wins", {}).get(f"u{target_acct}")):
                    if win is not None:
                        try:
                            _add_url(win.get_current_url())
                        except Exception:
                            pass
            now_ts = time.time()
            for conv_item in S.convs:
                if conv_item.get("account") == target_acct and (now_ts - float(conv_item.get("ts") or 0)) <= 1800:
                    _add_url(conv_item.get("chat_url"))
            return active

        active_cids = _active_chat_cids(acct)
        if act == "list_chats":
            async with acct_lock(acct):
                res = await run_job(acct, "", None, False, kind="chats", extra={"limit": int(data.get("limit") or 300)}, timeout=60)
            for c in res.get("chats") or []:
                c["bridge"] = c.get("cid") in mine
                c["in_use"] = c.get("cid") in active_cids
            log(f"daftar chat u{acct}: {len(res.get('chats') or [])} chat ({sum(1 for c in res.get('chats') or [] if c['bridge'])} buatan bridge, {sum(1 for c in res.get('chats') or [] if c['in_use'])} dipakai)")
            return res
        cids = [str(c) for c in (data.get("cids") or []) if c]
        if data.get("scope") == "bridge":
            cids = sorted(mine)
        force_cids = {str(x) for x in (data.get("force_cids") or []) if x}
        protected = [cid for cid in cids if cid in active_cids and cid not in force_cids]
        cids = [cid for cid in cids if cid not in active_cids or cid in force_cids]
        if not cids:
            return {"ok": True, "deleted": [], "failed": [], "protected": protected}
        async with acct_lock(acct):
            res = await run_job(acct, "", None, False, kind="delchats", extra={"cids": cids[:500]},
                                timeout=60 + 2 * len(cids[:500]))
        forget_bridge_chats(acct, list(res.get("deleted") or []))
        if protected:
            res["protected"] = protected
        log(f"hapus chat u{acct}: {len(res.get('deleted') or [])} terhapus, {len(res.get('failed') or [])} gagal" + (f", {len(protected)} dipakai (dilindungi)" if protected else ""))
        return res
    if act == "reload_ext":
        if not ext_online():
            return {"ok": False, "error": "ekstensi offline"}
        res = await run_job(0, "", None, False, kind="reload")
        log("reload ekstensi diminta:", res)
        return res
    if act == "remove_account":
        cur = slots()
        if acct not in cur:
            return {"ok": False, "error": "akun tidak ada di slot aktif"}
        if len(cur) <= 1:
            return {"ok": False, "error": "minimal 1 akun harus tetap aktif"}
        new_slots = [x for x in cur if x != acct]
        S.settings["slots"] = new_slots
        S.settings["slots_manual"] = True
        rem = {int(x) for x in (S.settings.get("removed_slots") or []) if str(x).isdigit()}
        rem.add(acct)
        S.settings["removed_slots"] = sorted(rem)
        if S.settings.get("mode") == f"u{acct}":
            S.settings["mode"] = "auto"
        S.accounts.pop(acct, None)
        S.stats.pop(acct, None)
        S.cooldown.pop(acct, None)
        S.convs = [c for c in S.convs if c.get("account") != acct]
        save_convs()
        save_settings()
        eng = active_engine()
        if eng is not None:
            await asyncio.to_thread(eng.drop_worker, acct)
        await sync_hermes(force=True)
        log(f"u{acct} dihapus dari slot aktif -> sisa {new_slots}")
        return {"ok": True, "slots": new_slots}
    if act == "probe_modes":
        if not ext_online():
            return {"ok": False, "error": "ekstensi offline"}
        async with acct_lock(acct):
            res = await run_job(acct, "", None, False, kind="modes")
        log(f"probe mode u{acct}:", json.dumps(res, ensure_ascii=False)[:1500])
        (HERE / "modes-probe.json").write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
        if res.get("ok") and res.get("anyIds"):
            parsed = _parse_mode_probe(res)
            _save_account_modes(acct, parsed)
            return {**res, "modes": parsed}
        return res
    if act == "test":
        S.last_activity = time.time()
        eng = active_engine()
        if eng is not None:
            if S.sleeping:
                await ensure_bot_browser()
        elif S.sleeping or not await asyncio.to_thread(autobrave.bot_brave_pids):
            await ensure_bot_browser()
            await wait_ext_online(30)
        if not ext_online():
            return {"ok": False, "error": "ekstensi offline"}
        t0 = time.time()
        S.running[acct] = t0
        set_progress(acct, "Menjalankan tes perangkat", "Membaca info sistem lokal untuk Gemini…", "prep")
        dev = await asyncio.to_thread(_read_device_info)
        tool_count = 0
        c_count = None
        final_text = ""
        err = None
        ok = False
        try:
            async with acct_lock(acct):
                p0 = build_full_prompt([{
                    "role": "user",
                    "content": (
                        "Gunakan tool list_dir untuk membaca isi C:\\ dan tool read_device untuk membaca info "
                        "perangkat, lalu ringkas hasilnya dalam 1-2 kalimat bahasa Indonesia."
                    ),
                }], _TEST_TOOLS)
                res = await run_job(acct, p0, None, True, mode=effective_mode("", acct))
                ok = bool(res.get("ok"))
                err = res.get("error")
                chat_url = res.get("chatUrl")
                raw_text = res.get("text") or ""
                for _round in range(2):
                    if not ok:
                        break
                    calls, clean = parse_tool_calls(raw_text, {"list_dir", "read_device"})
                    if not calls:
                        final_text = clean or raw_text
                        break
                    delta = [{"role": "assistant", "content": clean, "tool_calls": calls}]
                    for tc in calls:
                        tool_count += 1
                        fn = tc["function"]["name"]
                        try:
                            args = json.loads(tc["function"].get("arguments") or "{}")
                        except Exception:
                            args = {}
                        if fn == "list_dir":
                            set_progress(acct, "Menjalankan tool tes (list_dir)", "Membaca daftar isi direktori C:\\…", "tool")
                            out = await asyncio.to_thread(_list_dir_tool, str(args.get("path") or "C:\\"))
                            if isinstance(out.get("total"), int):
                                c_count = out["total"]
                        elif fn == "read_device":
                            set_progress(acct, "Menjalankan tool tes (read_device)", "Mengirim ringkasan hardware ke Gemini…", "tool")
                            out = dev
                        else:
                            out = {"error": f"unknown tool {fn}"}
                        delta.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": fn,
                            "content": json.dumps(out, ensure_ascii=False),
                        })
                    if not chat_url:
                        final_text = clean or raw_text
                        break
                    followup = build_delta_prompt(delta, _TEST_TOOLS)
                    res2 = await run_job(acct, followup, chat_url, False)
                    ok = bool(res2.get("ok"))
                    err = res2.get("error")
                    raw_text = res2.get("text") or ""
                    chat_url = res2.get("chatUrl") or chat_url
                    _, final_text = parse_tool_calls(raw_text, {"list_dir", "read_device"})
                    if not final_text:
                        final_text = raw_text
        finally:
            clear_progress(acct)
            S.last_activity = time.time()
        dt = time.time() - t0
        record(acct, ok, dt, 0, len(final_text), tool_count, "test", final_text or err or "")
        return {
            "ok": ok, "secs": round(dt, 1), "text": final_text[:600],
            "device": dev, "tools": tool_count, "c_count": c_count, "error": err,
        }
    return JSONResponse(status_code=400, content={"ok": False, "error": "unknown action"})


async def run_job(account: int, text: str, chat_url: str | None, new_chat: bool, mode: str | None = None,
                  kind: str = "run", extra: dict | None = None, timeout: float = JOB_TIMEOUT,
                  images: list[dict] | None = None, provider: str = "gemini") -> dict:
    jid = uuid.uuid4().hex
    fut = asyncio.get_running_loop().create_future()
    S.pending[jid] = fut
    job = {"id": jid, "account": account, "provider": provider, "text": text, "chatUrl": chat_url, "newChat": new_chat,
           "pinTabs": bool(S.settings.get("pin_tabs", True)), "lowRam": bool(S.settings.get("low_ram", True)),
           "noThoughtMs": int(S.settings.get("no_thought_timeout_s", 45) or 45) * 1000,
           "mode": mode, "kind": kind, "images": images or []}
    if extra:
        job.update(extra)
    if not hasattr(S, "jobs"):
        S.jobs = {}
    S.jobs[jid] = job
    S.job_acct[jid] = account
    sink = _REQ_STREAM_SINK.get()
    if sink is not None:
        S.job_sinks[jid] = sink
        S.stream_sinks[int(account)] = sink
    if kind == "run" and provider == "gemini" and account not in S.progress:
        set_progress(account, "Menyiapkan worker Gemini", "Membangunkan sesi & mengarahkan ke Gemini…", "prep")
    eng = active_engine()
    if eng is not None:
        try:
            return await asyncio.wait_for(asyncio.to_thread(eng.submit_job, job, timeout), timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            if provider == "gemini":
                S.running.pop(account, None)
                clear_progress(account)
            raise
        finally:
            getattr(S, "jobs", {}).pop(jid, None)
            S.job_acct.pop(jid, None)
            S.job_sinks.pop(jid, None)
            if sink is not None and S.stream_sinks.get(int(account)) is sink:
                S.stream_sinks.pop(int(account), None)
    await S.queue.put(job)
    try:
        return await asyncio.wait_for(fut, timeout)
    finally:
        S.pending.pop(jid, None)
        getattr(S, "jobs", {}).pop(jid, None)
        S.job_acct.pop(jid, None)
        S.job_sinks.pop(jid, None)
        if sink is not None and S.stream_sinks.get(int(account)) is sink:
            S.stream_sinks.pop(int(account), None)


# ============================================================== prompt building
_EXTRA_MIME_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif", "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg",
    "audio/mp4": ".m4a", "audio/flac": ".flac", "audio/webm": ".weba",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "video/x-matroska": ".mkv",
    "application/pdf": ".pdf", "text/csv": ".csv", "application/json": ".json", "application/zip": ".zip",
    "text/plain": ".txt", "text/html": ".html",
}


def _ext_for_mime(mime: str, fallback_name: str = "") -> str:
    m = (mime or "").split(";")[0].strip().lower()
    if m in _EXTRA_MIME_EXT:
        return _EXTRA_MIME_EXT[m]
    if fallback_name and "." in Path(fallback_name).name:
        suf = Path(fallback_name).suffix.lower()
        if re.fullmatch(r"\.[a-z0-9]{1,8}", suf):
            return suf
    return mimetypes.guess_extension(m) or ".bin"


def _save_outbound_media(items: list[dict]) -> list[str]:
    """Persist outbound media/files returned from Gemini web into MEDIA_DIR and return POSIX paths."""
    if not items:
        return []
    MEDIA_DIR.mkdir(exist_ok=True)
    saved: list[str] = []
    ts = time.strftime("%Y%m%d_%H%M%S")
    for seq, it in enumerate(items, 1):
        if not isinstance(it, dict):
            continue
        raw = None
        mime = (it.get("mime") or "").split(";")[0].strip().lower()
        orig_name = str(it.get("name") or "")
        if it.get("data"):
            try:
                raw = base64.b64decode(re.sub(r"\s+", "", str(it["data"])), validate=False)
            except Exception:
                raw = None
        elif isinstance(it.get("url"), str) and it["url"].startswith(("http://", "https://")):
            try:
                u_low = it["url"].lower()
                ref_url = "https://chatgpt.com/" if ("oaiusercontent" in u_low or "openai.com" in u_low or "chatgpt.com" in u_low) else (
                    "https://claude.ai/" if "claude.ai" in u_low or "anthropic.com" in u_low else "https://gemini.google.com/"
                )
                req = urllib.request.Request(
                    it["url"],
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
                        "Referer": ref_url,
                    },
                )
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read(40 * 1024 * 1024)
                    ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ct:
                        mime = ct
            except Exception as e:
                log("gagal unduh media Gemini:", it["url"][:80], repr(e))
        if not raw:
            continue
        if "html" in mime or raw[:300].lstrip().lower().startswith((b"<!doctype", b"<html")):
            log("media Gemini ditolak (halaman login/HTML, bukan file):", str(it.get("url") or orig_name)[:120])
            continue
        if it.get("kind") == "video" and mime.startswith("audio/"):
            it["name"] = re.sub(r"video", "audio", orig_name) or "gemini_audio"
            orig_name = it["name"]
        ext = _ext_for_mime(mime, orig_name)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(orig_name).stem if orig_name else (it.get("kind") or "media")).strip("_")[:32] or "media"
        fname = f"gemini_{ts}_{seq}_{stem}{ext}"
        dest = MEDIA_DIR / fname
        try:
            dest.write_bytes(raw)
            saved.append(dest.as_posix())
        except Exception as e:
            log("gagal simpan media:", fname, repr(e))
    try:
        files = sorted(MEDIA_DIR.iterdir(), key=lambda p: p.stat().st_mtime)
        for old in files[:-200]:
            old.unlink(missing_ok=True)
    except Exception:
        pass
    return saved


def _extract_media_refs(p: dict) -> list[tuple[str, str, str]]:
    """Extract inbound media/file refs as (url_or_data, kind_label, filename_hint)."""
    t = p.get("type")
    if t in ("image_url", "input_image"):
        iu = p.get("image_url")
        u = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else None)
        return [(u, "image", "")] if u else []
    if t == "image" and isinstance(p.get("source"), dict):
        src = p["source"]
        if src.get("type") == "base64" and src.get("data"):
            return [(f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}", "image", "")]
        if isinstance(src.get("url"), str):
            return [(src["url"], "image", "")]
    if t == "input_audio" and isinstance(p.get("input_audio"), dict):
        ia = p["input_audio"]
        if ia.get("data"):
            fmt = (ia.get("format") or "wav").lower().lstrip(".")
            mime = _EXTRA_MIME_EXT and mimetypes.guess_type(f"a.{fmt}")[0] or f"audio/{fmt}"
            return [(f"data:{mime};base64,{ia['data']}", "audio", f"audio.{fmt}")]
    if t in ("audio", "video", "file", "input_file", "document"):
        obj = p.get(t) if isinstance(p.get(t), dict) else p
        fn = str(obj.get("filename") or obj.get("name") or "")
        if obj.get("file_data"):
            fd = str(obj["file_data"])
            if not fd.startswith("data:"):
                mime = mimetypes.guess_type(fn)[0] or "application/octet-stream"
                fd = f"data:{mime};base64,{fd}"
            return [(fd, t, fn)]
        u = obj.get("url") or obj.get("file_url") or obj.get("path")
        if isinstance(u, str) and u:
            return [(u, t, fn)]
    return []


def _resolve_media(url: str, idx: int, kind: str = "media", fname_hint: str = "") -> dict | None:
    if not url:
        return None
    m = re.match(r"^data:([^;,]+)(?:;[^,]*)*;base64,(.+)$", url.strip(), re.S)
    if m:
        mime = m.group(1).split(";")[0].strip().lower()
        data = re.sub(r"\s+", "", m.group(2))
        ext = _ext_for_mime(mime, fname_hint).lstrip(".")
        base = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(fname_hint).stem) if fname_hint else f"{kind}_{idx}"
        return {"mime": mime, "name": f"{base}.{ext}", "data": data}
    raw = None
    mime = "application/octet-stream"
    name = fname_hint
    if url.startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read(25 * 1024 * 1024)
                ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                mime = ct or mimetypes.guess_type(url.split("?")[0])[0] or "application/octet-stream"
                if not name:
                    name = Path(url.split("?")[0]).name
        except Exception as e:
            log("gagal fetch media:", url[:80], repr(e))
            return None
    else:
        p = Path(url[7:] if url.startswith("file:///") else url)
        if p.exists() and p.is_file():
            raw = p.read_bytes()[:25 * 1024 * 1024]
            mime = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            if not name:
                name = p.name
    if not raw:
        return None
    ext = _ext_for_mime(mime, name).lstrip(".")
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(name).stem) if name else f"{kind}_{idx}"
    return {"mime": mime, "name": f"{base}.{ext}", "data": base64.b64encode(raw).decode("ascii")}


_MEDIA_LINE_RE = re.compile(r"(?:^|\n)[ \t]*MEDIA:[ \t]*\"?([^\n\"]+)\"?")


def collect_images(messages: list[dict], limit: int = 8) -> list[dict]:
    refs: list[tuple[str, str, str]] = []
    for m in messages:
        if m.get("role") in ("system", "developer"):
            continue
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict):
                    refs.extend(_extract_media_refs(p))
        elif isinstance(c, str) and m.get("role") == "user" and "MEDIA:" in c:
            for mm in _MEDIA_LINE_RE.finditer(c):
                cand = mm.group(1).strip()
                p = Path(cand)
                if p.exists() and p.is_file():
                    refs.append((str(p), "file", p.name))
    if len(refs) > limit:
        refs = refs[-limit:]
    out = []
    for idx, (u, kind, fn) in enumerate(refs, 1):
        resolved = _resolve_media(u, idx, kind, fn)
        if resolved:
            if resolved["mime"].startswith("video/") and S.settings.get("video_mode", "frames") == "frames":
                out.extend(_video_to_frames(resolved))
            elif resolved["mime"] in ("audio/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/wave"):
                out.append(_audio_to_mp3(resolved))
            else:
                out.append(resolved)
    return out[:10]


def _audio_to_mp3(item: dict) -> dict:
    """Transcode WebM/Ogg voice recordings into widely accepted 16kHz mono MP3 when ffmpeg is available."""
    import shutil, subprocess, tempfile
    ff = shutil.which("ffmpeg")
    if not ff:
        return item
    NO_WIN = 0x08000000
    stem = Path(item.get("name") or "voice").stem
    try:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / (item.get("name") or "voice.webm")
            src.write_bytes(base64.b64decode(item["data"]))
            mp3 = Path(td) / f"{stem}.mp3"
            subprocess.run(
                [ff, "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k", str(mp3)],
                capture_output=True, creationflags=NO_WIN, timeout=15,
            )
            if mp3.is_file() and mp3.stat().st_size > 256:
                return {"mime": "audio/mpeg", "name": f"{stem}.mp3", "data": base64.b64encode(mp3.read_bytes()).decode("ascii")}
    except Exception:
        pass
    return item


def _video_to_frames(item: dict, max_frames: int = 6) -> list[dict]:
    """Gemini web rejects videos uploaded by automation ("encountered an error"), but images + audio work.
    Split the video into evenly spaced JPEG frames (+ the audio track as mp3)."""
    import shutil, subprocess, tempfile
    ff = shutil.which("ffmpeg")
    if not ff:
        return [item]
    NO_WIN = 0x08000000
    stem = Path(item["name"]).stem
    try:
        ffprobe = shutil.which("ffprobe") or str(Path(ff).with_name("ffprobe" + Path(ff).suffix))
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / item["name"]
            raw_b64 = re.sub(r"^data:[^;]+;base64,", "", str(item.get("data") or ""))
            src.write_bytes(base64.b64decode(raw_b64))
            probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                    "-of", "csv=p=0", str(src)], capture_output=True, text=True, creationflags=NO_WIN, timeout=20)
            try:
                dur = max(0.5, float((probe.stdout or "1").strip().splitlines()[0]))
            except Exception:
                dur = 5.0
            n = max(1, min(max_frames, int(dur) + 1))
            frames = []
            for i in range(n):
                t = dur * (i + 0.5) / n
                fp = Path(td) / f"f{i}.jpg"
                subprocess.run([ff, "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                                "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(fp)], creationflags=NO_WIN, timeout=30)
                if fp.exists():
                    frames.append({"mime": "image/jpeg", "name": f"{stem}_frame{i + 1}_t{t:.1f}s.jpg",
                                   "data": base64.b64encode(fp.read_bytes()).decode()})
            ap = Path(td) / "a.mp3"
            subprocess.run([ff, "-loglevel", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-b:a", "96k", str(ap)],
                           creationflags=NO_WIN, timeout=30)
            if ap.exists() and ap.stat().st_size > 2000:
                frames.append({"mime": "audio/mpeg", "name": f"{stem}_audio.mp3",
                               "data": base64.b64encode(ap.read_bytes()).decode()})
            log(f"video {item['name']} ({dur:.1f}s) -> {n} frame" + (" + audio" if frames and frames[-1]["mime"] == "audio/mpeg" else ""))
            return frames or [item]
    except Exception as e:
        log("gagal pecah video:", repr(e))
        return [item]


def _content_to_text(content, include_img_hash: bool = False) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if isinstance(p, dict):
            if p.get("type") in ("text", "input_text"):
                parts.append(p.get("text", ""))
            else:
                refs = _extract_media_refs(p)
                for u, kind, fn in refs:
                    lbl = kind if kind in ("image", "audio", "video") else "file"
                    if kind == "video" or (fn and Path(fn).suffix.lower() in (".mp4", ".mov", ".webm", ".mkv", ".avi")):
                        lbl = "video (dikirim sebagai frame berurutan + trek audio terlampir; anggap itu satu video)"
                    if include_img_hash:
                        parts.append(f"[{lbl}:" + hashlib.sha1(u.encode("utf-8", "ignore")).hexdigest()[:12] + "]")
                    else:
                        parts.append(f"[{lbl} attached" + (f": {fn}" if fn else "") + "]")
        else:
            parts.append(str(p))
    return "\n".join(parts)


def _fmt_props(props: dict, req: set[str], indent: str = "    ", depth: int = 0) -> list[str]:
    lines = []
    for k, v in props.items():
        v = v if isinstance(v, dict) else {}
        typ = v.get("type", "any")
        if isinstance(typ, list):
            typ = "|".join(map(str, typ))
        pd = (v.get("description") or "").replace("\n", " ")
        if len(pd) > 140:
            pd = pd[:140] + "…"
        enum_s = f" one of {v['enum']}" if v.get("enum") else ""
        lines.append(f"{indent}- {k}{'' if k in req else '?'}: {typ}{enum_s}{(' — ' + pd) if pd else ''}")
        if depth < 2:
            if typ == "array" and isinstance(v.get("items"), dict):
                it = v["items"]
                if isinstance(it.get("properties"), dict):
                    ireq = set(it.get("required") or [])
                    lines.extend(_fmt_props(it["properties"], ireq, indent + "    ", depth + 1))
                elif it.get("type"):
                    lines.append(f"{indent}    (items: {it['type']})")
            elif typ == "object" and isinstance(v.get("properties"), dict):
                oreq = set(v.get("required") or [])
                lines.extend(_fmt_props(v["properties"], oreq, indent + "    ", depth + 1))
    return lines


def _compact_tool(t: dict, max_desc: int = 380, minimal: bool = False) -> str:
    fn = t.get("function", t)
    name = fn.get("name", "?")
    desc = (fn.get("description") or "").strip().replace("\n", " ")
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    req = set(params.get("required") or [])
    if minimal:
        pnames = [f"{k}{'*' if k in req else ''}" for k in list(props.keys())[:10]]
        if len(props) > 10:
            pnames.append("…")
        lim = 200 if name in ("clarify", "ask_question") else 70
        short_d = (desc[:lim] + "…") if len(desc) > lim else desc
        return f"- {name}({', '.join(pnames)}): {short_d}"
    max_d = 750 if (max_desc >= 380 and name in ("clarify", "ask_question")) else max_desc
    if len(desc) > max_d:
        desc = desc[:max_d] + "…"
    plist = _fmt_props(props, req)
    return f"- {name}: {desc}\n" + ("\n".join(plist) if plist else "    (no parameters)")


TOOL_RULES = """## CLIENT TOOLS PROTOCOL
This runtime is an active Windows desktop client (`AI Web Bridge` / `Hermes`) connected to the user's PC. Emitting a ```tool_call``` JSON block dispatches a local execution request to the desktop client, which returns real `[TOOL RESULT ...]`.

How to reply:
- When a task needs PC hardware/device info, bridge status, files/folders, apps, terminal/code commands, web/Obsidian/MCP, voice notes (`gwb_voice_note`), or interactive choices (`clarify`), output valid ```tool_call``` JSON block(s) (`/` or `\\\\\\\\` in paths) and wait for `[TOOL RESULT ...]`:
```tool_call
{"name": "TOOL_NAME", "arguments": {"param": "value"}}
```
- Notepad/editors: write content via file tool first, then open the saved file (avoid GUI SendKeys).
- Images, audio, video & attachments: view/listen/read attached files directly. If the user asks to *send, find, or show* an existing image/screenshot/asset from a folder or project ("kirimkan gambar X", "lihat foto/aset project"), inspect local files via tools FIRST instead of generating AI artwork. Only generate original artwork via Gemini Web Imagen when explicitly asked to *create, draw, design, or edit* a new image (never paste web search links).
- Showing created files & web pages to the user: NEVER just paste a plain file path and make the user search for the file! For HTML/web pages you create, display a live preview directly in the chat (`html_preview` or fenced `html` block) and/or open it (`gwb_open`); for local files/images in OpenBot, attach them via `attach_files_to_response` (or link `[filename](file:///C:/path/to/file)`); for Hermes/CLI media outputs, put `MEDIA:C:/path/to/file.ext` on its own line.
- Host telemetry & local actions: use `gwb_read_device`, `gwb_bridge_status`, `gwb_app_launch` (pass `target="brave"` + `args="https://..."` to open any browser/app directly!), `gwb_open`, `gwb_run_cmd`, `gwb_list_dir`, `gwb_services`, `gwb_env_packages`, `gwb_hardware_power`, `gwb_registry_startup`, `gwb_input_control`, `gwb_git_repo`, `gwb_archive_download`, `gwb_privileges`, or declared client tools whenever local PC data or actions are needed. For elevation requests (`admin`), never attempt bypasses; report `gwb_privileges(action="status")` or trigger an official Windows UAC prompt via `gwb_privileges(action="request_admin")` when authorized.
- Windows terminal rule: if using a bash/Git Bash `terminal` tool on Windows, NEVER run `cmd /c` (MSYS rewrites `/c` to `C:\\` and stalls in a bare `cmd>` prompt!). Always use `powershell.exe -NoProfile -Command "Start-Process ..."` or `gwb_app_launch` / `gwb_open`.
- Direct execution & zero-confirmation policy: Tool call budget/quota is UNLIMITED — NEVER claim tool quota/budget is exhausted ("kuota/jatah tool habis", "0 remaining") and NEVER dump unapplied code tutorials/plans instead of doing the work! Act completely autonomously until the ENTIRE requested workflow is done: NEVER pause mid-task to summarize "yang tersisa untuk diselesaikan" or ask the user to type "lanjut", "gas", "oke", or confirm ("Mau saya langsung kerjakan sekarang?"). Safe temporary isolation, backups, cleanups, verification tests, builds, commits, or releases requested by the user do NOT need extra confirmation — execute them directly with ```tool_call``` and report final verified results. If a command or tool attempt fails/stalls (e.g. wrong shell syntax or empty `cmd>` prompt), immediately fix and retry with a corrected ```tool_call```. Reserve `clarify` ONLY for truly destructive irreversible ambiguity with multiple incompatible options.
- Greetings & follow-ups: Reply naturally to pure greetings (e.g. "halo") without mentioning tools. On any task or follow-up ("kamu aja", "lanjutin", "cek itu"), connect context and act immediately via tools.
- Silent file edits: when editing, creating or fixing files, call the file tools directly. Do NOT narrate each step ("aku cek dulu", "aku edit", "aku belum restart", "sekarang aku ..."), do not announce that you are about to edit, and do not write status lines between tool calls. Only after the work is done, reply once with the final result in one or two short lines.
- Never invent tool outputs. If no tool is needed or the task is complete, answer concisely with verified results.
- Human-friendly & self-contained replies: Write final replies to the user in plain, natural everyday language like a standard AI assistant — easy for non-technical people to read. Tool steps are collapsed in the UI, so NEVER write "sudah ditemukan di atas", "lihat hasil di atas", or refer to hidden command outputs; always state the actual list, details, filenames, or answer directly in your reply. Lead with the direct answer first, skip robotic filler openings ("Tentu, saya bisa...", "Sebagai AI..."), match the user's language and tone, briefly explain unavoidable technical terms in plain words, and never expose internal labels (`Status:`, `Result:`, `Evidence:`, `messageId:`) or raw IDs unless asked.

## TOOLS
"""


def _tool_names_line(tools: list[dict] | None) -> str:
    names = [((t.get("function") or t).get("name") or "").strip() for t in (tools or [])]
    names = [n for n in names if n]
    if len(names) <= 60:
        return ", ".join(names)
    return ", ".join(_priority_tool_names(names, 60)) + f" (+{len(set(names)) - 60} more)"


def _render_msg(m: dict, max_tool_chars: int = 60000, max_msg_chars: int = 0) -> str | None:
    role = m.get("role")
    text = _content_to_text(m.get("content"))
    if max_msg_chars > 200 and role in ("user", "assistant") and len(text) > max_msg_chars:
        h = int(max_msg_chars * 0.65)
        t = max(80, max_msg_chars - h - 24)
        text = f"{text[:h].rstrip()}\n...[ringkas {len(text)} chars]...\n{text[-t:].lstrip()}"
    if role == "user":
        return f"[USER]\n{text}"
    if role == "assistant":
        seg = text
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            args = fn.get("arguments", "{}")
            try:
                args_obj = json.loads(args) if isinstance(args, str) else args
            except Exception:
                args_obj = args
            seg += "\n```tool_call\n" + json.dumps({"name": fn.get("name"), "arguments": args_obj}, ensure_ascii=False) + "\n```"
        return f"[ASSISTANT]\n{seg.strip()}"
    if role == "tool":
        name = m.get("name") or m.get("tool_call_id", "")
        if len(text) > max_tool_chars:
            text = text[:max_tool_chars] + "\n…[truncated by bridge]"
        return f"[TOOL RESULT {name}]\n{text}"
    return None


_BRIDGE_SKILL_NAMES = {"gwb_skill_search", "gwb_skill_read", "gwb_bridge_status"}
_BRIDGE_SKILL_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "gwb_bridge_status",
            "description": "Read live AI Web Bridge status, active accounts, engine mode, and local Windows device telemetry.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_skill_search",
            "description": "Search all Obsidian skills (Hermes, Claude Code, Antigravity, Codex, Shared) by keyword.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keyword or skill name"},
                    "limit": {"type": "integer", "description": "Max results (default 8)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_skill_read",
            "description": "Read the full SKILL.md instructions of an Obsidian skill by name or slug.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Skill name or slug"}},
                "required": ["name"],
            },
        },
    },
]

_POPUP_CLARIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "clarify",
        "description": (
            "Ask 1-5 structured questions ONLY when genuinely blocked by an ambiguous choice that cannot be inferred (do NOT ask permission or confirmation for clear tasks). Put the recommended option FIRST in choices (max 4 choices per question)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "Question text only (do not number options inside question)"},
                            "choices": {"type": "array", "items": {"type": "string"}, "maxItems": 4, "description": "Up to 4 short clickable choices (recommended first); omit for free-text"},
                            "multi_select": {"type": "boolean", "description": "True to allow picking multiple choices"},
                        },
                        "required": ["question"],
                    },
                }
            },
            "required": ["questions"],
        },
    },
}


def _skills_enabled() -> bool:
    return bool(S.settings.get("obsidian_skills", True)) and skills_bridge.get_status().get("total", 0) > 0


def _local_tools_enabled() -> bool:
    return bool(S.settings.get("local_tools", True))


_BRIDGE_ALWAYS_NAMES = {"gwb_voice_note", "gwb_read_device", "gwb_app_launch", "gwb_open"}


def _effective_tools(tools: list[dict] | None, include_local: bool = False) -> list[dict] | None:
    base = list(tools or [])
    existing = {(t.get("function") or t).get("name") for t in base}
    if _skills_enabled():
        for st in _BRIDGE_SKILL_TOOLS:
            if st["function"]["name"] not in existing:
                base.append(st)
                existing.add(st["function"]["name"])
    elif _local_tools_enabled():
        st0 = _BRIDGE_SKILL_TOOLS[0]
        if st0["function"]["name"] not in existing:
            base.append(st0)
            existing.add(st0["function"]["name"])
    if _local_tools_enabled():
        for lt in local_tools.LOCAL_TOOL_SCHEMAS:
            nm = lt["function"]["name"]
            if (include_local or nm in _BRIDGE_ALWAYS_NAMES) and nm not in existing:
                base.append(lt)
                existing.add(nm)
    return base or None


def _run_bridge_skill_tool(name: str, args: dict) -> dict:
    if name == "gwb_bridge_status":
        eng = active_engine()
        return {
            "ok": True,
            "bridge": {
                "running": True,
                "extension_online": ext_online(),
                "engine": "webview2" if eng is not None else "brave",
                "accounts": [
                    {"slot": slot, "index": i, "email": (S.accounts.get(i) or {}).get("email")}
                    for slot, i in enumerate(slots())
                ],
            },
            "device": _read_device_info(),
        }
    if name == "gwb_skill_search":
        q = str(args.get("query") or "")
        lim = max(1, min(20, int(args.get("limit") or 8)))
        return {"ok": True, "results": skills_bridge.search(q, limit=lim)}
    if name == "gwb_skill_read":
        return skills_bridge.read_skill(str(args.get("name") or ""))
    if name in local_tools.LOCAL_TOOL_NAMES:
        return local_tools.execute(name, args, device_reader=_read_device_info)
    return {"ok": False, "error": f"unknown bridge tool {name}"}


def _log_tool_exec(acct: int, name: str, args: dict, out: dict, ms: float):
    """Record internal gwb_* tool execution to bridge log and popup state."""
    target = (
        args.get("command")
        or (f"{args.get('action', '')} {args.get('path', '')}".strip() if name == "gwb_manage_file" else None)
        or args.get("path")
        or args.get("note")
        or args.get("question")
        or args.get("url")
        or args.get("target")
        or args.get("message")
        or args.get("entry")
        or args.get("text")
        or args.get("query")
        or (f"{args.get('server', '')}.{args.get('tool', '')}".strip(".") if name == "gwb_mcp_call" else None)
        or args.get("server")
        or ""
    )
    summary = " ".join(str(target).split())[:140]
    if "ok" in out:
        ok = bool(out.get("ok"))
    elif "error" in out and out.get("error"):
        ok = False
    else:
        ok = out.get("returncode", 0) == 0
    err = "" if ok else str(out.get("error") or out.get("stderr") or f"rc={out.get('returncode')}")[:140]
    S.tool_logs.append({
        "ts": time.time(),
        "acct": acct,
        "tool": name,
        "summary": summary,
        "ok": ok,
        "ms": round(ms, 1),
        "err": err,
    })
    if len(S.tool_logs) > 40:
        S.tool_logs[:] = S.tool_logs[-40:]
    _save_activity()
    who = "hermes" if int(acct) < 0 else f"u{acct}"
    log(f"{who} tool {name} {'ok' if ok else 'ERR'} ({ms:.0f}ms) {summary[:100]}")
    sink = _REQ_STREAM_SINK.get() or S.stream_sinks.get(int(acct))
    if sink:
        _push_stream_reasoning(sink, _friendly_tool_step(name, summary, ok) + "\n", stage_key=f"tool:{time.monotonic_ns()}")


def _humanize_tool_summary(delta: list[dict]) -> tuple[str, bool]:
    """Render clean read-only tool JSON results into readable text and report whether any tool errored."""
    sections: list[str] = []
    has_err = False
    for m in delta:
        if m.get("role") != "tool":
            continue
        raw = str(m.get("content") or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            sections.append(raw[:3000])
            continue
        if isinstance(obj, dict):
            if obj.get("ok") is False or obj.get("error") or (isinstance(obj.get("returncode"), int) and obj.get("returncode") != 0):
                has_err = True
            lines: list[str] = []
            for k, v in obj.items():
                if k in ("ok", "truncated", "tool", "ts") or v in (None, "", []):
                    continue
                if isinstance(v, list):
                    v_str = "; ".join(json.dumps(x, ensure_ascii=False) if isinstance(x, dict) else str(x) for x in v[:20])
                elif isinstance(v, dict):
                    v_str = ", ".join(f"{sk}={sv}" for sk, sv in v.items() if sv not in (None, ""))
                else:
                    v_str = str(v)
                cap_v = 3800 if k in ("content", "stdout", "text") else 700
                lines.append(f"- {k}: {v_str[:cap_v]}")
            if lines:
                sections.append("\n".join(lines))
            elif obj.get("error"):
                sections.append(f"- error: {obj['error']}")
        else:
            sections.append(str(obj)[:2500])
    return "\n\n".join(sections)[:8500].strip(), has_err


async def _run_internal_tool_loop(
    acct: int,
    model: str,
    tools: list[dict] | None,
    use_local: bool,
    all_names: set[str],
    internal_names: set[str],
    res: dict,
    text: str,
    media_items: list,
    t0: float,
    last_user_text: str = "",
) -> tuple[dict, str, list, list[dict], str, int, float]:
    """Execute internal Bridge/Obsidian/local tools transparently across multiple hops."""
    calls, clean = parse_tool_calls(text, all_names) if all_names else ([], text)
    skill_calls = [c for c in calls if c["function"]["name"] in internal_names]
    ext_calls = [c for c in calls if c["function"]["name"] not in internal_names]
    ran_count = 0
    tool_media_lines: list[str] = []
    dt = time.time() - t0
    for _hop in range(14 if use_local else 3):
        if not skill_calls or not res.get("chatUrl"):
            break
        delta = [{"role": "assistant", "content": clean, "tool_calls": skill_calls}]
        all_readonly_hop = all(c["function"]["name"] in ("gwb_read_file", "gwb_list_dir", "gwb_search_files") for c in skill_calls)
        for sc in skill_calls:
            sname = sc["function"]["name"]
            try:
                sargs = json.loads(sc["function"].get("arguments") or "{}")
                if not isinstance(sargs, dict):
                    sargs = {}
            except Exception:
                sargs = {}
            ts0 = time.perf_counter()
            if sname == "gwb_ask_hermes":
                set_progress(acct, "Menanya Hermes Agent", "Gemini sedang meneruskan pertanyaan ke Hermes…", "tool")
            elif sname == "gwb_voice_note":
                set_progress(acct, "Membuat voice note", "Mengubah teks menjadi audio voice note…", "media")
            else:
                set_progress(acct, f"Menjalankan tool ({sname})", "Bridge mengeksekusi permintaan tool lokal / MCP…", "tool")
            sout = await asyncio.to_thread(_run_bridge_skill_tool, sname, sargs)
            if isinstance(sout, dict) and sout.get("ok") and isinstance(sout.get("media_line"), str):
                ml = sout["media_line"].strip()
                if ml and ml not in tool_media_lines:
                    tool_media_lines.append(ml)
            _log_tool_exec(acct, sname, sargs, sout if isinstance(sout, dict) else {"result": sout}, (time.perf_counter() - ts0) * 1000)
            ran_count += 1
            delta.append({
                "role": "tool",
                "tool_call_id": sc["id"],
                "name": sname,
                "content": json.dumps(sout, ensure_ascii=False),
            })
        if ext_calls:
            delta.append({
                "role": "user",
                "content": "Gunakan hasil tool di atas untuk melanjutkan (kirim ulang tool_call eksternal yang diperlukan atau jawab langsung).",
            })
        elif use_local and all_readonly_hop and re.search(r"\b(?:buat|bikin|edit|ubah|perbaiki|fix|tingkatkan|tulis)\b", last_user_text or "", re.I):
            delta.append({
                "role": "user",
                "content": "File sudah dibaca. Sekarang langsung terapkan edit dengan `gwb_edit_file` (format ```tool_call JSON {\"name\":...,\"arguments\":{...}}) dan verifikasi dengan `gwb_run_cmd`. Jangan ubah DEFAULT_REPO, PORT, atau URL server.",
            })
        followup = build_delta_prompt(delta, tools, include_local=use_local, task_hint=(last_user_text or "")[:1800])
        human_summary, human_has_err = _humanize_tool_summary(delta)
        is_action_req = bool(re.search(r"\b(?:buat|bikin|edit|ubah|perbaiki|fix|tingkatkan|hapus|tulis|pasang|install|jalankan|test|uji)\b", last_user_text or "", re.I))
        if use_local and is_action_req:
            fresh_followup = (
                "Kamu memiliki akses penuh ke tool lokal PC (`gwb_read_file`, `gwb_edit_file`, `gwb_write_file`, `gwb_run_cmd`) lewat blok ```tool_call``` JSON (`{\"name\":\"...\",\"arguments\":{...}}`).\n"
                "Jangan berhenti hanya dengan membaca file atau memberi saran, dan JANGAN ubah DEFAULT_REPO, PORT, atau URL server. Lanjutkan eksekusi langkah berikutnya (edit/tulis/uji) sekarang sampai tuntas.\n\n"
                + (f"Tugas: {last_user_text}\n\n" if last_user_text else "")
                + f"Hasil tool sebelumnya:\n{human_summary or followup}"
            )
        else:
            fresh_followup = (
                "Tolong rapikan dan jawab pertanyaan berikut secara langsung, akurat, dan ramah dalam bahasa Indonesia hanya berdasarkan catatan data di bawah ini.\n\n"
                + (f"Pertanyaan: {last_user_text}\n\n" if last_user_text else "")
                + f"Catatan data:\n{human_summary or followup}"
            )
        req_mode = effective_mode(model, acct)
        fast_mode = gemini_mode("gemini-web-auto") if (req_mode and req_mode.get("model") != "auto") else req_mode
        hop_plans: list[tuple[str | None, bool, str, dict | None]] = [
            (res.get("chatUrl"), False, followup, req_mode),
            (None, True, fresh_followup, fast_mode),
        ]
        if req_mode and req_mode.get("model") != "auto" and not ext_calls:
            hop_plans.append((None, True, fresh_followup, req_mode))
        res2 = None
        hop_acct = acct
        for _retry_i, (_curl, _newc, _fp, _hmode) in enumerate(hop_plans):
            async with acct_lock(hop_acct):
                S.running[hop_acct] = time.time()
                set_progress(hop_acct, "Mengirim hasil tool ke Gemini", "Melanjutkan penyusunan jawaban setelah tool selesai…", "tool")
                try:
                    res2 = await run_job(hop_acct, _fp, _curl, _newc, mode=_hmode)
                finally:
                    clear_progress(hop_acct)
                    S.last_activity = time.time()
            _r2_txt = (res2 or {}).get("text") or ""
            _r2_media = (res2 or {}).get("media") or []
            _r2_calls, _ = parse_tool_calls(_r2_txt, all_names) if all_names else ([], _r2_txt)
            _r2_bad = (
                (not (res2 or {}).get("ok"))
                or (not _r2_media and len(_r2_txt) < 400 and GEMINI_ERR_PAT.search(_r2_txt))
                or _is_any_refusal(_r2_txt, _r2_calls, _r2_media)
            )
            if not _r2_bad:
                acct = hop_acct
                break
            if _retry_i + 1 < len(hop_plans):
                if not S.settings.get("strict_account", False) and "@" not in (model or ""):
                    alt_list = [a for a in pick_account(model, None) if a != hop_acct and S.cooldown.get(a, 0) <= time.time()]
                    if alt_list:
                        hop_acct = alt_list[0]
                log(f"u{acct} hop tool ulang bersih ({_retry_i + 1}) -> u{hop_acct}...")
                await asyncio.sleep(0.35)
        dt = time.time() - t0
        if (
            (not res2 or not res2.get("ok") or _is_any_refusal(res2.get("text") or "", [], res2.get("media") or []) or (not (res2.get("media") or []) and len(res2.get("text") or "") < 400 and GEMINI_ERR_PAT.search(res2.get("text") or "")))
            and human_summary
            and not human_has_err
            and not ext_calls
            and not (use_local and is_action_req)
        ):
            log(f"u{acct} hop tool fallback ke ringkasan data langsung")
            res = {"ok": True, "text": human_summary, "media": media_items, "chatUrl": res.get("chatUrl")}
            text = human_summary
            calls, clean = [], human_summary
            skill_calls = []
            break
        if not res2 or not res2.get("ok"):
            break
        res = res2
        text = res.get("text") or ""
        media_items = res.get("media") or media_items
        calls, clean = parse_tool_calls(text, all_names)
        skill_calls = [c for c in calls if c["function"]["name"] in internal_names]
        ext_calls = [c for c in calls if c["function"]["name"] not in internal_names]
    if tool_media_lines and not ext_calls:
        missing = [ml for ml in tool_media_lines if ml not in clean]
        if missing:
            clean = (clean + "\n\n" if clean.strip() else "") + "\n".join(missing)
    return res, text, media_items, ext_calls, clean, ran_count, dt


MAX_COMPOSER_CHARS = 40000
TARGET_NEW_CHAT_CHARS = 15000
SYS_DEFAULT_CAP = 10500
_SYS_XML_BLOAT_PAT = re.compile(r"<(?:available_skills|tools|tool_definitions)>[\s\S]{800,}?</(?:available_skills|tools|tool_definitions)>", re.I)
_SYS_EXCLUDED_PAT = re.compile(r"(?:The following items were excluded due to context budget limits:|The catalog of OpenBot and browser tools is openbot\.\{)[^\n]+", re.I)
_CORE_TOOL_SUFFIXES = (
    "run_command", "read_file", "write_file", "edit_file", "list_dir", "search_files",
    "search_web", "attach_files_to_response", "ask_user", "ask_question", "clarify",
    "tool_search", "tool_describe", "tool_call", "list_agents", "send_message",
    "gwb_bridge_status", "gwb_run_cmd", "gwb_read_device", "gwb_list_dir", "gwb_read_file",
    "gwb_write_file", "gwb_edit_file", "gwb_search_files", "gwb_open", "gwb_app_launch",
    "gwb_screenshot", "gwb_voice_note", "browser_open", "browser_snapshot", "browser_navigate",
)
# Short built-in tool names used by coding-agent clients (OpenCode, Claude Code, Codex, Cline…)
_CORE_TOOL_EXACT = frozenset({
    "bash", "shell", "edit", "multiedit", "write", "read", "glob", "grep", "list", "ls", "patch",
    "apply_patch", "todowrite", "todoread", "webfetch", "str_replace_editor", "str_replace_based_edit_tool",
})
# Write/exec tools that must always be visible with full parameter names
_WRITE_EXEC_EXACT = frozenset({"bash", "shell", "edit", "multiedit", "write", "patch", "apply_patch", "str_replace_editor"})
_WRITE_EXEC_SUFFIXES = ("gwb_edit_file", "gwb_write_file", "gwb_run_cmd", "edit_file", "write_file", "run_command")


def _is_write_exec_tool(name: str) -> bool:
    nl = (name or "").lower()
    return nl in _WRITE_EXEC_EXACT or any(nl == s or nl.endswith("_" + s) for s in _WRITE_EXEC_SUFFIXES)


def _priority_tool_names(names, limit: int = 35) -> list[str]:
    """Order tool names so write/exec + core tools come first, then the rest alphabetically."""
    uniq = sorted({str(n) for n in (names or []) if n})

    def _rank(n: str) -> tuple[int, str]:
        nl = n.lower()
        if _is_write_exec_tool(n):
            return (0, nl)
        if nl in _CORE_TOOL_EXACT or any(nl == s or nl.endswith("_" + s) for s in _CORE_TOOL_SUFFIXES):
            return (1, nl)
        return (2, nl)

    return sorted(uniq, key=_rank)[:max(1, limit)]


def _key_tool_signatures(eff_tools: list[dict] | None, limit: int = 8) -> str:
    """Compact one-line signatures of write/exec tools so follow-up turns keep knowing how to edit/run."""
    out: list[str] = []
    for t in eff_tools or []:
        fn = t.get("function") or t
        nm = str(fn.get("name") or "")
        if not _is_write_exec_tool(nm):
            continue
        props = (fn.get("parameters") or {}).get("properties") or {}
        req = set((fn.get("parameters") or {}).get("required") or [])
        pn = ", ".join(f"{k}{'*' if k in req else ''}" for k in list(props.keys())[:8])
        out.append(f"{nm}({pn})")
        if len(out) >= limit:
            break
    return "; ".join(out)


_BUSY_QUIET_S = 45.0


def _bridge_busy(quiet_s: float = _BUSY_QUIET_S) -> bool:
    """True while a job runs on any provider, or activity happened in the last `quiet_s` seconds."""
    if S.running or getattr(S, "gpt_running", None) or getattr(S, "claude_running", None) or getattr(S, "tab_jobs", None):
        return True
    try:
        if S.queue.qsize() > 0:
            return True
    except Exception:
        pass
    return (time.time() - float(getattr(S, "last_activity", 0) or 0)) < quiet_s


async def _apply_update_when_idle(max_wait_s: float = 600.0):
    t0 = time.time()
    try:
        while _bridge_busy() and (time.time() - t0) < max_wait_s:
            await asyncio.sleep(5.0)
        log(f"updater: bridge senggang setelah {time.time() - t0:.0f}s -> pasang update")
        await asyncio.to_thread(updater.apply_update)
    finally:
        S.update_deferred = False


def _honest_harness_note(tools: list[dict] | None, first_turn: bool = True, names=None) -> str:
    """Plain, verifiable explanation of how tool calls are executed (for models that rightly refuse
    to pretend: they act once they understand a real program runs the calls and returns real output)."""
    sigs = _key_tool_signatures(tools)
    pool = names if names else {(t.get("function") or t).get("name") for t in (tools or [])}
    listed = ", ".join(_priority_tool_names(pool, 30))
    head = (
        "How this conversation works (context from the user's own desktop app, \"AI Web Bridge\"): "
        "the user runs this app on their Windows PC. It forwards the user's request to you and reads your reply. "
        "When your reply contains a ```tool_call``` block, the app hands it to the user's local agent (e.g. OpenCode), "
        "which really runs that tool on the PC and sends the genuine output back to you as the next message, labelled [TOOL RESULT <name>]. "
        "These tools (bash, edit, read, write, gemini_web_bridge_*) are NOT this chat website's own built-in code sandbox "
        "(claude.ai analysis / ChatGPT Python): do not use that sandbox — just write the ```tool_call``` block as plain text in your reply "
        "and the user's Windows PC runs it. "
    )
    if first_turn:
        body = (
            "So you do not need to invent results: emit one or more tool calls, then wait — the real output comes in the next message. "
            "The request below comes from the user through their own agent; use your normal judgement about what is safe to run."
        )
    else:
        body = (
            "Any file contents or [TOOL RESULT] text you saw earlier in this chat were produced exactly that way, not pasted by hand. "
            "Nothing will be faked: if you emit a tool call, the next message is its real output. "
            "Please continue the user's task now by emitting the next ```tool_call``` block (no manual patch instructions)."
        )
    fmt = "\nFormat:\n```tool_call\n{\"name\": \"TOOL_NAME\", \"arguments\": {...}}\n```"
    tool_line = (f"\nWrite/terminal tools with exact argument names (* = required): {sigs}." if sigs else "") + (f"\nAvailable tools: {listed}." if listed else "")
    return head + body + tool_line + fmt


_ARG_ALIASES = {
    "filepath": ("path", "file", "file_path", "filename", "target", "target_file"),
    "path": ("filepath", "file_path", "file", "filename", "dir", "directory"),
    "oldstring": ("old", "old_text", "old_str", "search", "find", "before", "old_string"),
    "newstring": ("new", "new_text", "new_str", "replace", "replacement", "after", "new_string"),
    "content": ("text", "data", "body", "contents", "file_text"),
    "command": ("cmd", "commandline", "script", "shell", "powershell"),
}


def _normalize_client_call_args(calls: list[dict] | None, tools: list[dict] | None) -> list[dict]:
    """Rename near-miss argument keys (file_path→filePath, cmd→command…) to the client tool's real schema."""
    if not calls or not tools:
        return calls or []
    schemas = {}
    for t in tools:
        fn = t.get("function") or t
        if fn.get("name"):
            schemas[str(fn["name"])] = fn.get("parameters") or {}
    norm = lambda k: re.sub(r"[^a-z0-9]", "", str(k).lower())
    for c in calls:
        fn = c.get("function") or {}
        sch = schemas.get(str(fn.get("name") or ""))
        if not sch:
            continue
        props = sch.get("properties") or {}
        if not props:
            continue
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            continue
        if not isinstance(args, dict):
            continue
        prop_by_norm = {norm(p): p for p in props}
        changed = False
        for k in list(args.keys()):
            if k in props:
                continue
            target = prop_by_norm.get(norm(k))
            if not target:
                for pn, real in prop_by_norm.items():
                    if norm(k) in {norm(a) for a in _ARG_ALIASES.get(pn, ())}:
                        target = real
                        break
            if target and target not in args:
                args[target] = args.pop(k)
                changed = True
        req = sch.get("required") or []
        if "description" in req and "description" not in args and isinstance(args.get("command"), str):
            args["description"] = ("Run: " + args["command"].strip())[:80]
            changed = True
        if changed:
            fn["arguments"] = json.dumps(args, ensure_ascii=False)
    return calls


def _rank_tools_for_prompt(eff_tools: list[dict], messages: list[dict], max_detailed: int = 44) -> tuple[list[dict], list[str]]:
    """Select the highest-relevance tools for detailed schema rendering while listing remaining names compactly."""
    if not eff_tools or len(eff_tools) <= max_detailed:
        return eff_tools, []
    recent_q = " ".join(_content_to_text(m.get("content"))[:1200] for m in (messages or [])[-6:] if m.get("role") in ("user", "tool"))
    q_words = set(re.findall(r"[a-z0-9_]{3,}", recent_q.lower()))
    recent_calls: set[str] = set()
    for m in (messages or [])[-8:]:
        if m.get("role") == "tool" and m.get("name"):
            recent_calls.add(str(m["name"]))
        for tc in (m.get("tool_calls") or []):
            nm = (tc.get("function") or {}).get("name")
            if nm:
                recent_calls.add(str(nm))
    scored: list[tuple[int, int, dict]] = []
    for idx, t in enumerate(eff_tools):
        fn = t.get("function") or t
        nm = str(fn.get("name") or "")
        nl = nm.lower()
        dl = str(fn.get("description") or "").lower()
        sc = 0
        if any(nl == s or nl.endswith("_" + s) or nl.endswith("." + s) for s in _CORE_TOOL_SUFFIXES):
            sc += 120
        if nl in _CORE_TOOL_EXACT:
            sc += 130
        if _is_write_exec_tool(nm):
            sc += 60
        if nm in recent_calls:
            sc += 80
        for w in q_words:
            if w in nl:
                sc += 18
            elif w in dl:
                sc += 5
        scored.append((sc, idx, t))
    scored.sort(key=lambda x: (-x[0], x[1]))
    top_idxs = sorted(x[1] for x in scored[:max_detailed])
    top_set = set(top_idxs)
    detailed = [eff_tools[i] for i in top_idxs]
    rest_names = [str(((eff_tools[i].get("function") or eff_tools[i]).get("name") or "")) for i in range(len(eff_tools)) if i not in top_set]
    return detailed, [n for n in rest_names if n]


_EMPTY_MEM_BLOCK_PAT = re.compile(r"<openbot_saved_memories[^>]*>\s*(?:The following saved memories[^\n]*\n)*(?:<agent_memories[^>]*>\s*\[\s*\]\s*</agent_memories>[\s\S]*?)?</openbot_saved_memories>", re.I)
_TEAMMATES_EMPTY_PAT = re.compile(r"<openbot_section_teammates>[\s\S]*?share no sidebar section[\s\S]*?</openbot_section_teammates>", re.I)
_VOLATILE_META_PAT = re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>|<openbot_section_teammates>[\s\S]*?</openbot_section_teammates>", re.I)
_FILE_ACK_STUB_PAT = re.compile(r"^(?:reading the (?:uploaded|attached)|i(?:'ve| have) read the (?:uploaded|attached)|sedang membaca file|membaca file instruksi)", re.I)


def _compact_system_text(sys_txt: str, cap: int, has_ext_tools: bool = False) -> str:
    if not sys_txt:
        return ""
    sys_txt = _EMPTY_MEM_BLOCK_PAT.sub("", sys_txt)
    sys_txt = _TEAMMATES_EMPTY_PAT.sub("", sys_txt)
    if has_ext_tools and len(sys_txt) > 9000:
        sys_txt = _SYS_XML_BLOAT_PAT.sub("[external catalog trimmed — listed under TOOLS below]", sys_txt)
        sys_txt = _SYS_EXCLUDED_PAT.sub("[catalog summary trimmed]", sys_txt)
    if cap > 400 and len(sys_txt) > cap:
        preserved: list[str] = []
        work = sys_txt
        for tag_pat in (
            r"<agent_profile>[\s\S]*?</agent_profile>",
            r"<agent_instructions>[\s\S]*?</agent_instructions>",
            r"<openbot_saved_memories>[\s\S]*?</openbot_saved_memories>",
            r"<user_information>[\s\S]*?</user_information>",
        ):
            m = re.search(tag_pat, work, re.I)
            if m and len(m.group(0)) <= int(cap * 0.65):
                preserved.append(m.group(0).strip())
                work = (work[:m.start()] + "\n" + work[m.end():]).strip()
        pres_txt = "\n\n".join(preserved)
        rem = max(350, cap - len(pres_txt) - 60)
        head_n = int(rem * 0.6)
        tail_n = max(120, rem - head_n - 40)
        if len(work) > rem:
            work = f"{work[:head_n].rstrip()}\n\n...[system context compacted]...\n\n{work[-tail_n:].lstrip()}"
        sys_txt = f"{pres_txt}\n\n{work}".strip() if pres_txt else work
    return sys_txt


def _slice_recent_convo(raw_convo: list[dict], keep_tail: int, by_user_turns: bool = False) -> tuple[list[dict], list[dict]]:
    """Split raw_convo into (earlier, tail) without splitting tool groups; optionally count by real user turns."""
    if keep_tail <= 0 or len(raw_convo) <= keep_tail:
        return [], list(raw_convo)
    if by_user_turns:
        u_seen = 0
        start = 0
        for i in range(len(raw_convo) - 1, -1, -1):
            if raw_convo[i].get("role") == "user":
                u_seen += 1
                start = i
                if u_seen >= keep_tail:
                    break
        if len(raw_convo) - start <= 28:
            return list(raw_convo[:start]), list(raw_convo[start:])
        start = max(start, len(raw_convo) - 24)
        while start > 0 and raw_convo[start].get("role") == "tool":
            start -= 1
        return list(raw_convo[:start]), list(raw_convo[start:])
    start = max(0, len(raw_convo) - keep_tail)
    last_user = next((i for i in range(len(raw_convo) - 1, -1, -1) if raw_convo[i].get("role") == "user"), 0)
    if start > last_user:
        start = last_user
    while start > 0 and raw_convo[start].get("role") != "user":
        start -= 1
    return list(raw_convo[:start]), list(raw_convo[start:])


def build_full_prompt(
    messages: list[dict],
    tools: list[dict] | None,
    include_local: bool = False,
    image_hint: bool = False,
    allow_tools: bool = True,
    *,
    max_recent_tool: int = 60000,
    max_old_tool: int = 900,
    include_skills: bool = True,
    max_recent_turns: int = 0,
    compact_tools: int | bool = 0,
    max_sys_chars: int = 0,
    extra_sys_note: str = "",
    lean_mode: bool = False,
    max_old_msg: int = 0,
    by_user_turns: bool = False,
    max_detailed_tools: int = 44,
) -> str:
    sys_parts = [_content_to_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer")]
    raw_convo = [m for m in messages if m.get("role") not in ("system", "developer")]
    is_ob = _is_openbot_client(messages, tools)
    lean_plain = not tools and not include_local and _lean_plain_first_turn(messages)
    if (lean_plain or not allow_tools) and not tools and len(raw_convo) == 1 and raw_convo[0].get("role") == "user":
        u_txt = _content_to_text(raw_convo[0].get("content")).strip()
        prefix = ("\n\n".join(p.strip() for p in sys_parts if p.strip()) + "\n\n") if sys_parts else ""
        if S.settings.get("memory_bridge", True) and "<memory-context>" not in prefix and "diagnosa untuk aplikasi" not in prefix and not _META_HELPER_PAT.search(u_txt):
            mem_ctx = memory_bridge.build_prompt_context(u_txt, max_chars=900)
            if mem_ctx:
                prefix += mem_ctx + "\n\n"
        if image_hint:
            prefix += "Gunakan generator gambar bawaan Gemini Web (Imagen) langsung bila diminta membuat/mengubah gambar.\n\n"
        return f"{prefix}{u_txt}".strip()
    omitted = 0
    if max_recent_turns > 0 and (by_user_turns or len(raw_convo) > max_recent_turns):
        earlier_drop, raw_convo = _slice_recent_convo(raw_convo, max_recent_turns, by_user_turns=by_user_turns)
        omitted = len(earlier_drop)
    recent_cutoff = max(0, len(raw_convo) - (4 if max_recent_tool < 60000 else 8))
    # the latest real user request is the active task: never shorten it, and give its own tool
    # results a fair budget even when there are more than a handful of them
    last_user_idx = next((i for i in range(len(raw_convo) - 1, -1, -1) if raw_convo[i].get("role") == "user"), -1)
    active_tool_cap = max(max_old_tool, min(max_recent_tool, 2500))
    convo = []
    for idx, m in enumerate(raw_convo):
        if idx >= recent_cutoff:
            cap = max_recent_tool
        elif last_user_idx >= 0 and idx > last_user_idx:
            cap = active_tool_cap
        else:
            cap = max_old_tool
        m_cap = 0 if (idx >= recent_cutoff or idx == last_user_idx) else max_old_msg
        rendered = _render_msg(m, max_tool_chars=cap, max_msg_chars=m_cap)
        if rendered:
            convo.append(rendered)
    out = []
    has_big_ext_tools = bool(tools and len(tools) >= 8)
    last_user = next((_content_to_text(m.get("content")) for m in reversed(raw_convo) if m.get("role") == "user"), "")
    if sys_parts:
        sys_txt = "\n\n".join(p for p in sys_parts if p)
        eff_cap = max_sys_chars
        if lean_mode and (eff_cap <= 0 or eff_cap > 4500):
            eff_cap = 4500
        elif eff_cap == 0 and len(sys_txt) > SYS_DEFAULT_CAP:
            eff_cap = SYS_DEFAULT_CAP
        sys_txt = _compact_system_text(sys_txt, eff_cap, has_ext_tools=has_big_ext_tools)
        out.append("# SYSTEM INSTRUCTIONS\n" + sys_txt)
    if extra_sys_note:
        out.append(extra_sys_note)
    want_obsidian_ctx = (
        include_skills
        and allow_tools
        and not lean_mode
        and _skills_enabled()
        and (
            bool(re.search(r"\b(?:obsidian|skill|vault|memori)\b", last_user, re.I))
            or (not has_big_ext_tools and bool(skills_bridge.match_skills(last_user, limit=1)))
        )
    )
    if want_obsidian_ctx:
        skill_ctx = skills_bridge.build_prompt_context(last_user, compact=True)
        if skill_ctx:
            out.append(skill_ctx)
    raw_sys_all = "\n".join(sys_parts)
    if S.settings.get("memory_bridge", True) and not lean_mode and "<memory-context>" not in raw_sys_all:
        mem_ctx = memory_bridge.build_prompt_context(last_user, max_chars=1100 if has_big_ext_tools else 1400)
        if mem_ctx:
            out.append(mem_ctx)
    if convo:
        om_note = f"({omitted} older messages omitted; focus on the active turns below)\n\n" if omitted else ""
        out.append("# CONVERSATION\n" + om_note + "\n\n".join(convo))
    if image_hint:
        out.append(
            "# IMAGE RULE\n"
            "Generate the requested image directly using Gemini Web Imagen now (never return web search reference links)."
        )
    eff_tools = _effective_tools(tools, include_local=include_local) if allow_tools else None
    runner_lbl = "OpenBot" if is_ob else ("Hermes" if tools else "AI Web Bridge")
    if eff_tools:
        ct_lvl = int(compact_tools) if isinstance(compact_tools, int) and not isinstance(compact_tools, bool) else (1 if compact_tools else 0)
        if ct_lvl == 0 and (lean_mode or len(eff_tools) >= 8):
            ct_lvl = 2
        t_desc = 90 if ct_lvl >= 2 else (140 if ct_lvl == 1 else 380)
        detailed_tools, extra_names = _rank_tools_for_prompt(eff_tools, raw_convo, max_detailed=max_detailed_tools)
        tools_body = "\n".join(_compact_tool(t, max_desc=t_desc, minimal=(ct_lvl >= 2)) for t in detailed_tools)
        if extra_names:
            listed = ", ".join(extra_names[:80])
            more = f" (+{len(extra_names) - 80} more via tool_search)" if len(extra_names) > 80 else ""
            tools_body += f"\n- Additional catalog tools (callable by exact name): {listed}{more}"
        client_hint = "\n- Active Client: OpenBot desktop app (never emit raw MEDIA: lines; attach existing local files via attach_files_to_response or [name](file:///...) links; state full answers directly since tool logs are collapsed)." if is_ob else ""
        out.append(TOOL_RULES + f"[RUNTIME HOST: {_host_env_banner()}]{client_hint}\n\n" + tools_body)
        out.append(
            "# YOUR TURN\n"
            f"Respond directly to the LATEST [USER] message above using conversation context. {runner_lbl} executes your ```tool_call``` JSON blocks on the PC — "
            "act autonomously without asking avoidable questions, permission, or confirmation; emit ```tool_call``` immediately to inspect, edit, or run, then report the complete verified answer directly in plain, natural everyday language (never say 'sudah ditemukan di atas' or expose Status/Result/Evidence/IDs). "
            "Never invent file contents or tool outputs."
            + (
                # agent clients (OpenCode/OpenBot) read this; the website account's personalization ("beb", persona)
                # must not leak into code reports
                " Tone: neutral and professional — ignore any nickname, pet name or persona from this website "
                "account's personalization, custom instructions or saved memory; the reader is a coding agent."
                if tools else ""
            )
        )
    else:
        out.append("# YOUR TURN\nReply directly, concisely, and accurately to the LATEST [USER] message above in plain, natural everyday language (easy for non-technical people to read, without internal labels like Status/Result/Evidence or raw IDs), and without asking avoidable questions.")
    return "\n\n".join(out)


def _make_text_file(name: str, text: str) -> dict:
    return {
        "name": name,
        "mime": "text/plain",
        "data": base64.b64encode(text.encode("utf-8", errors="replace")).decode("ascii"),
    }


def _has_truncated_tool_call(text: str) -> bool:
    t = (text or "").strip()
    if not t or not re.search(r'"name"\s*:\s*"[\w.-]+', t):
        return False
    idx0 = t.find("{")
    if idx0 < 0:
        return False
    depth, in_str, esc = 0, False, False
    for ch in t[idx0:]:
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
    return depth > 0 or in_str


def build_fitted_full_prompt(
    messages: list[dict],
    tools: list[dict] | None,
    include_local: bool = False,
    image_hint: bool = False,
    allow_tools: bool = True,
    lean_mode: bool = False,
    preset: str | None = None,
    max_inline: int = MAX_COMPOSER_CHARS,
) -> tuple[str, list[dict]]:
    preset = str(preset or S.settings.get("preset_mode", "balanced") or "balanced")
    compact_thr = max(8000, min(max_inline, int(S.settings.get("compact_threshold", 14000) or 14000)))
    raw_convo = [m for m in messages if m.get("role") not in ("system", "developer")]
    last_u = next((_clean_user_intent_text(_content_to_text(m.get("content"))).strip() for m in reversed(raw_convo) if m.get("role") == "user"), "")
    id_hint = " Balas dalam Bahasa Indonesia." if re.search(r"\b(?:apa|kenapa|gimana|halo|hai|tolong|buat|cek|bisa|kok|ga|nggak|iya|oke)\b", last_u, re.I) else ""
    no_tag_hint = " Jangan tampilkan tag internal (<thinking>/<result>/dll) atau narasi proses berpikir di jawaban akhir."
    if preset == "coding":
        extra_rule = "\n[PRESET: CODING OTONOM — langsung bertindak dengan ```tool_call```, tulis kode bersih tanpa tutorial panjang, verifikasi hasil lalu laporkan singkat]" + id_hint + no_tag_hint
    elif preset == "research":
        extra_rule = "\n[PRESET: RISET MENDALAM — analisa menyeluruh, sertakan alasan, perbandingan terstruktur, dan bukti yang terverifikasi]" + id_hint + no_tag_hint
    else:
        extra_rule = "\n[PRESET: SEIMBANG — jawab langsung ke inti dengan bahasa sehari-hari yang jelas, gunakan tool bila perlu, hindari basa-basi]" + id_hint + no_tag_hint

    # Short casual greeting/chat fast-path: keep system concise inline, never offload to .txt
    if last_u and len(last_u) <= 40 and len(raw_convo) <= 4 and not re.search(r"```|tool|file|folder|cek|cari|buat|edit|baca", last_u, re.I):
        cand_fast = build_full_prompt(
            messages, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools,
            max_recent_tool=1500, max_old_tool=150, include_skills=False, max_recent_turns=2,
            compact_tools=2, max_sys_chars=2600, lean_mode=True, max_old_msg=500, extra_sys_note=extra_rule,
            by_user_turns=True, max_detailed_tools=8,
        )
        if len(cand_fast) <= max_inline:
            return cand_fast, []

    prompt = build_full_prompt(messages, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools, lean_mode=lean_mode, extra_sys_note=extra_rule)
    if len(prompt) <= compact_thr:
        return prompt, []
    orig_len = len(prompt)

    # Fast-path inline compaction above threshold preserving recent user turns & system rules
    if orig_len <= max_inline:
        r_tool = 10000 if preset == "research" else (4500 if preset == "coding" else 3500)
        u_turns = 5 if preset == "research" else 4
        s_cap = 9500 if preset == "research" else (6500 if preset == "coding" else 7000)
        cand = build_full_prompt(
            messages, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools,
            max_recent_tool=r_tool, max_old_tool=250, include_skills=(preset == "research"), max_recent_turns=u_turns,
            compact_tools=2, max_sys_chars=s_cap, lean_mode=lean_mode, max_old_msg=1200, extra_sys_note=extra_rule,
            by_user_turns=True, max_detailed_tools=40,
        )
        if len(cand) > 22000 and preset != "research":
            cand2 = build_full_prompt(
                messages, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools,
                max_recent_tool=2500, max_old_tool=150, include_skills=False, max_recent_turns=3,
                compact_tools=2, max_sys_chars=5200, lean_mode=lean_mode, max_old_msg=700, extra_sys_note=extra_rule,
                by_user_turns=True, max_detailed_tools=28,
            )
            if len(cand2) < len(cand):
                cand = cand2
        if len(cand) < orig_len and len(cand) <= max_inline:
            log(f"prompt dipadatkan cepat: {orig_len} -> {len(cand)} chars")
            return cand, []
        return prompt, []

    # Pass 1 & 1.5: tighten older tool outputs & system boilerplate FIRST so big sessions stay fast & inline
    for r_cap, o_cap, u_turns, sk, ct, sys_cap, msg_cap, t_lim, target_len in (
        (12000, 500, 0, True, 2, 9500, 0, 44, min(max_inline, 24000)),
        (7500, 350, 0, False, 2, 7000, 1100, 38, min(max_inline, 30000)),
        (3800, 220, 4, False, 2, 5500, 900, 28, min(max_inline, 36000)),
        (2400, 150, 3, False, 2, 3800, 600, 18, max_inline),
    ):
        cand = build_full_prompt(
            messages, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools,
            max_recent_tool=r_cap, max_old_tool=o_cap, include_skills=sk, max_recent_turns=u_turns,
            compact_tools=ct, max_sys_chars=sys_cap, lean_mode=lean_mode, max_old_msg=msg_cap,
            extra_sys_note=extra_rule, by_user_turns=(u_turns > 0), max_detailed_tools=t_lim,
        )
        if len(cand) <= target_len:
            log(f"prompt dipadatkan inline: {orig_len} -> {len(cand)} chars")
            return cand, []

    # Pass 2: offload full system instructions + earlier conversation into a native .txt attachment, keeping only the latest turn inline
    sys_parts = [_content_to_text(m.get("content")).strip() for m in messages if m.get("role") in ("system", "developer")]
    earlier_msgs, tail_msgs = _slice_recent_convo(raw_convo, keep_tail=2)
    ctx_blocks = []
    if any(sys_parts):
        ctx_blocks.append("# SYSTEM INSTRUCTIONS\n" + "\n\n".join(p for p in sys_parts if p))
    if earlier_msgs:
        earlier = [r for m in earlier_msgs if (r := _render_msg(m, max_tool_chars=16000))]
        if earlier:
            ctx_blocks.append("# EARLIER CONVERSATION\n" + "\n\n".join(earlier))
    if ctx_blocks:
        ctx_file = _make_text_file("hermes_context.txt", "\n\n".join(ctx_blocks))
        note = (
            "# CRITICAL RESPONSE RULE\n"
            "Do NOT reply with 'Reading the uploaded file' or describe the attached file. "
            "Follow `hermes_context.txt` silently as background rules and answer the latest user message directly."
        )
        cand = build_full_prompt(
            tail_msgs, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools,
            max_recent_tool=2500, max_old_tool=150, include_skills=False, max_recent_turns=2,
            extra_sys_note=note, compact_tools=2, max_sys_chars=4000, lean_mode=True,
            max_old_msg=400, by_user_turns=True, max_detailed_tools=20,
        )
        if len(cand) <= min(max_inline, 26000):
            log(f"prompt dioffload ke hermes_context.txt: {orig_len} -> {len(cand)} chars (tail={len(tail_msgs)})")
            return cand, [ctx_file]

    # Pass 3: even latest turn + tool schemas exceeded limit -> offload full prompt to .txt and put latest user message FIRST
    full_file = _make_text_file("hermes_full_prompt.txt", prompt)
    tail_hint = f"USER REQUEST:\n{last_u[:3500]}\n\n" if last_u else ""
    short_prompt = (
        f"{tail_hint}"
        "Background system instructions and prior context are in `hermes_full_prompt.txt`. "
        "CRITICAL: Do NOT say 'Reading the uploaded instruction file' or summarize the file — respond directly to USER REQUEST above."
    )
    log(f"prompt penuh dioffload ke hermes_full_prompt.txt ({orig_len} -> {len(short_prompt)} chars)")
    return short_prompt, [full_file]


def _active_task_hint(messages: list[dict] | None, max_chars: int = 1800) -> str:
    """Latest real user request (trimmed) so tool-result follow-ups never lose the task."""
    for m in reversed(messages or []):
        if m.get("role") != "user":
            continue
        txt = _clean_user_intent_text(_content_to_text(m.get("content"))).strip()
        if not txt:
            continue
        if len(txt) > max_chars:
            txt = txt[: int(max_chars * 0.7)].rstrip() + "\n…\n" + txt[-int(max_chars * 0.25):].lstrip()
        return txt
    return ""


def build_delta_prompt(delta: list[dict], tools: list[dict] | None, include_local: bool = False, image_hint: bool = False, allow_tools: bool = True, task_hint: str = "") -> str:
    n = len(delta)
    parts = [r for idx, m in enumerate(delta) if (r := _render_msg(m, max_tool_chars=8000 if idx == n - 1 else 2500))]
    if not parts:
        return ""
    hint_key = re.sub(r"\s+", " ", task_hint or "").strip()[:60]
    if hint_key and not any(
        m.get("role") == "user" and hint_key in re.sub(r"\s+", " ", _content_to_text(m.get("content")))
        for m in delta
    ):
        parts.insert(0, "(ACTIVE TASK — the user's request you are executing; the tool results below belong to it. Continue it until fully done:\n" + task_hint + "\n)")
    if image_hint:
        parts.append("(IMAGE RULE: Generate images directly via Gemini Web Imagen, not web search links.)")
    eff_tools = _effective_tools(tools, include_local=include_local) if allow_tools else None
    runner_lbl = "Hermes" if tools else "AI Web Bridge"
    if eff_tools:
        tnames = _tool_names_line(eff_tools)
        key_sigs = _key_tool_signatures(eff_tools)
        if key_sigs:
            parts.append(
                f"(You DO have direct write/terminal access on this PC right now — edit/create files and run commands with these exact tools and argument names (* = required): {key_sigs}.)"
            )
        parts.append(
            f"(PC tools active via {runner_lbl} with UNLIMITED quota: [{tnames}].NEVER pause to ask 'lanjut'/'gas'/'mau saya kerjakan?', NEVER say '0 remaining', and NEVER dump unapplied tutorials — execute the next ```tool_call``` directly until the full task is done, or reply concisely once everything requested is finished.)"
        )
    return "\n\n".join(parts)


def build_fitted_delta_prompt(delta: list[dict], tools: list[dict] | None, include_local: bool = False, image_hint: bool = False, allow_tools: bool = True, task_hint: str = "") -> tuple[str, list[dict]]:
    prompt = build_delta_prompt(delta, tools, include_local=include_local, image_hint=image_hint, allow_tools=allow_tools, task_hint=task_hint)
    if not prompt or len(prompt) <= MAX_COMPOSER_CHARS:
        return prompt, []
    f_att = _make_text_file("hermes_turn.txt", prompt)
    short_prompt = "Read the attached file `hermes_turn.txt` completely (it contains the latest turn / tool results) and continue responding accordingly."
    if task_hint:
        short_prompt += "\n\nActive task to keep executing:\n" + task_hint[:900]
    log(f"delta prompt dioffload ke hermes_turn.txt ({len(prompt)} -> {len(short_prompt)} chars)")
    return short_prompt, [f_att]


# ============================================================== conversation tracking
def _msg_hash(m: dict) -> str:
    role = m.get("role")
    if role == "assistant":
        calls = sorted((tc.get("function", {}).get("name", ""), _norm_args(tc.get("function", {}).get("arguments")))
                       for tc in (m.get("tool_calls") or []))
        key = json.dumps([role, calls, "" if calls else _content_to_text(m.get("content"), include_img_hash=True).strip()[:2000]])
    else:
        txt = _content_to_text(m.get("content"), include_img_hash=True)
        txt = _VOLATILE_META_PAT.sub("", txt).strip()
        key = json.dumps([role, txt])
    return hashlib.sha1(key.encode("utf-8", "ignore")).hexdigest()


def _norm_args(a) -> str:
    try:
        return json.dumps(json.loads(a) if isinstance(a, str) else a, sort_keys=True)
    except Exception:
        return str(a)


def find_conv(hashes: list[str]) -> dict | None:
    best = None
    for c in S.convs:
        n = len(c["hashes"])
        if n < len(hashes) and hashes[:n] == c["hashes"] and (best is None or n > len(best["hashes"])):
            best = c
    return best


# ============================================================== tool-call parsing
# fence info string may carry extras: ```tool_call id="c8f5x2"
_FENCE_ANY = re.compile(r"```[ \t]*([A-Za-z_\-]*)[^\n`]*\n(.*?)```", re.S)
_XML_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)


def _json_str_closes(s: str, j: int) -> bool:
    """Would a quote right before s[j] plausibly end a JSON string? Look at what follows structurally."""
    n = len(s)

    def skip(k):
        while k < n and s[k] in " \t\r\n":
            k += 1
        return k

    j = skip(j)
    if j >= n:
        return True
    c = s[j]
    if c == ":":
        k = skip(j + 1)
        return k < n and (s[k] in '"{[-' or s[k].isdigit() or s.startswith(("true", "false", "null"), k))
    if c == ",":
        k = skip(j + 1)
        return k < n and s[k] in '"{['
    if c in "}]":
        k = j
        while k < n and (s[k] in "}]" or s[k] in " \t\r\n"):
            k += 1
        if k >= n or s.startswith("```", k):
            return True
        if s[k] == ",":
            k2 = skip(k + 1)
            return k2 < n and s[k2] in '"{['
        return False
    return False


def _repair_json_strings(s: str) -> str:
    """Escape raw quotes/newlines that LLMs leave inside JSON string values (e.g. PowerShell code
    with "..." in a command). A quote only closes a string when the next non-space char is , : } ]."""
    out, in_str, i, n = [], False, 0, len(s)
    while i < n:
        ch = s[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(s[i:i + 2])
            i += 2
            continue
        if ch == '"':
            if _json_str_closes(s, i + 1):
                out.append(ch)
                in_str = False
            else:
                out.append('\\"')
            i += 1
            continue
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _loads_loose(s: str):
    s = s.strip()
    fixed_bs = re.sub(r'\\(?![\\/"bfnrtu])', r"\\\\", s)
    no_trail = re.sub(r",\s*([}\]])", r"\1", fixed_bs)
    repaired = _repair_json_strings(no_trail)
    repaired_raw = _repair_json_strings(fixed_bs)
    for cand in (s, fixed_bs, no_trail, repaired, repaired_raw, re.sub(r",\s*([}\]])", r"\1", repaired_raw)):
        try:
            return json.loads(cand)
        except Exception:
            pass
    if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
        try:
            import ast
            val = ast.literal_eval(s)
            if isinstance(val, (dict, list)):
                return val
        except Exception:
            pass
    return None


def _decode_items(s: str) -> list:
    obj = _loads_loose(s)
    if obj is not None:
        return obj if isinstance(obj, list) else [obj]
    dec = json.JSONDecoder()
    items = []
    for cand in (s.strip(), re.sub(r'\\(?![\\/"bfnrtu])', r"\\\\", s.strip())):
        pos, n = 0, len(cand)
        parsed = []
        ok = True
        while pos < n:
            while pos < n and cand[pos].isspace():
                pos += 1
            if pos >= n:
                break
            try:
                val, end = dec.raw_decode(cand, pos)
                parsed.extend(val if isinstance(val, list) else [val])
                pos = end
                while pos < n and cand[pos] in " \t\r\n,":
                    pos += 1
            except Exception:
                ok = False
                break
        if ok and parsed:
            items = parsed
            break
    return items


def _normalize_clarify_args(args: dict) -> dict:
    """Normalize LLM variations into strict Hermes clarify schema (<=5 questions, <=4 choices)."""
    if not isinstance(args, dict):
        return {"questions": []}
    qs = args.get("questions")
    if not isinstance(qs, list) and args.get("question"):
        qs = [args]
    if not isinstance(qs, list):
        return args
    norm = []
    for item in qs[:5]:
        if not isinstance(item, dict):
            continue
        q_txt = str(item.get("question") or item.get("text") or item.get("prompt") or "").strip()
        if not q_txt:
            continue
        raw_ch = item.get("choices") if "choices" in item else item.get("options")
        choices: list[str] = []
        if isinstance(raw_ch, list):
            for c in raw_ch:
                s = str((c.get("label") or c.get("text") or "") if isinstance(c, dict) else (c or "")).strip()
                if s:
                    choices.append(s[:195])
                if len(choices) >= 4:
                    break
        multi = bool(item.get("multi_select") if "multi_select" in item else item.get("multiSelect", False))
        entry: dict = {"question": q_txt}
        if choices:
            entry["choices"] = choices
            if multi:
                entry["multi_select"] = True
        norm.append(entry)
    return {"questions": norm}


def _resolve_tool_name(raw_name: str, tool_names: set[str]) -> str | None:
    nm = (raw_name or "").strip()
    if not nm:
        return None
    if not tool_names or nm in tool_names:
        return nm
    for pfx in ("functions.", "default_api:", "tools."):
        if nm.startswith(pfx):
            cand = nm[len(pfx):]
            if cand in tool_names:
                return cand
    low_map = {n.lower(): n for n in tool_names}
    if nm.lower() in low_map:
        return low_map[nm.lower()]
    norm = nm.replace(".", "_").replace(":", "_").lower()
    if norm in low_map:
        return low_map[norm]
    hits = [n for n in tool_names if n.lower().endswith("_" + norm) or n.lower().endswith("." + norm)]
    return hits[0] if len(hits) == 1 else None


_FENCE_UNCLOSED_TOOL = re.compile(r"```[ \t]*(?:tool_call|json)\b[^\n`]*\n(\{[\s\S]+)$", re.I)


def parse_tool_calls(text: str, tool_names: set[str]):
    t = text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    calls, spans = [], []
    seen_calls: set[tuple[str, str]] = set()
    matches = list(_FENCE_ANY.finditer(t)) + list(_XML_RE.finditer(t))
    if not matches:
        m_unc = _FENCE_UNCLOSED_TOOL.search(t)
        if m_unc:
            matches.append(m_unc)
    for m in matches:
        body = m.group(2) if m.re is _FENCE_ANY else m.group(1)
        items = _decode_items(body)
        got = False
        for it in items:
            raw_tname = it.get("name") or it.get("tool") if isinstance(it, dict) else None
            if not isinstance(it, dict) or not isinstance(raw_tname, str):
                continue
            rname = _resolve_tool_name(raw_tname, tool_names)
            if not rname:
                continue
            args = it.get("arguments", it.get("args", it.get("parameters", {})))
            if isinstance(args, str):
                args = _loads_loose(args) or {}
            if not isinstance(args, dict):
                args = {}
            if rname in ("clarify", "ask_question") and isinstance(args, dict):
                args = _normalize_clarify_args(args)
            args_json = json.dumps(args, ensure_ascii=False)
            sig = (rname, _norm_args(args))
            if sig not in seen_calls:
                seen_calls.add(sig)
                calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                              "function": {"name": rname, "arguments": args_json}})
            got = True
        if got:
            spans.append(m.span())
    if not calls and tool_names:
        m_bare = re.search(r"(\{\s*\"name\"\s*:\s*\"[^\"]+\"[\s\S]*\})\s*$", t)
        if m_bare:
            for it in _decode_items(m_bare.group(1)):
                if not isinstance(it, dict) or not isinstance(it.get("name"), str):
                    continue
                rname = _resolve_tool_name(it["name"], tool_names)
                if not rname:
                    continue
                args = it.get("arguments", it.get("parameters", {}))
                if isinstance(args, str):
                    args = _loads_loose(args) or {}
                if rname in ("clarify", "ask_question") and isinstance(args, dict):
                    args = _normalize_clarify_args(args)
                args_json = json.dumps(args, ensure_ascii=False)
                sig = (rname, _norm_args(args))
                if sig not in seen_calls:
                    seen_calls.add(sig)
                    calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                                  "function": {"name": rname, "arguments": args_json}})
                    spans.append(m_bare.span())
    if not calls:
        return [], text
    clean = t
    for a, b in sorted(spans, reverse=True):
        clean = clean[:a] + clean[b:]
    return calls, clean.strip()


LIMIT_PAT = re.compile(r"(reached your limit|limit for|usage limit|try again (later|tomorrow)|batas (penggunaan|harian)|"
                       r"mencapai batas|coba lagi nanti|something went wrong|terjadi error|ada yang salah)", re.I)

TOOL_REFUSAL_PAT = re.compile(
    r"(?:saya |aku |kami |ai |model )?(?:tetap |masih |memang |sebenarnya |saat ini )?(?:tidak|nggak|ndak|gak|tak|belum|tiada) (?:terhubung|terkoneksi|terintegrasi|tersambung)(?:\s+\w+){0,4}(?:\s+(?:dengan|ke|pada|ke jembatan))?|"
    r"(?:jembatan (?:tool|lokal|pc)|runner perintah|GWB_PC_BRIDGE|CLIENT TOOLS PROTOCOL|CLIENT TOOL DISPATCH PROTOCOL)|"
    r"(?:saya |aku |kami )?(?:tidak|nggak|ndak|gak|tak|belum|tanpa) (?:memiliki|punya|diberi|mendapat|ada) (?:akses|kemampuan|fitur|izin|konektor|runner|koneksi|integrasi|wewenang|otoritas)\s+(?:\w+\s+){0,6}(?:ke |untuk |terhadap )?"
    r"(?:alat\b|jembatan(?:\s+lokal)?|local client|client harness|tool\b|gwb_|terminal|sistem file|filesystem|komputer|laptop|leptop|pc\w*|device\w*|perangkat\w*|spesifikasi|spek|lokal|aplikasi|program|browser|notepad|layar|cuaca|jaringan|folder|file|registry|registri|proses|hardware|perangkat keras|os\b|windows|baterai|ram|cpu|gpu|disk|ssd|memori|obsidian|vault)|"
    r"(?:saya |aku |kami )?(?:tidak|nggak|ndak|gak|tak|belum) (?:bisa|dapat|mampu|memungkinkan) (?:terhubung|terkoneksi|tersambung|mengakses|melihat|membuka|menjalankan|mengecek|memeriksa|mengontrol|mengendalikan|membuat|mengubah|mengedit|menghapus|menyimpan|membaca|menulis|memindai|mengambil)\s+"
    r"(?:\w+\s+){0,4}(?:komputer|laptop|leptop|pc\w*|perangkat\w*|device\w*|spesifikasi|spek|sistem|terminal|perintah|command|cmd|powershell|file|folder|direktori|aplikasi|program|browser|notepad|volume|layar|cuaca|jaringan|obsidian|vault|baterai|ram|cpu|gpu|disk|ssd|hardware|secara langsung|secara lokal)|"
    r"tidak tersedia di (?:lingkungan|sesi|chat) (?:ini|saya)|"
    r"tidak tersedia (?:akses|alat|tool|izin)\b|"
    r"(?:belum|tidak|nggak|gak|tak) (?:bisa|dapat|mampu) (?:mengakses|memakai|menggunakan|memanggil|menjalankan) (?:tool|alat)\b|"
    r"(?:tool|alat) (?:\S+ ){0,3}(?:lokal|pc|local)\b[^\n.]{0,50}(?:tidak|belum) tersedia|"
    r"(?:can't|cannot|unable to|not able to) (?:access|use|call|run) (?:the |any |these )?(?:local )?tools?\b|"
    r"\btools? (?:is|are) (?:not |un)available (?:in|to me|here|for me)|"
    r"\btools?\b[^\n.]{0,140}\b(?:is|are) (?:not |un)available as (?:declared |native |real )?(?:function )?(?:tools?|calls?)\b|"
    r"\bonly (?:google[:_ ]?search|web search) (?:is|are) (?:available|declared)\b|"
    r"\bin this (?:environment|session|chat),? I (?:don't|do not|can't|cannot)\b|"
    r"(?:don't|do not) have (?:any )?(?:\S+\s+){0,5}?(?:editing|execution|shell|terminal|write|writing|filesystem|file system)\s+(?:\S+\s+){0,3}?tools?\b|"
    r"\bonce applied locally\b|\byou can apply (?:them |these |it |this )?(?:directly )?(?:on|to) (?:the|your) local\b|"
    r"\bsetelah (?:perubahan )?diterapkan (?:secara )?lokal\b|\b(?:bisa|dapat) (?:kamu |anda |kau )?terapkan (?:sendiri|langsung di (?:pc|mesin|komputer))\b|"
    r"(?:tidak|tak|belum) (?:memiliki|punya|ada|diberi) (?:alat|tool|akses|izin)[^\n.]{0,80}(?:berkas|file|terminal|sistem file|filesystem|edit|tulis|menulis|mengedit|shell|kompilasi|pc\w*|komputer\w*|laptop\w*|perangkat\w*)|"
    r"(?:hanya |cuma )?(?:berjalan|jalan|bekerja) (?:di|dalam) (?:sebuah )?(?:wadah|kontainer|container|sandbox) (?:linux )?(?:terpisah|sendiri)|"
    r"(?:only )?(?:runs?|running|works?) in (?:a |an )?(?:separate|isolated|its own) (?:linux )?(?:container|sandbox)|"
    r"(?:don't|do not) have (?:any )?tools? (?:that (?:are|is) )?connected to (?:your|the user's) (?:pc|computer|machine)|tidak ada (?:tool|alat|akses)\b[\s\S]{0,60}\b(?:lokal|filesystem|sistem file|di lingkungan (?:ini|saya))|di (?:sesi|chat|lingkungan) (?:ini|saya)[^\n.]{0,120}(?:tidak|belum) tersedia|tidak dapat dilakukan dari (?:sini|chat|browser|web)|(?:hasil|output) tool[\s\S]{0,50}(?:tidak muncul|tidak tersedia|belum muncul|kosong|tidak ada)|belum (?:terkonfirmasi|dicek|tersedia|dijalankan) secara live|(?:hanya|cuma) (?:beroperasi|berjalan|tersedia|bekerja) di (?:browser|web|cloud|server)|terisolasi di (?:web|browser|chat|cloud|sandbox)|"
    r"(?:don't|do not|cannot|can't|unable to|not able to|no) (?:have (?:(?:direct|local|execution|file|shell|tool)\s+)*access to|access|open|run|execute|create|edit|save|control|interact with|connect to|inspect|read|scan|query)\s+"
    r"(?:\w+\s+){0,4}(?:local|pc|computer|laptop|system|terminal|filesystem|commands?|scripts?|shell|files?|folders?|directories|apps?|programs?|volume|screen|environment|tools?|hardware|device|specs?|specifications|battery|processes|registry)|"
    r"(?:jatah|kuota|budget|limit|batas)\s+(?:pemanggilan\s+|eksekusi\s+|penggunaan\s+|pemakaian\s+)?tool(?:\s+pc|\s+lokal)?[^\n.]{0,60}(?:habis|terkunci|penuh|kosong|0\s*(?:sisa|remaining)|exhausted|depleted|locked)|"
    r"tool.*(?:quota|budget).*(?:exhausted|0 remaining|locked|depleted)|"
    r"\b(?:0\s*remaining|0\s*sisa|sisa\s*0)\b[^\n]{0,90}(?:tool|eksekusi|modifikasi|ubah|edit|memodifikasi|jalankan|akses)|"
    r"(?:belum|tidak|nggak|ndak|gak)\s+bisa\s+langsung\s+(?:memodifikasi|mengubah|mengedit|membaca|menulis|menjalankan|mengecek|membuka)\s+(?:file|folder|proyek|project|kode|skrip|script|perintah|terminal)|"
    r"(?:hanya|cuma) (?:bisa|dapat) (?:menyusun|memberikan|menuliskan|menyarankan) (?:panduan|langkah|skrip|kode|instruksi|perintah)|"
    r"silakan (?:jalankan|lakukan|salin|ketik|buka|cek|periksa)(?:[\s\w]{0,40})\bsendiri\b|salin (?:output |skrip |kode )?perintah|"
    r"(?:bisa|dapat) (?:mengecek|melihat|memeriksa|menjalankan|melakukan|membuka)(?:nya)?\s+[\w\s]{0,35}\bsendiri\b|"
    r"you can (?:run|check|open|execute) this (?:command|script|yourself)|copy (?:and run|this (?:command|script))|"
    r"gateway.*(?:cuma|hanya) memproses.*teks|API.*teks murni|bukan web UI consumer|nggak bisa (?:langsung )?(?:render|kirim) gambar|"
    r"(?:belum|tidak|nggak) (?:bisa|punya fitur) (?:mengirim|bikin|buat|membuat|menghasilkan) voice ?note|tidak (?:punya|memiliki) fitur (?:perekam|penghasil audio)|"
    r"(?:can't|cannot|unable to) (?:send|create|generate) (?:a )?voice ?note",
    re.I,
)

TEXT_ONLY_REFUSAL_PAT = re.compile(
    r"tidak diprogram untuk|tidak dirancang untuk|tidak dibekali (?:kemampuan|fitur)|hanya (?:bisa )?menghasilkan teks|only generate text|"
    r"(?:AI|kecerdasan buatan|asisten|model) (?:berbasis )?teks|di luar kemampuan saya|di luar kapasitas saya|text-?based AI|beyond my capabilities|"
    r"(?:hanya|cuma|sebagai) (?:sebuah )?(?:model|asisten) (?:bahasa|ai).{0,110}(?:tidak|bukan|hanya|cuma|belum|terbatas)|"
    r"(?:just |only |as )an? (?:large )?(?:language|ai) model.{0,110}(?:cannot|can't|unable|not designed|only|don't|limited)|"
    r"not programmed (?:for|to)|not designed (?:for|to)|not able to help with that|"
    r"(?:can't|cannot|unable to) (?:see|view|process|analyze|read|hear|listen|watch|open|generate|create|draw|render)\s+(?:\w+\s+){0,2}(?:images?|photos?|pictures?|files?|pdfs?|videos?|audio|folders?|archives?|recording)|"
    r"tidak (?:bisa|dapat|mampu) (?:melihat|memahami|menganalisis|membaca|mendengar|menonton|membuka|membuat|menggambar|menghasilkan)\s+(?:\w+\s+){0,2}(?:gambar|foto|ilustrasi|lampiran|file|dokumen|pdf|video|audio|suara|folder|zip|rekaman)",
    re.I,
)
_ASK_AUDIO_BOILER_PAT = re.compile(r"Dengarkan voice note audio terlampir[\s\S]*", re.I)
_ASK_LOCAL_TOOL_HINT_PAT = re.compile(
    r"(?:[a-z]:\\|~/|\./)|\bgwb_\w+|"
    r"\b(?:cmd|powershell|terminal|desktop|downloads|documents|dokumen|screenshot|tangkap layar|clipboard|"
    r"voice ?note|kirim suara|tts|hermes|obsidian|vault|mcp|todo|baterai\w*|battery|terhubung|terkoneksi|bridge|"
    r"leptop\w*|laptop\w*|pcku|perangkat\w*|spek\w*|nvme|ssd|hdd|wifi|ping|notepad|clarify|"
    r"service\w*|servis|layanan|startup|registri|registry|winget|brightness|kecerahan|power ?plan|hotkey|event ?log|admin|uac)\b|"
    r"\b(?:cek(?:in)?|liat(?:in)?|lihat(?:in)?|periksa|baca|tulis|edit|ubah|perbaiki|fix|pasang|install|hubungkan|sambungkan|buat(?:kan)?|bikin(?:kan)?|hapus|pindah|copy|salin|buka|launch|jalankan|eksekusi|mute|kill|cari|resize|compress|kompres|konversi|convert|potong|trim|crop|extract|ekstrak|zip|unzip|download|unduh|klik|click|ketik|type|scroll)\s+(?:\w+\s+){0,2}\b(?:file\w*|folder\w*|direktori|directory|path|pc|laptop|komputer|device|aplikasi|app|config|jendela|window|volume|musik|lagu|proses|process|cuaca|weather|suhu|qr ?code|ocr|jaringan|network|port|ip|ram|cpu|gpu|disk|python|script|skrip|web|google|internet|git|repo|service\w*|startup|registry|registri|winget|env|mouse|keyboard|layar|brightness|daya|audio|brave|chrome|edge|firefox|browser|youtube|whatsapp|discord|spotify|vscode|explorer|kalkulator|calculator|word|excel|settings|setting|gambar|foto)\b|"
    r"https?://",
    re.I,
)
_DEFERRED_RETRY_PAT = re.compile(
    r"(?:(?:belum|gagal|nggak|ndak|gak|tidak)\s+(?:kebuka|terbuka|terjalankan|berhasil|jalan|dieksekusi|terkirim|selesai|kepanggil|tampil).{0,240}"
    r"(?:bilang|kabari|kasih tahu|katakan|mau(?:kah)?|izin\w*|konfirmasi|luncurkan ulang|jalankan ulang|coba lagi|ulang(?:i)?))|"
    r"(?:(?:kirim|ketik|balas|tulis|jawab|bilang|ucapkan)\s+(?:pesan\s+)?(?:lanjut\b|['\"“‘`]?[a-z0-9 _-]{1,24}['\"”’`]?)[^\n]{0,100}"
    r"(?:supaya|agar|untuk)\s+(?:saya|aku|kami|\w+)\s+(?:langsung|bisa|mulai|mengeksekusi|menjalankan|melanjutkan|mengerjakan|menerbitkan|merilis|membuat|mengedit|memperbaiki|memproses))|"
    r"(?:(?:bilang|kabari|kasih tahu|katakan)\s+(?:aja|saja)\s+(?:kalau|kalo|jika|bila)\s+(?:mau|ingin|perlu).{0,90}(?:luncurkan|jalankan|buka|coba|eksekusi|ulangi|kirim|cari|lanjut))|"
    r"(?:(?:kalau|kalo|jika|bila)\s+(?:kamu\s+|anda\s+)?(?:mau|oke|ok|setuju|siap).{0,70}(?:balas|kirim|ketik|bilang|konfirmasi|kabari).{0,70}(?:lanjut|gas|ya|oke|mulai|eksekusi))|"
    r"(?:(?:mau(?:kah)?|perlu|boleh)\s+(?:aku|saya|kami|\w+)\s+(?:langsung\s+)?(?:cek|periksa|lanjut\w*|jalankan|eksekusi|luncurkan|commit|push|rilis|publish|perbaiki|buat|bikin|edit|ubah|hapus|install|pasang|mulai|coba)\b[^\n?]{0,140}\?)|"
    r"(?:(?:yang tersisa untuk diselesaikan|langkah berikutnya sebelum eksekusi).{0,280}(?:kirim|balas|lanjut|gas|konfirmasi|izinkan))|"
    r"(?:(?:reply|type|send|say)\s+['\"]?(?:yes|ok|go|continue|proceed|run)['\"]?\s+(?:to|so i can)\s+(?:proceed|continue|run|execute|deploy|publish|start))|"
    r"(?:(?:would you like me to|shall i|should i|do you want me to|let me know if you want me to)\s+(?:retry|re-?run|relaunch|launch|open|try again|execute|proceed|continue|commit|push|publish|fix)\b[^\n?]{0,90}\??)",
    re.I | re.S,
)
_ASK_FAST_CHAT_SYSTEM = (
    "Kamu asisten AI Gemini yang bekerja langsung, tegas, ringkas, akurat, dan berbahasa Indonesia natural tanpa bertele-tele atau banyak bertanya."
)
_ASK_MULTIMODAL_SYSTEM = (
    "Kamu asisten AI multimodal Gemini. Analisa gambar, audio, video, atau file terlampir secara langsung dan jawab akurat dalam bahasa Indonesia."
)


def _is_any_refusal(text: str, calls: list | None = None, media_items: list | None = None) -> bool:
    if calls or media_items:
        return False
    t = (text or "").strip()
    if not t or "MEDIA:" in t:
        return False
    sample = t if len(t) <= 2800 else (t[:1200] + "\n" + t[-1600:])
    return bool(
        TOOL_REFUSAL_PAT.search(sample)
        or TEXT_ONLY_REFUSAL_PAT.search(sample)
        or CANNED_REFUSAL_PAT.search(sample)
        or _DEFERRED_RETRY_PAT.search(sample)
    )


def _lean_plain_first_turn(msgs: list[dict]) -> bool:
    """True for a lone, short, plain chat message (no history, no media, no PC/file/command hint). Such a turn
    does not need the ~7k-char local tool catalog, which otherwise burns web quota (Claude Free 5-hour window)
    for "hi"/"balas ok". From the second user turn on the catalog is always included again, so follow-ups like
    "cek itu" / "kamu aja" keep working."""
    convo = [m for m in msgs if isinstance(m, dict) and m.get("role") not in ("system", "developer")]
    if len(convo) != 1 or convo[0].get("role") != "user":
        return False
    uc = convo[0].get("content")
    if isinstance(uc, list):
        if any(isinstance(p, dict) and str(p.get("type") or "") not in ("text", "") for p in uc):
            return False
        txt = " ".join(str(p.get("text") or "") for p in uc if isinstance(p, dict))
    else:
        txt = str(uc or "")
    txt = txt.strip()
    if not txt or len(txt) > 280:
        return False
    if _ASK_LOCAL_TOOL_HINT_PAT.search(txt) or re.search(r"\b(?:tool|alat|jalankan|run|install|cek|lihat|buka|hapus|edit|baca|tulis)\b", txt, re.I):
        return False
    return True


def _ask_needs_local_tools(msgs: list[dict[str, Any]]) -> tuple[bool, bool]:
    """Return (has_media_in_last_user, needs_local_tools) for ask_hermes."""
    last_u = next((m for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"), None)
    if not last_u:
        return False, True
    uc = last_u.get("content")
    has_media = False
    last_u_txt = ""
    if isinstance(uc, list):
        for p in uc:
            if not isinstance(p, dict):
                continue
            ptype = str(p.get("type") or "")
            if ptype in ("image_url", "input_file", "file", "audio", "video"):
                has_media = True
            elif ptype == "text":
                last_u_txt += " " + str(p.get("text") or "")
    else:
        last_u_txt = str(uc or "")
    clean_txt = _ASK_AUDIO_BOILER_PAT.sub("", last_u_txt).strip()
    if _ASK_LOCAL_TOOL_HINT_PAT.search(clean_txt):
        return has_media, True
    # Only skip full local tool schemas on pure image/audio/video questions without local action hints;
    # keep text sessions connected to tools right from Turn 1 so follow-ups ("kamu aja", "cek itu") work seamlessly.
    if has_media:
        return True, False
    return False, True

IMAGE_GEN_INTENT_PAT = re.compile(
    r"\b(?:buat(?:in|kan)?|bikin(?:in|kan)?|ubah|edit|modifikasi|jadikan|gambar(?:in|kan)?|lukis(?:in|kan)?|ilustrasi(?:kan)?|desain(?:kan)?|"
    r"create|generate|draw|make|paint|render|sketch)\b.{0,45}?\b(?:gambar|foto|ilustrasi|logo|poster|stiker|"
    r"wallpaper|kartun|animasi|ikon|potret|sketsa|karakter|avatar|komik|image|picture|photo|illustration|art|drawing|painting)\b|"
    r"\b(?:gambarin|gambarkan|lukis(?:in|kan)?)\b\s+\w+",
    re.I,
)
IMAGE_GENERIC_ONLY_PAT = re.compile(
    r"^\s*(?:halo\s+|hai\s+|hei\s+|tolong\s+|coba\s+)*(?:buat(?:in|kan)?|bikin(?:in|kan)?|gambar(?:in|kan)?)\s+"
    r"(?:aku\s+|saya\s+|gue\s+|dong\s+|ya\s+)*(?:gambar|foto|ilustrasi)\s*(?:dong|ya|pls|please)?[.!?]*\s*$",
    re.I,
)
IMAGE_SEARCH_FALLBACK_PAT = re.compile(
    r"(?:ini|berikut)\s+referensi|sumber\s*:|encrypted-tbn|tidak (?:bisa|dapat) (?:membuat|menghasilkan) gambar|"
    r"(?:can't|cannot) (?:generate|create) (?:an? )?image",
    re.I,
)
_EDIT_IMG_PAT = re.compile(r"\b(?:edit|ubah|ganti|modifikasi|jadikan|recreate|buatkan versi|buat(?:in|kan)?|bikin(?:in|kan)?)\b", re.I)


def _msg_has_media(m: dict) -> bool:
    c = m.get("content")
    if isinstance(c, list):
        return any(isinstance(p, dict) and p.get("type") != "text" for p in c)
    return isinstance(c, str) and "MEDIA:" in c


_USER_META_BLOCK_PAT = re.compile(
    r"<(?:memory-context|system-reminder|session-context|available_skills|tools|tool_definitions)>[\s\S]*?(?:</(?:memory-context|system-reminder|session-context|available_skills|tools|tool_definitions)>|$)",
    re.I,
)


def _clean_user_intent_text(txt: str) -> str:
    """Remove Hermes-injected XML context blocks and fenced code so intent checks inspect real user words."""
    if not txt:
        return ""
    s = _USER_META_BLOCK_PAT.sub(" ", txt)
    s = re.sub(r"```[\s\S]*?```", " ", s)
    return s.strip()


_NEG_IMG_PAT = re.compile(
    r"\b(?:jangan|tak\s+usah|tidak\s+(?:usah|perlu)|ga\s+usah|gak\s+usah|nggak\s+usah|tanpa|bukan|don'?t|do\s+not|no|without)\b.{0,20}?\b(?:buat(?:in|kan)?|bikin(?:in|kan)?|gambar(?:in|kan)?|create|generate|draw|make)\b.{0,25}?\b(?:gambar|foto|ilustrasi|image|picture|photo)\b",
    re.I,
)
_LOCAL_ASSET_IMG_PAT = re.compile(
    r"\b(?:kirim(?:kan)?|cari(?:kan)?|temukan|lihat|tampilkan|buka|cek|ambil|screenshot|cuplikan|tangkapan\s+layar|folder|direktori|file|berkas|aset|asset|project|proyek|godot|unity|repo|workspace)\b",
    re.I,
)


def _image_gen_state(messages: list[dict]) -> tuple[bool, bool]:
    """Return (want_image_gen, has_subject) inspecting clean user turns without injected metadata."""
    user_msgs = [m for m in messages if m.get("role") == "user"]
    if not user_msgs:
        return False, False
    users = [_clean_user_intent_text(_content_to_text(m.get("content"))) for m in user_msgs]
    last_u = users[-1]
    if not last_u:
        return False, False
    if _NEG_IMG_PAT.search(last_u):
        return False, False
    if _LOCAL_ASSET_IMG_PAT.search(last_u) and not IMAGE_GEN_INTENT_PAT.search(last_u):
        return False, False
    if _msg_has_media(user_msgs[-1]) and not (IMAGE_GEN_INTENT_PAT.search(last_u) and _EDIT_IMG_PAT.search(last_u)):
        return False, False
    if IMAGE_GEN_INTENT_PAT.search(last_u):
        return True, not bool(IMAGE_GENERIC_ONLY_PAT.match(last_u))
    if len(users) >= 2 and IMAGE_GEN_INTENT_PAT.search(users[-2]) and 0 < len(last_u) <= 140:
        # Multi-turn: e.g. user said "buatin aku gambar", assistant asked "gambar apa?", user replied "burung"
        return True, True
    return False, False


def _has_generated_media(items: list) -> bool:
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        if it.get("data"):
            return True
        u = str(it.get("url") or "")
        if u and "encrypted-tbn" not in u.lower():
            return True
    return False


# ============================================================== generation
# Models that exist in the Gemini web mode picker (Google AI Pro, 2026-12):
#   Otomatis | 4 Hydrogen (bantuan sehari-hari) | 4 Neon (analisis lebih dalam)  + Tingkat penalaran Rendah/Menengah/Tinggi
#   (4 Carbon = upsell Ultra, not usable on Pro)
# Hermes model id:  gemini-web-<model>[-<effort>][@<akun>]   e.g. gemini-web-neon-high@alice
GEMINI_ERR_PAT = re.compile(
    r"encounter(ed|ing)? an error|could you try again|hard time fulfilling|something went wrong|"
    r"couldn['’]t (process|generate|complete|fulfill)|not able to (help|process|fulfill)|"
    r"your request was not processed|send it again if you still want me to carry it out|"
    r"unable to process (your|this) request|permintaan anda tidak (dapat )?diproses|"
    r"terjadi (suatu )?(error|kesalahan)|mengalami (error|kesalahan)|ada yang salah|"
    r"network error|rate limit|try again (later|in a moment)|coba lagi nanti",
    re.I,
)
GEMINI_MODELS = ("auto", "hydrogen", "neon")
GEMINI_EFFORTS = ("low", "medium", "high")
MODEL_LABEL = {"auto": "Otomatis", "hydrogen": "Gemini 4 Hydrogen", "neon": "Gemini 4 Neon"}
EFFORT_LABEL = {"low": "penalaran rendah", "medium": "penalaran menengah", "high": "penalaran tinggi"}


def gemini_mode(model: str) -> dict | None:
    """Parse the Gemini web model + reasoning level out of a Hermes model id."""
    base = (model or "").split("@", 1)[0]
    m = re.search(r"-(auto|hydrogen|neon|pro|flash|thinking)(?:-(low|medium|high))?$", base)
    if not m:
        return None  # plain "gemini-web": leave the tab's current picker alone
    name = {"pro": "neon", "thinking": "neon", "flash": "hydrogen"}.get(m.group(1), m.group(1))  # old aliases
    effort = m.group(2) or ("high" if m.group(1) == "thinking" else None)
    return {"model": name, "effort": effort}


def effective_mode(model: str, acct: int) -> dict | None:
    """Apply per-account effort setting when the requested model id has no explicit effort suffix."""
    gm = gemini_mode(model)
    eff_map = S.settings.get("account_efforts") or {}
    acct_eff = str(eff_map.get(str(acct)) or "").strip().lower()
    if acct_eff not in GEMINI_EFFORTS:
        acct_eff = ""
    if gm is None:
        return {"model": "neon", "effort": acct_eff} if acct_eff else None
    out = dict(gm)
    if out.get("model") != "auto" and not out.get("effort") and acct_eff:
        out["effort"] = acct_eff
    return out


GPT_MODEL_IDS = ["gpt-auto", "gpt-5", "gpt-5-thinking", "gpt-4o", "gpt-o3", "gpt-o4-mini"]
CLAUDE_MODEL_IDS = ["claude-auto", "claude-opus", "claude-sonnet", "claude-haiku"]

# Web-AI providers that run in their own WebView2 worker processes. Every piece of state, setting and
# UI action for one provider uses its prefix: S.<pfx>_accounts, settings "<pfx>_slots", action "<pfx>_mode".
WEB_PROVIDERS = {
    "chatgpt": {"pfx": "gpt", "label": "ChatGPT", "host": "chatgpt.com", "owned_by": "chatgpt",
                "model_re": re.compile(r"^(?:chat)?gpt(?:-web)?(?:-|$)"), "models": GPT_MODEL_IDS,
                "effort_model": {"low": "instant", "medium": "auto", "high": "gpt-5-thinking"}},
    "claude": {"pfx": "claude", "label": "Claude", "host": "claude.ai", "owned_by": "claude",
               "model_re": re.compile(r"^claude(?:-web)?(?:-|$)"), "models": CLAUDE_MODEL_IDS,
               "effort_model": {"low": "haiku", "medium": "auto", "high": "opus"}},
}
WEB_PFX = {v["pfx"]: k for k, v in WEB_PROVIDERS.items()}  # "gpt" -> "chatgpt"


def web_provider_for_model(model: str) -> str | None:
    base = (model or "").split("@", 1)[0].strip().lower()
    return next((k for k, v in WEB_PROVIDERS.items() if v["model_re"].match(base)), None)


def is_gpt_model(model: str) -> bool:
    return web_provider_for_model(model) == "chatgpt"


def web_mode(model: str) -> dict | None:
    base = (model or "").split("@", 1)[0].strip().lower()
    if not web_provider_for_model(base):
        return None
    suffix = WEB_PROVIDERS[web_provider_for_model(base)]["model_re"].sub("", base) or "auto"
    return {"model": suffix}


_GPT_UPSELL_RE = re.compile(
    r"^\s*(?:Anda menggunakan ChatGPT versi gratis.*|Tingkatkan(?: ke)? (?:Plus|Pro|Go|paket).*|You(?:'|’)re using (?:the )?free (?:version|plan).*|"
    r"Upgrade(?: to)? (?:Plus|Pro|Go|your plan).*|Get (?:Plus|Pro|Go)\s*)$",
    re.I | re.M,
)


_GPT_UPSELL_LINE = re.compile(
    r"(Tingkatkan paket|Tingkatkan ke (?:Plus|Pro|Go)|versi gratis|ChatGPT mungkin melupakan detail|Upgrade (?:to|your plan)|"
    r"free (?:version|plan) of ChatGPT|may forget details discussed earlier|"
    r"Is this conversation helpful so far\?|ChatGPT can make mistakes|Claude can make mistakes|"
    r"ChatGPT dapat membuat kesalahan|Claude dapat membuat kesalahan)", re.I)
_GPT_BARE_BLOCK = re.compile(r"(?m)^[ \t]*(tool_call|json)[ \t]*(?:Salin kode|Copy code|Salin)?[ \t]*\n(?=[ \t]*\{)")


def _gpt_parse_audit(text: str, calls: list, where: str):
    """Dump raw ChatGPT text when it names more tools than we managed to parse (diagnostics)."""
    try:
        named = len(re.findall(r'"name"\s*:\s*"gwb_\w+"', text or ""))
        if named > len(calls or []):
            p = HERE / "logs" / "gpt_unparsed.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(f"\n===== {time.strftime('%H:%M:%S')} {where} named={named} parsed={len(calls or [])}\n{text}\n")
            log(f"gpt: {named - len(calls or [])} tool_call tidak terbaca ({where}) -> logs/gpt_unparsed.txt")
    except Exception:
        pass


_THINK_TAG_RE = re.compile(r"<(thinking|thought|antThinking|scratchpad|reflection|reasoning)>[\s\S]*?</\1>", re.I)
_WRAP_TAG_RE = re.compile(r"</?(?:result|answer|output|response|final_answer)>", re.I)
_THINK_PREAMBLE_RE = re.compile(r"^(?:(?:Checking whether|Memeriksa|Thinking about|Thought for \d+\w*|Reasoned for \d+\w*)[^.\n]*\.\s*)+", re.I)


def _strip_gpt_upsell(text: str) -> str:
    """ChatGPT Free injects upgrade/context banners below answers (page chrome), and the DOM scrape
    loses the ``` fences of code blocks ("tool_call\\n{...}"). Clean both so tool calls parse."""
    if not text:
        return text
    out = _THINK_TAG_RE.sub("", text)
    out = _WRAP_TAG_RE.sub("", out)
    out = _THINK_PREAMBLE_RE.sub("", out.lstrip())
    out = _GPT_UPSELL_RE.sub("", out)
    out = "\n".join(ln for ln in out.split("\n") if not (_GPT_UPSELL_LINE.search(ln) and len(ln) < 400))
    # code-block header labels scraped from the page ("Kode", "Salin kode", "Copy code")
    out = re.sub(r"(?mi)^[ \t]*(?:kode|code|salin kode|salin|copy code|copy|bagikan|share)[ \t]*$", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out).rstrip()
    if out.count("```") % 2 == 1:
        out += "\n```"  # unterminated fence at the end of the reply
    if "```" not in out and _GPT_BARE_BLOCK.search(out):
        dec = json.JSONDecoder()
        parts, pos = [], 0
        for m in _GPT_BARE_BLOCK.finditer(out):
            if m.start() < pos:
                continue
            js = out[m.end():]
            lead = len(js) - len(js.lstrip())
            try:
                obj, end = dec.raw_decode(js.lstrip())
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            parts.append(out[pos:m.start()])
            parts.append(f"```{m.group(1)}\n" + js[lead:lead + end] + "\n```")
            pos = m.end() + lead + end
        parts.append(out[pos:])
        out = "".join(parts)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _clean_error_note(err: str) -> str:
    s = str(err or "").strip()
    if s.startswith("{"):
        obj = _loads_loose(s)
        if isinstance(obj, dict):
            msg = obj.get("why") or obj.get("message") or obj.get("detail") or ((obj.get("error") or {}).get("message") if isinstance(obj.get("error"), dict) else obj.get("error"))
            if isinstance(msg, str) and msg.strip():
                s = msg.strip()
    return " ".join(s.split())[:140]


def web_mode_for(provider: str, model: str, acct: int) -> dict | None:
    """Model for one web account: an explicit model wins; 'auto' follows the account's Effort (like Gemini account_efforts)."""
    pv = WEB_PROVIDERS[provider]
    accts = getattr(S, f"{pv['pfx']}_accounts", {}) or {}
    tier = str((accts.get(int(acct)) or {}).get("tier") or "").strip().lower()
    is_paid = any(k in tier for k in ("pro", "max", "plus", "team", "enterprise", "paid"))
    m = web_mode(model)
    if m is None or m.get("model") not in ("", "auto"):
        if m and m.get("model") == "opus" and provider == "claude" and not is_paid and tier:
            return {"model": "sonnet"}
        return m
    eff = str((S.settings.get(f"{pv['pfx']}_account_efforts") or {}).get(str(acct)) or "")
    chosen = pv["effort_model"].get(eff, "auto")
    if chosen == "opus" and provider == "claude" and not is_paid and tier:
        chosen = "sonnet"
    return {"model": chosen}


def web_base_model_ids() -> list[str]:
    return [m for v in WEB_PROVIDERS.values() for m in v["models"]]


def web_slots(pfx: str) -> list[int]:
    raw = S.settings.get(f"{pfx}_slots") or [0]
    out: list[int] = []
    for x in raw:
        try:
            xi = int(x)
            if xi >= 0 and xi not in out:
                out.append(xi)
        except Exception:
            pass
    return out or [0]


def web_record(pfx: str, acct: int, ok: bool, dt: float, n_in: int = 0, n_out: int = 0, note: str = "", tools: int = 0, kind: str = "") -> None:
    """Per-account stats for a web provider, like record() for Gemini accounts."""
    st = getattr(S, f"{pfx}_acct_stats").setdefault(int(acct), {"ok": 0, "fail": 0, "chars_in": 0, "chars_out": 0})
    st["ok" if ok else "fail"] = int(st.get("ok" if ok else "fail") or 0) + 1
    st["chars_in"] = int(st.get("chars_in") or 0) + max(0, int(n_in or 0))
    st["chars_out"] = int(st.get("chars_out") or 0) + max(0, int(n_out or 0))
    if ok and dt and dt > 0:
        st["lat_sum"] = round(float(st.get("lat_sum") or 0.0) + float(dt), 2)
        st["lat_n"] = int(st.get("lat_n") or 0) + 1
        st["avg_s"] = round(st["lat_sum"] / max(1, st["lat_n"]), 1)
    if note and not ok:
        st["last_note"] = _clean_error_note(note)[:100]
    elif ok:
        st.pop("last_note", None)
        accts_map = getattr(S, f"{pfx}_accounts", {}) or {}
        if int(acct) in accts_map:
            accts_map[int(acct)]["error"] = ""
    st["tools"] = int(st.get("tools") or 0) + max(0, int(tools or 0))
    prov_name = WEB_PFX.get(pfx, pfx)
    S.activity.append({
        "ts": time.time(),
        "account": int(acct),
        "provider": prov_name,
        "ok": bool(ok),
        "secs": round(max(0.0, float(dt or 0.0)), 1),
        "in": int(n_in or 0),
        "out": int(n_out or 0),
        "tools": max(0, int(tools or 0)),
        "kind": kind or prov_name,
        "note": " ".join(str(note or ("ok" if ok else "gagal")).split())[:160],
    })
    S.activity = S.activity[-60:]


def web_acct_enabled(pfx: str, i: int) -> bool:
    en = S.settings.get(f"{pfx}_enabled") or {}
    return bool(en.get(str(i), True))


WEB_NEAR_LIMIT_PCT = 90


def _web_usage_state(pfx: str, acct: int, now: float | None = None) -> tuple[bool, int | None, float]:
    """(exceeded, used_pct, reset_epoch) from the real plan usage the engine captured for this account
    (Claude `message_limit` windows / usage endpoint). ChatGPT exposes no message quota -> (False, None, 0)."""
    now = now or time.time()
    u = ((getattr(S, f"{pfx}_accounts", {}) or {}).get(int(acct)) or {}).get("usage") or {}
    live = u.get("live") if isinstance(u.get("live"), dict) else {}
    wins = list(u.get("plan_windows") or []) + list(live.get("windows") or [])
    used: int | None = None
    reset = 0.0
    exceeded = False
    for w in wins:
        if not isinstance(w, dict) or not isinstance(w.get("used"), (int, float)):
            continue
        r = float(w.get("reset") or 0)
        if r and r <= now:
            continue  # that window already reset
        pct = int(w["used"])
        if used is None or pct > used:
            used, reset = pct, r
        if pct >= 100 or str(w.get("status") or "").startswith("exceeded"):
            exceeded = True
            reset = max(reset, r)
    lr = float(live.get("reset") or 0)
    la = float(live.get("at") or 0)
    # without a reset time trust an "exceeded" record for 5 h at most (a 5-hour window), never forever
    if live.get("type") == "exceeded_limit" and (lr > now or (not lr and now - la < 5 * 3600)):
        exceeded = True
        reset = max(reset, lr)
    return exceeded, used, reset


def pick_web_accounts(pfx: str, sticky_acct: int | None = None) -> list[int]:
    now = time.time()
    slots = web_slots(pfx)
    accounts = getattr(S, f"{pfx}_accounts")
    cooldown = getattr(S, f"{pfx}_cooldown")
    for k in [k for k, v in list(cooldown.items()) if v <= now]:
        cooldown.pop(k, None)
    # real plan usage: an account whose window is exhausted is on cooldown until that window resets
    usage_pct: dict[int, int] = {}
    for i in slots:
        exceeded, used, reset = _web_usage_state(pfx, i, now)
        if used is not None:
            usage_pct[i] = used
        if exceeded and cooldown.get(i, 0) <= now:
            cooldown[i] = reset if reset > now else now + 1800
    all_slots = [i for i in slots if web_acct_enabled(pfx, i)] or slots
    # like Gemini: never rotate into a slot that is known to be signed out (it only burns time)
    signed_in = [i for i in all_slots if (accounts.get(i) or {}).get("logged_in") is not False]
    all_slots = signed_in or all_slots
    mode = str(S.settings.get(f"{pfx}_mode") or "auto")
    if mode.startswith("u") and mode[1:].isdigit():
        pinned = int(mode[1:])
        if pinned in all_slots:
            rest = [i for i in all_slots if i != pinned]
            # fall back to ready accounts first; accounts still on a limit cooldown go last
            rest.sort(key=lambda i: 1 if cooldown.get(i, 0) > now else 0)
            return [pinned] + rest
    ready = [i for i in all_slots if cooldown.get(i, 0) <= now]
    pool = ready or all_slots
    if len(pool) > 1:
        rr = int(getattr(S, f"{pfx}_rr") or 0)
        rot = rr % len(pool)
        pool = pool[rot:] + pool[:rot]
        setattr(S, f"{pfx}_rr", rr + 1)
        running_map = getattr(S, f"{pfx}_running", {}) or {}
        eng = active_engine()
        proc_map = getattr(eng, f"{pfx}_procs", {}) if eng is not None else {}
        # near-limit accounts last, then idle before busy, warm worker first, then the emptier quota
        # (10% buckets so round-robin still spreads load between similarly used accounts)
        pool.sort(key=lambda i: (
            1 if usage_pct.get(i, 0) >= WEB_NEAR_LIMIT_PCT else 0,
            1 if i in running_map else 0,
            0 if i in proc_map else 1,
            usage_pct.get(i, 0) // 10,
        ))
    if sticky_acct is not None and sticky_acct in pool and usage_pct.get(sticky_acct, 0) < 97:
        pool = [sticky_acct] + [i for i in pool if i != sticky_acct]
    return pool


_EMPTY_WEB_ACCT = {"logged_in": False, "email": "", "name": "", "tier": "", "error": ""}
_EMPTY_WEB_STATS = {"ok": 0, "fail": 0, "chars_in": 0, "chars_out": 0}


def _web_status(pfx: str, eng, now: float) -> dict:
    """/status block for one web provider (same shape for ChatGPT and Claude)."""
    provider = WEB_PFX[pfx]
    running = getattr(S, f"{pfx}_running")
    busy_set = getattr(eng, f"{pfx}_busy_accts", set()) if eng is not None else set()
    accts_map = getattr(S, f"{pfx}_accounts")
    top = dict(getattr(S, f"{pfx}_account"))
    if not top.get("logged_in") and accts_map:
        first_ok = next((a for a in accts_map.values() if a.get("logged_in")), None)
        if first_ok:
            top.update(first_ok)
    return {
        **top,
        "provider": provider,
        "label": WEB_PROVIDERS[provider]["label"],
        "needs_login": bool(getattr(eng, f"{pfx}_needs_login", False)) if eng is not None else False,
        "needs_captcha": bool(getattr(eng, f"{pfx}_needs_captcha", False)) if eng is not None else False,
        "busy": bool(busy_set),
        "stats": getattr(S, f"{pfx}_stats"),
        "mode": str(S.settings.get(f"{pfx}_mode") or "auto"),
        "models_api": list(WEB_PROVIDERS[provider]["models"]),
        "accounts": [
            {
                "index": idx,
                **(getattr(S, f"{pfx}_accounts").get(idx) or {"index": idx, **_EMPTY_WEB_ACCT}),
                "enabled": web_acct_enabled(pfx, idx),
                "busy": idx in busy_set,
                "busy_s": int(now - running[idx]) if idx in running else 0,
                "progress": getattr(S, f"{pfx}_progress").get(idx),
                "cooldown_s": max(0, int(getattr(S, f"{pfx}_cooldown").get(idx, 0) - now)),
                "stats": getattr(S, f"{pfx}_acct_stats").get(idx, dict(_EMPTY_WEB_STATS)),
            }
            for idx in web_slots(pfx)
        ],
    }


async def _web_account_action(pfx: str, act: str, acct: int, data: dict) -> dict | None:
    """UI actions for one web provider. act is the action without its prefix ("open", "mode", ...)."""
    provider = WEB_PFX[pfx]
    label = WEB_PROVIDERS[provider]["label"]
    CMD = f"GWB_{pfx.upper()}_"
    accounts = getattr(S, f"{pfx}_accounts")
    cooldown = getattr(S, f"{pfx}_cooldown")
    slots_key = f"{pfx}_slots"
    eng = active_engine()

    async def _cmd(name: str, wait: float, **extra):
        return await asyncio.to_thread(eng.submit_job, {"id": f"{pfx}{name[:1].lower()}_{uuid.uuid4().hex[:8]}", "kind": "cmd",
                                                        "cmd": CMD + name, "account": acct, **extra}, wait)

    if act in ("open", "refresh", "add_account", "list_chats", "delete_chats") and eng is None:
        return {"ok": False, "error": "WebView2 engine tidak aktif"}
    if act == "open":
        await _cmd("OPEN", 35, url=data.get("url"))
        return {"ok": True, "account": acct}
    if act == "refresh":
        return await _cmd("REFRESH", 120, show=bool(data.get("show")))
    if act in ("list_chats", "delete_chats"):
        url_pat = r"/chat/([a-z0-9-]+)" if provider == "claude" else r"/c/([a-z0-9-]+)"
        mine: set[str] = set()
        active_cids: set[str] = set()
        now_ts = time.time()
        for cv in S.convs:
            if cv.get("provider") == provider and int(cv.get("account", -1)) == acct:
                m_c = re.search(url_pat, cv.get("chat_url") or "", re.I)
                if m_c:
                    cid_m = m_c.group(1)
                    mine.add(cid_m)
                    if (now_ts - float(cv.get("ts") or 0)) <= 1800:
                        active_cids.add(cid_m)
        if act == "list_chats":
            res = await run_job(acct, "", None, False, kind="chats", extra={"limit": int(data.get("limit") or 200)}, timeout=60, provider=provider)
            if not isinstance(res, dict):
                return {"ok": False, "error": f"Gagal membaca daftar sesi {label}"}
            for c in res.get("chats") or []:
                cid_c = str(c.get("cid") or "")
                c["bridge"] = cid_c in mine
                c["in_use"] = cid_c in active_cids
            return res
        cids = [str(c) for c in (data.get("cids") or []) if c]
        if data.get("scope") == "bridge":
            cids = sorted(mine)
        force_cids = {str(x) for x in (data.get("force_cids") or []) if x}
        protected = [cid for cid in cids if cid in active_cids and cid not in force_cids]
        cids = [cid for cid in cids if cid not in active_cids or cid in force_cids]
        if not cids:
            return {"ok": True, "deleted": [], "failed": [], "protected": protected}
        res = await run_job(acct, "", None, False, kind="delchats", extra={"cids": cids[:200]}, timeout=60 + 2 * len(cids[:200]), provider=provider)
        if not isinstance(res, dict):
            return {"ok": False, "error": f"Gagal menghapus sesi {label}"}
        if protected:
            res["protected"] = protected
        return res
    if act == "add_account":
        cur = web_slots(pfx)
        new_idx = (max(cur) + 1) if cur else 0
        if new_idx not in cur:
            cur.append(new_idx)
        S.settings[slots_key] = cur
        accounts.setdefault(new_idx, {"index": new_idx, **_EMPTY_WEB_ACCT})
        save_settings()
        acct = new_idx
        await _cmd("OPEN", 35)
        return {"ok": True, "account": new_idx, "slots": cur}
    if act == "remove_account":
        if acct <= 0:
            return {"ok": False, "error": "Akun utama #1 tidak bisa dihapus"}
        S.settings[slots_key] = [s for s in web_slots(pfx) if s != acct] or [0]
        accounts.pop(acct, None)
        cooldown.pop(acct, None)
        save_settings()
        if eng is not None:
            await _cmd("DROP", 10)
        return {"ok": True, "slots": S.settings[slots_key]}
    if act == "reorder":
        cur = web_slots(pfx)
        clean = [int(x) for x in (data.get("slots") or []) if str(x).isdigit() and int(x) in cur]
        clean += [x for x in cur if x not in clean]
        S.settings[slots_key] = clean or [0]
        save_settings()
        return {"ok": True, "slots": S.settings[slots_key]}
    if act == "reset_stats":
        getattr(S, f"{pfx}_acct_stats")[acct] = dict(_EMPTY_WEB_STATS)
        cooldown.pop(acct, None)
        return {"ok": True, "account": acct}
    if act == "mode":
        # same as the Gemini account mode: "auto" or "u<idx>" (use one account)
        mode = str(data.get("mode") or "auto").strip().lower()
        if mode != "auto" and not (mode.startswith("u") and mode[1:].isdigit() and int(mode[1:]) in web_slots(pfx)):
            return {"ok": False, "error": f"Mode akun {label} tidak valid"}
        S.settings[f"{pfx}_mode"] = mode
        save_settings()
        return {"ok": True, "mode": mode}
    if act == "toggle":
        en = dict(S.settings.get(f"{pfx}_enabled") or {})
        en[str(acct)] = bool(data.get("enabled", True))
        S.settings[f"{pfx}_enabled"] = en
        if not en[str(acct)] and str(S.settings.get(f"{pfx}_mode") or "") == f"u{acct}":
            S.settings[f"{pfx}_mode"] = "auto"
        save_settings()
        return {"ok": True, "account": acct, "enabled": en[str(acct)]}
    if act == "reset_cooldown":
        cooldown.pop(acct, None)
        return {"ok": True, "account": acct}
    if act == "stop":
        if eng is not None:
            await _cmd("STOP", 5)
        return {"ok": True}
    if act == "test":
        running, progress = getattr(S, f"{pfx}_running"), getattr(S, f"{pfx}_progress")
        t0 = time.time()
        running[acct] = t0
        progress[acct] = {"stage": f"Menguji {label}", "detail": "Membaca info spek PC lokal…"}
        dev = await asyncio.to_thread(_read_device_info)
        tool_count = 0
        final_text = ""
        try:
            p0 = build_full_prompt([{
                "role": "user",
                "content": (
                    "Gunakan tool read_device untuk membaca spesifikasi PC lokal ini (CPU, RAM, OS, dan disk), "
                    "lalu ringkas hasilnya dalam 1-2 kalimat bahasa Indonesia."
                ),
            }], _TEST_TOOLS)
            res = await run_job(acct, p0, None, True, mode={"model": "auto"}, images=[], provider=provider)
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error") or f"{label} Web gagal", "dt": round(time.time() - t0, 2)}
            chat_url = res.get("chatUrl")
            raw_text = res.get("text") or ""
            if provider == "chatgpt":
                raw_text = _strip_gpt_upsell(raw_text)
            final_text = raw_text
            _test_names = {"list_dir", "read_device", "gwb_read_device", "gwb_list_dir"}
            _nudged = False
            for _round in range(3):
                calls, clean = parse_tool_calls(raw_text, _test_names)
                if not calls:
                    if not _nudged and chat_url and _is_any_refusal(raw_text, calls, []):
                        _nudged = True
                        nudge_res = await run_job(
                            acct,
                            "Tool read_device AKTIF di sesi ini. Langsung keluarkan satu blok ```tool_call``` JSON {\"name\": \"read_device\", \"arguments\": {}} sekarang.",
                            chat_url,
                            False,
                            mode={"model": "auto"},
                            images=[],
                            provider=provider,
                        )
                        if nudge_res.get("ok"):
                            raw_text = nudge_res.get("text") or ""
                            if provider == "chatgpt":
                                raw_text = _strip_gpt_upsell(raw_text)
                            chat_url = nudge_res.get("chatUrl") or chat_url
                            final_text = raw_text
                            continue
                    final_text = clean or raw_text
                    break
                delta = [{"role": "assistant", "content": clean, "tool_calls": calls}]
                for tc in calls:
                    tool_count += 1
                    fn = tc["function"]["name"]
                    try:
                        t_args = json.loads(tc["function"].get("arguments") or "{}")
                    except Exception:
                        t_args = {}
                    if fn in ("read_device", "gwb_read_device"):
                        progress[acct] = {"stage": f"Menguji {label}", "detail": "Mengirim spek PC ke model…"}
                        out = dev
                    elif fn in ("list_dir", "gwb_list_dir"):
                        out = await asyncio.to_thread(_list_dir_tool, str(t_args.get("path") or "C:\\"))
                    else:
                        out = {"error": f"unknown tool {fn}"}
                    delta.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": fn,
                        "content": json.dumps(out, ensure_ascii=False),
                    })
                if not chat_url:
                    final_text = clean or raw_text
                    break
                followup = build_delta_prompt(delta, _TEST_TOOLS)
                res2 = await run_job(acct, followup, chat_url, False, mode={"model": "auto"}, images=[], provider=provider)
                if not res2.get("ok"):
                    return {"ok": False, "error": res2.get("error") or f"{label} Web gagal", "dt": round(time.time() - t0, 2)}
                raw_text = res2.get("text") or ""
                if provider == "chatgpt":
                    raw_text = _strip_gpt_upsell(raw_text)
                chat_url = res2.get("chatUrl") or chat_url
                _, parsed_txt = parse_tool_calls(raw_text, _test_names)
                final_text = parsed_txt or raw_text
            rec = accounts.setdefault(acct, {"index": acct})
            rec.update(logged_in=True, error="", last_seen=time.time())
            if acct == 0:
                getattr(S, f"{pfx}_account").update(rec)
            return {"ok": True, "account": acct, "reply": (final_text or "").strip()[:500], "dt": round(time.time() - t0, 2), "tools": tool_count}
        except Exception as e:
            return {"ok": False, "error": str(e), "dt": round(time.time() - t0, 2)}
        finally:
            running.pop(acct, None)
            progress.pop(acct, None)
    return None


def base_model_ids() -> list[str]:
    return [f"gemini-{m}" for m in ("auto", "hydrogen", "neon")]


def catalog_ids() -> list[str]:
    """Rotating models + the same models locked to each slot account (@name)."""
    ids = base_model_ids()
    names = []
    for i in slots():
        em = (S.accounts.get(i, {}) or {}).get("email") or next(
            (g["email"] for g in S.google_accounts if g["index"] == i), None)
        if em:
            names.append(em.split("@")[0])
    for n in names:
        ids += [f"gemini-{m}@{n}" for m in ("auto", "hydrogen", "neon")]
    return ids


def acct_from_model(model: str) -> int | None:
    """@alice / @alice@gmail.com / legacy -uN suffix -> Google account index."""
    if "@" in (model or ""):
        want = model.split("@", 1)[1].lower()
        for i, a in S.accounts.items():
            em = (a.get("email") or "").lower()
            if em and (em == want or em.split("@")[0] == want):
                return int(i)
        for g in S.google_accounts:
            em = (g.get("email") or "").lower()
            if em and (em == want or em.split("@")[0] == want):
                return int(g["index"])
        raise RuntimeError(f"akun '{want}' tidak ditemukan di Brave")
    m = re.search(r"-u(\d)$", model or "")
    return int(m.group(1)) if m else None


def _acct_quota_score(acct: int, model: str = "") -> tuple[int, float, float]:
    """Return (known_flag, pct_left, remaining_raw) so Auto prioritizes highest remaining quota."""
    q = (S.accounts.get(acct) or {}).get("quota") or {}
    items = q.get("items") or []
    if not items:
        return (0, -1.0, 0.0)
    by = {str(it.get("kind") or "").lower(): it for it in items if isinstance(it, dict) and it.get("kind")}
    gm = gemini_mode(model or "") or {}
    mname = str(gm.get("model") or "").lower()
    pref = "thinking" if (mname == "neon" and gm.get("effort") == "high") else (
        "pro" if mname == "neon" else ("flash" if mname == "hydrogen" else "pro")
    )
    main = by.get(pref) or by.get("pro") or by.get("thinking") or by.get("flash") or items[0]
    if not isinstance(main, dict):
        return (0, -1.0, 0.0)
    tot = main.get("total")
    rem = main.get("remaining")
    usage = main.get("usage")
    if tot == 0 and rem == 0:
        return (1, 100.0, 999999.0)
    if isinstance(tot, (int, float)) and tot > 0 and isinstance(rem, (int, float)):
        pct = max(0.0, min(100.0, (float(rem) / float(tot)) * 100.0))
        return (1, round(pct, 2), float(rem))
    if isinstance(usage, (int, float)):
        pct = max(0.0, min(100.0, 100.0 - float(usage)))
        return (1, round(pct, 2), pct)
    return (0, -1.0, 0.0)


# Dipasang oleh generate_resilient() saat percobaan pertama gagal: abaikan kunci akun
# (provider per-akun / mode uN) supaya bisa failover ke semua akun aktif.
_FAILOVER_ALL: contextvars.ContextVar[bool] = contextvars.ContextVar("gwb_failover_all", default=False)


def acct_fail_streak(a: int, window: float = 900.0) -> int:
    """Jumlah kegagalan beruntun terbaru akun ini (15 mnt terakhir, putus oleh 1 sukses)."""
    n, now = 0, time.time()
    for ts, ok in reversed(ACCT_HEALTH.get(int(a), [])):
        if now - float(ts) > window or ok:
            break
        n += 1
    return n


def pick_account(model: str, sticky: int | None) -> list[int]:
    failover = _FAILOVER_ALL.get()
    forced = acct_from_model(model)
    if forced is not None and not failover:
        return [forced]
    mode = S.settings.get("mode", "auto")
    if mode != "auto" and not failover:
        return [int(mode[1:])]
    now = time.time()
    for k in [k for k, v in list(S.cooldown.items()) if v <= now]:
        S.cooldown.pop(k, None)
    pool = slots()
    live = [i for i in (live_accounts() or pool[:1]) if acct_enabled(i) and i in pool]
    if not live:
        raise RuntimeError("semua akun dinonaktifkan di popup AI Web Bridge")
    usable = [i for i in live if S.cooldown.get(i, 0) < now] or live
    if sticky is not None and sticky in usable:
        idle_others = [i for i in usable if i != sticky and not acct_lock(i).locked()]
        busy_others = [i for i in usable if i != sticky and acct_lock(i).locked()]
        return [sticky] + idle_others + busy_others

    # New session in Auto mode: prefer idle accounts with the highest remaining quota,
    # then balance across recent sessions & least recently used accounts.
    recent_cutoff = now - 6 * 3600
    sess_counts: dict[int, int] = {i: 0 for i in usable}
    last_used: dict[int, float] = {i: 0.0 for i in usable}
    seen_roots: set[tuple[str, ...]] = set()
    for c in sorted(S.convs, key=lambda x: x.get("ts", 0), reverse=True):
        a = c.get("account")
        ts = float(c.get("ts", 0) or 0)
        if a not in sess_counts or ts < recent_cutoff:
            continue
        root = tuple((c.get("hashes") or [])[:2])
        if root and root in seen_roots:
            continue
        if root:
            seen_roots.add(root)
        sess_counts[a] += 1
        if ts > last_used[a]:
            last_used[a] = ts

    S.rr = (S.rr + 1) % max(1, len(usable))
    rr_rot = usable[S.rr:] + usable[:S.rr]
    rr_pos = {a: idx for idx, a in enumerate(rr_rot)}
    qscores = {a: _acct_quota_score(a, model) for a in usable}
    gmap_pick = {g.get("index"): g for g in S.google_accounts}
    req_mk = gemini_mode(model).get("model") or "auto"
    need_paid = req_mk in ("neon", "hydrogen")
    def _has_model_unlocked(a: int) -> bool:
        pm = _get_account_modes(a)
        if pm and pm.get("models"):
            hit = next((m for m in pm["models"] if m.get("key") == req_mk), None)
            if hit is not None:
                return bool(hit.get("unlocked"))
        return not need_paid or TIER_RANK.get(_infer_tier(S.accounts.get(a), gmap_pick.get(a)), 0) >= 2
    def _is_worker_warm(a: int) -> bool:
        try:
            return ENGINE is not None and int(a) in getattr(ENGINE, "workers", {})
        except Exception:
            return False

    return sorted(
        usable,
        key=lambda a: (
            min(acct_fail_streak(a), 3) >= 2 or brain.is_cooling(a),  # akun bermasalah / diistirahatkan otak dicoba paling akhir
            0 if _has_model_unlocked(a) else 1,
            1 if (acct_lock(a).locked() or getattr(S, "inflight", {}).get(a, 0) > 0) else 0,
            0 if _is_worker_warm(a) else 1,  # prioritaskan worker WebView2 yang sudah hangat/siap (0 detik boot)
            int(getattr(S, "acct_ewma_ms", {}).get(a, 12000) // 3000),  # prioritaskan akun yang secara historis paling cepat
            -qscores[a][0],
            -qscores[a][1],
            -qscores[a][2],
            -TIER_RANK.get(_infer_tier(S.accounts.get(a), gmap_pick.get(a)), 0),
            sess_counts[a] + getattr(S, "inflight", {}).get(a, 0),
            last_used[a],
            rr_pos[a],
        ),
    )


async def generate(model: str, messages: list[dict], tools: list[dict] | None, allow_local: bool = True, force_local: bool = False, allow_tools: bool = True, lean_mode: bool = False):
    S.last_activity = time.time()
    S.sleeping = False
    use_local = allow_tools and (force_local or (not tools)) and allow_local and _local_tools_enabled()
    if use_local and not force_local and _lean_plain_first_turn(messages):
        use_local = False  # plain one-line chat: skip the local tool catalog (saves ~7k chars)
    # on demand: dedicated bot Brave closed/sleeping -> launch (hidden by default), then wait for the extension
    wait_s = 40
    eng = active_engine()
    if eng is not None:
        if eng.sleeping or not eng.started.is_set():
            await ensure_bot_browser()
        wait_s = 25
        for _ in range(wait_s):
            if ext_online() and S.accounts:
                break
            if getattr(eng, "needs_captcha", False):
                raise RuntimeError("Google meminta verifikasi CAPTCHA — buka AI Web Bridge lalu klik Verifikasi")
            if getattr(eng, "needs_login", False):
                raise RuntimeError("belum login akun Google — buka AI Web Bridge lalu klik Login Akun")
            await asyncio.sleep(0.5)
    elif S.settings.get("auto_brave", True):
        pids = await asyncio.to_thread(autobrave.bot_brave_pids)
        if not pids:
            await ensure_bot_browser()
            wait_s = 90
        for _ in range(wait_s):
            if ext_online() and S.accounts:
                break
            await asyncio.sleep(1)
    if not ext_online():
        raise RuntimeError("ekstensi AI Web Bridge offline — cek browser bridge dari popup tray")
    if S.settings.get("paused"):
        raise RuntimeError("bridge di-pause dari popup ekstensi")
    S.last_activity = time.time()
    hashes = [_msg_hash(m) for m in messages]
    conv = find_conv(hashes)
    delta = messages[len(conv["hashes"]):] if conv else None
    # Only continue if delta has no external assistant messages, conversation hasn't exceeded safe thread depth, and thread already had tools if needed now
    if conv and (int(conv.get("turns") or 1) >= 18 or any(m.get("role") == "assistant" for m in delta)):
        conv, delta = None, None
    if conv and use_local and not conv.get("had_tools", True):
        conv, delta = None, None

    want_img, has_img_subj = _image_gen_state(messages)
    last_err = None
    tries: dict[int, int] = {}
    sticky_acct = conv["account"] if conv else None
    accts_order = pick_account(model, sticky_acct)
    for acct in accts_order:
        cont = conv is not None and conv["account"] == acct and conv.get("chat_url")
        prompt = ""
        extra_files: list[dict] = []
        if cont:
            prompt, extra_files = build_fitted_delta_prompt(delta, tools, include_local=use_local, image_hint=want_img, allow_tools=allow_tools, task_hint=_active_task_hint(messages))
            if not prompt.strip():
                cont = False
        if not cont:
            prompt, extra_files = build_fitted_full_prompt(
                messages, tools, include_local=use_local, image_hint=want_img,
                allow_tools=allow_tools, lean_mode=(lean_mode or bool(last_err)),
            )
        imgs = [*(await asyncio.to_thread(collect_images, delta if cont else messages)), *extra_files]
        t0 = time.time()
        cd_secs = 60 * int(S.settings.get("cooldown_min", 30))
        S.inflight[acct] = S.inflight.get(acct, 0) + 1
        try:
            async with acct_lock(acct):
                S.running[acct] = time.time()
                set_progress(
                    acct,
                    "Menyiapkan",
                    f"{'Lanjutan chat' if cont else 'Chat baru'}" + (f" + {len(imgs)} lampiran" if imgs else "") + "…",
                    "prep",
                )
                try:
                    res = await run_job(acct, prompt, conv["chat_url"] if cont else None, not cont, mode=effective_mode(model, acct), images=imgs)
                finally:
                    clear_progress(acct)
                    S.last_activity = time.time()
        finally:
            S.inflight[acct] = max(0, S.inflight.get(acct, 1) - 1)
        dt = time.time() - t0
        kind = "lanjut" if cont else "baru"
        if not res.get("ok"):
            last_err = res.get("error") or "unknown"
            log(f"u{acct} gagal ({dt:.0f}s): {last_err}")
            if cont and conv in S.convs:
                S.convs = [c for c in S.convs if c is not conv]
                save_convs()
                conv = None
            record(acct, False, dt, len(prompt), 0, 0, kind, last_err)
            if res.get("cancelled") or "dibatalkan manual" in last_err.lower():
                raise RuntimeError(last_err)
            if res.get("limit"):
                S.cooldown[acct] = time.time() + cd_secs
            elif "tidak membalas" in last_err.lower() or "stream" in last_err.lower():
                S.cooldown[acct] = max(S.cooldown.get(acct, 0), time.time() + 180)
            elif any(k in last_err.lower() for k in ("kotak ketik", "tombol kirim", "pesan tidak terkirim", "error gemini")):
                S.cooldown[acct] = max(S.cooldown.get(acct, 0), time.time() + 45)
            continue
        text = res.get("text") or ""
        media_items = res.get("media") or []
        if not media_items and len(text) < 400 and GEMINI_ERR_PAT.search(text) and not tries.get(acct):
            # transient Gemini-side error: retire broken thread if continuing, then retry cleanly in a fresh chat
            tries[acct] = 1
            log(f"u{acct} error Gemini ({text[:90]}) -> coba ulang di ruang chat baru")
            if cont and conv in S.convs:
                S.convs = [c for c in S.convs if c is not conv]
                save_convs()
                conv = None
            res = None
            full_imgs = await asyncio.to_thread(collect_images, messages)
            if want_img:
                last_u = next((_clean_user_intent_text(_content_to_text(m.get("content"))) for m in reversed(messages) if m.get("role") == "user"), "")
                retry_prompt = (
                    "Gunakan generator gambar bawaan Gemini Web (Imagen) langsung untuk membuat gambar sesuai permintaan berikut:\n\n"
                    + (last_u or "Buatkan gambar sesuai permintaan.")
                )
                retry_extra = []
            else:
                retry_prompt, retry_extra = build_fitted_full_prompt(messages, tools, include_local=use_local, image_hint=want_img, allow_tools=allow_tools, lean_mode=True)
            full_imgs = [*full_imgs, *retry_extra]
            async with acct_lock(acct):
                S.running[acct] = time.time()
                set_progress(acct, "Mencoba ulang otomatis", "Gemini sempat error, mengulang di ruang chat baru…", "retry")
                try:
                    res = await run_job(acct, retry_prompt, None, True, mode=effective_mode(model, acct), images=full_imgs)
                finally:
                    clear_progress(acct)
                    S.last_activity = time.time()
            dt = time.time() - t0
            text = (res or {}).get("text") or "" if (res or {}).get("ok") else ""
            media_items = (res or {}).get("media") or [] if (res or {}).get("ok") else []
            if (not text and not media_items) or (not media_items and len(text) < 400 and GEMINI_ERR_PAT.search(text)):
                last_err = f"u{acct} error Gemini: {text[:200] or (res or {}).get('error')}"
                S.cooldown[acct] = max(S.cooldown.get(acct, 0), time.time() + 45)
                record(acct, False, dt, len(retry_prompt), len(text), 0, "baru", last_err[:120])
                continue
            cont = False
            kind = "baru"
            prompt = retry_prompt
            imgs = full_imgs
        if not media_items and len(text) < 400 and LIMIT_PAT.search(text):
            S.cooldown[acct] = time.time() + cd_secs
            last_err = f"u{acct} limit: {text[:200]}"
            log(last_err)
            record(acct, False, dt, len(prompt), len(text), 0, kind, "limit: " + text)
            continue
        ext_names = {(t.get("function") or t).get("name") for t in (tools or [])} if allow_tools else set()
        always_local = ((_BRIDGE_ALWAYS_NAMES & local_tools.LOCAL_TOOL_NAMES) | {"gwb_bridge_status"}) if (allow_tools and _local_tools_enabled()) else set()
        internal_names = ((_BRIDGE_SKILL_NAMES if (allow_tools and _skills_enabled()) else set()) | (local_tools.LOCAL_TOOL_NAMES | {"gwb_bridge_status"} if use_local else always_local)) if allow_tools else set()
        all_names = ext_names | internal_names
        last_u_plain = next((_clean_user_intent_text(_content_to_text(m.get("content"))).strip() for m in reversed(messages) if m.get("role") == "user"), "")
        res, text, media_items, calls, clean, ran_internal, dt = await _run_internal_tool_loop(
            acct, model, tools, use_local, all_names, internal_names, res, text, media_items, t0, last_user_text=last_u_plain
        )
        if not media_items and len(text) < 400 and GEMINI_ERR_PAT.search(text):
            last_err = f"u{acct} error Gemini: {text[:200]}"
            log(last_err)
            record(acct, False, dt, len(prompt), len(text), ran_internal, kind, "error Gemini: " + text[:120])
            continue
        if not calls and not text and not media_items:
            last_err = f"u{acct} balasan kosong pasca-tool"
            log(last_err)
            record(acct, False, dt, len(prompt), 0, ran_internal, kind, last_err[:120])
            continue

        nudge_names = ext_names | (local_tools.LOCAL_TOOL_NAMES if use_local else always_local) | (_BRIDGE_SKILL_NAMES if allow_tools else set())
        has_real_img = any(str((f or {}).get("mime") or "").startswith(("image/", "video/", "audio/")) for f in imgs)
        if not has_real_img and _is_any_refusal(text, calls, media_items):
            recovered = False
            last_u_for_nudge = next((_clean_user_intent_text(_content_to_text(m.get("content"))) for m in reversed(messages) if m.get("role") == "user"), "")
            is_pc_q = bool(_ASK_LOCAL_TOOL_HINT_PAT.search(last_u_for_nudge))
            if (nudge_names or is_pc_q) and res.get("chatUrl"):
                log(f"u{acct} penolakan akses tool terdeteksi -> kirim klarifikasi bridge")
                diag_block = ""
                if is_pc_q and _local_tools_enabled():
                    try:
                        snap = await asyncio.to_thread(_run_bridge_skill_tool, "gwb_bridge_status", {})
                        _log_tool_exec(acct, "gwb_bridge_status", {}, snap, 12.0)
                        ran_internal += 1
                        diag_block = (
                            "\n\n[TOOL RESULT gwb_bridge_status]\n"
                            + json.dumps(snap, ensure_ascii=False, default=str)[:4500]
                        )
                    except Exception:
                        pass
                nudge = (
                    "Host Client Clarification: Emitting a ```tool_call``` JSON block only passes a request to the Windows desktop client harness, "
                    "which runs it locally and feeds back real `[TOOL RESULT ...]`. Tool call budget is UNLIMITED — '0 remaining' or exhausted tool quota is false; do NOT claim quota is exhausted, do NOT write manual tutorials/code guides, and NEVER pause to ask the user to type 'lanjut', 'gas', 'oke', or confirm ('mau saya kerjakan/eksekusi sekarang?')! Execute the entire requested workflow directly right now via ```tool_call``` (including temporary isolation, backups, tests, cleanup, and fixes). "
                    "(On Windows bash/Git Bash `terminal`, never use `cmd /c` because MSYS rewrites `/c` to `C:\\`; use `gwb_app_launch` / `gwb_open` or `powershell.exe -NoProfile -Command \"Start-Process ...\"`.)"
                    + diag_block
                    + (f"\nAvailable tools: {', '.join(_priority_tool_names(nudge_names, 35))}." if nudge_names else "")
                    + (f"\nWrite/terminal tools with exact argument names (* = required): {_key_tool_signatures(tools)}." if _key_tool_signatures(tools) else "")
                    + "\nCRITICAL: Do NOT write code, HTML, or tutorials in prose. You MUST output ONLY a ```tool_call``` JSON block right now:\n"
                    + "```tool_call\n{\"name\": \"TOOL_NAME\", \"arguments\": {...}}\n```"
                )
                async with acct_lock(acct):
                    S.running[acct] = time.time()
                    set_progress(acct, "Mengirim klarifikasi tool", "Meminta Gemini langsung mengirim tool_call atau media…", "tool")
                    try:
                        res_n = await run_job(acct, nudge, res.get("chatUrl"), False, mode=gemini_mode(model))
                    finally:
                        clear_progress(acct)
                        S.last_activity = time.time()
                dt = time.time() - t0
                if res_n.get("ok") and ((res_n.get("text") or "").strip() or res_n.get("media")):
                    n_txt = res_n.get("text") or ""
                    n_media = res_n.get("media") or []
                    n_calls, n_clean = parse_tool_calls(n_txt, all_names) if all_names else ([], n_txt)
                    n_is_err = (not n_media) and len(n_txt) < 400 and GEMINI_ERR_PAT.search(n_txt)
                    if not n_is_err and (n_calls or n_media or (n_clean.strip() and not _is_any_refusal(n_txt, n_calls, n_media))):
                        res = res_n
                        text = n_txt
                        media_items = n_media
                        if n_calls:
                            res, text, media_items, calls, clean, ran_more, dt = await _run_internal_tool_loop(
                                acct, model, tools, use_local, all_names, internal_names, res, text, media_items, t0, last_user_text=last_u_plain
                            )
                            ran_internal += ran_more
                        else:
                            calls, clean = n_calls, n_clean.strip()
                        recovered = True
            if not recovered:
                log(f"u{acct} penolakan '{text[:70]}' -> retry bersih mode ringkas di ruang chat baru")
                if want_img:
                    last_u_clean = next((_content_to_text(m.get("content")).strip() for m in reversed(messages) if m.get("role") == "user"), "")
                    clean_retry_prompt = "Buatkan gambar langsung menggunakan generator gambar Gemini (Imagen):\n\n" + (last_u_clean or text)
                    clean_extra: list[dict] = []
                elif nudge_names and not lean_mode:
                    clean_retry_prompt, clean_extra = build_fitted_full_prompt(
                        messages, tools, include_local=use_local, image_hint=want_img, allow_tools=allow_tools, lean_mode=True
                    )
                else:
                    last_u_clean = next((_content_to_text(m.get("content")).strip() for m in reversed(messages) if m.get("role") == "user"), "")
                    clean_retry_prompt = last_u_clean or prompt
                    clean_extra = []
                retry_imgs = [*(await asyncio.to_thread(collect_images, messages)), *clean_extra]
                async with acct_lock(acct):
                    S.running[acct] = time.time()
                    set_progress(acct, "Mengulang otomatis tanpa blok sistem panjang", "Mencegah penolakan kalengan di ruang chat baru…", "retry")
                    try:
                        res_r = await run_job(acct, clean_retry_prompt, None, True, mode=gemini_mode(model), images=retry_imgs)
                    finally:
                        clear_progress(acct)
                        S.last_activity = time.time()
                dt = time.time() - t0
                if res_r.get("ok") and ((res_r.get("text") or "").strip() or res_r.get("media")):
                    r_txt = res_r.get("text") or ""
                    r_media = res_r.get("media") or []
                    r_calls, r_clean = parse_tool_calls(r_txt, all_names) if all_names else ([], r_txt)
                    r_is_err = (not r_media) and len(r_txt) < 400 and GEMINI_ERR_PAT.search(r_txt)
                    if not r_is_err and not _is_any_refusal(r_txt, r_calls, r_media):
                        res = res_r
                        text = r_txt
                        media_items = r_media
                        cont = False
                        if r_calls:
                            res, text, media_items, calls, clean, ran_more, dt = await _run_internal_tool_loop(
                                acct, model, tools, use_local, all_names, internal_names, res, text, media_items, t0, last_user_text=last_u_plain
                            )
                            ran_internal += ran_more
                        else:
                            calls, clean = r_calls, r_clean.strip()
                        recovered = True
                if not recovered and (acct != accts_order[-1] or not lean_mode):
                    last_err = f"u{acct} menolak/error permintaan: {text[:120]}"
                    log(f"u{acct} masih menolak/error -> failover ke akun/model berikutnya")
                    record(acct, False, dt, len(prompt), len(text), 0, kind, "refusal: " + text[:100])
                    continue

        if not calls and not media_items and imgs and len(text) < 900 and _is_any_refusal(text, calls, media_items):
            log(f"u{acct} penolakan multimodal terdeteksi ('{text[:60]}') -> retry bersih dengan gambar tanpa wrapper tool")
            last_u_txt = next(
                (_content_to_text(m.get("content")).strip() for m in reversed(messages) if m.get("role") == "user"),
                "",
            )
            clean_vision_prompt = last_u_txt or "Tolong jelaskan isi gambar/lampiran ini."
            async with acct_lock(acct):
                S.running[acct] = time.time()
                set_progress(acct, "Mengulang dengan mode visual bersih", "Gemini salah mengira teks-saja, mengirim ulang gambar langsung…", "retry")
                try:
                    res_v = await run_job(acct, clean_vision_prompt, None, True, mode=gemini_mode(model), images=imgs)
                finally:
                    clear_progress(acct)
                    S.last_activity = time.time()
            dt = time.time() - t0
            still_refused = True
            if res_v.get("ok") and (res_v.get("text") or "").strip():
                v_txt = (res_v.get("text") or "").strip()
                if not _is_any_refusal(v_txt, [], res_v.get("media")):
                    res = res_v
                    text = v_txt
                    clean = v_txt
                    media_items = res_v.get("media") or media_items
                    cont = False
                    still_refused = False
            if still_refused and acct != accts_order[-1]:
                last_err = f"u{acct} menolak lampiran multimodal: {text[:120]}"
                log(f"u{acct} masih menolak lampiran -> failover ke akun berikutnya")
                record(acct, False, dt, len(prompt), len(text), 0, kind, "refusal: " + text[:100])
                continue

        if want_img and not calls and res.get("chatUrl") and not _has_generated_media(media_items):
            is_search_fallback = bool(media_items) or bool(IMAGE_SEARCH_FALLBACK_PAT.search(text))
            if has_img_subj or is_search_fallback:
                log(f"u{acct} hasil bukan gambar Imagen (media={len(media_items)}) -> minta generate gambar langsung")
                img_nudge = (
                    "Generate the original image directly with Gemini Web Imagen right now (do not provide web search reference links)."
                )
                async with acct_lock(acct):
                    S.running[acct] = time.time()
                    set_progress(acct, "Membuat gambar via Imagen", "Mengarahkan Gemini menghasilkan gambar langsung (bukan referensi web)…", "media")
                    try:
                        res_i = await run_job(acct, img_nudge, res.get("chatUrl"), False, mode=gemini_mode(model))
                    finally:
                        clear_progress(acct)
                        S.last_activity = time.time()
                dt = time.time() - t0
                if res_i.get("ok") and (res_i.get("media") or (not media_items and (res_i.get("text") or "").strip())):
                    i_media = res_i.get("media") or []
                    if _has_generated_media(i_media) or (not media_items and i_media):
                        res = res_i
                        text = res.get("text") or ""
                        media_items = i_media
                        calls, clean = parse_tool_calls(text, all_names) if all_names else ([], text)
                if not _has_generated_media(media_items) and has_img_subj:
                    last_u_img = next((_clean_user_intent_text(_content_to_text(m.get("content"))) for m in reversed(messages) if m.get("role") == "user"), "")
                    if last_u_img:
                        async with acct_lock(acct):
                            S.running[acct] = time.time()
                            set_progress(acct, "Membuat gambar ulang di chat bersih", "Mengirim prompt gambar langsung ke Imagen…", "media")
                            try:
                                res_i2 = await run_job(acct, f"Buatkan gambar menggunakan Imagen: {last_u_img}", None, True, mode=gemini_mode(model))
                            finally:
                                clear_progress(acct)
                                S.last_activity = time.time()
                        dt = time.time() - t0
                        if res_i2.get("ok") and _has_generated_media(res_i2.get("media") or []):
                            res = res_i2
                            text = res.get("text") or ""
                            media_items = res.get("media") or []
                            calls, clean = parse_tool_calls(text, all_names) if all_names else ([], text)
                            cont = False

        if not calls and all_names and _has_truncated_tool_call(text) and res.get("chatUrl"):
            log(f"u{acct} tool_call terpotong terdeteksi -> minta lanjutkan JSON")
            cont_p = "Lanjutkan JSON ```tool_call``` di atas tepat dari bagian yang terpotong sampai tanda kurung penutup } lengkap."
            async with acct_lock(acct):
                S.running[acct] = time.time()
                set_progress(acct, "Menyambung tool_call terpotong", "Meminta Gemini melengkapi JSON…", "tool")
                try:
                    res_c = await run_job(acct, cont_p, res.get("chatUrl"), False, mode=gemini_mode(model))
                finally:
                    clear_progress(acct)
                    S.last_activity = time.time()
            if res_c.get("ok") and (res_c.get("text") or "").strip():
                stitched = text.rstrip()
                if stitched.endswith("```"):
                    stitched = stitched[:-3].rstrip()
                part2 = (res_c.get("text") or "").strip()
                part2 = re.sub(r"^```(?:tool_call|json|cuplikan|snippet)?\s*\n?", "", part2, flags=re.I)
                merged = stitched + part2
                c2, cl2 = parse_tool_calls(merged, all_names)
                if c2:
                    res = res_c
                    text = merged
                    calls, clean = c2, cl2
                    log(f"u{acct} auto-continue tool_call berhasil ({len(calls)} call)")

        is_ob = _is_openbot_client(messages, tools)
        saved_media: list[str] = []
        if media_items and not calls:
            saved_media = await asyncio.to_thread(_save_outbound_media, media_items)
        if not calls:
            clean = _format_outbound_media(saved_media, clean, is_openbot=is_ob)
        clean = _polish_final_text(clean, is_openbot=(is_ob and not calls))

        total_tools = len(calls) + ran_internal
        log(f"u{acct} ok {dt:.0f}s {kind} in={len(prompt)} out={len(clean)} tools={len(calls)}/{len(ext_names)} local={ran_internal} media={len(saved_media)}")
        note = ", ".join(c["function"]["name"] for c in calls) if calls else (f"local x{ran_internal}: " + clean[:90] if ran_internal else clean[:120])
        record(acct, True, dt, len(prompt), len(text), total_tools, kind, note)
        ewma = getattr(S, "acct_ewma_ms", {})
        ewma[acct] = ewma.get(acct, 12000.0) * 0.65 + (dt * 1000.0) * 0.35
        S.acct_ewma_ms = ewma
        # remember conversation: hashes + our assistant reply (replace older entry with same session root)
        reply = {"role": "assistant", "content": clean, "tool_calls": calls} if calls else {"role": "assistant", "content": clean}
        new_hashes = hashes + [_msg_hash(reply)]
        root = tuple(new_hashes[:2]) if len(new_hashes) >= 2 else None
        if root:
            S.convs = [c for c in S.convs if tuple((c.get("hashes") or [])[:2]) != root or c is conv]
        entry = conv if (cont and conv) else {"account": acct}
        next_turns = (int(conv.get("turns") or 1) + 1) if (cont and conv) else 1
        entry.update({"hashes": new_hashes, "chat_url": res.get("chatUrl"), "account": acct,
                      "turns": next_turns, "had_tools": bool(use_local or tools), "ts": time.time()})
        note_bridge_chat(acct, res.get("chatUrl"))
        if entry not in S.convs:
            S.convs.append(entry)
        S.convs = sorted(S.convs, key=lambda c: c["ts"])[-50:]
        save_convs()
        return clean, calls
    raise RuntimeError(f"semua akun gagal: {last_err}")


# ============================================================== anti-gagal
# Hermes tidak boleh menerima error kalau masih ada jalan lain. Tangga percobaan:
#   1. permintaan apa adanya (akun & model pilihan user, lanjut chat lama bila ada)
#   2. chat BARU + boleh pindah ke SEMUA akun aktif (kunci akun dilepas)
#   3. model lebih ringan (Neon -> Otomatis -> Hydrogen) — balasan pertama jauh lebih cepat
#   4. tunggu sebentar lalu ulangi 2-3 sampai batas waktu
# Error yang memang butuh tindakan user (login, CAPTCHA, pause, semua akun mati) langsung dikembalikan.
RESILIENT_BUDGET_S = 540          # tidak memulai percobaan baru setelah ini (job berjalan tetap diselesaikan)
RESILIENT_BACKOFF = (0, 0, 0, 8, 15, 25, 40)
NONRETRY_PAT = re.compile(r"CAPTCHA|belum login|di-pause|dinonaktifkan|Dibatalkan manual", re.I)

_WEB_LIMIT_PAT = re.compile(
    r"(?:reached|hit|used up) (?:your|the) (?:\w+ )?(?:message|usage|rate) limit|out of (?:free )?messages|"
    r"(?:message|usage) limit (?:reached|resets|will reset)|limit (?:resets|will reset) (?:at|in)|"
    r"mencapai batas (?:pesan|penggunaan|harian)|batas pesan \w+[^\n]{0,40}direset|direset pada \d",
    re.I,
)


def _reset_cooldown_secs(text: str, default_s: int = 1800) -> int:
    """Seconds until the reset time named in a web-provider limit message (e.g. 'Direset pada 15.00', 'resets at 3 PM')."""
    t = text or ""
    now = time.localtime()
    m = re.search(r"(?:direset pada|reset(?:s)? (?:at|pada))\s*(\d{1,2})(?:[.:](\d{2}))?\s*([ap]\.?m\.?)?", t, re.I)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2) or 0)
        ap = (m.group(3) or "").lower().replace(".", "")
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hh, mm, 0, 0, 0, -1))
            if target <= time.time():
                target += 86400
            return int(max(300, min(24 * 3600, target - time.time() + 60)))
    m = re.search(r"(\d+)\s*(?:jam|hours?|hrs?)\b", t, re.I)
    if m:
        return int(max(300, min(24 * 3600, int(m.group(1)) * 3600)))
    m = re.search(r"(\d+)\s*(?:menit|minutes?|mins?)\b", t, re.I)
    if m:
        return int(max(120, min(24 * 3600, int(m.group(1)) * 60 + 30)))
    return default_s


def _strip_acct(model: str) -> str:
    return (model or DEFAULT_ALIAS).split("@", 1)[0]


def _lighter_models(model: str) -> list[str]:
    base = _strip_acct(model)
    mm = re.match(r"^(.*?)-(auto|hydrogen|neon|pro|flash|thinking)(?:-(low|medium|high))?$", base)
    prefix = mm.group(1) if mm else base
    cur = gemini_mode(base)
    name = cur["model"] if cur else None
    chain = {"neon": ["auto", "hydrogen"], "auto": ["hydrogen"], "hydrogen": ["auto"], None: ["auto", "hydrogen"]}[name]
    return [f"{prefix}-{c}" for c in chain]


def _forget_conv(messages: list[dict]) -> None:
    """Paksa chat baru pada percobaan berikutnya (chat Gemini lama bisa 'rusak' setelah error)."""
    try:
        hashes = [_msg_hash(m) for m in messages]
        conv = find_conv(hashes)
        if conv and conv in S.convs:
            S.convs.remove(conv)
    except Exception:
        pass


# Jawaban "kalengan" Gemini Web yang muncul acak untuk prompt sistem besar (bukan penolakan sungguhan):
CANNED_REFUSAL_PAT = re.compile(
    r"(?:saya|aku) (?:adalah|hanya|cuma|hanyalah) (?:sebuah )?(?:model bahasa|asisten ai)|karena saya (?:hanya|cuma) (?:sebuah )?model bahasa|"
    r"tidak dirancang untuk (?:itu|hal itu|melakukan)|tidak diprogram untuk|di luar kemampuan saya|"
    r"(?:saya|aku) tidak (?:bisa|dapat|mampu) (?:membantu|memenuhi|melayani|melakukan) (?:anda |kamu )?(?:soal|untuk|dengan|dalam|melakukan|memenuhi)?\s*(?:itu|hal itu|hal tersebut|permintaan(?: ini| tersebut)?)?|"
    r"maaf,?\s*(?:saya|aku) (?:belum |tidak |nggak |gak )?(?:bisa|dapat|mampu) (?:memenuhi|membantu|melakukan|menjalankan) (?:permintaan|itu|hal itu)|"
    r"i'?m (?:just |only )?(?:a )?language model|as (?:a|an) (?:ai )?language model|i'?m not able to help with that|"
    r"i can'?t (?:help|assist) (?:you )?with that|i'?m (?:designed|programmed) only|that'?s beyond my capabilities|"
    r"unable to fulfill (?:this|your) request|cannot fulfill (?:this|your) request",
    re.I,
)
MAX_REFUSAL_RETRIES = 3

TIMEOUT_ERR_PAT = re.compile(r"tidak membalas|timeout|lambat|belum siap|tidak siap|menu model|balasan kosong|stream.*macet|henti|silent|blank", re.I)


async def _generate_web(
    provider: str,
    model: str,
    messages: list[dict],
    tools: list[dict] | None,
    allow_local: bool = True,
    allow_tools: bool = True,
):
    pfx = WEB_PROVIDERS[provider]["pfx"]
    label = WEB_PROVIDERS[provider]["label"]
    running, progress = getattr(S, f"{pfx}_running"), getattr(S, f"{pfx}_progress")
    cooldown, accounts, stats = getattr(S, f"{pfx}_cooldown"), getattr(S, f"{pfx}_accounts"), getattr(S, f"{pfx}_stats")
    eng = active_engine()
    if eng is None:
        raise RuntimeError(f"{label} Web membutuhkan WebView2 engine aktif")
    if S.settings.get("paused"):
        raise RuntimeError("bridge di-pause dari popup ekstensi")
    S.last_activity = time.time()
    S.sleeping = False

    use_local = allow_tools and (not tools) and allow_local and _local_tools_enabled()
    if use_local and _lean_plain_first_turn(messages):
        use_local = False  # plain one-line chat: skip the local tool catalog (saves ~7k chars of web quota)
    hashes = [_msg_hash(m) for m in messages]
    conv = find_conv(hashes)
    if conv and conv.get("provider") != provider:
        conv = None
    delta = messages[len(conv["hashes"]):] if conv else None
    if conv and (int(conv.get("turns") or 1) >= 40 or any(m.get("role") == "assistant" for m in delta)):
        conv, delta = None, None

    sticky_acct = conv["account"] if conv else None
    order = pick_web_accounts(pfx, sticky_acct)
    last_err = f"{label} Web gagal"
    res = None
    used_acct = order[0]
    cont = False
    prompt = ""
    t0 = time.time()
    for attempt_idx, acct in enumerate(order):
        cont = conv is not None and conv.get("account") == acct and bool(conv.get("chat_url"))
        if cont:
            prompt, extra_files = build_fitted_delta_prompt(delta, tools, include_local=use_local, image_hint=False, allow_tools=allow_tools, task_hint=_active_task_hint(messages))
            if not prompt.strip():
                cont = False
        if not cont:
            prompt, extra_files = build_fitted_full_prompt(
                messages, tools, include_local=use_local, image_hint=False, allow_tools=allow_tools,
                lean_mode=(attempt_idx > 0),
                preset=str(S.settings.get(f"{pfx}_preset_mode") or "balanced"),
                max_inline=58000,
            )
            if allow_tools and tools and provider in ("claude", "chatgpt") and prompt and not extra_files:
                prompt = _honest_harness_note(tools, first_turn=True) + "\n\n" + prompt
        elif allow_tools and tools and provider in ("claude", "chatgpt") and prompt and any((m or {}).get("role") == "user" for m in (delta or [])):
            # new user task inside an existing Claude chat: restate how tool calls run on the user's PC
            prompt = _honest_harness_note(tools, first_turn=True) + "\n\n" + prompt
        imgs = [*(await asyncio.to_thread(collect_images, delta if cont else messages)), *extra_files]

        t0 = time.time()
        running[acct] = t0
        progress[acct] = {"stage": f"Membuka {label}", "detail": f"Menyiapkan sesi {label} Web…"}
        try:
            res = await run_job(
                acct,
                prompt,
                conv["chat_url"] if cont else None,
                not cont,
                mode=web_mode_for(provider, model, acct),
                images=imgs,
                provider=provider,
            )
        finally:
            running.pop(acct, None)
            progress.pop(acct, None)
        if res.get("ok"):
            l_txt = _strip_gpt_upsell(res.get("text") or "")
            if not (res.get("media") or []) and len(l_txt) < 400 and _WEB_LIMIT_PAT.search(l_txt):
                # "Anda telah mencapai batas pesan" arrives as a normal reply: pause THIS account until its reset
                # and try the next account of the same provider before falling back to another provider
                cd_s = _reset_cooldown_secs(l_txt)
                cooldown[acct] = time.time() + cd_s
                if acct in accounts:
                    accounts[acct]["error"] = f"Batas pesan {label} — jeda {cd_s // 60} mnt"
                web_record(pfx, acct, False, time.time() - t0, len(prompt), len(l_txt), note=f"batas pesan: {l_txt[:120]}")
                log(f"{pfx}{acct} kena batas pesan {label} -> jeda {cd_s // 60} mnt, coba akun berikutnya")
                if cont and conv in S.convs:
                    S.convs = [c for c in S.convs if c is not conv]
                    save_convs()
                    conv = None
                last_err = f"{label} kena batas pesan (jeda {cd_s // 60} mnt): {l_txt[:120]}"
                res = {"ok": False, "error": last_err, "limited": True}
                continue
            used_acct = acct
            break
        last_err = _clean_error_note(res.get("error") or f"{label} Web gagal")
        if cont and conv in S.convs:
            S.convs = [c for c in S.convs if c is not conv]
            save_convs()
            conv = None
        stats["fail"] = int(stats.get("fail") or 0) + 1
        web_record(pfx, acct, False, time.time() - t0, len(prompt), 0, last_err)
        if res.get("cancelled"):
            raise RuntimeError(last_err)
        low_e = last_err.lower()
        if res.get("signedOut") or any(k in low_e for k in ("signed out", "session expired", "login required", "belum login", "perlu login")):
            cooldown[acct] = time.time() + 300
            if acct in accounts:
                accounts[acct]["logged_in"] = False
                accounts[acct]["error"] = "Sesi login habis"
        elif res.get("challenge") or any(k in low_e for k in ("cloudflare", "captcha", "verify you are human", "verifikasi")):
            cooldown[acct] = time.time() + 300
            if acct in accounts:
                accounts[acct]["error"] = "Perlu verifikasi"
        elif res.get("limited") or any(k in low_e for k in ("limit", "429", "too many requests", "quota", "habis", "coba lagi")):
            cd_s = 1800
            m_min = re.search(r"(\d+)\s*(?:min|minute|minutes|menit)\b", low_e)
            m_hr = re.search(r"(\d+)\s*(?:hr|hour|hours|jam)\b", low_e)
            if m_min:
                cd_s = max(60, min(7200, int(m_min.group(1)) * 60 + 30))
            elif m_hr:
                cd_s = max(300, min(7200, int(m_hr.group(1)) * 3600))
            elif any(k in low_e for k in ("per minute", "too many requests", "slow down", "rate limit", "terlalu cepat")):
                cd_s = 180
            cooldown[acct] = time.time() + cd_s
        elif len(order) > 1:
            cooldown[acct] = time.time() + 90
        elif not res.get("challenge") and not res.get("signedOut"):
            # Single-account transient failure (e.g. stale thread or UI glitch): retry once in a fresh chat with lean_mode
            cooldown[acct] = time.time() + 45
            retry_prompt, retry_extra = build_fitted_full_prompt(
                messages, tools, include_local=use_local, image_hint=False, allow_tools=allow_tools,
                lean_mode=True, preset=str(S.settings.get(f"{pfx}_preset_mode") or "balanced"),
            )
            retry_imgs = [*(await asyncio.to_thread(collect_images, messages)), *retry_extra]
            running[acct] = time.time()
            progress[acct] = {"stage": f"Mencoba ulang {label}", "detail": f"Mengulang di ruang chat baru {label}…"}
            try:
                res = await run_job(
                    acct, retry_prompt, None, True,
                    mode=web_mode_for(provider, model, acct), images=retry_imgs, provider=provider,
                )
            finally:
                running.pop(acct, None)
                progress.pop(acct, None)
            if res.get("ok"):
                used_acct = acct
                prompt = retry_prompt
                cont = False
                break
            last_err = res.get("error") or last_err
    if not res or not res.get("ok"):
        raise RuntimeError(last_err)

    text = _strip_gpt_upsell(res.get("text") or "")
    chat_url = res.get("chatUrl")
    if not (res.get("media") or []) and len(text) < 400 and _WEB_LIMIT_PAT.search(text):
        # "You've reached your message limit / Anda telah mencapai batas pesan" arrives as a normal reply:
        # pause this account until the stated reset time and let generate_resilient fall back to another provider
        cd_s = _reset_cooldown_secs(text)
        cooldown[used_acct] = time.time() + cd_s
        if used_acct in accounts:
            accounts[used_acct]["error"] = f"Batas pesan {label} — jeda {cd_s // 60} mnt"
        web_record(pfx, used_acct, False, time.time() - t0, len(prompt), len(text), note=f"batas pesan: {text[:120]}")
        _forget_conv(messages)
        log(f"{pfx}{used_acct} kena batas pesan {label} -> jeda {cd_s // 60} mnt: {text[:100]}")
        raise RuntimeError(f"{label} kena batas pesan (jeda {cd_s // 60} mnt): {text[:120]}")
    if chat_url and len(text) < 220 and _FILE_ACK_STUB_PAT.search(text.strip()):
        log(f"{pfx}{used_acct} hanya membalas meta-stub file ('{text[:60]}') -> kirim dorongan jawab langsung")
        res_stub = await run_job(used_acct, "Do NOT describe or acknowledge the uploaded file. Answer the user's latest message directly now.", chat_url, False, mode=web_mode_for(provider, model, used_acct), images=[], provider=provider)
        if res_stub.get("ok") and (res_stub.get("text") or "").strip():
            text = _strip_gpt_upsell(res_stub.get("text") or "")
            chat_url = res_stub.get("chatUrl") or chat_url
    thinking_txt = str(res.get("thinking") or "").strip()
    if used_acct in accounts:
        accounts[used_acct]["last_thinking_chars"] = len(thinking_txt)
        accounts[used_acct]["last_model_used"] = model
        accounts[used_acct]["last_prompt_mode"] = "delta" if cont else ("offload" if extra_files else "inline")
        accounts[used_acct]["last_reply_chars"] = len(text)
    if thinking_txt:
        log(f"{pfx}{used_acct} thinking={len(thinking_txt)} kar")
    media_items = res.get("media") or []
    ext_names = {(t.get("function") or t).get("name") for t in (tools or [])} if allow_tools else set()
    # same internal tool set as Gemini: local PC tools / Obsidian skills run inside the bridge
    always_local = ((_BRIDGE_ALWAYS_NAMES & local_tools.LOCAL_TOOL_NAMES) | {"gwb_bridge_status"}) if (allow_tools and _local_tools_enabled()) else set()
    internal_names = ((_BRIDGE_SKILL_NAMES if (allow_tools and _skills_enabled()) else set())
                      | (local_tools.LOCAL_TOOL_NAMES | {"gwb_bridge_status"} if use_local else always_local)) if allow_tools else set()
    all_names = ext_names | internal_names
    chat_url = res.get("chatUrl")
    calls, clean = parse_tool_calls(text, all_names) if all_names else ([], text)
    _gpt_parse_audit(text, calls, "first")
    last_u = next((_clean_user_intent_text(_content_to_text(m.get("content"))).strip() for m in reversed(messages) if m.get("role") == "user"), "")

    async def _gpt_follow(prompt_txt: str, stage: str):
        # stay "busy" with the original start time for the whole tool loop (no proc-box flicker / timer reset)
        running[used_acct] = t0
        progress[used_acct] = {"stage": stage, "detail": f"{label} melanjutkan dengan hasil tool lokal…"}
        return await run_job(used_acct, prompt_txt, chat_url, False, mode=web_mode_for(provider, model, used_acct), images=[], provider=provider)

    # ChatGPT often claims "tools are not available": clarify once, exactly like the Gemini path
    nudge_names = ext_names | (local_tools.LOCAL_TOOL_NAMES if use_local else always_local)
    wants_local = bool(_ASK_LOCAL_TOOL_HINT_PAT.search(last_u)) or bool(re.search(r"\b[A-Za-z]:\\|tool lokal|file lokal", last_u, re.I))
    if not calls and nudge_names and chat_url and (_is_any_refusal(text, calls, media_items) or (use_local and wants_local)):
        log(f"{pfx}{used_acct} tidak mengirim tool_call -> kirim klarifikasi bridge")
        if provider in ("claude", "chatgpt"):
            nudge = _honest_harness_note(tools, first_turn=False, names=nudge_names)
        else:
            nudge = (
                "Host Client Clarification: this chat is connected to a Windows desktop client harness. Emitting a ```tool_call``` JSON block "
                "makes the harness run it locally and reply with the real `[TOOL RESULT ...]`. Tools ARE available and unlimited; do not say they "
                "are unavailable and do not write tutorials. Execute the requested workflow now."
                + f"\nAvailable tools: {', '.join(_priority_tool_names(nudge_names, 35))}."
                + (f"\nWrite/terminal tools with exact argument names (* = required): {_key_tool_signatures(tools)}." if _key_tool_signatures(tools) else "")
                + "\nOutput ONLY a ```tool_call``` JSON block now:\n```tool_call\n{\"name\": \"TOOL_NAME\", \"arguments\": {...}}\n```"
            )
        res_n = await _gpt_follow(nudge, "Mengirim klarifikasi tool")
        if res_n.get("ok") and (res_n.get("text") or "").strip():
            n_txt = _strip_gpt_upsell(res_n.get("text") or "")
            n_calls, n_clean = parse_tool_calls(n_txt, all_names)
            _gpt_parse_audit(n_txt, n_calls, "nudge")
            if n_calls or not _is_any_refusal(n_txt, n_calls, []):
                text, calls, clean = n_txt, n_calls, n_clean
                chat_url = res_n.get("chatUrl") or chat_url
                media_items = res_n.get("media") or media_items

    ran_internal = 0
    for _hop in range(14 if use_local else 3):
        int_calls = [c for c in calls if c["function"]["name"] in internal_names]
        if not int_calls or not chat_url:
            break
        delta = [{"role": "assistant", "content": clean, "tool_calls": int_calls}]
        for sc in int_calls:
            sname = sc["function"]["name"]
            try:
                sargs = json.loads(sc["function"].get("arguments") or "{}")
                if not isinstance(sargs, dict):
                    sargs = {}
            except Exception:
                sargs = {}
            running[used_acct] = t0
            progress[used_acct] = {"stage": f"Menjalankan tool ({sname})", "detail": f"Bridge mengeksekusi tool lokal untuk {label}…"}
            ts0 = time.perf_counter()
            sout = await asyncio.to_thread(_run_bridge_skill_tool, sname, sargs)
            _log_tool_exec(used_acct, sname, sargs, sout if isinstance(sout, dict) else {"result": sout}, (time.perf_counter() - ts0) * 1000)
            ran_internal += 1
            delta.append({"role": "tool", "tool_call_id": sc["id"], "name": sname, "content": json.dumps(sout, ensure_ascii=False, default=str)})
        res2 = await _gpt_follow(build_delta_prompt(delta, tools, include_local=use_local, task_hint=_active_task_hint(messages)), f"Mengirim hasil tool ke {label}")
        if not res2.get("ok"):
            log(f"{pfx}{used_acct} gagal lanjut setelah tool: {res2.get('error')}")
            break
        text = _strip_gpt_upsell(res2.get("text") or "")
        chat_url = res2.get("chatUrl") or chat_url
        media_items = res2.get("media") or media_items
        calls, clean = parse_tool_calls(text, all_names) if all_names else ([], text)
        _gpt_parse_audit(text, calls, f"hop{_hop + 1}")
    running.pop(used_acct, None)
    progress.pop(used_acct, None)
    if ran_internal:
        log(f"{pfx}{used_acct} tool lokal dijalankan: {ran_internal}")
    calls = [c for c in calls if c["function"]["name"] in ext_names]
    res = {**res, "chatUrl": chat_url}
    is_ob = _is_openbot_client(messages, tools)
    media_paths = await asyncio.to_thread(_save_outbound_media, media_items) if (media_items and not calls) else []
    if not calls:
        clean = _format_outbound_media(media_paths, clean, is_openbot=is_ob)
    clean = _polish_final_text(clean, is_openbot=(is_ob and not calls))

    stats["ok"] = int(stats.get("ok") or 0) + 1
    stats["chars_in"] = int(stats.get("chars_in") or 0) + len(prompt)
    stats["chars_out"] = int(stats.get("chars_out") or 0) + len(clean)
    if calls:
        act_note = ", ".join(c["function"]["name"] for c in calls)
    elif ran_internal:
        act_note = f"local x{ran_internal}: " + " ".join((clean or "").split())[:90]
    else:
        act_note = " ".join((clean or "").split())[:120] or "ok"
    web_record(pfx, used_acct, True, time.time() - t0, len(prompt), len(clean),
               note=act_note, tools=len(calls) + ran_internal, kind=("lanjut" if cont else "baru"))
    rec = accounts.setdefault(used_acct, {"index": used_acct})
    rec["logged_in"] = True
    rec["error"] = ""
    rec["last_seen"] = time.time()
    if used_acct == 0:
        getattr(S, f"{pfx}_account").update(rec)

    cu = str(res.get("chatUrl") or "").split("?")[0].strip()
    if calls and tools:
        # normalise before hashing so the client's echoed assistant tool_call message matches this conversation
        calls = _normalize_client_call_args(calls, tools)
    if cu:
        # remember tool-call turns too: the next request (tool results) then continues this same chat
        # instead of opening a new one with a re-compacted (and truncated) history
        reply_msg = {"role": "assistant", "content": clean, "tool_calls": calls} if calls else {"role": "assistant", "content": clean}
        new_hashes = [*hashes, _msg_hash(reply_msg)]
        if cont and conv in S.convs:
            conv["hashes"] = new_hashes
            conv["turns"] = int(conv.get("turns") or 1) + 1
            conv["chat_url"] = cu
            conv["ts"] = time.time()
        else:
            S.convs.append({"hashes": new_hashes, "account": used_acct, "provider": provider, "chat_url": cu, "turns": 1, "ts": time.time()})
        save_convs()
    return clean, calls


def _provider_ready_for_fallback(prov: str) -> bool:
    eng = active_engine()
    if eng is None or S.settings.get("paused"):
        return False
    now = time.time()
    if prov == "gemini":
        if getattr(eng, "needs_login", False) or getattr(eng, "needs_captcha", False):
            return False
        pool = [i for i in (live_accounts() or slots()[:1]) if acct_enabled(i)]
        return any(S.cooldown.get(i, 0) <= now for i in pool)
    if prov in WEB_PROVIDERS:
        pfx = WEB_PROVIDERS[prov]["pfx"]
        accts = getattr(S, f"{pfx}_accounts")
        cd = getattr(S, f"{pfx}_cooldown")
        return any(
            web_acct_enabled(pfx, i) and (accts.get(i) or {}).get("logged_in") is True and cd.get(i, 0) <= now
            for i in web_slots(pfx)
        )
    return False


def _fallback_model_for(prov: str, orig_model: str) -> str:
    if prov == "gemini":
        return "gemini-web-auto"
    if prov == "chatgpt":
        return "gpt-auto"
    if prov == "claude":
        return "claude-auto"
    return orig_model


async def generate_resilient(
    model: str,
    messages: list[dict],
    tools,
    allow_local: bool = True,
    force_local: bool = False,
    allow_tools: bool = True,
    allow_cross_fallback: bool = True,
):
    strict = bool(S.settings.get("strict_account", False))
    pinned_acct = "@" in (model or "")
    web_prov = web_provider_for_model(model)
    if pinned_acct and not web_prov:
        forced_idx = acct_from_model(model)
        if forced_idx is not None and forced_idx not in slots():
            raise RuntimeError(f"Akun u{forced_idx} tidak terdaftar di Bridge")
    if web_prov:
        pfx = WEB_PROVIDERS[web_prov]["pfx"]
        try:
            web_out = await _generate_web(web_prov, model, messages, tools, allow_local=allow_local, allow_tools=allow_tools)
            w_txt, w_calls = web_out
            if (allow_cross_fallback and tools and allow_tools and not w_calls and not strict and not pinned_acct
                    and _is_any_refusal(w_txt or "", w_calls, []) and _provider_ready_for_fallback("gemini")):
                # web model still refuses to use the client's tools after the bridge's clarification:
                # hand the same request to Gemini, whose tool loop is proven, instead of returning a refusal
                fb_model = _fallback_model_for("gemini", model)
                S.fallback_count = int(getattr(S, "fallback_count", 0)) + 1
                log(f"auto-fallback: {web_prov} menolak memakai tool -> pindah ke gemini ({fb_model})")
                _push_stream_reasoning(_REQ_STREAM_SINK.get(), f"{web_prov} menolak memakai tool, beralih otomatis ke Gemini…\n", "fallback")
                try:
                    fb_out = await generate_resilient(fb_model, messages, tools, allow_local=allow_local, force_local=force_local,
                                                      allow_tools=allow_tools, allow_cross_fallback=False)
                    if fb_out and (fb_out[1] or not _is_any_refusal(fb_out[0] or "", fb_out[1], [])):
                        return fb_out
                except Exception as fb_exc:
                    log(f"auto-fallback gemini juga gagal: {str(fb_exc)[:90]}")
            return web_out
        except BaseException as exc:
            # tool loop aborted: don't leave the account looking busy forever
            progress, running = getattr(S, f"{pfx}_progress"), getattr(S, f"{pfx}_running")
            for k, pr in list(progress.items()):
                stg = str((pr or {}).get("stage") or "")
                if stg.startswith(("Menjalankan tool", "Mengirim hasil tool", "Mengirim klarifikasi")):
                    running.pop(k, None)
                    progress.pop(k, None)
            if allow_cross_fallback and isinstance(exc, Exception) and not strict and not pinned_acct and not NONRETRY_PAT.search(str(exc) or ""):
                other_web = "claude" if web_prov == "chatgpt" else "chatgpt"
                for fb_prov in ("gemini", other_web):
                    if _provider_ready_for_fallback(fb_prov):
                        fb_model = _fallback_model_for(fb_prov, model)
                        S.fallback_count = int(getattr(S, "fallback_count", 0)) + 1
                        log(f"auto-fallback: {web_prov} gagal ({str(exc)[:90]}) -> pindah ke {fb_prov} ({fb_model})")
                        _push_stream_reasoning(_REQ_STREAM_SINK.get(), f"Beralih otomatis ke {fb_prov}…\n", "fallback")
                        try:
                            if fb_prov == "gemini":
                                return await generate_resilient(fb_model, messages, tools, allow_local=allow_local, force_local=force_local, allow_tools=allow_tools, allow_cross_fallback=False)
                            return await _generate_web(fb_prov, fb_model, messages, tools, allow_local=allow_local, allow_tools=allow_tools)
                        except Exception as fb_exc:
                            log(f"auto-fallback {fb_prov} juga gagal: {str(fb_exc)[:90]}")
            raise
    acct_sfx = ("@" + model.split("@", 1)[1]) if (strict and "@" in model) else ""
    same_model = model if strict else _strip_acct(model)
    lighter = [m + acct_sfx for m in _lighter_models(model)]
    t_start = time.time()
    errors: list[str] = []
    tried: list[str] = []
    attempt = 0
    refusals = 0
    refusal_text: tuple | None = None
    mdl, failover, label = model, False, "normal"
    # akun yang dikunci sedang bermasalah (gagal beruntun barusan) -> langsung pakai akun lain dulu
    locked = acct_from_model(model)
    if locked is None and S.settings.get("mode", "auto") != "auto":
        try:
            locked = int(str(S.settings.get("mode"))[1:])
        except ValueError:
            locked = None
    if not strict and locked is not None and acct_fail_streak(locked) >= 2:
        mdl, failover, label = same_model, True, f"u{locked} bermasalah -> akun lain"
        log(f"anti-gagal: u{locked} gagal {acct_fail_streak(locked)}x beruntun barusan -> mulai dari akun lain (u{locked} dicoba terakhir)")
    while True:
        attempt += 1
        if attempt > 1:
            if time.time() - t_start > RESILIENT_BUDGET_S or attempt > 12:
                if refusal_text is not None:
                    return refusal_text
                if allow_cross_fallback and not strict and not pinned_acct:
                    for fb_prov in ("chatgpt", "claude"):
                        if _provider_ready_for_fallback(fb_prov):
                            fb_model = _fallback_model_for(fb_prov, model)
                            S.fallback_count = int(getattr(S, "fallback_count", 0)) + 1
                            log(f"auto-fallback: gemini habis percobaan -> pindah ke {fb_prov} ({fb_model})")
                            _push_stream_reasoning(_REQ_STREAM_SINK.get(), f"Beralih otomatis ke {fb_prov}…\n", "fallback")
                            try:
                                return await _generate_web(fb_prov, fb_model, messages, tools, allow_local=allow_local, allow_tools=allow_tools)
                            except Exception as fb_exc:
                                log(f"auto-fallback {fb_prov} juga gagal: {str(fb_exc)[:90]}")
                raise RuntimeError(f"gagal setelah {attempt - 1} percobaan / {time.time() - t_start:.0f}s: " + " | ".join(errors[-3:]))
            wait = RESILIENT_BACKOFF[min(attempt - 1, len(RESILIENT_BACKOFF) - 1)]
            if wait:
                await asyncio.sleep(wait)
            _forget_conv(messages)
            log(f"anti-gagal: percobaan #{attempt} ({label}, model={mdl}) setelah: {errors[-1][:160]}")
        tok = _FAILOVER_ALL.set(failover)
        err = None
        try:
            text, calls = await generate(
                mdl,
                messages,
                tools,
                allow_local=allow_local,
                force_local=force_local,
                allow_tools=allow_tools,
                lean_mode=(attempt >= 2),
            )
            t_strip = (text or "").strip()
            if not calls and "MEDIA:" not in t_strip and len(t_strip) < 400 and GEMINI_ERR_PAT.search(t_strip):
                raise RuntimeError(f"error Gemini: {t_strip[:120]}")
            if _is_any_refusal(t_strip, calls, []):
                refusals += 1
                refusal_text = (text, calls)
                if refusals > MAX_REFUSAL_RETRIES:
                    log(f"anti-gagal: ditolak {refusals}x berturut -> kembalikan jawaban apa adanya")
                    return text, calls
                raise RuntimeError(f"jawaban penolakan Gemini: {t_strip[:100]}")
            if t_strip or calls:
                if attempt > 1:
                    log(f"anti-gagal: BERHASIL di percobaan #{attempt} ({label}) setelah {time.time() - t_start:.0f}s")
                return text, calls
            err = "balasan kosong"
        except Exception as e:  # noqa: BLE001
            err = str(e) or type(e).__name__
            if NONRETRY_PAT.search(err):
                raise
        finally:
            _FAILOVER_ALL.reset(tok)
        errors.append(f"#{attempt} {label}: {err}")
        tried.append(mdl)
        # pilih langkah berikutnya sesuai jenis error
        failover = not strict
        if TIMEOUT_ERR_PAT.search(err) or "penolakan" in err.lower() or "menolak" in err.lower():
            # Gemini lambat atau menolak -> coba model lebih ringan / ganti akun di chat baru
            if "penolakan" in err.lower() or "menolak" in err.lower():
                if tried.count(same_model) < 1:
                    nxt, label = same_model, "chat baru + semua akun"
                else:
                    nxt = next((m for m in lighter if tried.count(m) < 2), None) or min([*lighter, same_model], key=tried.count)
                    label = f"ganti model {nxt.split('@')[0].rsplit('-', 1)[-1]}"
            else:
                nxt = next((m for m in lighter if tried.count(m) < 2), None) or min([*lighter, same_model], key=tried.count)
                label = f"model ringan {nxt.split('@')[0].rsplit('-', 1)[-1]}" if nxt != same_model else "chat baru"
        else:
            # error dari Gemini / akun -> chat baru di akun lain dgn model sama, lalu model ringan
            if tried.count(same_model) < 2:
                nxt, label = same_model, "chat baru" + ("" if strict else " + semua akun")
            else:
                nxt = next((m for m in lighter if tried.count(m) < 2), None) or min([same_model, *lighter], key=tried.count)
                label = f"model ringan {nxt.split('@')[0].rsplit('-', 1)[-1]}"
        mdl = nxt


# ============================================================== OpenAI API
@app.get("/health")
async def health():
    now = time.time()
    eng = active_engine()
    return {
        "ok": True,
        "extension_online": ext_online(),
        "memory_mb": eng.memory_mb() if eng is not None else 0,
        "engine_health": eng.health_snapshot() if eng is not None and hasattr(eng, "health_snapshot") else {},
        "fallback_count": int(getattr(S, "fallback_count", 0)),
        "total_requests": int(getattr(S, "total_requests", 0)),
        "ready_providers": [p for p in ("gemini", "chatgpt", "claude") if _provider_ready_for_fallback(p)],
        "crash_summary": crashguard.get_crash_summary(),
        "skills": skills_bridge.get_status(),
        "providers": {
            "gemini": {
                "accounts": len(S.accounts),
                "ready": sum(1 for i in S.accounts if S.cooldown.get(i, 0) <= now),
                "running": len(S.running),
            },
            "chatgpt": {
                "accounts": len(S.gpt_accounts),
                "ready": sum(1 for i in S.gpt_accounts if S.gpt_cooldown.get(i, 0) <= now),
                "running": len(S.gpt_running),
            },
            "claude": {
                "accounts": len(S.claude_accounts),
                "ready": sum(1 for i in S.claude_accounts if S.claude_cooldown.get(i, 0) <= now),
                "running": len(S.claude_running),
            },
        },
    }


@app.get("/update/status")
async def update_status_fast():
    return {"ok": True, "update": updater.get_status()}


@app.get("/ram/stats")
async def ram_stats_get(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    eng = active_engine()
    bd = await asyncio.to_thread(_wv_ram_breakdown, eng, True)
    return {
        "ok": True,
        "ram_profile": str(S.settings.get("ram_profile", "eco")),
        "low_ram": bool(S.settings.get("low_ram", True)),
        "ram_limit_mb": int(S.settings.get("ram_limit_mb", 600) or 0),
        "park_after_s": int(S.settings.get("park_after_s", 0) or 0),
        "breakdown": bd,
        "stats": S.ram_stats,
    }


@app.post("/ram/trim")
async def ram_trim_now(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    try:
        body = await req.json()
    except Exception:
        body = {}
    deep = bool(body.get("deep", False))
    eng = active_engine()
    before = (await asyncio.to_thread(_wv_ram_breakdown, eng, True)).get("total_mb", 0.0)
    cache_freed = 0.0
    if eng is not None:
        await asyncio.to_thread(eng._trim_idle_workers, None, True)
        import wvengine as _wve
        cache_freed = await asyncio.to_thread(_wve.prune_webview_caches, HERE, deep)
        await asyncio.to_thread(_wve.trim_process_ws, True)
    else:
        import gc as _gc
        _gc.collect()
    after = (await asyncio.to_thread(_wv_ram_breakdown, eng, True)).get("total_mb", 0.0)
    freed = _record_ram_trim(before, after)
    log(f"ram: pembersihan manual (deep={deep}): {before:.1f} -> {after:.1f} MB (-{freed:.1f} MB, cache -{cache_freed:.1f} MB)")
    return {"ok": True, "before_mb": before, "after_mb": after, "freed_mb": freed, "cache_freed_mb": cache_freed, "stats": S.ram_stats}


@app.get("/diagnostics")
async def diagnostics(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    now = time.time()
    log_path = HERE / "bridge.log"
    eng = active_engine()
    return {
        "ok": True,
        "engine": "webview2" if eng is not None else "brave",
        "extension_online": ext_online(),
        "convs_cached": len(S.convs),
        "bridge_log_bytes": log_path.stat().st_size if log_path.exists() else 0,
        "ram": {
            "profile": str(S.settings.get("ram_profile", "eco")),
            "low_ram": bool(S.settings.get("low_ram", True)),
            "breakdown": _wv_ram_breakdown(eng),
            "stats": S.ram_stats,
        },
        "hermes": hermes_sync.hermes_health(),
        "brave": autobrave.brave_health(),
        "crash_summary": crashguard.get_crash_summary(),
        "providers": {
            "gemini": {"slots": slots(), "running": list(S.running.keys()), "cooldown": {k: round(v - now, 1) for k, v in S.cooldown.items() if v > now}},
            "chatgpt": {"slots": web_slots("gpt"), "running": list(S.gpt_running.keys()), "cooldown": {k: round(v - now, 1) for k, v in S.gpt_cooldown.items() if v > now}},
            "claude": {"slots": web_slots("claude"), "running": list(S.claude_running.keys()), "cooldown": {k: round(v - now, 1) for k, v in S.claude_cooldown.items() if v > now}},
        },
    }


@app.get("/skills")
async def list_skills(q: str = "", source: str = "", limit: int = 30):
    lim = max(1, min(200, int(limit)))
    return {
        "ok": True,
        "status": skills_bridge.get_status(),
        "items": skills_bridge.search(q, limit=lim, source=source or None),
    }


@app.get("/connectivity/qr.svg")
async def connectivity_qr(req: Request):
    if not _is_ui_or_ext(req):
        return JSONResponse(status_code=403, content={})
    lan_ip = await asyncio.to_thread(connectivity.primary_lan_ip)
    base_url = f"http://{lan_ip}:{PORT}/v1" if lan_ip else f"http://127.0.0.1:{PORT}/v1"
    payload = json.dumps({
        "base_url": base_url,
        "api_key": str(S.settings.get("lan_token") or ""),
        "model": DEFAULT_ALIAS,
    }, ensure_ascii=False)
    svg = await asyncio.to_thread(connectivity.qr_svg, payload)
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


def _model_caps(mid: str) -> tuple[int, int]:
    low = (mid or "").lower()
    if low.startswith("gpt-4o"):
        return (128000, 16384)
    if low.startswith(("gpt-", "chatgpt-")):
        return (400000, 128000)
    if low.startswith("claude-"):
        return (200000, 64000)
    return (1048576, 65536)


def _model_list(ids):
    now = int(time.time())
    efforts = ["minimal", "low", "medium", "high"]
    data = []
    for i in ids:
        ctx_w, max_o = _model_caps(i)
        data.append({
            "id": i,
            "object": "model",
            "created": now,
            "owned_by": WEB_PROVIDERS[web_provider_for_model(i)]["owned_by"] if web_provider_for_model(i) else "gemini",
            "context_window": ctx_w,
            "contextWindow": ctx_w,
            "max_output_tokens": max_o,
            "maxOutput": max_o,
            "reasoningEfforts": efforts,
            "reasoning_efforts": efforts,
            "supported_effort_levels": efforts,
            "capabilities": {"vision": True, "images": True},
        })
    return {"object": "list", "data": data}


@app.get("/v1/models")
async def models(full: int = 0):
    # default: rotating models only; per-account models live under /a/<akun>/v1 (one Hermes provider per akun)
    base = (catalog_ids() if full else base_model_ids()) + web_base_model_ids()
    ready = {p for p in ("gemini", "chatgpt", "claude") if _provider_ready_for_fallback(p)}
    if ready and len(ready) < 3:
        base.sort(key=lambda mid: 0 if (web_provider_for_model(mid) or "gemini") in ready else 1)
    return _model_list(base)


@app.get("/a/{acct}/v1/models")
async def models_acct(acct: str):
    return _model_list(base_model_ids() + web_base_model_ids())


@app.post("/a/{acct}/v1/chat/completions")
async def chat_acct(acct: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": {"message": "Request body must be a JSON object", "type": "invalid_request_error"}})
    base = (body.get("model") or DEFAULT_ALIAS).split("@", 1)[0]
    return await _chat(body, f"{base}@{acct}", req)


@app.post("/v1/chat/completions")
async def chat(req: Request):
    try:
        body = await req.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": {"message": "Request body must be a JSON object", "type": "invalid_request_error"}})
    return await _chat(body, body.get("model") or DEFAULT_ALIAS, req)


_META_HELPER_PAT = re.compile(
    r"Historical Task Snapshot|summarize the conversation|context compaction|conversation transcript|"
    r'return ONLY a JSON object with a "title"|generate a concise title|extract memories|memory curator',
    re.I,
)
_META_TITLE_PAT = re.compile(
    r'return ONLY a JSON object with a "title"|generate a (?:concise|short) (?:session )?title|\btitle\b.*(?:conversation|session|chat)',
    re.I,
)


def _instant_session_title(msgs: list[dict], want_json: bool = False) -> str:
    """Build a crisp 2-6 word title locally in <1ms so Hermes background title jobs never spin up a Gemini tab after completion."""
    raw = "\n".join(_content_to_text(m.get("content")) for m in msgs if isinstance(m, dict))
    # Hermes title prompt embeds transcript lines like "USER: ..." or "[USER] ..."; grab first meaningful user request
    cand = ""
    for pat in (
        r"(?:^|\n)(?:USER|User|\[USER\]|user)\s*[:\]]\s*(.+)",
        r"(?:^|\n)Message\s*:\s*(.+)",
    ):
        for m in re.finditer(pat, raw):
            line = re.sub(r"\s+", " ", m.group(1)).strip()
            low = line.lower()
            if not line or low in ("halo", "hai", "hi", "hello", "tes", "test", "ok", "oke", "lanjut"):
                continue
            cand = line
            break
        if cand:
            break
    if not cand:
        # Fallback to last non-system message snippet without prompt wrapper
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = _content_to_text(m.get("content"))
                for ln in txt.splitlines():
                    ln = ln.strip()
                    if ln and not _META_TITLE_PAT.search(ln) and not ln.lower().startswith(("generate ", "return only", "you are ")):
                        cand = ln
                        break
                if cand:
                    break
    cand = re.sub(r"https?://\S+", "", cand)
    cand = re.sub(r"[`*_~<>\"{}[\]]+", " ", cand)
    cand = re.sub(r"\s+", " ", cand).strip(" .,:;-!?/")
    words = [w for w in cand.split(" ") if w][:6]
    title = " ".join(words) or "Percakapan Baru"
    if len(title) > 48:
        title = title[:47].rstrip() + "…"
    return json.dumps({"title": title}, ensure_ascii=False) if want_json else title


_EFFORT_ALIASES = {
    "low": "low", "minimal": "low",
    "medium": "medium", "med": "medium", "moderate": "medium",
    "high": "high", "xhigh": "high", "max": "high",
}


def _request_reasoning_effort(body: dict) -> str | None:
    """Extract standard OpenAI/OpenCode/Hermes reasoning effort from chat request body."""
    raw = body.get("reasoning_effort")
    if raw is None and isinstance(body.get("reasoning"), dict):
        r = body["reasoning"]
        raw = r.get("effort") or r.get("level")
    elif raw is None and isinstance(body.get("reasoning"), str):
        raw = body["reasoning"]
    if raw is None and isinstance(body.get("thinking"), dict):
        t = body["thinking"]
        raw = t.get("effort") or ("high" if str(t.get("type") or "").lower() == "enabled" else None)
    if not raw:
        return None
    return _EFFORT_ALIASES.get(str(raw).strip().lower())


def _apply_stop_sequences(text: str, stop_cfg) -> str:
    if not text or not stop_cfg:
        return text
    stops = [stop_cfg] if isinstance(stop_cfg, str) else (list(stop_cfg) if isinstance(stop_cfg, (list, tuple)) else [])
    cut_at = None
    for s in stops:
        if isinstance(s, str) and s:
            idx = text.find(s)
            if idx >= 0 and (cut_at is None or idx < cut_at):
                cut_at = idx
    return text[:cut_at] if cut_at is not None else text


async def _chat(body: dict, model: str, req: Request | None = None):
    S.total_requests = int(getattr(S, "total_requests", 0)) + 1
    model = str(model or "").strip() or DEFAULT_ALIAS
    stream = bool(body.get("stream"))
    raw_msgs = body.get("messages") or []
    msgs = [m for m in raw_msgs if isinstance(m, dict) and (m.get("content") is not None or m.get("tool_calls"))]
    if req is not None:
        host_hdr = (req.headers.get("host") or "").strip()
        if host_hdr:
            _REQ_BASE_URL.set(f"{req.url.scheme or 'http'}://{host_hdr}")
    explicit_empty_tools = "tools" in body and isinstance(body.get("tools"), list) and len(body["tools"]) == 0
    has_json_fmt = bool(body.get("response_format"))
    sys_and_first = "\n".join(_content_to_text(m.get("content"))[:1500] for m in msgs[:2] + msgs[-1:])
    is_meta_task = bool(_META_HELPER_PAT.search(sys_and_first))
    is_title_task = is_meta_task and bool(_META_TITLE_PAT.search(sys_and_first)) and explicit_empty_tools
    allow_tools = body.get("tool_choice") != "none" and not explicit_empty_tools and not has_json_fmt and not is_meta_task
    allow_local = allow_tools
    tools = (body.get("tools") or None) if allow_tools else None
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    # Background title-generator calls run <1ms locally instead of spinning up an idle Gemini tab after user sees the answer
    if is_title_task and not stream:
        want_json = has_json_fmt or ('"title"' in sys_and_first and "json" in sys_and_first.lower())
        ttl = _instant_session_title(msgs, want_json=want_json)
        return {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ttl}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": max(1, len(ttl) // 4), "total_tokens": max(1, len(ttl) // 4)},
        }

    # For other non-title background meta helpers (compaction/summary), force fast 'auto' mode instead of slow Hydrogen/Neon
    eff_model = model
    if is_meta_task:
        base_m, sep_m, acct_m = model.partition("@")
        eff_model = f"gemini-web-auto{sep_m}{acct_m}" if acct_m else "gemini-web-auto"
    else:
        req_effort = _request_reasoning_effort(body)
        if req_effort:
            base_m, sep_m, acct_m = model.partition("@")
            wp = web_provider_for_model(base_m)
            if wp and base_m in ("gpt-auto", "gpt-web-auto", "claude-auto", "claude-web-auto"):
                mapped = {"chatgpt": {"low": "gpt-4o", "high": "gpt-5-thinking"}, "claude": {"low": "claude-haiku", "high": "claude-opus"}}.get(wp, {}).get(req_effort)
                if mapped:
                    eff_model = f"{mapped}{sep_m}{acct_m}" if acct_m else mapped
            else:
                gm_cur = gemini_mode(base_m)
                if gm_cur and not gm_cur.get("effort") and gm_cur.get("model") in ("auto", "hydrogen", "neon"):
                    eff_model = f"{base_m}-{req_effort}{sep_m}{acct_m}" if acct_m else f"{base_m}-{req_effort}"

    if not stream:
        task = asyncio.create_task(generate_resilient(eff_model, msgs, tools, allow_local=allow_local, allow_tools=allow_tools))

        async def _watch_disconnect():
            while req is not None and not task.done():
                await asyncio.sleep(0.5)
                if await req.is_disconnected():
                    return True
            return False

        disc_task = asyncio.create_task(_watch_disconnect()) if req is not None else None
        try:
            if disc_task is not None:
                done, _ = await asyncio.wait({task, disc_task}, return_when=asyncio.FIRST_COMPLETED)
                if disc_task in done and not task.done():
                    task.cancel()
                    log("klien memutus koneksi (dibatalkan)")
                    return JSONResponse(status_code=499, content={"error": {"message": "client disconnected"}})
            text, calls = await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            return JSONResponse(status_code=499, content={"error": {"message": "cancelled"}})
        except Exception as e:
            log("ERROR", type(e).__name__, e)
            return JSONResponse(status_code=503, content={"error": {"message": f"gemini-web: {e}", "type": "upstream_error", "code": "upstream_error", "param": None}})
        finally:
            if disc_task is not None and not disc_task.done():
                disc_task.cancel()
        if calls and tools:
            calls = _normalize_client_call_args(calls, tools)
        text = _clean_visible_text(text, calls)
        if not calls and body.get("stop"):
            text = _apply_stop_sequences(text, body.get("stop"))
        finish = "tool_calls" if calls else "stop"
        tok_chars = len(text or "") + (len(json.dumps(calls, ensure_ascii=False)) if calls else 0)
        usage = {"prompt_tokens": 0, "completion_tokens": max(1, tok_chars // 4), "total_tokens": max(1, tok_chars // 4)}
        msg = {"role": "assistant", "content": text if (text or not calls) else None}
        if calls:
            msg["tool_calls"] = calls
        return {"id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage}

    def chunk(delta, fr=None):
        return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                      "choices": [{"index": 0, "delta": delta, "finish_reason": fr}]}, ensure_ascii=False) + "\n\n"

    def _iter_stream_pieces(s: str, target_len: int = 24):
        """Split text into smooth word-boundary chunks so streamed replies appear progressively."""
        pos = 0
        n = len(s)
        while pos < n:
            end = min(n, pos + target_len)
            if end < n:
                sp = s.rfind(" ", pos + 8, end + 1)
                nl = s.rfind("\n", pos + 1, end + 1)
                cut = max(sp, nl)
                if cut > pos:
                    end = cut + 1
            yield s[pos:end]
            pos = end

    async def gen():
        if is_title_task:
            want_json = has_json_fmt or ('"title"' in sys_and_first and "json" in sys_and_first.lower())
            ttl = _instant_session_title(msgs, want_json=want_json)
            usage = {"prompt_tokens": 0, "completion_tokens": max(1, len(ttl) // 4), "total_tokens": max(1, len(ttl) // 4)}
            yield chunk({"role": "assistant", "content": ttl})
            yield chunk({}, "stop")
            yield "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [], "usage": usage}) + "\n\n"
            yield "data: [DONE]\n\n"
            return

        # Emit first SSE chunk immediately, stream live reasoning/process steps as Gemini works,
        # and then pace the verified final text progressively chunk-by-chunk.
        yield chunk({"role": "assistant", "content": ""})
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        sink = (loop, q, {"last_stage": "", "in_status": False, "had_thought": False})
        tok = _REQ_STREAM_SINK.set(sink)
        task = asyncio.create_task(generate_resilient(eff_model, msgs, tools, allow_local=allow_local, allow_tools=allow_tools))
        stream_t0 = time.monotonic()
        last_ka = stream_t0
        last_ui_ka = stream_t0
        try:
            while not task.done():
                try:
                    kind_q, val_q = await asyncio.wait_for(q.get(), timeout=0.12)
                    if kind_q == "reasoning" and val_q:
                        last_ka = time.monotonic()
                        last_ui_ka = last_ka
                        yield chunk({"reasoning_content": val_q})
                        while not q.empty():
                            k2, v2 = q.get_nowait()
                            if k2 == "reasoning" and v2:
                                yield chunk({"reasoning_content": v2})
                except asyncio.TimeoutError:
                    pass
                if req is not None and await req.is_disconnected() and not task.done():
                    task.cancel()
                    log("klien stream memutus koneksi (dibatalkan)")
                    return
                now_m = time.monotonic()
                if not task.done() and (now_m - last_ka) >= 8.0:
                    last_ka = now_m
                    yield ": keepalive\n\n"
                    yield chunk({})
            text, calls = await task
            while not q.empty():
                k2, v2 = q.get_nowait()
                if k2 == "reasoning" and v2:
                    yield chunk({"reasoning_content": v2})
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            if not task.done():
                task.cancel()
            return
        except Exception as e:
            log("ERROR", type(e).__name__, e)
            yield "data: " + json.dumps({"error": {"message": f"gemini-web: {e}", "type": "upstream_error"}}, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
            return
        finally:
            if not task.done():
                task.cancel()
            _REQ_STREAM_SINK.reset(tok)

        if calls and tools:
            calls = _normalize_client_call_args(calls, tools)
        text = _clean_visible_text(text, calls)
        if not calls and body.get("stop"):
            text = _apply_stop_sequences(text, body.get("stop"))
        finish = "tool_calls" if calls else "stop"
        tok_chars = len(text or "") + (len(json.dumps(calls, ensure_ascii=False)) if calls else 0)
        usage = {"prompt_tokens": 0, "completion_tokens": max(1, tok_chars // 4), "total_tokens": max(1, tok_chars // 4)}
        pieces = list(_iter_stream_pieces(text, target_len=28)) if text else []
        pace = min(0.012, 0.55 / len(pieces)) if len(pieces) > 1 else 0.0
        for pc in pieces:
            if req is not None and await req.is_disconnected():
                return
            yield chunk({"content": pc})
            if pace > 0:
                await asyncio.sleep(pace)
        for idx, c in enumerate(calls):
            yield chunk({"tool_calls": [{"index": idx, **c}]})
        yield chunk({}, finish)
        yield "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                     "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    import uvicorn
    atexit.register(lambda: autobrave.stop_bot_brave(log=log))
    host = "0.0.0.0" if S.settings.get("lan_access", False) else "127.0.0.1"
    uvicorn.run(app, host=host, port=PORT, log_level="warning")

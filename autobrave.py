"""Manage the dedicated hidden/visible Brave profile for Gemini Web Bridge."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover
    psutil = None

HERE = Path(__file__).resolve().parent
BOT_PROFILE_DIR = HERE / "brave-profile"
EXT_DIR = HERE / "extension"
STATE_FILE = HERE / "brave-bot.json"
BOT_HELLO_URL = "http://127.0.0.1:38480/bot-hello"

BRAVE_CANDIDATES = [
    r"C:/Program Files/BraveSoftware/Brave-Browser/Application/brave.exe",
    os.path.expandvars(r"%LOCALAPPDATA%/BraveSoftware/Brave-Browser/Application/brave.exe"),
]
NO_WINDOW = 0x08000000
BG_FLAGS = 0x00000200 | NO_WINDOW  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (never combine DETACHED_PROCESS + CREATE_NO_WINDOW)


def brave_exe() -> str | None:
    return next((p for p in BRAVE_CANDIDATES if Path(p).exists()), None)


def _pid_is_brave(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return False
        buf = ctypes.create_unicode_buffer(512)
        sz = ctypes.c_ulong(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return Path(buf.value).name.lower() == "brave.exe"
        return True
    finally:
        k32.CloseHandle(h)


def _is_bot_cmdline(cmdline: str) -> bool:
    low = cmdline.lower().replace("/", "\\")
    target = str(BOT_PROFILE_DIR).lower().replace("/", "\\")
    return target in low or "brave-profile" in low


def _scan_bot_processes() -> list[tuple[int, str]]:
    """Return [(pid, cmdline)] only for Brave processes using our dedicated brave-profile."""
    if psutil is not None:
        rows: list[tuple[int, str]] = []
        try:
            for proc in psutil.process_iter(["pid", "name", "cmdline"]):
                info = proc.info
                if (info.get("name") or "").lower() != "brave.exe":
                    continue
                cmd = " ".join(info.get("cmdline") or [])
                if _is_bot_cmdline(cmd):
                    rows.append((int(info["pid"]), cmd))
            return rows
        except Exception:
            pass

    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='brave.exe'\" | "
        "Where-Object { $_.CommandLine -like '*brave-profile*' } | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=8,
        ).stdout
    except Exception:
        out = ""
    rows = []
    for line in out.splitlines():
        if "|" not in line:
            continue
        pid_s, cmd = line.split("|", 1)
        try:
            rows.append((int(pid_s.strip()), cmd))
        except ValueError:
            pass
    return rows


def clear_session_tabs() -> None:
    """Clear stored Brave tab/session restore state while preserving Google logins/cookies."""
    default_dir = BOT_PROFILE_DIR / "Default"
    if not default_dir.exists():
        return
    sessions_dir = default_dir / "Sessions"
    if sessions_dir.exists():
        shutil.rmtree(sessions_dir, ignore_errors=True)
    for name in ("Current Session", "Current Tabs", "Last Session", "Last Tabs"):
        p = default_dir / name
        try:
            if p.exists():
                p.unlink(missing_ok=True)
        except Exception:
            pass
    prefs_file = default_dir / "Preferences"
    if prefs_file.exists():
        try:
            prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
            if isinstance(prefs, dict):
                prof = prefs.setdefault("profile", {})
                if isinstance(prof, dict):
                    prof["exit_type"] = "Normal"
                    prof["exited_cleanly"] = True
                sess = prefs.setdefault("session", {})
                if isinstance(sess, dict):
                    sess["restore_on_startup"] = 5
                if "pinned_tabs" in prefs:
                    prefs["pinned_tabs"] = []
                tmp = default_dir / "Preferences.tmp"
                tmp.write_text(json.dumps(prefs, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                tmp.replace(prefs_file)
        except Exception:
            pass


def bot_brave_pids() -> list[int]:
    try:
        meta = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        pid = int(meta.get("pid", 0))
        if _pid_is_brave(pid):
            return [pid]
    except Exception:
        pass
    return [pid for pid, _ in _scan_bot_processes()]


def brave_pids() -> list[int]:
    """Compatibility alias: only return PIDs of our dedicated bot Brave profile."""
    return bot_brave_pids()


def browser_mode() -> str:
    """Return 'hidden', 'visible', or 'stopped' for the dedicated bot Brave profile."""
    try:
        meta = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        pid = int(meta.get("pid", 0))
        if _pid_is_brave(pid):
            return "hidden" if meta.get("hidden", True) else "visible"
    except Exception:
        pass
    rows = _scan_bot_processes()
    if not rows:
        return "stopped"
    return "hidden" if any("--headless" in cmd.lower() for _, cmd in rows) else "visible"


def brave_health() -> dict:
    exe = brave_exe()
    pids = bot_brave_pids()
    return {"installed": bool(exe), "exe": exe, "mode": browser_mode(), "pids": pids}


def stop_bot_brave(log=print) -> bool:
    killed = 0
    root_pid = 0
    try:
        meta = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        pid = int(meta.get("pid", 0))
        if _pid_is_brave(pid):
            root_pid = pid
    except Exception:
        pass

    if root_pid:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(root_pid)], capture_output=True, creationflags=NO_WINDOW, timeout=3)
        except (subprocess.TimeoutExpired, OSError):
            pass
        killed += 1
        for _ in range(10):
            if not _pid_is_brave(root_pid):
                break
            time.sleep(0.05)

    # Always sweep any stray/child/orphaned brave-profile processes (e.g. crashpad, GPU, detached tabs)
    rows = _scan_bot_processes()
    stray_pids = [pid for pid, _ in rows]
    if stray_pids:
        cmd = ["taskkill", "/F"]
        for pid in stray_pids:
            cmd.extend(["/PID", str(pid)])
        try:
            subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW, timeout=3)
        except (subprocess.TimeoutExpired, OSError):
            pass
        killed += len(stray_pids)
        for _ in range(12):
            if not any(_pid_is_brave(pid) for pid in stray_pids):
                break
            time.sleep(0.05)

    STATE_FILE.unlink(missing_ok=True)
    clear_session_tabs()
    if killed:
        log(f"autobrave: semua proses & tab Brave khusus dihentikan ({killed})")
        return True
    return False


def launch(urls: list[str] | None = None, hidden: bool = True, low_ram: bool = True, log=print) -> bool:
    exe = brave_exe()
    if not exe:
        log("autobrave: brave.exe tidak ditemukan")
        return False
    BOT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    clear_session_tabs()
    urls = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()] or ["https://gemini.google.com/u/0/app"]
    args = [
        exe,
        f"--user-data-dir={BOT_PROFILE_DIR}",
        f"--load-extension={EXT_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
    ]
    if low_ram:
        args.extend([
            "--process-per-site",
            "--mute-audio",
            "--disable-features=BraveNews,BraveRewards,BraveWallet,BraveVPN,Translate",
            "--disable-background-networking",
            "--disable-sync",
            "--metrics-recording-only",
            "--no-pings",
            "--disable-default-apps",
            "--disk-cache-size=10485760",
            "--js-flags=--max-old-space-size=384",
        ])
    if hidden:
        args.append("--headless=new")
        args.append(BOT_HELLO_URL)  # 1 CLI URL only in headless; background.js marks bot profile and opens slot tabs
    else:
        args.append("--new-window")
        args.append(BOT_HELLO_URL)
        args.extend(urls)
    proc = subprocess.Popen(
        args,
        creationflags=NO_WINDOW if hidden else 0,
        cwd=str(HERE),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        STATE_FILE.write_text(json.dumps({"pid": proc.pid, "hidden": bool(hidden), "ts": time.time()}), encoding="utf-8")
    except OSError as e:
        log(f"autobrave: gagal menulis state file: {e}")
    log(f"autobrave: Brave khusus dijalankan ({'tersembunyi' if hidden else 'terlihat'}, low_ram={low_ram}, pid={proc.pid})")
    return True


def restart(urls: list[str] | None = None, hidden: bool = True, low_ram: bool = True, log=print) -> bool:
    stop_bot_brave(log=log)
    time.sleep(0.4)
    return launch(urls=urls, hidden=hidden, low_ram=low_ram, log=log)


def launch_detached(profile: str = "Default", urls: list[str] | None = None, hidden: bool = True, low_ram: bool = True, log=print) -> bool:
    """Launch the dedicated bot Brave profile detached from the server process."""
    return launch(urls=urls, hidden=hidden, low_ram=low_ram, log=log)

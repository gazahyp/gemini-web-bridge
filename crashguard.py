"""Crash guard: deteksi & pemulihan kalau Gemini Web Bridge keluar mendadak.

- runstate.json  : status sesi berjalan + heartbeat tiap 15 dtk (ditulis atomik).
- crash_history.json : penghitung + riwayat penutupan mendadak.

Saat start: kalau sesi sebelumnya masih "running" (tidak sempat menandai keluar normal)
-> dihitung sebagai keluar mendadak. Alasan ditebak dari waktu boot Windows:
   boot > heartbeat terakhir  => laptop mati / restart paksa / baterai habis ("power")
   selain itu                  => app crash / dipaksa tutup ("crash")
Shutdown/restart Windows yang NORMAL ditangkap lewat WM_QUERYENDSESSION -> tidak dihitung.

Pemulihan: file JSON penting dicek; kalau rusak (terpotong saat listrik putus) dipulihkan
dari salinan .bak terakhir yang valid. Semua penulisan memakai atomic_write_json().
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNSTATE = HERE / "runstate.json"
HISTORY = HERE / "crash_history.json"
GUARDED = ["settings.json", "convs.json", "accounts_cache.json", "bridge_memory.json", "todos.json", "acct_health.json"]
HEARTBEAT_SEC = 15

_lock = threading.Lock()
_started = False
_state: dict = {}
_status: dict = {"recovered_this_start": None, "repaired_files": []}
_log = print

REASON_TXT = {
    "power": "Laptop mati / restart paksa / baterai habis",
    "crash": "Aplikasi crash / dipaksa tutup",
    "update": "Restart karena kode diperbarui",
    "doctor": "Restart oleh otak (perbaikan otomatis)",
}
CODE_GLOBS = ["*.py", "extension/*.js", "extension/*.html", "extension/*.css", "*.exe"]


def _code_changed_since(ts: float) -> bool:
    """True kalau ada file kode yang diubah setelah ts (restart developer/updater, bukan crash)."""
    if not ts:
        return False
    for g in CODE_GLOBS:
        try:
            files = list(HERE.glob(g))
        except OSError:
            continue
        for f in files:
            try:
                if f.stat().st_mtime > ts + 1:
                    return True
            except OSError:
                pass
    return False


# ------------------------------------------------------------------ atomic json
def atomic_write_json(path: Path, obj, indent: int | None = 1, keep_bak: bool = True) -> None:
    """Tulis JSON aman listrik-putus: tmp -> fsync -> replace; simpan .bak versi valid sebelumnya."""
    path = Path(path)
    data = json.dumps(obj, indent=indent, ensure_ascii=False)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if keep_bak and path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8"))  # hanya backup kalau versi lama valid
            shutil.copyfile(path, path.with_name(path.name + ".bak"))
        except Exception:
            pass
    for attempt in range(3):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.02 * (attempt + 1))


def safe_read_json(path: Path, default=None):
    """Baca JSON dengan fallback otomatis ke .bak bila file utama rusak."""
    path = Path(path)
    for cand in (path, path.with_name(path.name + ".bak")):
        try:
            if cand.exists():
                val = json.loads(cand.read_text(encoding="utf-8"))
                if val is not None:
                    return val
        except Exception:
            continue
    return default


def _valid_json(p: Path) -> bool:
    try:
        val = json.loads(p.read_text(encoding="utf-8"))
        return val is not None
    except Exception:
        return False


def repair_json_files(names=GUARDED) -> list[dict]:
    """Cek file JSON penting; pulihkan dari .bak / .tmp kalau rusak. Return daftar perbaikan."""
    fixed = []
    now = time.time()
    for stale_tmp in HERE.glob("*.tmp"):
        try:
            if now - stale_tmp.stat().st_mtime > 60.0 and stale_tmp.stem not in names:
                stale_tmp.unlink(missing_ok=True)
        except Exception:
            pass
    for stale_rusak in HERE.glob("*.rusak-*"):
        try:
            if stale_rusak.is_file() and now - stale_rusak.stat().st_mtime > 7 * 86400:
                stale_rusak.unlink(missing_ok=True)
        except Exception:
            pass
    for n in names:
        p = HERE / n
        tmp = p.with_name(p.name + ".tmp")
        bak = p.with_name(p.name + ".bak")
        if p.exists() and _valid_json(p):
            if tmp.exists():
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
            continue
        if not p.exists() and not tmp.exists() and not bak.exists():
            continue
        src = None
        for cand in (tmp, bak):
            if cand.exists() and _valid_json(cand):
                src = cand
                break
        if p.exists():
            try:
                shutil.copyfile(p, p.with_name(p.name + f".rusak-{time.strftime('%Y%m%d-%H%M%S')}"))
            except Exception:
                pass
        if src is not None:
            shutil.copyfile(src, p)
            fixed.append({"file": n, "from": src.name})
            _log(f"crashguard: {n} rusak/hilang -> dipulihkan dari {src.name}")
        elif p.exists():
            # tidak ada cadangan valid: singkirkan file rusak, app pakai default
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
            fixed.append({"file": n, "from": "default"})
            _log(f"crashguard: {n} rusak tanpa cadangan -> pakai default")
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    return fixed


# ------------------------------------------------------------------ history
def _load_history() -> dict:
    h = {"total": 0, "power": 0, "crash": 0, "unseen": False, "events": []}
    for p in (HISTORY, HISTORY.with_name(HISTORY.name + ".bak")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                h.update(d)
                if not isinstance(h.get("events"), list):
                    h["events"] = []
                break
        except Exception:
            continue
    return h


def _save_history(h: dict) -> None:
    ev = h.get("events")
    h["events"] = ev[-50:] if isinstance(ev, list) else []
    atomic_write_json(HISTORY, h)


def _boot_time() -> float:
    try:
        import psutil
        return float(psutil.boot_time())
    except Exception:
        try:
            import ctypes
            ms = ctypes.windll.kernel32.GetTickCount64()
            return time.time() - ms / 1000.0
        except Exception:
            return 0.0


def _pid_alive(pid: int) -> bool:
    if not pid or pid == os.getpid():
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        return False


def _write_state(**kw) -> None:
    with _lock:
        _state.update(kw)
        try:
            atomic_write_json(RUNSTATE, _state, keep_bak=False)
        except Exception as e:
            _log("crashguard: gagal tulis runstate:", repr(e))


# ------------------------------------------------------------------ public
def begin_session(log=print) -> dict | None:
    """Panggil sekali saat app start (setelah single-instance). Return event kalau sesi lalu mati mendadak."""
    global _started, _log
    _log = log
    if _started:
        return _status.get("recovered_this_start")
    _started = True

    prev = None
    try:
        prev = json.loads(RUNSTATE.read_text(encoding="utf-8"))
    except Exception:
        prev = None

    event = None
    if isinstance(prev, dict) and prev.get("state") == "running" and not _pid_alive(int(prev.get("pid") or 0)):
        last_hb = max(0.0, float(prev.get("heartbeat") or prev.get("started") or 0))
        started_ts = max(0.0, float(prev.get("started") or 0))
        boot = _boot_time()
        reason = "power" if boot and last_hb and boot > last_hb else "crash"
        if reason == "crash" and _code_changed_since(started_ts):
            reason = "update"
        if reason == "crash" and prev.get("doctor"):
            reason = "doctor"
        event = {
            "ts": time.time(),
            "reason": reason,
            "reason_text": REASON_TXT[reason],
            "last_alive": last_hb,
            "started": started_ts,
            "uptime_s": round(max(0.0, last_hb - (started_ts or last_hb))),
            "boot": boot,
        }
    fixed = repair_json_files()
    _trim_log(HERE / "crash.log")
    _trim_log(HERE / "bridge.log", max_bytes=4 * 1024 * 1024, keep_bytes=1024 * 1024)
    if event and event["reason"] in ("update", "doctor"):
        # dimatikan untuk memuat kode baru / restart sengaja oleh otak -> dicatat, tidak dihitung mati mendadak
        h = _load_history()
        h[event["reason"]] = int(h.get(event["reason"], 0)) + 1
        _save_history(h)
        _log(f"crashguard: sesi lalu: {event['reason_text']} -> tidak dihitung mati mendadak")
        event = None
    if event:
        event["repaired"] = fixed
        h = _load_history()
        h["total"] = int(h.get("total", 0)) + 1
        h[event["reason"]] = int(h.get(event["reason"], 0)) + 1
        h["unseen"] = True
        h.setdefault("events", []).append(event)
        _save_history(h)
        _log(f"crashguard: sesi lalu keluar MENDADAK ({event['reason_text']}); "
             f"terakhir hidup {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(event['last_alive']))}; "
             f"total {h['total']}x; file diperbaiki: {len(fixed)}")
    elif fixed:
        _log(f"crashguard: {len(fixed)} file JSON diperbaiki")
    _status["recovered_this_start"] = event
    _status["repaired_files"] = fixed

    now = time.time()
    _write_state(state="running", pid=os.getpid(), started=now, heartbeat=now, clean=False, exit_reason=None)
    threading.Thread(target=_heartbeat_loop, daemon=True, name="gwb-crashguard").start()
    return event


def _heartbeat_loop() -> None:
    next_tick = time.monotonic() + HEARTBEAT_SEC
    while True:
        time.sleep(max(1.0, next_tick - time.monotonic()))
        next_tick = time.monotonic() + HEARTBEAT_SEC
        if _state.get("state") != "running":
            return
        _write_state(heartbeat=time.time())


def mark_clean_exit(why: str = "keluar normal") -> None:
    """Tandai keluar normal (menu Keluar, shutdown Windows normal, setup/uninstall)."""
    if not _started:
        return
    with _lock:
        _state.update(state="stopped", clean=True, exit_reason=why, stopped=time.time())
        try:
            atomic_write_json(RUNSTATE, dict(_state), indent=1, keep_bak=False)
        except Exception:
            pass
    try:
        h = _load_history()
        h["clean_exits"] = int(h.get("clean_exits") or 0) + 1
        _save_history(h)
    except Exception:
        pass


def ack() -> None:
    h = _load_history()
    if h.get("unseen"):
        h["unseen"] = False
        _save_history(h)


def reset() -> None:
    _save_history({"total": 0, "power": 0, "crash": 0, "update": 0, "unseen": False, "events": []})


def get_status() -> dict:
    h = _load_history()
    ev = h.get("events") or []
    now = time.time()
    recent_crashes = sum(1 for e in ev[-6:] if isinstance(e, dict) and e.get("reason") == "crash" and (now - float(e.get("ts") or 0)) < 180)
    return {
        "total": int(h.get("total", 0)),
        "power": int(h.get("power", 0)),
        "crash": int(h.get("crash", 0)),
        "update_restarts": int(h.get("update", 0)),
        "doctor_restarts": int(h.get("doctor", 0)),
        "crash_loop": recent_crashes >= 3,
        "unseen": bool(h.get("unseen")),
        "last": ev[-1] if ev else None,
        "events": ev[-10:][::-1],
        "recovered_this_start": _status.get("recovered_this_start"),
        "repaired_files": _status.get("repaired_files") or [],
        "session_started": _state.get("started"),
        "restarts": _supervisor_restarts(),
    }


def get_crash_summary() -> dict:
    st = get_status()
    return {
        "crashes": st["crash"],
        "power_losses": st["power"],
        "crash_loop": st["crash_loop"],
        "repaired_files": st["repaired_files"],
        "restarts": st["restarts"],
    }


def _trim_log(path: Path, max_bytes: int = 2 * 1024 * 1024, keep_bytes: int = 768 * 1024) -> None:
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return
        data = path.read_bytes()
        tail = data[-keep_bytes:]
        nl = tail.find(b"\n")
        if nl >= 0:
            tail = tail[nl + 1:]
        path.write_bytes(tail)
    except Exception:
        pass


def _supervisor_restarts() -> int:
    """Jumlah auto-restart oleh supervisor (Start-Gemini-Web-Bridge.vbs) sejak login."""
    try:
        return int((HERE / "supervisor.count").read_text(encoding="ascii").strip() or 0)
    except Exception:
        return 0

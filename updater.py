"""Auto-update checker & safe self-updater via GitHub Releases / main branch."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

DEFAULT_REPO = os.environ.get("GWB_UPDATE_REPO", "gazahyp/gemini-web-bridge").strip() or "gazahyp/gemini-web-bridge"
DEFAULT_BRANCH = os.environ.get("GWB_UPDATE_BRANCH", "main").strip() or "main"

_LOCK = threading.RLock()
_APP_DIR: Path = Path(__file__).resolve().parent
_LOG: Callable[..., Any] = print
_NOTIFY_CB: Callable[[str, str], Any] | None = None
_SETTINGS_FN: Callable[[], dict] | None = None

_STATE: dict[str, Any] = {
    "repo": DEFAULT_REPO,
    "branch": DEFAULT_BRANCH,
    "current_version": "0.0.0",
    "current_sha": "",
    "remote_version": "",
    "remote_sha": "",
    "commit_message": "",
    "commit_date": "",
    "available": False,
    "checking": False,
    "applying": False,
    "phase": "",
    "progress": 0,
    "dl_bytes": 0,
    "dl_total": 0,
    "dl_speed": 0,
    "stage": "",
    "last_check": 0.0,
    "error": None,
    "etag": "",
    "notified_key": "",
}


def _ver_tuple(v: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(v or "")[:64])]
    return tuple(nums) if nums else (0,)


def _read_local_version(app_dir: Path) -> str:
    try:
        m = json.loads((app_dir / "extension" / "manifest.json").read_text(encoding="utf-8"))
        return str(m.get("version") or "0.0.0") if isinstance(m, dict) else "0.0.0"
    except Exception:
        return "0.0.0"


def _read_local_sha(app_dir: Path) -> str:
    vf = app_dir / ".gwb-version.json"
    if vf.is_file():
        try:
            d = json.loads(vf.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("sha"):
                return str(d["sha"])
        except Exception:
            pass
    if (app_dir / ".git").exists():
        try:
            out = subprocess.check_output(
                ["git", "-C", str(app_dir), "rev-parse", "HEAD"],
                timeout=3,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000 if os.name == "nt" else 0,
            ).decode("utf-8", errors="ignore").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", out):
                return out
        except Exception:
            pass
    return ""


def _load_saved_meta(app_dir: Path):
    sf = app_dir / "update_state.json"
    if not sf.is_file():
        return
    try:
        d = json.loads(sf.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            for k in ("etag", "last_check", "remote_sha", "remote_version", "commit_message", "commit_date", "notified_key"):
                if k in d:
                    _STATE[k] = d[k]
    except Exception:
        pass


def _save_meta():
    try:
        payload = {
            k: _STATE.get(k)
            for k in ("etag", "last_check", "remote_sha", "remote_version", "commit_message", "commit_date", "notified_key")
        }
        sf = _APP_DIR / "update_state.json"
        tmp = sf.with_name(sf.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, sf)
    except Exception:
        pass


def init(app_dir: Path, log_fn=print, settings_fn: Callable[[], dict] | None = None, notify_fn: Callable[[str, str], Any] | None = None):
    global _APP_DIR, _LOG, _SETTINGS_FN, _NOTIFY_CB
    _APP_DIR = Path(app_dir)
    _LOG = log_fn or print
    _SETTINGS_FN = settings_fn
    _NOTIFY_CB = notify_fn
    with _LOCK:
        _STATE["current_version"] = _read_local_version(_APP_DIR)
        _STATE["current_sha"] = _read_local_sha(_APP_DIR)
        _load_saved_meta(_APP_DIR)


def set_notify_callback(fn: Callable[[str, str], Any] | None):
    global _NOTIFY_CB
    _NOTIFY_CB = fn


def get_status() -> dict[str, Any]:
    with _LOCK:
        cur_v = _read_local_version(_APP_DIR)
        _STATE["current_version"] = cur_v
        return {
            "repo": _STATE["repo"],
            "branch": _STATE["branch"],
            "current_version": cur_v,
            "current_sha": (_STATE["current_sha"] or "")[:7],
            "remote_version": _STATE["remote_version"],
            "remote_sha": (_STATE["remote_sha"] or "")[:7],
            "commit_message": _STATE["commit_message"],
            "commit_date": _STATE["commit_date"],
            "available": bool(_STATE["available"]),
            "checking": bool(_STATE["checking"]),
            "applying": bool(_STATE["applying"]),
            "phase": _STATE["phase"],
            "progress": int(_STATE["progress"] or 0),
            "dl_bytes": int(_STATE["dl_bytes"] or 0),
            "dl_total": int(_STATE["dl_total"] or 0),
            "dl_speed": int(_STATE["dl_speed"] or 0),
            "stage": _STATE["stage"],
            "last_check": _STATE["last_check"],
            "error": _STATE["error"],
            "url": f"https://github.com/{_STATE['repo']}",
        }


def _http_json(url: str, etag: str = "", timeout: float = 8.0) -> tuple[int, Any, str]:
    hdrs = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "GeminiWebBridge-Updater/1.0",
        "Cache-Control": "no-cache",
        "Connection": "close",
    }
    if etag:
        hdrs["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
            return getattr(r, "status", 200), json.loads(raw), str(r.headers.get("ETag") or "")
    except urllib.error.HTTPError as he:
        if he.code == 304:
            return 304, None, etag
        raise


def _fetch_remote_meta(repo: str, branch: str, etag: str = "") -> tuple[str, str, str, str, str, bool]:
    """Fetch remote commit metadata & manifest version from GitHub. Falls back to raw.githubusercontent on 403/429 rate limits."""
    cur_ver = _read_local_version(_APP_DIR)
    cur_sha = _read_local_sha(_APP_DIR)
    remote_sha = str(_STATE.get("remote_sha") or "")
    remote_ver = str(_STATE.get("remote_version") or "")
    msg = str(_STATE.get("commit_message") or "")
    cdate = str(_STATE.get("commit_date") or "")
    new_etag = etag

    try:
        code, data, new_etag = _http_json(
            f"https://api.github.com/repos/{repo}/commits/{branch}",
            etag=etag,
            timeout=10.0,
        )
        if code == 200 and isinstance(data, dict):
            remote_sha = str(data.get("sha") or "")
            cinfo = data.get("commit") if isinstance(data.get("commit"), dict) else {}
            msg = str(cinfo.get("message") or "").splitlines()[0].strip()[:120]
            cdate = str((cinfo.get("author") or {}).get("date") or "")
    except urllib.error.HTTPError as he:
        if he.code not in (403, 429):
            raise

    try:
        _, m_json, _ = _http_json(
            f"https://raw.githubusercontent.com/{repo}/{branch}/extension/manifest.json",
            timeout=8.0,
        )
        if isinstance(m_json, dict) and m_json.get("version"):
            remote_ver = str(m_json["version"])
    except Exception:
        remote_ver = remote_ver or cur_ver

    ver_newer = bool(remote_ver) and (_ver_tuple(remote_ver) > _ver_tuple(cur_ver))
    sha_diff = bool(cur_sha and remote_sha and cur_sha.lower() != remote_sha.lower())
    return remote_ver or cur_ver, remote_sha, msg, cdate, new_etag, (ver_newer or sha_diff)


def check_update(force: bool = False) -> dict[str, Any]:
    with _LOCK:
        if _STATE["checking"] or _STATE["applying"]:
            return get_status()
        if not force and _STATE["last_check"] and (time.time() - float(_STATE["last_check"]) < 1800):
            return get_status()
        _STATE["checking"] = True
        _STATE["error"] = None
        if _STATE.get("phase") == "error":
            _STATE["phase"] = ""
            _STATE["progress"] = 0
        repo = _STATE["repo"]
        branch = _STATE["branch"]
        etag = "" if force else str(_STATE.get("etag") or "")

    try:
        cur_ver = _read_local_version(_APP_DIR)
        cur_sha = _read_local_sha(_APP_DIR)
        remote_ver, remote_sha, msg, cdate, new_etag, is_avail = _fetch_remote_meta(repo, branch, etag=etag)

        notify_title = ""
        notify_body = ""
        with _LOCK:
            _STATE["current_version"] = cur_ver
            _STATE["current_sha"] = cur_sha
            _STATE["remote_sha"] = remote_sha
            _STATE["remote_version"] = remote_ver
            _STATE["commit_message"] = msg
            _STATE["commit_date"] = cdate
            if new_etag:
                _STATE["etag"] = new_etag
            _STATE["last_check"] = time.time()
            _STATE["available"] = is_avail
            _STATE["error"] = None
            nkey = f"{_STATE['remote_version']}:{remote_sha[:7]}"
            if is_avail and nkey != _STATE.get("notified_key"):
                _STATE["notified_key"] = nkey
                notify_title = f"Update tersedia ({_STATE['remote_version'] or remote_sha[:7]})"
                notify_body = msg or "Buka Gemini Web Bridge lalu klik Update & Restart."
            _save_meta()

        if is_avail:
            _LOG(f"updater: pembaruan ditemukan -> v{_STATE['remote_version']} ({remote_sha[:7]}): {msg}")
            if notify_title and callable(_NOTIFY_CB):
                try:
                    _NOTIFY_CB(notify_title, notify_body)
                except Exception:
                    pass
        elif force:
            _LOG(f"updater: sudah versi terbaru (v{cur_ver} {cur_sha[:7]})")
    except Exception as e:
        err_s = f"{type(e).__name__}: {e}"[:140]
        with _LOCK:
            _STATE["error"] = err_s
            _STATE["last_check"] = time.time()
            _save_meta()
        _LOG("updater: gagal cek update:", err_s)
    finally:
        with _LOCK:
            _STATE["checking"] = False
    return get_status()


def _run_apply_update():
    """Background worker: fetch GitHub zipball with progress, verify/extract archive, launch self-updater."""
    with _LOCK:
        repo = _STATE["repo"]
        branch = _STATE["branch"]

    work_dir = Path(tempfile.mkdtemp(prefix="gwb-upd-"))
    zip_path = work_dir / "update.zip"
    extract_dir = work_dir / "extract"
    try:
        try:
            remote_ver, remote_sha, msg, cdate, new_etag, is_avail = _fetch_remote_meta(repo, branch, etag="")
            with _LOCK:
                _STATE["remote_version"] = remote_ver
                _STATE["remote_sha"] = remote_sha
                _STATE["commit_message"] = msg
                _STATE["commit_date"] = cdate
                if new_etag:
                    _STATE["etag"] = new_etag
                _STATE["available"] = is_avail
                _save_meta()
        except Exception:
            pass

        with _LOCK:
            _STATE["phase"] = "downloading"
            _STATE["stage"] = "Mengunduh paket pembaruan dari GitHub…"
            _STATE["progress"] = 5

        dl_url = f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}"
        req = urllib.request.Request(dl_url, headers={"User-Agent": "GeminiWebBridge-Updater/1.0"})
        dl_bytes = 0
        last_t = time.monotonic()
        last_b = 0
        ema_speed = 0.0
        for dl_try in range(2):
            try:
                dl_bytes = 0
                last_t = time.monotonic()
                last_b = 0
                ema_speed = 0.0
                with urllib.request.urlopen(req, timeout=45) as resp, open(zip_path, "wb") as fh:
                    try:
                        dl_total = int(resp.headers.get("Content-Length") or 0)
                    except Exception:
                        dl_total = 0
                    with _LOCK:
                        _STATE["dl_total"] = dl_total
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
                        dl_bytes += len(chunk)
                        now_m = time.monotonic()
                        dt_m = now_m - last_t
                        if dt_m >= 0.2 or dl_bytes == dl_total:
                            inst = (dl_bytes - last_b) / max(0.05, dt_m)
                            ema_speed = inst if ema_speed <= 0 else (0.35 * inst + 0.65 * ema_speed)
                            last_t = now_m
                            last_b = dl_bytes
                        if dl_total > 0:
                            pct = min(68, int(5 + 63 * dl_bytes / dl_total))
                        else:
                            pct = min(65, int(5 + 60 * (dl_bytes / (dl_bytes + 900_000))))
                        with _LOCK:
                            _STATE["dl_bytes"] = dl_bytes
                            _STATE["dl_speed"] = int(ema_speed)
                            _STATE["progress"] = max(int(_STATE.get("progress") or 0), pct)
                break
            except Exception:
                if dl_try == 1:
                    raise
                time.sleep(0.8)

        with _LOCK:
            _STATE["phase"] = "verifying"
            _STATE["stage"] = "Memeriksa keutuhan arsip ZIP…"
            _STATE["progress"] = 72
            _STATE["dl_speed"] = 0

        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad:
                raise RuntimeError(f"arsip update rusak: {bad}")
            members = zf.infolist()
            total_m = max(1, len(members))
            with _LOCK:
                _STATE["phase"] = "extracting"
                _STATE["stage"] = f"Mengekstrak berkas ({len(members)} item)…"
                _STATE["progress"] = 74
            for idx, member in enumerate(members, 1):
                _dest = (extract_dir / member.filename).resolve()
                _base = extract_dir.resolve()
                if _dest != _base and _base not in _dest.parents:
                    raise RuntimeError(f"entri arsip tidak aman: {member.filename[:80]}")
                zf.extract(member, extract_dir)
                if idx == total_m or idx % 3 == 0:
                    with _LOCK:
                        _STATE["progress"] = max(int(_STATE.get("progress") or 0), 74 + int(16 * idx / total_m))

        roots = [p for p in extract_dir.iterdir() if p.is_dir()]
        if not roots:
            raise RuntimeError("struktur arsip update tidak valid")
        src_root = roots[0]
        if not (src_root / "server.py").is_file() or not (src_root / "extension" / "popup.js").is_file():
            raise RuntimeError("paket update tidak lengkap")

        with _LOCK:
            remote_sha = str(_STATE.get("remote_sha") or "")
            remote_ver = str(_STATE.get("remote_version") or "")
            _STATE["phase"] = "installing"
            _STATE["stage"] = "Menyiapkan pemasangan berkas…"
            _STATE["progress"] = 91

        ver_stamp = {
            "sha": remote_sha,
            "version": remote_ver or _read_local_version(src_root),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        (src_root / ".gwb-version.json").write_text(json.dumps(ver_stamp, ensure_ascii=False), encoding="utf-8")

        skip_names = {
            ".venv", ".git", "webview-data", "brave-profile", "media", "dist", "__pycache__",
            "settings.json", "settings.json.bak", "accounts_cache.json", "accounts_cache.json.bak",
            "convs.json", "convs.json.bak", "bridge-chats.json", "bridge-chats.json.bak",
            "crash_history.json", "crash_history.json.bak", "runstate.json", "update_state.json", "todos.json",
            "bridge.log", "crash.log", "launcher.log", "setup.log", "supervisor.log", "supervisor.count",
        }
        try:
            import crashguard
            crashguard.mark_clean_exit("auto-update")
        except Exception:
            pass

        ps_script = work_dir / "apply.ps1"
        app_dir_str = str(_APP_DIR).replace("'", "''")
        src_dir_str = str(src_root).replace("'", "''")
        work_dir_str = str(work_dir).replace("'", "''")
        skip_ps = ", ".join(f"'{n}'" for n in sorted(skip_names))

        ps_body = f"""$ErrorActionPreference = 'SilentlyContinue'
$AppDir = '{app_dir_str}'
$SrcDir = '{src_dir_str}'
$WorkDir = '{work_dir_str}'
$Skip = @({skip_ps})
$LogFile = Join-Path $AppDir 'update_apply.log'
"[$(Get-Date -Format 'HH:mm:ss')] apply.ps1 started" | Out-File -FilePath $LogFile -Encoding utf8

Start-Sleep -Milliseconds 600
Get-CimInstance Win32_Process -Filter "Name='wscript.exe'" | Where-Object {{ $_.CommandLine -match 'Gemini[- ]Web[- ]Bridge\\.vbs' }} | ForEach-Object {{ & taskkill.exe /F /PID $_.ProcessId 2>$null | Out-Null }}
& taskkill.exe /F /IM "Gemini Web Bridge.exe" 2>$null | Out-Null
Get-Process -Name 'Gemini Web Bridge' | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" | Where-Object {{ $_.CommandLine -match [regex]::Escape($AppDir) -and $_.CommandLine -match 'tray_app|server\\.py' }} | ForEach-Object {{ & taskkill.exe /F /PID $_.ProcessId 2>$null | Out-Null }}
Get-CimInstance Win32_Process -Filter "Name='msedgewebview2.exe'" | Where-Object {{ $_.CommandLine -match 'webview-data' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Start-Sleep -Seconds 2

Get-ChildItem -LiteralPath $SrcDir -Force | ForEach-Object {{
    if ($Skip -contains $_.Name) {{ return }}
    $dst = Join-Path $AppDir $_.Name
    if ($_.PSIsContainer) {{
        Copy-Item -LiteralPath $_.FullName -Destination $AppDir -Recurse -Force
    }} else {{
        Copy-Item -LiteralPath $_.FullName -Destination $dst -Force
    }}
}}
"[$(Get-Date -Format 'HH:mm:ss')] files copied" | Out-File -FilePath $LogFile -Append -Encoding utf8

$pyw = Join-Path $AppDir '.venv\\Scripts\\pythonw.exe'
$trayPy = Join-Path $AppDir 'tray_app.py'
$restarted = $false
if ((Test-Path $pyw) -and (Test-Path $trayPy)) {{
    try {{
        Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = "`"$pyw`" `"$trayPy`""; CurrentDirectory = $AppDir }} | Out-Null
        $restarted = $true
    }} catch {{
        Start-Process -FilePath $pyw -ArgumentList "`"$trayPy`"" -WorkingDirectory $AppDir
        $restarted = $true
    }}
}}
if (-not $restarted) {{
    $vbs = Join-Path $AppDir 'Start-Gemini-Web-Bridge.vbs'
    if (Test-Path $vbs) {{
        Start-Process wscript.exe -ArgumentList '//B', "`"$vbs`"" -WorkingDirectory $AppDir
    }}
}}
"[$(Get-Date -Format 'HH:mm:ss')] restart triggered (pyw=$restarted)" | Out-File -FilePath $LogFile -Append -Encoding utf8
Remove-Item -LiteralPath $WorkDir -Recurse -Force
"""
        ps_script.write_text(ps_body, encoding="utf-8")

        with _LOCK:
            _STATE["phase"] = "restarting"
            _STATE["stage"] = "Menyalin berkas & memulai ulang aplikasi…"
            _STATE["progress"] = 96
            _STATE["available"] = False
            if _STATE.get("remote_sha"):
                _STATE["current_sha"] = _STATE["remote_sha"]
            _save_meta()

        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(ps_script)],
            creationflags=(0x08000000 | 0x00000200) if os.name == "nt" else 0,
            close_fds=True,
        )
        _LOG("updater: pemasang pembaruan diluncurkan, aplikasi akan restart...")

        def _watchdog():
            time.sleep(20)
            with _LOCK:
                if _STATE.get("applying") and _STATE.get("phase") == "restarting":
                    _STATE["applying"] = False
                    _STATE["phase"] = "error"
                    _STATE["progress"] = 0
                    _STATE["stage"] = ""
                    _STATE["error"] = "Restart otomatis gagal — tutup dan buka ulang aplikasi secara manual"
                    _LOG("updater: watchdog: proses tidak restart dalam 20 detik")

        threading.Thread(target=_watchdog, daemon=True, name="gwb-upd-watchdog").start()
    except Exception as e:
        err_s = f"{type(e).__name__}: {e}"[:150]
        with _LOCK:
            _STATE["applying"] = False
            _STATE["phase"] = "error"
            _STATE["progress"] = 0
            _STATE["dl_speed"] = 0
            _STATE["stage"] = ""
            _STATE["error"] = err_s
        _LOG("updater: gagal pasang update:", err_s)
        try:
            shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass


def apply_update() -> dict[str, Any]:
    """Start background GitHub download + self-updater and return live state immediately."""
    with _LOCK:
        if _STATE["applying"]:
            return {"ok": True, "applying": True, "update": get_status()}
        _STATE["applying"] = True
        _STATE["phase"] = "downloading"
        _STATE["stage"] = "Menghubungi GitHub…"
        _STATE["progress"] = 2
        _STATE["dl_bytes"] = 0
        _STATE["dl_total"] = 0
        _STATE["dl_speed"] = 0
        _STATE["error"] = None
        threading.Thread(target=_run_apply_update, daemon=True, name="gwb-apply-update").start()
        return {"ok": True, "applying": True, "started": True, "update": get_status()}


def start_loop():
    def _loop():
        time.sleep(20.0)
        while True:
            try:
                auto_on = True if _SETTINGS_FN is None else bool(_SETTINGS_FN().get("auto_update", True))
                if auto_on:
                    check_update(force=False)
            except Exception as e:
                try:
                    _LOG("updater: loop cek otomatis gagal:", f"{type(e).__name__}: {e}"[:140])
                except Exception:
                    pass
            time.sleep(6 * 3600)

    threading.Thread(target=_loop, daemon=True, name="gwb-updater").start()

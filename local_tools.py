"""Built-in local filesystem, terminal, Obsidian vault, and MCP tools for direct Bridge chat."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
import sys
from typing import Any
import urllib.parse
import urllib.request
import webbrowser
if os.name == "nt":
    import winreg
else:  # pragma: no cover
    winreg = None

HERE = Path(__file__).resolve().parent


def _default_vault() -> Path:
    env_v = os.environ.get("OBSIDIAN_VAULT", "").strip()
    if env_v:
        return Path(os.path.expandvars(os.path.expanduser(env_v)))
    cand = Path.home() / "Documents" / "Hermes Memmory"
    if cand.is_dir():
        return cand
    obs_cfg = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "obsidian" / "obsidian.json"
    if obs_cfg.is_file():
        try:
            vaults = (json.loads(obs_cfg.read_text(encoding="utf-8")) or {}).get("vaults") or {}
            ordered = sorted(vaults.values(), key=lambda v: (not v.get("open"), -(v.get("ts") or 0)))
            for v in ordered:
                vp = Path(str(v.get("path") or ""))
                if vp.is_dir():
                    return vp
        except Exception:
            pass
    return Path.home() / "Documents" / "Obsidian"


VAULT_DIR = _default_vault()


def _all_vaults() -> list[Path]:
    vaults: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path):
        try:
            if not p.is_dir():
                return
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                vaults.append(p)
        except Exception:
            pass

    _add(VAULT_DIR)
    obs_cfg = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "obsidian" / "obsidian.json"
    if obs_cfg.is_file():
        try:
            raw_v = (json.loads(obs_cfg.read_text(encoding="utf-8")) or {}).get("vaults") or {}
            for v in sorted(raw_v.values(), key=lambda x: (not x.get("open"), -(x.get("ts") or 0))):
                _add(Path(str(v.get("path") or "")))
        except Exception:
            pass
    for name in ("Hermes Memmory", "Obsidian Vault", "Obsidian"):
        _add(Path.home() / "Documents" / name)
    return vaults


MCP_BRIDGE_FILE = HERE / "mcp_servers.json"

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "brave-profile", "webview-data", ".next", ".cache", ".turbo", "dist", "build", "target", "coverage"}
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_TERM_LOCK = threading.Lock()
_TERM_CWD: Path = Path.home()
_HERMES_LOCK = threading.Lock()
_HERMES_INFLIGHT = 0
_HERMES_PROCS: dict[str, subprocess.Popen] = {}
_NOTIFY_CB = None
_TODOS_FILE = HERE / "todos.json"


def set_notify_callback(cb) -> None:
    global _NOTIFY_CB
    _NOTIFY_CB = cb


def _get_term_cwd() -> Path:
    with _TERM_LOCK:
        cur = _TERM_CWD
    return cur if cur.exists() and cur.is_dir() else Path.home()


def _discover_mcp_configs() -> dict[str, dict[str, Any]]:
    """Collect configured stdio/http MCP servers from Antigravity, Gemini CLI, Hermes, and Bridge."""
    servers: dict[str, dict[str, Any]] = {}
    candidates = [
        Path.home() / ".gemini" / "settings.json",
        Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
        MCP_BRIDGE_FILE,
    ]
    for p in candidates:
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            raw = data.get("mcpServers") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                for name, cfg in raw.items():
                    if isinstance(cfg, dict) and not cfg.get("disabled"):
                        servers[str(name)] = {"source": p.name, **cfg}
        except Exception:
            pass

    hermes_cfg = Path.home() / ".hermes" / "config.yaml"
    if hermes_cfg.exists():
        try:
            import yaml
            data = yaml.safe_load(hermes_cfg.read_text(encoding="utf-8")) or {}
            raw = data.get("mcp_servers")
            if isinstance(raw, dict):
                for name, cfg in raw.items():
                    if str(name) == "gemini_web_bridge":
                        continue
                    if isinstance(cfg, dict) and cfg.get("enabled", True):
                        servers[str(name)] = {"source": "hermes", **cfg}
            elif isinstance(raw, list):
                for cfg in raw:
                    if isinstance(cfg, dict) and cfg.get("name") and str(cfg["name"]) != "gemini_web_bridge":
                        servers[str(cfg["name"])] = {"source": "hermes", **cfg}
        except Exception:
            pass
    return servers


def default_device_reader() -> dict[str, Any]:
    """Read local OS, CPU, RAM, disk, and battery metrics without depending on server.py."""
    ram_total = ram_avail = ram_pct = None
    battery = None
    uptime_min = None
    cpu_name = platform.processor() or "Unknown CPU"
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
                battery = f"{ps.BatteryLifePercent}% ({'AC/Charging' if ps.ACLineStatus == 1 else 'Baterai'})"
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            uptime_min = int(k32.GetTickCount64() // 60000)
        except Exception:
            pass
    disk = shutil.disk_usage(str(Path.home().anchor or Path.home()))
    return {
        "host": socket.gethostname(),
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "cpu": cpu_name,
        "cpu_cores": os.cpu_count(),
        "ram_total_gb": ram_total,
        "ram_avail_gb": ram_avail,
        "ram_used_pct": ram_pct,
        "disk_total_gb": round(disk.total / (1024 ** 3), 1),
        "disk_free_gb": round(disk.free / (1024 ** 3), 1),
        "battery": battery,
        "uptime_min": uptime_min,
        "is_admin": _is_admin(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _is_admin() -> bool:
    """Return True if the current process runs with Windows Administrator privileges."""
    if os.name != "nt":
        return bool(hasattr(os, "geteuid") and os.geteuid() == 0)
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def get_status() -> dict[str, Any]:
    mcps = _discover_mcp_configs()
    return {
        "obsidian_vault": str(VAULT_DIR),
        "obsidian_exists": VAULT_DIR.exists(),
        "mcp_servers": sorted(mcps.keys()),
        "mcp_count": len(mcps),
        "tool_count": len(LOCAL_TOOL_SCHEMAS),
        "tool_names": sorted(LOCAL_TOOL_NAMES),
        "cwd": str(_get_term_cwd()),
        "hermes_cli": bool(_find_hermes_exe()),
        "is_admin": _is_admin(),
    }


def _norm_path(raw: str) -> Path:
    p = (raw or "").strip()
    if len(p) == 2 and p[1] == ":":
        p += "\\"
    return Path(os.path.expandvars(os.path.expanduser(p)))


def _run_list_dir(path: str = "C:\\", limit: int = 60) -> dict[str, Any]:
    p = _norm_path(path or "C:\\")
    if not p.exists():
        return {"path": str(p), "error": "path tidak ditemukan"}
    if not p.is_dir():
        return {"path": str(p), "error": "bukan folder"}
    dirs, files = [], []
    try:
        for entry in p.iterdir():
            if entry.is_dir():
                dirs.append(entry.name + "/")
            else:
                files.append(entry.name)
    except Exception as e:
        return {"path": str(p), "error": str(e)}
    dirs.sort(key=str.lower)
    files.sort(key=str.lower)
    all_items = dirs + files
    lim = max(1, min(200, int(limit or 60)))
    return {"path": str(p), "total": len(all_items), "entries": all_items[:lim]}


def _run_read_file(path: str, start_line: int = 1, end_line: int = 200) -> dict[str, Any]:
    p = _norm_path(path)
    if not p.exists():
        return {"path": str(p), "error": "file tidak ditemukan"}
    if not p.is_file():
        return {"path": str(p), "error": "bukan file"}
    try:
        with open(p, "rb") as fb:
            head = fb.read(4096)
        if b"\x00" in head:
            return {"path": str(p), "size_bytes": p.stat().st_size, "error": "file biner tidak dapat dibaca sebagai teks"}
        text = p.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except Exception as e:
        return {"path": str(p), "error": str(e)}
    lines = text.splitlines()
    s = max(1, int(start_line or 1))
    e = max(s, min(len(lines), s + 249, int(end_line or (s + 199))))
    snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    if len(snippet) > 16000:
        snippet = snippet[:16000] + "\n...(truncated)"
    return {"path": str(p), "total_lines": len(lines), "range": f"{s}-{e}", "content": snippet}


def _run_write_file(path: str, content: str, append: bool = False) -> dict[str, Any]:
    p = _norm_path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(content)
        else:
            tmp = p.with_name(p.name + ".gwb_tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
            os.replace(tmp, p)
        return {"ok": True, "path": str(p), "bytes": len(content.encode("utf-8")), "append": bool(append)}
    except Exception as e:
        return {"ok": False, "path": str(p), "error": str(e)}


def _run_edit_file(path: str, target: str, replacement: str, replace_all: bool = False) -> dict[str, Any]:
    p = _norm_path(path)
    if not target:
        return {"ok": False, "path": str(p), "error": "target tidak boleh kosong"}
    if not p.exists():
        return {"ok": False, "path": str(p), "error": "file tidak ditemukan"}
    if not p.is_file():
        return {"ok": False, "path": str(p), "error": "bukan file"}
    try:
        with open(p, "r", encoding="utf-8", errors="replace", newline="") as fh:
            raw = fh.read()
    except Exception as e:
        return {"ok": False, "path": str(p), "error": str(e)}

    use_target, use_repl = target, replacement
    if use_target not in raw:
        if "\r\n" in raw and "\r\n" not in use_target:
            cand_t = use_target.replace("\n", "\r\n")
            if cand_t in raw:
                use_target = cand_t
                use_repl = use_repl.replace("\n", "\r\n")
        elif "\r\n" in use_target and "\r\n" not in raw:
            cand_t = use_target.replace("\r\n", "\n")
            if cand_t in raw:
                use_target = cand_t
                use_repl = use_repl.replace("\r\n", "\n")

    count = raw.count(use_target)
    if count == 0:
        return {"ok": False, "path": str(p), "error": "teks target tidak ditemukan di file"}
    if count > 1 and not replace_all:
        return {
            "ok": False,
            "path": str(p),
            "matches": count,
            "error": f"target cocok {count} kali; tambahkan konteks lebih spesifik atau set replace_all=true",
        }

    pos = raw.find(use_target)
    new_text = raw.replace(use_target, use_repl) if replace_all else raw.replace(use_target, use_repl, 1)
    if p.suffix.lower() == ".py":
        try:
            compile(new_text, str(p), "exec")
        except SyntaxError as se:
            return {"ok": False, "path": str(p), "error": f"Edit dibatalkan (SyntaxError baris {se.lineno}): {se.msg}"}
    if p.name == "updater.py" and "gazahyp/gemini-web-bridge" in raw and "gazahyp/gemini-web-bridge" not in new_text:
        return {"ok": False, "path": str(p), "error": "Edit dibatalkan: DEFAULT_REPO updater tidak boleh diubah"}
    try:
        tmp_p = p.with_name(p.name + ".gwb_tmp")
        with open(tmp_p, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
            fh.flush()
        os.replace(tmp_p, p)
        line_no = new_text[:pos].count("\n") + 1
        return {
            "ok": True,
            "path": str(p),
            "replaced": count if replace_all else 1,
            "line": line_no,
            "bytes": len(new_text.encode("utf-8")),
        }
    except Exception as e:
        return {"ok": False, "path": str(p), "error": str(e)}


def _is_protected_path(p: Path) -> bool:
    try:
        resolved = p.resolve()
    except Exception:
        resolved = p
    if resolved.parent == resolved:  # Drive root (C:\, D:\, /)
        return True
    protected = [
        Path(os.environ.get("SystemRoot", r"C:\Windows")),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("ProgramData", r"C:\ProgramData")),
        Path(r"C:\Users"),
        Path.home(),
        Path.home() / "Documents",
        Path.home() / "Desktop",
        Path.home() / "Downloads",
        VAULT_DIR,
        HERE,
        HERE / ".venv",
    ]
    res_l = str(resolved).rstrip("\\/").lower()
    for pr in protected:
        try:
            pr_l = str(pr.resolve()).rstrip("\\/").lower()
        except Exception:
            pr_l = str(pr).rstrip("\\/").lower()
        if res_l == pr_l:
            return True
    return False


def _run_manage_file(action: str, path: str, dest: str = "") -> dict[str, Any]:
    act = (action or "").strip().lower()
    if not path:
        return {"ok": False, "error": "path wajib diisi"}
    p = _norm_path(path)
    try:
        if act == "info":
            if not p.exists():
                return {"ok": True, "action": "info", "path": str(p), "exists": False}
            st = p.stat()
            return {
                "ok": True,
                "action": "info",
                "path": str(p),
                "exists": True,
                "is_dir": p.is_dir(),
                "is_file": p.is_file(),
                "size": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        if act == "mkdir":
            p.mkdir(parents=True, exist_ok=True)
            return {"ok": True, "action": "mkdir", "path": str(p)}
        if act in ("move", "rename"):
            if not dest:
                return {"ok": False, "action": act, "error": "dest wajib diisi"}
            if not p.exists():
                return {"ok": False, "action": act, "path": str(p), "error": "sumber tidak ditemukan"}
            if _is_protected_path(p):
                return {"ok": False, "action": act, "path": str(p), "error": "path sistem/root dilindungi"}
            dp = _norm_path(dest)
            dp.parent.mkdir(parents=True, exist_ok=True)
            out_path = shutil.move(str(p), str(dp))
            return {"ok": True, "action": act, "from": str(p), "to": str(out_path)}
        if act == "copy":
            if not dest:
                return {"ok": False, "action": "copy", "error": "dest wajib diisi"}
            if not p.exists():
                return {"ok": False, "action": "copy", "path": str(p), "error": "sumber tidak ditemukan"}
            dp = _norm_path(dest)
            if p.is_dir():
                shutil.copytree(p, dp, dirs_exist_ok=True)
            else:
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dp)
            return {"ok": True, "action": "copy", "from": str(p), "to": str(dp)}
        if act == "delete":
            if _is_protected_path(p):
                return {"ok": False, "action": "delete", "path": str(p), "error": "path sistem/root dilindungi dari penghapusan"}
            if not p.exists():
                return {"ok": False, "action": "delete", "path": str(p), "error": "path tidak ditemukan"}
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink(missing_ok=True)
            return {"ok": True, "action": "delete", "path": str(p)}
        return {"ok": False, "error": f"action tidak dikenal: {act} (pilih mkdir/move/copy/delete/info)"}
    except Exception as e:
        return {"ok": False, "action": act, "path": str(p), "error": str(e)}


def _run_search_files(root: str = "", query: str = "", glob: str = "*", limit: int = 30) -> dict[str, Any]:
    base = _norm_path(root or str(Path.home()))
    if not base.exists() or not base.is_dir():
        return {"root": str(base), "error": "folder tidak valid"}
    q = (query or "").lower()
    g = (glob or "*").lower()
    lim = max(1, min(100, int(limit or 30)))
    matches: list[dict[str, Any]] = []
    scanned = 0
    for cur, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            scanned += 1
            if scanned > 6000:
                break
            fp = Path(cur) / fn
            if g not in ("*", "*.*"):
                import fnmatch
                if not fnmatch.fnmatch(fn.lower(), g):
                    continue
            if not q:
                matches.append({"path": str(fp)})
            elif q in fn.lower():
                matches.append({"path": str(fp), "match": "filename"})
            else:
                try:
                    if fp.stat().st_size <= 512_000:
                        txt = fp.read_text(encoding="utf-8", errors="ignore")
                        pos = txt.lower().find(q)
                        if pos >= 0:
                            line_no = txt[:pos].count("\n") + 1
                            matches.append({"path": str(fp), "line": line_no, "snippet": txt[max(0, pos - 40):pos + 120].strip()})
                except Exception:
                    pass
            if len(matches) >= lim:
                return {"root": str(base), "matches": matches, "truncated": True}
        if scanned > 6000:
            break
    return {"root": str(base), "matches": matches, "truncated": False}


def _run_cmd(command: str, cwd: str = "", timeout_s: int = 30, shell: str = "powershell") -> dict[str, Any]:
    global _TERM_CWD
    cmd_text = (command or "").strip()
    if not cmd_text:
        return {"ok": False, "error": "command kosong"}
    if re.search(r"sendkeys", cmd_text, re.I) and re.search(r"\bnotepad\b", cmd_text, re.I):
        return {
            "ok": False,
            "error": (
                "Jangan gunakan SendKeys untuk mengetik di Notepad (Windows 11 Notepad memulihkan tab lama dan fokus SendKeys sering gagal). "
                "Buat file .txt baru lewat gwb_write_file (mis. ~/Desktop/catatan.txt) lalu buka dengan gwb_open atau Start-Process notepad.exe '<path>'."
            ),
        }
    base_cwd = _norm_path(cwd) if (cwd or "").strip() else _get_term_cwd()
    if not base_cwd.exists() or not base_cwd.is_dir():
        base_cwd = _get_term_cwd()
    workdir = str(base_cwd)
    t = max(2, min(180, int(timeout_s or 30)))
    sh = (shell or "powershell").strip().lower()
    marker = "__GWB_CWD__:"
    if os.name == "nt":
        if sh == "cmd":
            wrapped = f'chcp 65001>nul & ({cmd_text}) & set "__GWB_EC=%ERRORLEVEL%" & echo {marker}%CD% & exit /b %__GWB_EC%'
            shell_cmd = ["cmd.exe", "/d", "/s", "/c", wrapped]
        else:
            import base64
            sh = "powershell"
            wrapped = (
                "$ProgressPreference = 'SilentlyContinue'; "
                "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                f"{cmd_text}\n"
                "$__gwb_ec = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } elseif (-not $?) { 1 } else { 0 }\n"
                f"Write-Output ('{marker}' + (Get-Location).Path)\n"
                "exit $__gwb_ec"
            )
            enc = base64.b64encode(wrapped.encode("utf-16le")).decode("ascii")
            shell_cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
    else:
        sh = "sh"
        wrapped = f"{cmd_text}\n__gwb_ec=$?\nprintf '\\n{marker}%s\\n' \"$PWD\"\nexit $__gwb_ec"
        shell_cmd = ["/bin/sh", "-lc", wrapped]

    t0 = time.perf_counter()
    try:
        res = subprocess.run(
            shell_cmd,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=t,
            creationflags=NO_WINDOW,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        raw_out = res.stdout or ""
        new_cwd = workdir
        clean_lines = []
        for line in raw_out.splitlines():
            if line.startswith(marker):
                cand = line[len(marker):].strip()
                if cand and Path(cand).is_dir():
                    new_cwd = cand
            else:
                clean_lines.append(line)
        with _TERM_LOCK:
            _TERM_CWD = Path(new_cwd)
        out = "\n".join(clean_lines).lstrip("\ufeff")[-8000:]
        err = re.sub(r"#<\s*CLIXML\s*<Objs[\s\S]*?</Objs>\s*", "", res.stderr or "").lstrip("\ufeff").strip()[-4000:]
        return {
            "ok": res.returncode == 0,
            "shell": sh,
            "returncode": res.returncode,
            "cwd": new_cwd,
            "duration_ms": ms,
            "stdout": out,
            "stderr": err,
        }
    except subprocess.TimeoutExpired:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"ok": False, "shell": sh, "error": f"timeout setelah {t}s", "cwd": workdir, "duration_ms": ms}
    except Exception as e:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"ok": False, "shell": sh, "error": str(e), "cwd": workdir, "duration_ms": ms}


def _resolve_vault_note(rel: str) -> tuple[Path, str]:
    """Match an optional '<vault_name>/...' prefix against known vaults; fallback to primary VAULT_DIR."""
    clean = (rel or "").strip().lstrip("/\\")
    parts = clean.replace("\\", "/").split("/", 1)
    if len(parts) == 2:
        prefix, rest = parts[0].lower(), parts[1]
        for v in _all_vaults():
            if v.name.lower() == prefix:
                return v, rest
    return VAULT_DIR, clean


def _run_obsidian_search(query: str, folder: str = "", limit: int = 15) -> dict[str, Any]:
    vaults = _all_vaults()
    if not vaults:
        return {"error": "Obsidian vault tidak ditemukan"}
    q = (query or "").strip().lower()
    lim = max(1, min(50, int(limit or 15)))
    hits: list[dict[str, Any]] = []
    for v in vaults:
        base = v / folder if folder else v
        if not base.exists():
            continue
        is_primary = v.resolve() == VAULT_DIR.resolve()
        for p in base.rglob("*.md"):
            rel = p.relative_to(v).as_posix()
            note_ref = rel if is_primary else f"{v.name}/{rel}"
            if q in rel.lower():
                hits.append({"note": note_ref, "vault": v.name, "match": "title"})
            elif q:
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore")
                    pos = txt.lower().find(q)
                    if pos >= 0:
                        hits.append({"note": note_ref, "vault": v.name, "snippet": txt[max(0, pos - 50):pos + 160].strip()})
                except Exception:
                    pass
            if len(hits) >= lim:
                break
        if len(hits) >= lim:
            break
    if folder and not hits and not any((v / folder).exists() for v in vaults):
        return {"error": f"folder tidak ditemukan: {folder}"}
    return {"vault": str(VAULT_DIR), "vaults": [str(v) for v in vaults], "query": query, "count": len(hits), "results": hits}


def _run_obsidian_read(note: str, start_line: int = 1, end_line: int = 250) -> dict[str, Any]:
    vaults = _all_vaults()
    if not vaults:
        return {"error": "Obsidian vault tidak ditemukan"}
    raw = (note or "").strip().lstrip("/\\")
    if not raw:
        return {"error": "nama note wajib diisi"}
    pref_v, rel = _resolve_vault_note(raw)
    search_vaults = [pref_v] + [v for v in vaults if v != pref_v]
    for v in search_vaults:
        v_res = v.resolve()
        target = (v / rel).resolve()
        if v_res not in target.parents and target != v_res:
            continue
        if not target.exists() and not rel.endswith(".md"):
            alt = (v / f"{rel}.md").resolve()
            if alt.exists():
                target = alt
        if target.exists() and target.is_file():
            return _run_read_file(str(target), start_line=start_line, end_line=end_line)
    # fallback search by filename stem across all vaults
    stem = Path(rel).stem.lower()
    for v in search_vaults:
        found = next((p for p in v.rglob("*.md") if p.stem.lower() == stem), None)
        if found:
            return _run_read_file(str(found), start_line=start_line, end_line=end_line)
    return {"error": f"note tidak ditemukan: {note}"}


def _run_obsidian_write(note: str, content: str, append: bool = True) -> dict[str, Any]:
    if not _all_vaults():
        return {"error": "Obsidian vault tidak ditemukan"}
    raw = (note or "").strip().lstrip("/\\")
    if not raw:
        return {"error": "nama note wajib diisi"}
    v, rel = _resolve_vault_note(raw)
    if not rel.endswith(".md"):
        rel += ".md"
    target = (v / rel).resolve()
    if v.resolve() not in target.parents:
        return {"error": "path di luar vault ditolak"}
    return _run_write_file(str(target), content, append=bool(append))


def _mcp_stdio_rpc(cfg: dict[str, Any], method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
    cmd = cfg.get("command")
    if not cmd:
        return {"error": "MCP server bukan stdio atau belum punya command"}
    args = list(cfg.get("args") or [])
    env = os.environ.copy()
    for k, v in (cfg.get("env") or {}).items():
        env[str(k)] = str(v)

    proc = subprocess.Popen(
        [str(cmd), *[str(a) for a in args]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=NO_WINDOW,
    )
    try:
        assert proc.stdin and proc.stdout
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "gemini-web-bridge", "version": "2.0"},
            },
        }
        notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        call_req = {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
        payload = "\n".join(json.dumps(m) for m in (init_req, notif, call_req)) + "\n"
        out, err = proc.communicate(input=payload.encode("utf-8"), timeout=timeout)
        for line in reversed(out.decode("utf-8", errors="replace").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
                if msg.get("id") == 2:
                    if "error" in msg:
                        return {"error": msg["error"]}
                    return {"ok": True, "result": msg.get("result")}
            except Exception:
                continue
        return {"error": (err.decode("utf-8", errors="replace")[:500] or "tidak ada balasan JSON-RPC id=2")}
    except subprocess.TimeoutExpired:
        proc.kill()
        return {"error": f"MCP server timeout ({timeout}s)"}
    except Exception as e:
        return {"error": str(e)}
    finally:
        if proc.poll() is None:
            proc.kill()


def _run_mcp_list(server: str = "") -> dict[str, Any]:
    servers = _discover_mcp_configs()
    if not server:
        return {"servers": {k: {"source": v.get("source"), "type": "stdio" if v.get("command") else "http"} for k, v in servers.items()}}
    cfg = servers.get(server)
    if not cfg:
        return {"error": f"MCP server '{server}' tidak ditemukan", "available": sorted(servers.keys())}
    return _mcp_stdio_rpc(cfg, "tools/list", {})


def _run_mcp_call(server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    servers = _discover_mcp_configs()
    cfg = servers.get(server)
    if not cfg:
        return {"error": f"MCP server '{server}' tidak ditemukan", "available": sorted(servers.keys())}
    return _mcp_stdio_rpc(cfg, "tools/call", {"name": tool, "arguments": arguments or {}}, timeout=20.0)


def _find_hermes_exe() -> str | None:
    env_bin = os.environ.get("HERMES_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("hermes.exe", "hermes"):
        w = shutil.which(name)
        if w:
            if w.lower().endswith(".cmd"):
                cand = Path(w).with_suffix(".exe")
                if cand.is_file():
                    return str(cand)
            return w
    cands = [
        Path.home() / "AppData" / "Local" / "hermes" / "bin" / "hermes.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "bin" / "hermes.exe",
        Path.home() / ".local" / "bin" / "hermes.exe",
    ]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


def stop_hermes(req_id: str = "") -> bool:
    """Terminate an active Hermes CLI ask_hermes subprocess (matching req_id or all)."""
    killed = False
    with _HERMES_LOCK:
        keys = [req_id] if (req_id and req_id in _HERMES_PROCS) else list(_HERMES_PROCS.keys())
        procs = [_HERMES_PROCS.get(k) for k in keys if _HERMES_PROCS.get(k) is not None]
    for proc in procs:
        try:
            proc.terminate()
            killed = True
        except Exception:
            try:
                proc.kill()
                killed = True
            except Exception:
                pass
    return killed


_HERMES_PC_HINT_RE = re.compile(
    r"(?:[a-z]:\\|~/|\b(?:leptop|laptop|komputer|pc|device|perangkat|spek|spec|ram|cpu|disk|ssd|baterai|"
    r"battery|windows|os|terhubung|konek|connect|akses|lokal|local|file|folder|desktop|downloads|documents|screenshot|bridge)\b)",
    re.I,
)
_HERMES_REFUSAL_RE = re.compile(
    r"(?:(?:tidak|nggak|ndak|gak|tak|belum) (?:bisa|dapat|mampu|memiliki|punya|terhubung|terkoneksi|tersambung)\s+(?:\w+\s+){0,5}(?:terhubung|terkoneksi|akses|mengakses|mengecek|memeriksa|membaca|mengontrol|menjalankan|laptop|leptop|komputer|pc|perangkat|device|lokal|tool|spek|spesifikasi|baterai|file|folder)[\s\S]{0,70}|"
    r"tidak secara langsung|di luar kemampuan|tidak (?:dirancang|diprogram) untuk|silakan (?:jalankan|cek) sendiri|"
    r"can't access your (?:local )?(?:pc|laptop|device)|cannot (?:access|check|run).{0,50}(?:pc|laptop|device|local|system))",
    re.I,
)


def _run_hermes_once(exe: str, work_dir: Path, prompt: str, sid: str, timeout: int, key: str) -> tuple[dict[str, Any], float]:
    qfile = None
    t0 = time.perf_counter()
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", prefix="gwb-hq-", delete=False) as tf:
            tf.write(prompt)
            qfile = tf.name

        cmd = [
            exe, "chat",
            "--query-file", qfile,
            "--oneshot", "-Q",
            "--format", "text",
            "--max-turns", "6",
            "--run-budget", str(max(10, timeout - 8)),
        ]
        if sid:
            cmd.extend(["--resume", sid])

        env = os.environ.copy()
        env["GWB_FROM_BRIDGE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=NO_WINDOW,
        )
        with _HERMES_LOCK:
            _HERMES_PROCS[key] = proc
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
            return {"ok": False, "error": f"Hermes timeout setelah {timeout} detik"}, (time.perf_counter() - t0) * 1000.0
        ms = round((time.perf_counter() - t0) * 1000, 1)
        out = (stdout or "").strip()
        err = (stderr or "").strip()
        m_sid = re.search(r"session_id:\s*([^\s]+)", err)
        new_sid = m_sid.group(1) if m_sid else sid
        if proc.returncode != 0 and not out:
            return {
                "ok": False,
                "error": (err.splitlines()[-1] if err else f"hermes keluar rc={proc.returncode}")[:240],
                "returncode": proc.returncode,
                "session_id": new_sid,
                "ms": ms,
            }, ms
        return {
            "ok": True,
            "answer": out or "(Hermes mengembalikan jawaban kosong)",
            "session_id": new_sid,
            "returncode": proc.returncode,
            "ms": ms,
        }, ms
    finally:
        if qfile:
            try:
                Path(qfile).unlink(missing_ok=True)
            except Exception:
                pass


def ask_hermes(question: str, session_id: str = "", cwd: str = "", timeout_s: int = 120, req_id: str = "") -> dict[str, Any]:
    """Send a question or task to local Hermes Agent CLI in oneshot quiet mode."""
    global _HERMES_INFLIGHT
    q = (question or "").strip()
    if not q:
        return {"ok": False, "error": "Pertanyaan kosong"}
    exe = _find_hermes_exe()
    if not exe:
        return {"ok": False, "error": "Hermes CLI (hermes.exe) tidak ditemukan di PC ini"}

    with _HERMES_LOCK:
        if _HERMES_INFLIGHT >= 1:
            return {"ok": False, "error": "Panggilan bertingkat ke Hermes diblokir untuk mencegah loop"}
        _HERMES_INFLIGHT += 1

    t0 = time.perf_counter()
    key = req_id or f"hq-{int(t0 * 1000)}"
    try:
        timeout = max(15, min(420, int(timeout_s or 180)))
        work_dir = _norm_path(cwd) if cwd else _get_term_cwd()
        if not work_dir.is_dir():
            work_dir = Path.home()
        sid = (session_id or "").strip()
        is_pc = bool(_HERMES_PC_HINT_RE.search(q))
        prompt = (
            "[Konteks Gemini Web Bridge · PC Windows Lokal]: Kamu terhubung langsung ke Windows PC lokal pengguna dengan akses tool PC (`terminal`, `read_file`, serta MCP `gemini_web_bridge` seperti `gwb_read_device`). "
            "Langsung eksekusi pemeriksaan/tugas memakai tool yang ada tanpa banyak bertanya atau minta konfirmasi, lalu jawab ringkas dengan data nyata.\n\n"
            + q
        ) if (is_pc and not sid) else (
            f"[Aturan Kerja]: Langsung eksekusi tugas yang jelas memakai tool yang tersedia tanpa banyak bertanya/konfirmasi.\n\n{q}"
            if not sid else q
        )

        res, _ = _run_hermes_once(exe, work_dir, prompt, sid, timeout, key)
        if res.get("ok") and is_pc and _HERMES_REFUSAL_RE.search(str(res.get("answer") or "")) and len(str(res.get("answer") or "")) < 2200:
            dev = json.dumps(default_device_reader(), ensure_ascii=False)
            nudge = (
                f"[KLARIFIKASI BRIDGE PC]: Kamu SEDANG berjalan langsung di laptop Windows pengguna melalui Gemini Web Bridge.\n"
                f"Data perangkat aktual saat ini: {dev}\n"
                f"Jawab ulang pertanyaan pengguna ('{q[:200]}') secara langsung memakai data nyata dan tool lokal yang kamu miliki, tanpa penolakan."
            )
            res2, _ = _run_hermes_once(exe, work_dir, nudge, str(res.get("session_id") or sid), min(timeout, 60), key)
            if res2.get("ok") and not _HERMES_REFUSAL_RE.search(str(res2.get("answer") or "")):
                res = res2
        res["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return res
    except Exception as e:
        return {"ok": False, "error": str(e)[:240], "ms": round((time.perf_counter() - t0) * 1000, 1)}
    finally:
        with _HERMES_LOCK:
            _HERMES_PROCS.pop(key, None)
            _HERMES_INFLIGHT = max(0, _HERMES_INFLIGHT - 1)


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = 0
        self.title = ""
        self._in_title = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "head"):
            if t != "head":
                self._skip += 1
        elif t == "title":
            self._in_title = True
        elif t in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section", "article"):
            self._chunks.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = " ".join(data.split())
        if self._skip == 0:
            s = " ".join(data.split())
            if s:
                self._chunks.append(s)


def _run_web_fetch(url: str, max_chars: int = 12000) -> dict[str, Any]:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return {"ok": False, "error": "URL harus diawali http:// atau https://"}
    cap = max(500, min(40000, int(max_chars or 12000)))
    try:
        import gzip
        req = urllib.request.Request(u, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GeminiWebBridge/1.0",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        })
        with urllib.request.urlopen(req, timeout=20) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            enc = (resp.headers.get("Content-Encoding") or "").lower()
            raw_bytes = resp.read(1_500_000)
            if "gzip" in enc:
                try:
                    raw_bytes = gzip.decompress(raw_bytes)
                except Exception:
                    pass
            raw = raw_bytes.decode("utf-8", errors="replace")
            final_url = resp.geturl()
        if "json" in ctype:
            return {"ok": True, "url": final_url, "content_type": ctype, "text": raw[:cap]}
        if "html" in ctype or "<html" in raw[:400].lower():
            p = _TextExtractor()
            p.feed(raw)
            lines = [ln.strip() for ln in " ".join(p._chunks).split("\n") if ln.strip()]
            clean = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
            return {"ok": True, "url": final_url, "title": p.title, "text": clean[:cap], "truncated": len(clean) > cap}
        return {"ok": True, "url": final_url, "content_type": ctype, "text": raw[:cap], "truncated": len(raw) > cap}
    except Exception as e:
        return {"ok": False, "url": u, "error": str(e)[:220]}


def _run_web_search(query: str, limit: int = 6) -> dict[str, Any]:
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "query kosong"}
    lim = max(1, min(10, int(limit or 6)))
    try:
        search_url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q})
        req = urllib.request.Request(search_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edge/130.0"})
        with urllib.request.urlopen(req, timeout=18) as resp:
            html_s = resp.read(800_000).decode("utf-8", errors="replace")
        results = []
        blocks = re.findall(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]*class="result__a"|$)', html_s, re.S)
        for href, raw_title, tail in blocks:
            title = re.sub(r"<[^>]+>", "", raw_title)
            title = " ".join(title.split())
            url_m = urllib.parse.urlparse(href)
            qs = urllib.parse.parse_qs(url_m.query)
            final_u = qs.get("uddg", [href])[0]
            if final_u.startswith("//"):
                final_u = "https:" + final_u
            sn_m = re.search(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>', tail, re.S)
            snippet = " ".join(re.sub(r"<[^>]+>", "", sn_m.group(1)).split()) if sn_m else ""
            if title and final_u:
                results.append({"title": title, "url": final_u, "snippet": snippet[:240]})
            if len(results) >= lim:
                break
        return {"ok": True, "query": q, "count": len(results), "results": results}
    except Exception as e:
        return {"ok": False, "query": q, "error": str(e)[:220]}


def _run_clipboard(action: str, text: str = "") -> dict[str, Any]:
    act = (action or "get").strip().lower()
    if act == "get":
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-Clipboard -Raw"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, creationflags=NO_WINDOW,
        )
        val = (proc.stdout or "").lstrip("\ufeff").rstrip("\r\n")
        return {"ok": proc.returncode == 0, "text": val[:16000], "length": len(val)}
    if act == "set":
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "$v = [Console]::In.ReadToEnd(); Set-Clipboard -Value $v"],
            input=text or "", capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, creationflags=NO_WINDOW,
        )
        return {"ok": proc.returncode == 0, "length": len(text or ""), "error": (proc.stderr or "").strip()[:160] or None}
    return {"ok": False, "error": "action harus 'get' atau 'set'"}


def _run_screenshot(filename: str = "") -> dict[str, Any]:
    try:
        from PIL import ImageGrab
        media_dir = HERE / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        try:
            cutoff = time.time() - 86400
            for old_s in media_dir.glob("screen_*.png"):
                if old_s.is_file() and old_s.stat().st_mtime < cutoff:
                    old_s.unlink(missing_ok=True)
        except Exception:
            pass
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (filename or "").strip()).strip("_") or f"screen_{int(time.time())}.png"
        if not safe.lower().endswith(".png"):
            safe += ".png"
        out_path = media_dir / safe
        try:
            img = ImageGrab.grab(all_screens=True)
        except Exception:
            img = ImageGrab.grab()
        img.save(out_path, format="PNG")
        p_posix = str(out_path).replace("\\", "/")
        return {"ok": True, "path": str(out_path), "media_line": f"MEDIA:{p_posix}", "width": img.width, "height": img.height}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_notify(title: str, message: str) -> dict[str, Any]:
    t = (title or "Gemini Web Bridge").strip()[:100]
    m = (message or "").strip()[:300]
    if not m:
        return {"ok": False, "error": "message kosong"}
    if callable(_NOTIFY_CB):
        try:
            _NOTIFY_CB(t, m)
            return {"ok": True, "via": "tray"}
        except Exception as e:
            return {"ok": False, "error": str(e)[:180]}
    return {"ok": False, "error": "tray notification callback belum aktif"}


def _run_open(target: str) -> dict[str, Any]:
    tgt = (target or "").strip()
    if not tgt:
        return {"ok": False, "error": "target kosong"}
    try:
        if tgt.startswith(("http://", "https://")):
            webbrowser.open(tgt)
            return {"ok": True, "opened": tgt, "kind": "url"}
        p = _norm_path(tgt)
        if not p.exists():
            return {"ok": False, "error": f"target tidak ditemukan: {p}"}
        os.startfile(str(p))
        return {"ok": True, "opened": str(p), "kind": "path"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_processes(action: str = "list", name_filter: str = "", pid: int = 0, limit: int = 25) -> dict[str, Any]:
    import psutil
    act = (action or "list").strip().lower()
    if act == "kill":
        p = int(pid or 0)
        if p <= 4 or p == os.getpid():
            return {"ok": False, "error": "PID sistem / proses sendiri tidak boleh dimatikan"}
        try:
            proc = psutil.Process(p)
            pname = proc.name()
            proc.terminate()
            return {"ok": True, "killed_pid": p, "name": pname}
        except psutil.NoSuchProcess:
            return {"ok": False, "error": f"PID {p} sudah tidak berjalan"}
        except psutil.AccessDenied:
            return {"ok": False, "error": f"Akses ditolak untuk menghentikan PID {p} (butuh hak admin)"}
        except Exception as e:
            return {"ok": False, "error": str(e)[:180]}
    filt = (name_filter or "").strip().lower()
    lim = max(1, min(60, int(limit or 25)))
    rows = []
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            nm = proc.info.get("name") or ""
            if filt and filt not in nm.lower():
                continue
            mem_mb = round((proc.info["memory_info"].rss if proc.info.get("memory_info") else 0) / (1024 * 1024), 1)
            rows.append({"pid": proc.info["pid"], "name": nm, "ram_mb": mem_mb})
        except Exception:
            pass
    rows.sort(key=lambda r: -r["ram_mb"])
    return {"ok": True, "total": len(rows), "processes": rows[:lim]}


def _memory_dir() -> Path:
    d = Path.home() / ".hermes" / "memories"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _run_memory(action: str = "list", target: str = "all", entry: str = "", match: str = "") -> dict[str, Any]:
    import memory_bridge
    act = (action or "list").strip().lower()
    tgt = (target or "all").strip().lower()
    if act in ("list", "read", "search"):
        items = memory_bridge.list_entries(scope=tgt, query=(match or entry or ""), limit=60)
        return {"ok": True, "count": len(items), "entries": items, "status": memory_bridge.get_status()}
    if act == "add":
        return memory_bridge.add_entry(entry or "", target=("bridge" if tgt == "all" else tgt), sync_hermes=(tgt in ("all", "bridge")))
    if act == "remove":
        return memory_bridge.remove_entry(entry_id="", match=(match or entry or ""), source=tgt)
    return {"ok": False, "error": f"action memori tidak dikenal: {act}"}


def _load_todos() -> list[dict[str, Any]]:
    if not _TODOS_FILE.is_file():
        return []
    try:
        d = json.loads(_TODOS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save_todos(items: list[dict[str, Any]]) -> None:
    try:
        import crashguard
        crashguard.atomic_write_json(_TODOS_FILE, items, indent=2)
    except Exception:
        _TODOS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_todo(action: str = "list", items: list | None = None, text: str = "", index: int = 0) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    todos = _load_todos()
    if act == "list":
        return {"ok": True, "items": todos}
    if act == "clear":
        _save_todos([])
        return {"ok": True, "items": []}
    if act == "set":
        new_list = []
        for it in (items or []):
            if isinstance(it, dict):
                t = str(it.get("text") or it.get("content") or "").strip()
                if t:
                    new_list.append({"text": t, "done": bool(it.get("done", False))})
            elif isinstance(it, str) and it.strip():
                new_list.append({"text": it.strip(), "done": False})
        _save_todos(new_list)
        return {"ok": True, "items": new_list}
    if act == "add":
        t = (text or "").strip()
        if not t:
            return {"ok": False, "error": "text kosong"}
        todos.append({"text": t, "done": False})
        _save_todos(todos)
        return {"ok": True, "items": todos}
    if act == "toggle":
        idx = int(index or 0) - 1
        if idx < 0 or idx >= len(todos):
            return {"ok": False, "error": f"index di luar batas (1..{len(todos)})"}
        todos[idx]["done"] = not bool(todos[idx].get("done"))
        _save_todos(todos)
        return {"ok": True, "items": todos}
    return {"ok": False, "error": f"action tidak dikenal: {act}"}


def _run_python_code(code: str, timeout_s: int = 20) -> dict[str, Any]:
    src = (code or "").strip()
    if not src:
        return {"ok": False, "error": "code kosong"}
    tmo = max(2, min(120, int(timeout_s or 20)))
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", src],
            cwd=str(_get_term_cwd()),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=tmo,
            env=env,
            creationflags=NO_WINDOW,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
            "stdout": (proc.stdout or "").lstrip("\ufeff")[-12000:],
            "stderr": (proc.stderr or "").lstrip("\ufeff")[-4000:],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Python timeout setelah {tmo}s"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_voice_note(text: str, voice: str = "", rate: str = "+0%", filename: str = "") -> dict[str, Any]:
    """Generate a natural voice note MP3 via edge-tts (with offline Windows SAPI fallback)."""
    spoken = (text or "").strip()
    if not spoken:
        return {"ok": False, "error": "Teks voice note kosong"}
    if len(spoken) > 4000:
        spoken = spoken[:4000]
    v_in = (voice or "").strip().lower()
    voice_map = {
        "": "id-ID-GadisNeural",
        "id": "id-ID-GadisNeural",
        "gadis": "id-ID-GadisNeural",
        "cewek": "id-ID-GadisNeural",
        "female": "id-ID-GadisNeural",
        "ardi": "id-ID-ArdiNeural",
        "cowok": "id-ID-ArdiNeural",
        "male": "id-ID-ArdiNeural",
        "en": "en-US-AriaNeural",
        "english": "en-US-AriaNeural",
    }
    chosen_voice = voice_map.get(v_in, voice.strip()) or "id-ID-GadisNeural"
    r_str = (rate or "+0%").strip()
    if not re.fullmatch(r"[+-]\d+%", r_str):
        r_str = "+0%"

    media_dir = HERE / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    try:
        cutoff = time.time() - 86400
        for old_v in media_dir.glob("voice_*.mp3"):
            if old_v.is_file() and old_v.stat().st_mtime < cutoff:
                old_v.unlink(missing_ok=True)
    except Exception:
        pass
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (filename or "").strip()).strip("_") or f"voice_{int(time.time())}.mp3"
    if not safe.lower().endswith((".mp3", ".wav")):
        safe += ".mp3"
    out_path = media_dir / safe

    # 1. Try edge-tts (natural Indonesian / multilingual neural voices)
    edge_err = ""
    try:
        import asyncio
        import edge_tts

        async def _synth():
            comm = edge_tts.Communicate(spoken, chosen_voice, rate=r_str)
            await comm.save(str(out_path))

        asyncio.run(_synth())
        if out_path.is_file() and out_path.stat().st_size > 200:
            p_posix = str(out_path).replace("\\", "/")
            return {
                "ok": True,
                "engine": "edge-tts",
                "voice": chosen_voice,
                "path": str(out_path),
                "media_line": f"MEDIA:{p_posix}",
                "size_kb": round(out_path.stat().st_size / 1024, 1),
            }
    except Exception as e:
        edge_err = str(e)[:180]

    # 2. Offline Windows SAPI fallback (+ optional ffmpeg conversion to mp3)
    try:
        wav_path = out_path.with_suffix(".wav")
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$txt = [Console]::In.ReadToEnd(); "
            f"$s.SetOutputToWaveFile('{str(wav_path).replace(chr(39), chr(39)*2)}'); "
            "$s.Speak($txt); $s.Dispose()"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            input=spoken, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=25, creationflags=NO_WINDOW,
        )
        if proc.returncode == 0 and wav_path.is_file() and wav_path.stat().st_size > 200:
            final_p = wav_path
            ff = shutil.which("ffmpeg")
            if ff and out_path.suffix.lower() == ".mp3":
                ff_proc = subprocess.run(
                    [ff, "-y", "-i", str(wav_path), "-codec:a", "libmp3lame", "-qscale:a", "4", str(out_path)],
                    capture_output=True, timeout=20, creationflags=NO_WINDOW,
                )
                if ff_proc.returncode == 0 and out_path.is_file():
                    wav_path.unlink(missing_ok=True)
                    final_p = out_path
            p_posix = str(final_p).replace("\\", "/")
            return {
                "ok": True,
                "engine": "windows-sapi",
                "voice": "system-default",
                "path": str(final_p),
                "media_line": f"MEDIA:{p_posix}",
                "size_kb": round(final_p.stat().st_size / 1024, 1),
            }
    except Exception as e2:
        return {"ok": False, "error": f"TTS gagal (edge: {edge_err}; sapi: {str(e2)[:120]})"}

    return {"ok": False, "error": edge_err or "Gagal membuat audio voice note"}


def _run_window_control(action: str = "list", title: str = "", pid: int = 0) -> dict[str, Any]:
    """List, focus, minimize, maximize, restore, or close visible Windows application windows."""
    import ctypes
    from ctypes import wintypes

    if os.name != "nt":
        return {"ok": False, "error": "Hanya didukung di Windows"}
    act = (action or "list").strip().lower()
    if act not in ("list", "focus", "minimize", "maximize", "restore", "close"):
        return {"ok": False, "error": "action tidak valid"}
    u32 = ctypes.windll.user32
    wins: list[dict[str, Any]] = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lp):
        try:
            if not u32.IsWindowVisible(hwnd):
                return True
            ln = u32.GetWindowTextLengthW(hwnd)
            if ln <= 0:
                return True
            buf = ctypes.create_unicode_buffer(ln + 1)
            u32.GetWindowTextW(hwnd, buf, ln + 1)
            txt = (buf.value or "").strip()
            if not txt:
                return True
            p = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            wins.append({"hwnd": int(hwnd), "pid": int(p.value), "title": txt[:140]})
        except Exception:
            pass
        return True

    u32.EnumWindows(EnumProc(_cb), 0)
    q = (title or "").strip().lower()
    matched = [
        w for w in wins
        if (not q or q in w["title"].lower()) and (not pid or w["pid"] == pid)
    ]
    if act == "list":
        return {"ok": True, "count": len(matched), "windows": matched[:35]}
    if not matched:
        return {"ok": False, "error": "jendela tidak ditemukan"}
    tgt = matched[0]
    hwnd = tgt["hwnd"]
    if act == "minimize":
        u32.ShowWindow(hwnd, 6)
    elif act == "maximize":
        u32.ShowWindow(hwnd, 3)
    elif act == "restore":
        u32.ShowWindow(hwnd, 9)
    elif act == "focus":
        u32.ShowWindow(hwnd, 9)
        u32.SetForegroundWindow(hwnd)
    elif act == "close":
        u32.PostMessageW(hwnd, 0x0010, 0, 0)
    return {"ok": True, "action": act, "window": tgt}


def _run_volume(action: str = "mute", steps: int = 5) -> dict[str, Any]:
    """Adjust Windows master audio volume or send media playback keys (play/pause/next/prev)."""
    import ctypes

    if os.name != "nt":
        return {"ok": False, "error": "Hanya didukung di Windows"}
    vk_map = {
        "mute": 0xAD,
        "down": 0xAE,
        "up": 0xAF,
        "next": 0xB0,
        "prev": 0xB1,
        "stop": 0xB2,
        "play_pause": 0xB3,
    }
    act = (action or "mute").strip().lower()
    if act not in vk_map:
        return {"ok": False, "error": f"action tidak dikenal: {act}"}
    vk = vk_map[act]
    n = max(1, min(50, int(steps or 5))) if act in ("up", "down") else 1
    u32 = ctypes.windll.user32
    for _ in range(n):
        u32.keybd_event(vk, 0, 0, 0)
        u32.keybd_event(vk, 0, 2, 0)
    return {"ok": True, "action": act, "steps": n}


_APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "kalkulator": "calc.exe",
    "explorer": "explorer.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
    "pwsh": "pwsh.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "snip": "SnippingTool.exe",
    "snipping": "SnippingTool.exe",
    "taskmgr": "taskmgr.exe",
    "settings": "ms-settings:",
    "pengaturan": "ms-settings:",
    "control": "control.exe",
    "terminal": "wt.exe",
    "wt": "wt.exe",
    "vscode": "code",
    "code": "code",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "brave": "brave.exe",
    "spotify": "spotify:",
    "whatsapp": "whatsapp:",
    "discord": "discord:",
    "obsidian": "obsidian://",
}


def _find_start_menu_shortcut(query: str) -> Path | None:
    q = query.strip().lower()
    if not q:
        return None
    dirs = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for base in dirs:
        if not base.is_dir():
            continue
        try:
            for lnk in base.rglob("*.lnk"):
                if q in lnk.stem.lower():
                    return lnk
        except Exception:
            continue
    return None


def _find_win_app_exe(name: str) -> str | None:
    """Resolve a Windows app executable via App Paths registry and common install directories."""
    if os.name != "nt" or not name:
        return None
    exe = name if name.lower().endswith(".exe") else f"{name}.exe"
    try:
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for sub in (
                rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}",
                rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{exe}",
            ):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        val, _ = winreg.QueryValueEx(k, "")
                        val = str(val or "").strip().strip('"')
                        if val and Path(val).is_file():
                            return val
                except OSError:
                    pass
    except Exception:
        pass
    low = exe.lower()
    common_rel = {
        "brave.exe": [r"BraveSoftware\Brave-Browser\Application\brave.exe"],
        "chrome.exe": [r"Google\Chrome\Application\chrome.exe"],
        "msedge.exe": [r"Microsoft\Edge\Application\msedge.exe"],
        "firefox.exe": [r"Mozilla Firefox\firefox.exe"],
        "code.exe": [r"Microsoft VS Code\Code.exe", r"Programs\Microsoft VS Code\Code.exe"],
        "obsidian.exe": [r"Programs\Obsidian\Obsidian.exe", r"Obsidian\Obsidian.exe"],
    }.get(low, [])
    roots = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""), os.environ.get("LocalAppData", "")]
    for rt in roots:
        if not rt:
            continue
        for rel in common_rel:
            cand = Path(rt) / rel
            if cand.is_file():
                return str(cand)
    return None


def _run_app_launch(target: str = "", args: str = "") -> dict[str, Any]:
    """Launch a Windows application by friendly name, alias, Start Menu shortcut, or executable path."""
    raw = (target or "").strip()
    if not raw:
        return {"ok": False, "error": "target aplikasi kosong"}
    mapped = _APP_ALIASES.get(raw.lower(), raw)
    extra = (args or "").strip()
    extra_parts = shlex.split(extra, posix=False) if extra else []
    extra_parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p for p in extra_parts]
    try:
        if mapped.startswith(("http://", "https://", "ms-settings:", "spotify:", "whatsapp:", "discord:", "obsidian://")):
            os.startfile(mapped)
            return {"ok": True, "launched": mapped, "kind": "uri"}
        p = _norm_path(mapped)
        if p.exists():
            cmd = [str(p)] + extra_parts
            if p.suffix.lower() in (".exe", ".cmd", ".bat"):
                subprocess.Popen(cmd, creationflags=NO_WINDOW)
            else:
                os.startfile(str(p))
            return {"ok": True, "launched": str(p), "args": extra_parts, "kind": "path"}
        found = shutil.which(mapped) or shutil.which(raw) or _find_win_app_exe(mapped) or _find_win_app_exe(raw)
        if found:
            subprocess.Popen([found] + extra_parts, creationflags=NO_WINDOW)
            return {"ok": True, "launched": found, "args": extra_parts, "kind": "exe"}
        lnk = _find_start_menu_shortcut(raw)
        if lnk is not None and not extra_parts:
            os.startfile(str(lnk))
            return {"ok": True, "launched": str(lnk), "kind": "shortcut"}
        if os.name == "nt":
            if extra_parts:
                ps_args = ", ".join("'" + a.replace("'", "''") + "'" for a in extra_parts)
                tgt_ps = mapped.replace("'", "''")
                subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", f"Start-Process '{tgt_ps}' -ArgumentList {ps_args}"],
                    creationflags=NO_WINDOW,
                )
            else:
                subprocess.Popen(["cmd.exe", "/d", "/c", "start", "", mapped], creationflags=NO_WINDOW)
            return {"ok": True, "launched": mapped, "args": extra_parts, "kind": "shell_start"}
        return {"ok": False, "error": f"aplikasi tidak ditemukan: {raw}"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_weather(location: str = "") -> dict[str, Any]:
    """Fetch live weather and 3-day forecast via wttr.in without needing an API key."""
    loc = (location or "").strip()
    url = f"https://wttr.in/{urllib.parse.quote(loc)}?format=j1"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        cur = (data.get("current_condition") or [{}])[0]
        area = (data.get("nearest_area") or [{}])[0]
        area_name = ((area.get("areaName") or [{}])[0]).get("value") or loc or "Lokasi saat ini"
        country = ((area.get("country") or [{}])[0]).get("value") or ""
        desc = ((cur.get("weatherDesc") or [{}])[0]).get("value") or ""
        forecast = []
        for day in (data.get("weather") or [])[:3]:
            forecast.append({
                "date": day.get("date"),
                "min_c": day.get("mintempC"),
                "max_c": day.get("maxtempC"),
                "avg_c": day.get("avgtempC"),
            })
        return {
            "ok": True,
            "location": f"{area_name}, {country}".strip(", "),
            "temp_c": cur.get("temp_C"),
            "feels_like_c": cur.get("FeelsLikeC"),
            "humidity_pct": cur.get("humidity"),
            "wind_kmph": cur.get("windspeedKmph"),
            "condition": desc,
            "forecast": forecast,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_qrcode(data: str = "", filename: str = "") -> dict[str, Any]:
    """Generate a high-contrast PNG QR code in media/ and return its MEDIA: path."""
    txt = (data or "").strip()
    if not txt:
        return {"ok": False, "error": "isi QR kosong"}
    try:
        import qrcode
    except Exception as e:
        return {"ok": False, "error": f"qrcode belum terpasang: {e}"}
    media_dir = HERE / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(filename).stem) if (filename or "").strip() else f"qr_{int(time.time())}"
    out_path = media_dir / f"{stem}.png"
    try:
        qr = qrcode.QRCode(border=2, box_size=10)
        qr.add_data(txt)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#0f172a", back_color="white")
        img.save(out_path)
        p_posix = str(out_path).replace("\\", "/")
        return {"ok": True, "path": str(out_path), "media_line": f"MEDIA:{p_posix}", "bytes": out_path.stat().st_size}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _run_ocr(path: str = "") -> dict[str, Any]:
    """Extract readable text from an image file offline using Windows WinRT OcrEngine."""
    import base64 as _b64

    if os.name != "nt":
        return {"ok": False, "error": "WinRT OCR hanya tersedia di Windows"}
    p = _norm_path(path)
    if not p.is_file():
        return {"ok": False, "error": f"file gambar tidak ditemukan: {p}"}
    tmp_png: Path | None = None
    scan_path = p
    try:
        if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".bmp"):
            from PIL import Image
            tmp_png = Path(tempfile.gettempdir()) / f"gwb_ocr_{int(time.time() * 1000)}.png"
            with Image.open(p) as im:
                im.convert("RGB").save(tmp_png, format="PNG")
            scan_path = tmp_png
        safe_path = str(scan_path.resolve()).replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime\n"
            "$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]\n"
            "$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]\n"
            "$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]\n"
            "function Await($op, $t) {\n"
            "  $m = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod } | Select-Object -First 1\n"
            "  $task = $m.MakeGenericMethod($t).Invoke($null, @($op))\n"
            "  $task.Wait() | Out-Null\n"
            "  return $task.Result\n"
            "}\n"
            f"$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_path}')) ([Windows.Storage.StorageFile])\n"
            "$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])\n"
            "$dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])\n"
            "$bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])\n"
            "$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()\n"
            "if (-not $eng) { $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US')) }\n"
            "$res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])\n"
            "$lines = @($res.Lines | ForEach-Object { $_.Text })\n"
            "Write-Output ([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes(($lines -join \"`n\"))))\n"
        )
        enc = _b64.b64encode(ps.encode("utf-16le")).decode("ascii")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-EncodedCommand", enc],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=25, creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stderr or "OCR gagal")[:240]}
        b64_line = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
        text = _b64.b64decode(b64_line).decode("utf-8", errors="replace") if b64_line else ""
        return {"ok": True, "path": str(p), "text": text[:12000], "line_count": len(text.splitlines()) if text else 0}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}
    finally:
        if tmp_png is not None:
            tmp_png.unlink(missing_ok=True)


def _run_media_tools(
    action: str = "probe",
    path: str = "",
    start: str = "",
    duration: str = "",
    width: int = 0,
    height: int = 0,
    fmt: str = "",
    out_name: str = "",
) -> dict[str, Any]:
    """Inspect, resize, convert, trim, extract MP3, make GIF, or compress local image/audio/video files."""
    p = _norm_path(path)
    if not p.is_file():
        return {"ok": False, "error": f"file tidak ditemukan: {p}"}
    act = (action or "probe").strip().lower()
    ext = p.suffix.lower()
    media_dir = HERE / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(out_name).stem) if (out_name or "").strip() else f"{p.stem}_{int(time.time())}"

    if act == "probe":
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico"):
            try:
                from PIL import Image
                with Image.open(p) as im:
                    return {"ok": True, "kind": "image", "width": im.width, "height": im.height, "format": im.format, "mode": im.mode, "size_kb": round(p.stat().st_size / 1024, 1)}
            except Exception as e:
                return {"ok": False, "error": str(e)[:180]}
        ffp = shutil.which("ffprobe")
        if not ffp:
            return {"ok": True, "kind": "file", "size_kb": round(p.stat().st_size / 1024, 1), "note": "ffprobe tidak ditemukan"}
        pr = subprocess.run(
            [ffp, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(p)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=NO_WINDOW,
        )
        if pr.returncode != 0:
            return {"ok": False, "error": (pr.stderr or "ffprobe gagal")[:200]}
        info = json.loads(pr.stdout or "{}")
        fmt_d = info.get("format") or {}
        streams = [
            {"type": s.get("codec_type"), "codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height")}
            for s in (info.get("streams") or [])
        ]
        return {"ok": True, "kind": "av", "duration_s": fmt_d.get("duration"), "size_kb": round(p.stat().st_size / 1024, 1), "streams": streams}

    if act in ("resize_image", "convert_image"):
        try:
            from PIL import Image
            tgt_fmt = (fmt or ("png" if act == "resize_image" else "jpg")).lower().lstrip(".")
            if tgt_fmt == "jpeg":
                tgt_fmt = "jpg"
            out_p = media_dir / f"{stem}.{tgt_fmt}"
            with Image.open(p) as im:
                if width > 0 or height > 0:
                    w = width if width > 0 else max(1, round(im.width * (height / max(1, im.height))))
                    h = height if height > 0 else max(1, round(im.height * (width / max(1, im.width))))
                    im = im.resize((w, h), Image.Resampling.LANCZOS)
                save_im = im.convert("RGB") if tgt_fmt == "jpg" else im
                pil_fmt = "JPEG" if tgt_fmt == "jpg" else tgt_fmt.upper()
                save_im.save(out_p, format=pil_fmt)
            p_posix = str(out_p).replace("\\", "/")
            return {"ok": True, "path": str(out_p), "media_line": f"MEDIA:{p_posix}", "size_kb": round(out_p.stat().st_size / 1024, 1)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    ff = shutil.which("ffmpeg")
    if not ff:
        return {"ok": False, "error": "ffmpeg tidak ditemukan"}
    cmd = [ff, "-y"]
    if (start or "").strip():
        cmd += ["-ss", start.strip()]
    cmd += ["-i", str(p)]
    if (duration or "").strip():
        cmd += ["-t", duration.strip()]
    if act == "to_mp3":
        out_p = media_dir / f"{stem}.mp3"
        cmd += ["-vn", "-codec:a", "libmp3lame", "-qscale:a", "3", str(out_p)]
    elif act == "to_gif":
        out_p = media_dir / f"{stem}.gif"
        scale_w = width if width > 0 else 480
        cmd += ["-vf", f"fps=12,scale={scale_w}:-1:flags=lanczos", str(out_p)]
    elif act == "compress":
        out_p = media_dir / f"{stem}.mp4"
        cmd += ["-vcodec", "libx264", "-crf", "28", "-preset", "veryfast", "-acodec", "aac", str(out_p)]
    elif act == "trim":
        out_p = media_dir / f"{stem}{ext or '.mp4'}"
        cmd += ["-c", "copy", str(out_p)]
    else:
        return {"ok": False, "error": f"action media tidak valid: {act}"}
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, creationflags=NO_WINDOW)
    if proc.returncode != 0 or not out_p.is_file():
        return {"ok": False, "error": (proc.stderr or "ffmpeg gagal")[-300:]}
    p_posix = str(out_p).replace("\\", "/")
    return {"ok": True, "path": str(out_p), "media_line": f"MEDIA:{p_posix}", "size_kb": round(out_p.stat().st_size / 1024, 1)}


def _run_network_info(action: str = "summary", host: str = "", port: int = 0) -> dict[str, Any]:
    """Inspect local network/Wi-Fi details, check public IP, ping a host, or test a TCP port."""
    import socket

    act = (action or "summary").strip().lower()
    if act == "summary":
        hostname = socket.gethostname()
        ips = []
        try:
            for res in socket.getaddrinfo(hostname, None, socket.AF_INET):
                ip = res[4][0]
                if ip not in ips and not ip.startswith("127."):
                    ips.append(ip)
        except Exception:
            pass
        wifi = {}
        if os.name == "nt":
            try:
                pr = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
                for line in (pr.stdout or "").splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        ks = k.strip().lower()
                        if ks in ("ssid", "state", "signal", "radio type", "receive rate (mbps)", "transmit rate (mbps)"):
                            wifi[ks] = v.strip()
            except Exception:
                pass
        return {"ok": True, "hostname": hostname, "local_ips": ips, "wifi": wifi}
    if act == "public_ip":
        try:
            with urllib.request.urlopen("https://api.ipify.org?format=json", timeout=6) as r:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
            return {"ok": True, "public_ip": d.get("ip")}
        except Exception as e:
            return {"ok": False, "error": str(e)[:180]}
    h = (host or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.:-]+", h):
        return {"ok": False, "error": "host tidak valid"}
    if act == "ping":
        args = ["ping", "-n" if os.name == "nt" else "-c", "3", h]
        pr = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=NO_WINDOW)
        return {"ok": pr.returncode == 0, "host": h, "output": (pr.stdout or pr.stderr or "")[-2000:]}
    if act == "port_check":
        if not (1 <= int(port or 0) <= 65535):
            return {"ok": False, "error": "port harus 1-65535"}
        t0 = time.perf_counter()
        try:
            with socket.create_connection((h, int(port)), timeout=3):
                return {"ok": True, "host": h, "port": int(port), "open": True, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
        except Exception as e:
            return {"ok": True, "host": h, "port": int(port), "open": False, "reason": str(e)[:120]}
    return {"ok": False, "error": f"action jaringan tidak valid: {act}"}


def _ps_run(script: str, timeout_s: int = 18) -> subprocess.CompletedProcess:
    full = "$OutputEncoding = [System.Text.Encoding]::UTF8; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8;\n" + script
    enc = base64.b64encode(full.encode("utf-16le")).decode("ascii")
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(3, min(120, int(timeout_s or 18))),
        creationflags=NO_WINDOW,
    )


def _ps_json(script: str, timeout_s: int = 18) -> dict[str, Any]:
    pr = _ps_run(script, timeout_s=timeout_s)
    out = (pr.stdout or "").strip()
    if pr.returncode != 0 and not out:
        return {"ok": False, "error": (pr.stderr or f"powershell rc={pr.returncode}").strip()[:400]}
    if not out:
        return {"ok": pr.returncode == 0, "data": None}
    try:
        return {"ok": pr.returncode == 0, "data": json.loads(out)}
    except Exception:
        return {"ok": pr.returncode == 0, "output": out[-3000:], "stderr": (pr.stderr or "")[-600:]}


def _run_services(action: str = "list", name: str = "", filt: str = "", limit: int = 40) -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": False, "error": "khusus Windows"}
    act = (action or "list").strip().lower()
    lim = max(1, min(120, int(limit or 40)))
    nm = (name or "").strip()
    flt = (filt or "").strip()
    if act == "list":
        f_esc = flt.replace("'", "''")
        where = f"| Where-Object {{ $_.Name -like '*{f_esc}*' -or $_.DisplayName -like '*{f_esc}*' }}" if flt else ""
        r = _ps_json(f"Get-Service {where} | Sort-Object Status,Name | Select-Object -First {lim} Name,DisplayName,@{{n='Status';e={{$_.Status.ToString()}}}},@{{n='StartType';e={{$_.StartType.ToString()}}}} | ConvertTo-Json -Compress")
        items = r.get("data") or []
        if isinstance(items, dict):
            items = [items]
        return {"ok": bool(r.get("ok")), "count": len(items), "services": items, "error": r.get("error")}
    if act in ("status", "start", "stop", "restart"):
        if not nm or not re.fullmatch(r"[A-Za-z0-9._\-$ ]{1,120}", nm):
            return {"ok": False, "error": "nama service tidak valid"}
        n_esc = nm.replace("'", "''")
        if act == "status":
            r = _ps_json(f"$s=Get-Service -Name '{n_esc}' -ErrorAction Stop; [pscustomobject]@{{Name=$s.Name;DisplayName=$s.DisplayName;Status=$s.Status.ToString();StartType=$s.StartType.ToString();CanStop=$s.CanStop}} | ConvertTo-Json -Compress")
            return {"ok": bool(r.get("ok")), "service": r.get("data"), "error": r.get("error")}
        cmd_map = {"start": "Start-Service", "stop": "Stop-Service", "restart": "Restart-Service"}
        r = _ps_json(f"{cmd_map[act]} -Name '{n_esc}' -ErrorAction Stop; $s=Get-Service -Name '{n_esc}'; [pscustomobject]@{{Name=$s.Name;Status=$s.Status.ToString()}} | ConvertTo-Json -Compress", timeout_s=25)
        if not r.get("ok") and not _is_admin() and "access" in str(r.get("error") or "").lower():
            r["hint"] = "Operasi service sistem ini memerlukan hak Admin (UAC); panggil gwb_privileges(action='request_admin') bila user menyetujui."
        return r
    if act == "tasks_list":
        f_esc = flt.replace("'", "''")
        where = f"| Where-Object {{ $_.TaskName -like '*{f_esc}*' -or $_.TaskPath -like '*{f_esc}*' }}" if flt else ""
        r = _ps_json(f"Get-ScheduledTask {where} | Select-Object -First {lim} TaskName,TaskPath,@{{n='State';e={{$_.State.ToString()}}}} | ConvertTo-Json -Compress")
        items = r.get("data") or []
        if isinstance(items, dict):
            items = [items]
        return {"ok": bool(r.get("ok")), "count": len(items), "tasks": items, "error": r.get("error")}
    if act == "task_run":
        if not nm:
            return {"ok": False, "error": "nama task wajib diisi"}
        pr = subprocess.run(["schtasks", "/Run", "/TN", nm], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
        return {"ok": pr.returncode == 0, "task": nm, "output": (pr.stdout or pr.stderr or "").strip()[:400]}
    return {"ok": False, "error": f"action service tidak valid: {act}"}


def _run_env_packages(action: str = "toolchains", name: str = "", value: str = "", query: str = "", pkg_id: str = "") -> dict[str, Any]:
    act = (action or "toolchains").strip().lower()
    if act == "env_list":
        flt = (query or name or "").strip().lower()
        items = {k: v for k, v in sorted(os.environ.items()) if not flt or flt in k.lower()}
        return {"ok": True, "count": len(items), "env": dict(list(items.items())[:80])}
    if act == "env_get":
        k = (name or "").strip()
        if not k:
            return {"ok": False, "error": "nama variabel wajib diisi"}
        return {"ok": True, "name": k, "value": os.environ.get(k), "exists": k in os.environ}
    if act == "env_set_user":
        if os.name != "nt" or not name.strip():
            return {"ok": False, "error": "nama variabel Windows wajib diisi"}
        k = name.strip()
        n_esc = k.replace("'", "''")
        v_esc = str(value or "").replace("'", "''")
        r = _ps_json(f"[Environment]::SetEnvironmentVariable('{n_esc}', '{v_esc}', 'User'); [pscustomobject]@{{name='{n_esc}';scope='User'}} | ConvertTo-Json -Compress")
        os.environ[k] = str(value or "")
        return r
    if act == "toolchains":
        tools_bin = ["python", "node", "npm", "git", "uv", "php", "composer", "docker", "winget", "ffmpeg", "ollama"]
        found = {}
        for t in tools_bin:
            p = shutil.which(t)
            if p:
                found[t] = p
        return {"ok": True, "toolchains": found, "python_venv": sys.executable}
    if act in ("winget_list", "winget_search", "winget_install", "winget_upgrade"):
        if not shutil.which("winget"):
            return {"ok": False, "error": "winget tidak tersedia"}
        args = ["winget"]
        q = (query or name or pkg_id or "").strip()
        pid = (pkg_id or name or "").strip()
        if act == "winget_list":
            args += ["list"] + ([q] if q else [])
        elif act == "winget_search":
            if not q:
                return {"ok": False, "error": "query pencarian winget wajib diisi"}
            args += ["search", q, "--accept-source-agreements"]
        elif act == "winget_install":
            if not pid:
                return {"ok": False, "error": "pkg_id winget wajib diisi"}
            args += ["install", "--id", pid, "--exact", "--accept-package-agreements", "--accept-source-agreements"]
        else:
            args += (["upgrade", "--id", pid, "--exact"] if pid else ["upgrade"]) + ["--accept-package-agreements", "--accept-source-agreements"]
        pr = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, creationflags=NO_WINDOW)
        lines = [ln for ln in (pr.stdout or pr.stderr or "").splitlines() if ln.strip() and not set(ln.strip()) <= set("-\\|/ ")]
        return {"ok": pr.returncode == 0, "returncode": pr.returncode, "output": "\n".join(lines[-50:])[:4000]}
    return {"ok": False, "error": f"action env/packages tidak valid: {act}"}


def _run_hardware_power(action: str = "summary", level: int = -1, plan: str = "") -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": False, "error": "khusus Windows"}
    act = (action or "summary").strip().lower()
    if act == "summary":
        r = _ps_json(
            "$cs=Get-CimInstance Win32_ComputerSystem; "
            "$gpu=@(Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion,@{n='VRAM_GB';e={[math]::Round($_.AdapterRAM/1GB,2)}}); "
            "$bat=Get-CimInstance Win32_Battery | Select-Object -First 1 EstimatedChargeRemaining,BatteryStatus; "
            "$d=@(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | Select-Object DeviceID,VolumeName,@{n='TotalGB';e={[math]::Round($_.Size/1GB,1)}},@{n='FreeGB';e={[math]::Round($_.FreeSpace/1GB,1)}}); "
            "[pscustomobject]@{manufacturer=$cs.Manufacturer;model=$cs.Model;gpus=$gpu;battery=$bat;disks=$d} | ConvertTo-Json -Compress -Depth 4"
        )
        return r
    if act == "disks":
        r = _ps_json("Get-PhysicalDisk | Select-Object FriendlyName,MediaType,HealthStatus,@{n='SizeGB';e={[math]::Round($_.Size/1GB,1)}} | ConvertTo-Json -Compress")
        return r
    if act == "battery":
        r = _ps_json("Get-CimInstance Win32_Battery | Select-Object Name,EstimatedChargeRemaining,EstimatedRunTime,BatteryStatus | ConvertTo-Json -Compress")
        return r
    if act == "brightness_get":
        return _ps_json("Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness | Select-Object CurrentBrightness,Levels | ConvertTo-Json -Compress")
    if act == "brightness_set":
        lvl = max(0, min(100, int(level if level >= 0 else 60)))
        return _ps_json(f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{lvl}); [pscustomobject]@{{brightness={lvl}}} | ConvertTo-Json -Compress")
    if act == "power_plans":
        pr = subprocess.run(["powercfg", "/list"], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, creationflags=NO_WINDOW)
        return {"ok": pr.returncode == 0, "plans": (pr.stdout or "").strip()[:1500]}
    if act == "power_plan_set":
        p = (plan or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{8,40}", p):
            return {"ok": False, "error": "GUID power plan tidak valid (ambil GUID via action='power_plans')"}
        pr = subprocess.run(["powercfg", "/setactive", p], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
        return {"ok": pr.returncode == 0, "guid": p, "stderr": (pr.stderr or "").strip()[:200]}
    if act == "audio_devices":
        return _ps_json("Get-PnpDevice -Class AudioEndpoint -Status OK | Select-Object FriendlyName,InstanceId | ConvertTo-Json -Compress")
    if act == "lock_screen":
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return {"ok": ok, "action": "lock_screen"}
    if act == "display_off":
        ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
        return {"ok": True, "action": "display_off"}
    return {"ok": False, "error": f"action hardware/power tidak valid: {act}"}


def _split_reg_path(raw: str) -> tuple[Any, str, str]:
    s = (raw or "").strip().replace("/", "\\")
    roots = {
        "HKCU": ("HKCU", winreg.HKEY_CURRENT_USER if winreg else None),
        "HKEY_CURRENT_USER": ("HKCU", winreg.HKEY_CURRENT_USER if winreg else None),
        "HKLM": ("HKLM", winreg.HKEY_LOCAL_MACHINE if winreg else None),
        "HKEY_LOCAL_MACHINE": ("HKLM", winreg.HKEY_LOCAL_MACHINE if winreg else None),
        "HKCR": ("HKCR", winreg.HKEY_CLASSES_ROOT if winreg else None),
        "HKEY_CLASSES_ROOT": ("HKCR", winreg.HKEY_CLASSES_ROOT if winreg else None),
        "HKU": ("HKU", winreg.HKEY_USERS if winreg else None),
    }
    head, _, sub = s.partition("\\")
    canon, hive = roots.get(head.upper(), ("", None))
    return hive, canon, sub


def _run_registry_startup(action: str = "startup_list", path: str = "", name: str = "", value: str = "", kind: str = "REG_SZ", log_name: str = "System", limit: int = 15) -> dict[str, Any]:
    if os.name != "nt" or not winreg:
        return {"ok": False, "error": "khusus Windows"}
    act = (action or "startup_list").strip().lower()
    if act in ("reg_list", "reg_get", "reg_set_user"):
        hive, canon, sub = _split_reg_path(path)
        if hive is None or not sub:
            return {"ok": False, "error": "path registry harus diawali HKCU\\... atau HKLM\\..."}
        if act == "reg_list":
            try:
                with winreg.OpenKey(hive, sub, 0, winreg.KEY_READ) as k:
                    nsub, nval, _ = winreg.QueryInfoKey(k)
                    subkeys = [winreg.EnumKey(k, i) for i in range(min(nsub, 60))]
                    vals = []
                    for i in range(min(nval, 60)):
                        vn, vv, vt = winreg.EnumValue(k, i)
                        vals.append({"name": vn or "(Default)", "type": vt, "value": str(vv)[:300]})
                    return {"ok": True, "path": f"{canon}\\{sub}", "subkeys": subkeys, "values": vals}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        if act == "reg_get":
            try:
                with winreg.OpenKey(hive, sub, 0, winreg.KEY_READ) as k:
                    vv, vt = winreg.QueryValueEx(k, name or "")
                    return {"ok": True, "path": f"{canon}\\{sub}", "name": name or "(Default)", "type": vt, "value": vv}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        if canon != "HKCU":
            return {"ok": False, "error": "penulisan registry langsung dibatasi aman ke HKCU\\... (lingkup user)"}
        try:
            k_type = {"REG_DWORD": winreg.REG_DWORD, "REG_EXPAND_SZ": winreg.REG_EXPAND_SZ}.get((kind or "").upper(), winreg.REG_SZ)
            val_obj: Any = int(value) if k_type == winreg.REG_DWORD else str(value or "")
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, name or "", 0, k_type, val_obj)
            return {"ok": True, "path": f"HKCU\\{sub}", "name": name, "value": val_obj}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    run_sub = r"Software\Microsoft\Windows\CurrentVersion\Run"
    if act == "startup_list":
        entries = []
        for lbl, h in (("HKCU", winreg.HKEY_CURRENT_USER), ("HKLM", winreg.HKEY_LOCAL_MACHINE)):
            try:
                with winreg.OpenKey(h, run_sub, 0, winreg.KEY_READ) as k:
                    _, nval, _ = winreg.QueryInfoKey(k)
                    for i in range(nval):
                        vn, vv, _ = winreg.EnumValue(k, i)
                        entries.append({"scope": lbl, "name": vn, "command": str(vv)})
            except Exception:
                pass
        st_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if st_dir.is_dir():
            for it in st_dir.iterdir():
                entries.append({"scope": "StartupFolder", "name": it.name, "command": str(it)})
        return {"ok": True, "count": len(entries), "startup": entries}
    if act == "startup_add":
        if not name.strip() or not value.strip():
            return {"ok": False, "error": "name dan value perintah startup wajib diisi"}
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, run_sub, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name.strip(), 0, winreg.REG_SZ, value.strip())
        return {"ok": True, "added": name.strip(), "command": value.strip()}
    if act == "startup_remove":
        if not name.strip():
            return {"ok": False, "error": "name startup yang dihapus wajib diisi"}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_sub, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name.strip())
            return {"ok": True, "removed": name.strip()}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if act == "event_logs":
        ln = "Application" if str(log_name).lower().startswith("app") else "System"
        lim = max(1, min(50, int(limit or 15)))
        r = _ps_json(f"Get-WinEvent -FilterHashtable @{{LogName='{ln}';Level=1,2,3}} -MaxEvents {lim} -ErrorAction SilentlyContinue | Select-Object @{{n='Time';e={{$_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss')}}}},LevelDisplayName,ProviderName,Id,@{{n='Msg';e={{($_.Message -replace '\\s+',' ').Substring(0,[Math]::Min(180,($_.Message -replace '\\s+',' ').Length))}}}} | ConvertTo-Json -Compress")
        items = r.get("data") or []
        if isinstance(items, dict):
            items = [items]
        return {"ok": True, "log_name": ln, "count": len(items), "events": items}
    return {"ok": False, "error": f"action registry/startup tidak valid: {act}"}


_VK_MAP = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "del": 0x2E, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def _run_input_control(action: str = "screen_size", x: int = 0, y: int = 0, delta: int = 0, keys: str = "", text: str = "") -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": False, "error": "khusus Windows"}
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    act = (action or "screen_size").strip().lower()
    if act == "screen_size":
        return {"ok": True, "width": u32.GetSystemMetrics(0), "height": u32.GetSystemMetrics(1)}
    if act == "mouse_pos":
        class _PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        pt = _PT()
        u32.GetCursorPos(ctypes.byref(pt))
        return {"ok": True, "x": pt.x, "y": pt.y}
    if act == "move":
        u32.SetCursorPos(int(x), int(y))
        return {"ok": True, "x": int(x), "y": int(y)}
    if act in ("click", "double_click", "right_click"):
        if x or y:
            u32.SetCursorPos(int(x), int(y))
            time.sleep(0.03)
        if act == "right_click":
            u32.mouse_event(0x0008, 0, 0, 0, 0)
            u32.mouse_event(0x0010, 0, 0, 0, 0)
        else:
            reps = 2 if act == "double_click" else 1
            for _ in range(reps):
                u32.mouse_event(0x0002, 0, 0, 0, 0)
                u32.mouse_event(0x0004, 0, 0, 0, 0)
                if reps > 1:
                    time.sleep(0.06)
        return {"ok": True, "action": act, "x": int(x), "y": int(y)}
    if act == "scroll":
        amt = int(delta or -240)
        u32.mouse_event(0x0800, 0, 0, amt, 0)
        return {"ok": True, "action": "scroll", "delta": amt}
    if act == "hotkey":
        parts = [p.strip().lower() for p in re.split(r"[+\s]+", keys or "") if p.strip()]
        if not parts:
            return {"ok": False, "error": "parameter keys wajib diisi (contoh: ctrl+c, alt+tab, win+e)"}
        vks = []
        for p in parts:
            if p in _VK_MAP:
                vks.append(_VK_MAP[p])
            elif len(p) == 1 and p.isalnum():
                vks.append(ord(p.upper()))
            else:
                return {"ok": False, "error": f"tombol tidak dikenal: {p}"}
        for vk in vks:
            u32.keybd_event(vk, 0, 0, 0)
            time.sleep(0.015)
        for vk in reversed(vks):
            u32.keybd_event(vk, 0, 0x0002, 0)
            time.sleep(0.015)
        return {"ok": True, "action": "hotkey", "keys": parts}
    if act == "type_text":
        txt = str(text or "")
        if not txt:
            return {"ok": False, "error": "text kosong"}
        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]
        class _INPUT(ctypes.Structure):
            class _U(ctypes.Union):
                _fields_ = [("ki", _KEYBDINPUT), ("_pad", ctypes.c_byte * 28)]
            _anonymous_ = ("_u",)
            _fields_ = [("type", ctypes.c_ulong), ("_u", _U)]
        arr = (_INPUT * (len(txt) * 2))()
        idx = 0
        for ch in txt:
            code = ord(ch)
            arr[idx].type = 1
            arr[idx].ki = _KEYBDINPUT(0, code, 0x0004, 0, 0)
            arr[idx + 1].type = 1
            arr[idx + 1].ki = _KEYBDINPUT(0, code, 0x0004 | 0x0002, 0, 0)
            idx += 2
        u32.SendInput(len(arr), arr, ctypes.sizeof(_INPUT))
        return {"ok": True, "action": "type_text", "chars": len(txt)}
    return {"ok": False, "error": f"action input tidak valid: {act}"}


def _run_git_repo(action: str = "status", repo_path: str = "", message: str = "", branch: str = "", limit: int = 12) -> dict[str, Any]:
    if not shutil.which("git"):
        return {"ok": False, "error": "git tidak terpasang di PATH"}
    rp = _norm_path(repo_path) if repo_path else _get_term_cwd()
    if not rp.is_dir():
        return {"ok": False, "error": f"folder repo tidak ditemukan: {rp}"}
    act = (action or "status").strip().lower()
    if act == "status":
        args = ["status", "-sb"]
    elif act == "log":
        args = ["log", f"-n{max(1, min(40, int(limit or 12)))}", "--oneline"]
    elif act == "diff":
        args = ["diff", "--stat"]
    elif act == "branches":
        args = ["branch", "-a"]
    elif act == "remotes":
        args = ["remote", "-v"]
    elif act == "pull":
        args = ["pull"]
    elif act == "push":
        args = ["push"] + ([branch.strip()] if branch.strip() else [])
    elif act == "checkout":
        if not branch.strip():
            return {"ok": False, "error": "nama branch wajib diisi"}
        args = ["checkout", branch.strip()]
    elif act == "commit":
        if not message.strip():
            return {"ok": False, "error": "pesan commit wajib diisi"}
        pr_a = subprocess.run(["git", "-C", str(rp), "add", "-A"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
        if pr_a.returncode != 0:
            return {"ok": False, "error": (pr_a.stderr or pr_a.stdout)[:400]}
        args = ["commit", "-m", message.strip()]
    else:
        return {"ok": False, "error": f"action git tidak valid: {act}"}
    pr = subprocess.run(["git", "-C", str(rp), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45, creationflags=NO_WINDOW)
    return {"ok": pr.returncode == 0, "repo": str(rp), "returncode": pr.returncode, "output": ((pr.stdout or "") + ("\n" + pr.stderr if pr.stderr else "")).strip()[:5000]}


def _run_archive_download(action: str = "list_zip", source: str = "", dest: str = "", url: str = "", filename: str = "") -> dict[str, Any]:
    act = (action or "list_zip").strip().lower()
    if act == "download":
        u = (url or source or "").strip()
        pr = urllib.parse.urlparse(u)
        if pr.scheme not in ("http", "https") or not pr.netloc:
            return {"ok": False, "error": "URL download harus http:// atau https://"}
        fname = Path(filename or Path(urllib.parse.unquote(pr.path)).name or "download.bin").name
        target = _norm_path(dest) if dest else (Path.home() / "Downloads" / fname)
        if target.is_dir():
            target = target / fname
        target.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(u, headers={"User-Agent": "Gemini-Web-Bridge/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(target, "wb") as fh:
            shutil.copyfileobj(resp, fh)
        return {"ok": True, "url": u, "path": str(target), "size_bytes": target.stat().st_size}
    src = _norm_path(source)
    if not src.exists():
        return {"ok": False, "error": f"sumber tidak ditemukan: {src}"}
    if act == "list_zip":
        with zipfile.ZipFile(src, "r") as zf:
            infos = [{"name": zi.filename, "size": zi.file_size} for zi in zf.infolist()[:120]]
        return {"ok": True, "path": str(src), "count": len(infos), "entries": infos}
    if act == "unzip":
        out_dir = _norm_path(dest) if dest else src.with_suffix("")
        out_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(src, "r") as zf:
            zf.extractall(out_dir)
            cnt = len(zf.namelist())
        return {"ok": True, "source": str(src), "dest": str(out_dir), "extracted": cnt}
    if act == "zip":
        dst = _norm_path(dest) if dest else src.with_suffix(".zip")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            out_zip = Path(shutil.make_archive(str(dst.with_suffix("")), "zip", str(src)))
        else:
            with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(src, arcname=src.name)
            out_zip = dst
        return {"ok": True, "source": str(src), "path": str(out_zip), "size_bytes": out_zip.stat().st_size}
    return {"ok": False, "error": f"action archive/download tidak valid: {act}"}


def _run_privileges(action: str = "status", target: str = "", args: str = "", command: str = "") -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": True, "is_admin": _is_admin(), "os": platform.system()}
    act = (action or "status").strip().lower()
    if act == "status":
        groups: list[str] = []
        integrity = "unknown"
        try:
            pr = subprocess.run(["whoami", "/groups", "/fo", "csv", "/nh"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW)
            for ln in (pr.stdout or "").splitlines():
                if "Administrators" in ln:
                    groups.append("Administrators")
                if "Mandatory Label\\" in ln:
                    integrity = ln.split(",")[0].strip('"')
        except Exception:
            pass
        return {
            "ok": True,
            "is_admin": _is_admin(),
            "user": os.environ.get("USERNAME") or "",
            "integrity_level": integrity,
            "in_admin_group": "Administrators" in groups,
            "note": "Saat is_admin=True seluruh aksi tool berjalan dengan hak Administrator. Saat is_admin=False, action='request_admin' akan memunculkan dialog UAC Windows resmi agar user memberi persetujuan.",
        }
    if act == "request_admin":
        if _is_admin() and not command.strip() and not target.strip():
            return {"ok": True, "already_admin": True, "is_admin": True}
        exe = (target or "").strip()
        cli = (args or "").strip()
        if command.strip() and not exe:
            enc = base64.b64encode(command.strip().encode("utf-16le")).decode("ascii")
            exe = "powershell.exe"
            cli = f"-NoProfile -ExecutionPolicy Bypass -EncodedCommand {enc}"
        elif not exe:
            tray_exe = HERE / "Gemini Web Bridge.exe"
            launch_cmd = (
                f"Start-Sleep -Milliseconds 350; Get-Process -Name 'Gemini Web Bridge' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue; "
                f"Start-Sleep -Milliseconds 500; Start-Process -FilePath '{tray_exe}' -ArgumentList '--tray' -WorkingDirectory '{HERE}'"
                if tray_exe.is_file()
                else f"Start-Process -FilePath '{sys.executable}' -ArgumentList '\"{HERE / 'tray_app.py'}\"' -WorkingDirectory '{HERE}'"
            )
            enc = base64.b64encode(launch_cmd.encode("utf-16le")).decode("ascii")
            exe = "powershell.exe"
            cli = f"-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -EncodedCommand {enc}"
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, cli or None, str(HERE), 1)
        ok = int(rc) > 32
        return {
            "ok": ok,
            "uac_prompt_launched": ok,
            "shell_rc": int(rc),
            "target": exe,
            "note": "Dialog UAC resmi Windows telah ditampilkan untuk konfirmasi Administrator." if ok else f"Gagal memicu dialog UAC (rc={rc}; mungkin dibatalkan pengguna).",
        }
    return {"ok": False, "error": f"action privileges tidak valid: {act}"}


LOCAL_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "gwb_list_dir",
            "description": "List folders and files in a local Windows directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path, e.g. C:\\ or user home folder"},
                    "limit": {"type": "integer", "description": "Max entries (default 60)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_read_file",
            "description": "Read a local file with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_write_file",
            "description": "Create, overwrite, or append text to a local file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "append": {"type": "boolean"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_edit_file",
            "description": "Surgically replace an exact block of text inside a local file (without rewriting the whole file).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "target": {"type": "string", "description": "Exact existing text to replace"},
                    "replacement": {"type": "string", "description": "New text to insert in place of target"},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_manage_file",
            "description": "Create folder (mkdir), move/rename, copy, inspect (info), or delete local files and directories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["mkdir", "move", "copy", "delete", "info"]},
                    "path": {"type": "string"},
                    "dest": {"type": "string", "description": "Destination path for move or copy"},
                },
                "required": ["action", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_search_files",
            "description": "Search filenames or text contents under a local folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "root": {"type": "string"},
                    "query": {"type": "string"},
                    "glob": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_run_cmd",
            "description": "Run a terminal command (PowerShell/CMD) on Windows with persistent cwd. Pass raw script/command directly (do NOT wrap in `powershell -Command`). Never use SendKeys on Notepad.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string", "description": "Optional starting folder; defaults to last active terminal cwd"},
                    "shell": {"type": "string", "enum": ["powershell", "cmd"], "description": "Terminal shell (default powershell)"},
                    "timeout_s": {"type": "integer", "description": "Timeout in seconds (2-120, default 30)"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_read_device",
            "description": "Read PC specifications (CPU, GPU, RAM, disk, OS, host).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_obsidian_search",
            "description": "Search notes in the user's local Obsidian vault (if configured).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "folder": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_obsidian_read",
            "description": "Read a markdown note from the Obsidian vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "note": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["note"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_obsidian_write",
            "description": "Write or append to a markdown note in the Obsidian vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "note": {"type": "string"},
                    "content": {"type": "string"},
                    "append": {"type": "boolean"},
                },
                "required": ["note", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_mcp_list",
            "description": "List configured MCP servers, or list tools exposed by one MCP server.",
            "parameters": {
                "type": "object",
                "properties": {"server": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_mcp_call",
            "description": "Invoke a tool on a configured local MCP server.",
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "tool": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["server", "tool"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_ask_hermes",
            "description": "Ask a question or delegate a local task to the user's Hermes Agent and receive its text answer (plus session_id for follow-ups).",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Clear question or task to send to Hermes Agent"},
                    "session_id": {"type": "string", "description": "Optional Hermes session_id from a previous call to continue the same conversation"},
                    "cwd": {"type": "string", "description": "Optional workspace folder"},
                    "timeout_s": {"type": "integer", "description": "Timeout in seconds (15-240, default 120)"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_web_search",
            "description": "Search the web via DuckDuckGo and return top results (title, url, snippet).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "description": "Max results (1-10, default 6)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_web_fetch",
            "description": "Fetch a webpage or JSON URL and extract clean readable text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": "integer", "description": "Max output chars (default 12000)"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_clipboard",
            "description": "Read or write text on the Windows clipboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "set"]},
                    "text": {"type": "string", "description": "Text to copy when action is set"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_screenshot",
            "description": "Capture a screenshot of the Windows desktop to a PNG file (returns path and MEDIA: line).",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Optional output filename"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_notify",
            "description": "Show a Windows desktop notification toast/balloon from Gemini Web Bridge.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_open",
            "description": "Open a URL in the default browser or open a local file/folder on Windows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "http(s) URL or local file/folder path"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_processes",
            "description": "List top Windows processes sorted by RAM usage, or safely terminate a specific PID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "kill"]},
                    "filter": {"type": "string", "description": "Optional process name filter"},
                    "pid": {"type": "integer", "description": "PID to terminate when action is kill"},
                    "limit": {"type": "integer", "description": "Max processes to return (default 25)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_memory",
            "description": "Search, list, add, or remove persistent long-term memory across Gemini Web Bridge, Hermes (~/.hermes/memories), and Obsidian vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "read", "search", "add", "remove"]},
                    "target": {"type": "string", "enum": ["all", "bridge", "memory", "user", "obsidian"]},
                    "entry": {"type": "string", "description": "Memory text to save"},
                    "match": {"type": "string", "description": "Search keyword or substring to remove"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_todo",
            "description": "Manage a persistent task checklist (list, set, add, toggle 1-based index, clear).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "set", "add", "toggle", "clear"]},
                    "text": {"type": "string"},
                    "index": {"type": "integer", "description": "1-based index to toggle"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "done": {"type": "boolean"},
                            },
                        },
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_python",
            "description": "Run a Python code snippet using the bridge virtual environment and return stdout/stderr.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "timeout_s": {"type": "integer", "description": "Timeout in seconds (2-60, default 20)"},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_voice_note",
            "description": "Generate a natural speech voice note audio file (.mp3) from text (supports Indonesian voices 'gadis'/'ardi', English 'en', or Edge TTS voice name) and return a playable MEDIA: line.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Spoken message text for the voice note"},
                    "voice": {"type": "string", "description": "Optional voice: 'gadis' (default Indonesian female), 'ardi' (Indonesian male), 'en', or full voice ID"},
                    "rate": {"type": "string", "description": "Optional speed adjustment like '+10%' or '-10%'"},
                    "filename": {"type": "string", "description": "Optional output mp3 filename"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_window_control",
            "description": "List, focus, minimize, maximize, restore, or close open desktop windows by title or PID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "focus", "minimize", "maximize", "restore", "close"]},
                    "title": {"type": "string", "description": "Substring of window title"},
                    "pid": {"type": "integer", "description": "Optional process PID"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_volume",
            "description": "Control Windows master audio volume or media playback (mute, up, down, play_pause, next, prev, stop).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["mute", "up", "down", "play_pause", "next", "prev", "stop"]},
                    "steps": {"type": "integer", "description": "Volume steps (each step = 2%, default 5) for up/down"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_app_launch",
            "description": "Open any Windows app by friendly name/alias (calc, notepad, vscode, spotify, settings, terminal, chrome, etc.) or Start Menu shortcut.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "App name, alias, URI (e.g. ms-settings:), or path"},
                    "args": {"type": "string", "description": "Optional CLI argument"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_weather",
            "description": "Get current weather and 3-day forecast for a city/location without requiring an API key.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "City name (e.g. Jakarta) or empty for auto location"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_qrcode",
            "description": "Generate a QR code PNG image for any text or URL and return its MEDIA: path for inline preview.",
            "parameters": {
                "type": "object",
                "properties": {
                    "data": {"type": "string", "description": "Text or URL to encode in the QR code"},
                    "filename": {"type": "string", "description": "Optional output filename"},
                },
                "required": ["data"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_ocr",
            "description": "Extract text offline from a local image or screenshot using Windows OCR.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to image file (.png, .jpg, .webp, etc.)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_media_tools",
            "description": "Inspect media metadata (probe), resize/convert images, or trim/to_mp3/to_gif/compress audio & video files (returns MEDIA: line).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["probe", "resize_image", "convert_image", "trim", "to_mp3", "to_gif", "compress"]},
                    "path": {"type": "string"},
                    "start": {"type": "string", "description": "Optional start timestamp (e.g. 00:00:05)"},
                    "duration": {"type": "string", "description": "Optional duration seconds (e.g. 10)"},
                    "width": {"type": "integer"},
                    "height": {"type": "integer"},
                    "format": {"type": "string", "description": "Output image format (png, jpg, webp)"},
                    "out_name": {"type": "string"},
                },
                "required": ["action", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_network_info",
            "description": "Inspect Wi-Fi SSID/signal/local IP (summary), get public IP (public_ip), ping a host, or check TCP port.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["summary", "public_ip", "ping", "port_check"]},
                    "host": {"type": "string"},
                    "port": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_services",
            "description": "Inspect and manage Windows Services (list/status/start/stop/restart) and Scheduled Tasks (tasks_list/task_run).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "status", "start", "stop", "restart", "tasks_list", "task_run"]},
                    "name": {"type": "string", "description": "Service or Scheduled Task name"},
                    "filter": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_env_packages",
            "description": "Manage Windows environment variables (env_list/env_get/env_set_user), inspect toolchains, and search/list/install/upgrade packages via winget.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["toolchains", "env_list", "env_get", "env_set_user", "winget_list", "winget_search", "winget_install", "winget_upgrade"]},
                    "name": {"type": "string"},
                    "value": {"type": "string"},
                    "query": {"type": "string"},
                    "pkg_id": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_hardware_power",
            "description": "Inspect GPU/disks/battery, get/set display brightness (0-100), inspect/set Windows power plans, list audio devices, lock screen, or turn off display.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["summary", "disks", "battery", "brightness_get", "brightness_set", "power_plans", "power_plan_set", "audio_devices", "lock_screen", "display_off"]},
                    "level": {"type": "integer", "description": "Brightness level 0-100"},
                    "plan": {"type": "string", "description": "Power plan GUID"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_registry_startup",
            "description": "Read Windows Registry keys (HKCU/HKLM), write HKCU user keys, list/add/remove Windows Startup apps, and inspect recent System/Application Event Log errors.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["startup_list", "startup_add", "startup_remove", "reg_list", "reg_get", "reg_set_user", "event_logs"]},
                    "path": {"type": "string"},
                    "name": {"type": "string"},
                    "value": {"type": "string"},
                    "kind": {"type": "string", "enum": ["REG_SZ", "REG_DWORD", "REG_EXPAND_SZ"]},
                    "log_name": {"type": "string", "enum": ["System", "Application"]},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_input_control",
            "description": "Control desktop mouse and keyboard via documented Windows user32 API (screen_size, mouse_pos, move, click, double_click, right_click, scroll, hotkey, type_text).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["screen_size", "mouse_pos", "move", "click", "double_click", "right_click", "scroll", "hotkey", "type_text"]},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "delta": {"type": "integer"},
                    "keys": {"type": "string", "description": "Hotkey combo e.g. ctrl+c, alt+tab, win+e"},
                    "text": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_git_repo",
            "description": "Run structured Git operations (status, log, diff, branches, remotes, pull, commit, push, checkout) directly on a local repository folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "log", "diff", "branches", "remotes", "pull", "commit", "push", "checkout"]},
                    "repo_path": {"type": "string"},
                    "message": {"type": "string"},
                    "branch": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_archive_download",
            "description": "Download files over HTTP/HTTPS or create/list/extract local .zip archives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["download", "zip", "unzip", "list_zip"]},
                    "source": {"type": "string"},
                    "dest": {"type": "string"},
                    "url": {"type": "string"},
                    "filename": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gwb_privileges",
            "description": "Check Windows privilege/Administrator status or trigger an official Windows UAC elevation consent prompt (ShellExecute runas) for Admin launch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "request_admin"]},
                    "target": {"type": "string", "description": "Optional executable path for UAC prompt (defaults to Gemini Web Bridge)"},
                    "args": {"type": "string"},
                    "command": {"type": "string", "description": "Optional PowerShell command to run in an elevated UAC prompt"},
                },
                "required": ["action"],
            },
        },
    },
]

LOCAL_TOOL_NAMES = {t["function"]["name"] for t in LOCAL_TOOL_SCHEMAS}


def execute(name: str, args: dict[str, Any], device_reader=None) -> dict[str, Any]:
    if name == "gwb_list_dir":
        return _run_list_dir(str(args.get("path") or "C:\\"), int(args.get("limit") or 60))
    if name == "gwb_read_file":
        return _run_read_file(str(args.get("path") or ""), int(args.get("start_line") or 1), int(args.get("end_line") or 200))
    if name == "gwb_write_file":
        return _run_write_file(str(args.get("path") or ""), str(args.get("content") or ""), bool(args.get("append", False)))
    if name == "gwb_edit_file":
        return _run_edit_file(
            str(args.get("path") or ""),
            str(args.get("target") or ""),
            str(args.get("replacement") or ""),
            bool(args.get("replace_all", False)),
        )
    if name == "gwb_manage_file":
        return _run_manage_file(str(args.get("action") or ""), str(args.get("path") or ""), str(args.get("dest") or ""))
    if name == "gwb_search_files":
        return _run_search_files(str(args.get("root") or str(Path.home())), str(args.get("query") or ""), str(args.get("glob") or "*"))
    if name == "gwb_run_cmd":
        return _run_cmd(
            str(args.get("command") or ""),
            str(args.get("cwd") or ""),
            int(args.get("timeout_s") or 30),
            str(args.get("shell") or "powershell"),
        )
    if name == "gwb_read_device":
        return device_reader() if callable(device_reader) else default_device_reader()
    if name == "gwb_obsidian_search":
        return _run_obsidian_search(str(args.get("query") or ""), str(args.get("folder") or ""))
    if name == "gwb_obsidian_read":
        return _run_obsidian_read(str(args.get("note") or ""), int(args.get("start_line") or 1), int(args.get("end_line") or 250))
    if name == "gwb_obsidian_write":
        return _run_obsidian_write(str(args.get("note") or ""), str(args.get("content") or ""), bool(args.get("append", True)))
    if name == "gwb_mcp_list":
        return _run_mcp_list(str(args.get("server") or ""))
    if name == "gwb_mcp_call":
        a = args.get("arguments")
        return _run_mcp_call(str(args.get("server") or ""), str(args.get("tool") or ""), a if isinstance(a, dict) else {})
    if name == "gwb_ask_hermes":
        return ask_hermes(
            str(args.get("question") or ""),
            str(args.get("session_id") or ""),
            str(args.get("cwd") or ""),
            int(args.get("timeout_s") or 120),
        )
    if name == "gwb_web_search":
        return _run_web_search(str(args.get("query") or ""), int(args.get("limit") or 6))
    if name == "gwb_web_fetch":
        return _run_web_fetch(str(args.get("url") or ""), int(args.get("max_chars") or 12000))
    if name == "gwb_clipboard":
        return _run_clipboard(str(args.get("action") or "get"), str(args.get("text") or ""))
    if name == "gwb_screenshot":
        return _run_screenshot(str(args.get("filename") or ""))
    if name == "gwb_notify":
        return _run_notify(str(args.get("title") or "Gemini Web Bridge"), str(args.get("message") or ""))
    if name == "gwb_open":
        return _run_open(str(args.get("target") or ""))
    if name == "gwb_processes":
        return _run_processes(str(args.get("action") or "list"), str(args.get("filter") or ""), int(args.get("pid") or 0), int(args.get("limit") or 25))
    if name == "gwb_memory":
        return _run_memory(str(args.get("action") or "list"), str(args.get("target") or "memory"), str(args.get("entry") or ""), str(args.get("match") or ""))
    if name == "gwb_todo":
        its = args.get("items")
        return _run_todo(str(args.get("action") or "list"), its if isinstance(its, list) else None, str(args.get("text") or ""), int(args.get("index") or 0))
    if name == "gwb_python":
        return _run_python_code(str(args.get("code") or ""), int(args.get("timeout_s") or 20))
    if name == "gwb_voice_note":
        return _run_voice_note(
            str(args.get("text") or ""),
            str(args.get("voice") or ""),
            str(args.get("rate") or "+0%"),
            str(args.get("filename") or ""),
        )
    if name == "gwb_window_control":
        return _run_window_control(str(args.get("action") or "list"), str(args.get("title") or ""), int(args.get("pid") or 0))
    if name == "gwb_volume":
        return _run_volume(str(args.get("action") or "mute"), int(args.get("steps") or 5))
    if name == "gwb_app_launch":
        return _run_app_launch(str(args.get("target") or ""), str(args.get("args") or ""))
    if name == "gwb_weather":
        return _run_weather(str(args.get("location") or ""))
    if name == "gwb_qrcode":
        return _run_qrcode(str(args.get("data") or ""), str(args.get("filename") or ""))
    if name == "gwb_ocr":
        return _run_ocr(str(args.get("path") or ""))
    if name == "gwb_media_tools":
        return _run_media_tools(
            str(args.get("action") or "probe"),
            str(args.get("path") or ""),
            str(args.get("start") or ""),
            str(args.get("duration") or ""),
            int(args.get("width") or 0),
            int(args.get("height") or 0),
            str(args.get("format") or ""),
            str(args.get("out_name") or ""),
        )
    if name == "gwb_network_info":
        return _run_network_info(str(args.get("action") or "summary"), str(args.get("host") or ""), int(args.get("port") or 0))
    if name == "gwb_services":
        return _run_services(str(args.get("action") or "list"), str(args.get("name") or ""), str(args.get("filter") or ""), int(args.get("limit") or 40))
    if name == "gwb_env_packages":
        return _run_env_packages(str(args.get("action") or "toolchains"), str(args.get("name") or ""), str(args.get("value") or ""), str(args.get("query") or ""), str(args.get("pkg_id") or ""))
    if name == "gwb_hardware_power":
        return _run_hardware_power(str(args.get("action") or "summary"), int(args.get("level") if args.get("level") is not None else -1), str(args.get("plan") or ""))
    if name == "gwb_registry_startup":
        return _run_registry_startup(str(args.get("action") or "startup_list"), str(args.get("path") or ""), str(args.get("name") or ""), str(args.get("value") or ""), str(args.get("kind") or "REG_SZ"), str(args.get("log_name") or "System"), int(args.get("limit") or 15))
    if name == "gwb_input_control":
        return _run_input_control(str(args.get("action") or "screen_size"), int(args.get("x") or 0), int(args.get("y") or 0), int(args.get("delta") or 0), str(args.get("keys") or ""), str(args.get("text") or ""))
    if name == "gwb_git_repo":
        return _run_git_repo(str(args.get("action") or "status"), str(args.get("repo_path") or ""), str(args.get("message") or ""), str(args.get("branch") or ""), int(args.get("limit") or 12))
    if name == "gwb_archive_download":
        return _run_archive_download(str(args.get("action") or "list_zip"), str(args.get("source") or ""), str(args.get("dest") or ""), str(args.get("url") or ""), str(args.get("filename") or ""))
    if name == "gwb_privileges":
        return _run_privileges(str(args.get("action") or "status"), str(args.get("target") or ""), str(args.get("args") or ""), str(args.get("command") or ""))
    return {"error": f"unknown bridge tool: {name}"}

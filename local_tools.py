"""Built-in local filesystem, terminal, Obsidian vault, and MCP tools for direct Bridge chat."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
MCP_BRIDGE_FILE = HERE / "mcp_servers.json"

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "brave-profile", "webview-data"}
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_TERM_LOCK = threading.Lock()
_TERM_CWD: Path = Path.home()
_HERMES_LOCK = threading.Lock()
_HERMES_INFLIGHT = 0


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
                    if isinstance(cfg, dict) and cfg.get("enabled", True):
                        servers[str(name)] = {"source": "hermes", **cfg}
            elif isinstance(raw, list):
                for cfg in raw:
                    if isinstance(cfg, dict) and cfg.get("name"):
                        servers[str(cfg["name"])] = {"source": "hermes", **cfg}
        except Exception:
            pass
    return servers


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
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return {"path": str(p), "error": str(e)}
    lines = text.splitlines()
    s = max(1, int(start_line or 1))
    e = max(s, min(len(lines), int(end_line or (s + 199))))
    snippet = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    if len(snippet) > 16000:
        snippet = snippet[:16000] + "\n...(truncated)"
    return {"path": str(p), "total_lines": len(lines), "range": f"{s}-{e}", "content": snippet}


def _run_write_file(path: str, content: str, append: bool = False) -> dict[str, Any]:
    p = _norm_path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with open(p, mode, encoding="utf-8") as fh:
            fh.write(content)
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
    try:
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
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
                p.unlink()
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
    base_cwd = _norm_path(cwd) if (cwd or "").strip() else _get_term_cwd()
    if not base_cwd.exists() or not base_cwd.is_dir():
        base_cwd = _get_term_cwd()
    workdir = str(base_cwd)
    t = max(2, min(120, int(timeout_s or 30)))
    sh = (shell or "powershell").strip().lower()
    marker = "__GWB_CWD__:"
    if os.name == "nt":
        if sh == "cmd":
            wrapped = f'chcp 65001>nul & ({cmd_text}) & set "__GWB_EC=%ERRORLEVEL%" & echo {marker}%CD% & exit /b %__GWB_EC%'
            shell_cmd = ["cmd.exe", "/d", "/s", "/c", wrapped]
        else:
            sh = "powershell"
            wrapped = (
                "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                f"{cmd_text}\n"
                "$__gwb_ec = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } elseif (-not $?) { 1 } else { 0 }\n"
                f"Write-Output ('{marker}' + (Get-Location).Path)\n"
                "exit $__gwb_ec"
            )
            shell_cmd = ["powershell", "-NoProfile", "-Command", wrapped]
    else:
        sh = "sh"
        wrapped = f"{cmd_text}\n__gwb_ec=$?\nprintf '\\n{marker}%s\\n' \"$PWD\"\nexit $__gwb_ec"
        shell_cmd = ["/bin/sh", "-lc", wrapped]

    t0 = time.perf_counter()
    try:
        res = subprocess.run(
            shell_cmd,
            cwd=workdir,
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
        out = "\n".join(clean_lines)[-8000:]
        err = (res.stderr or "")[-4000:]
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


def _run_obsidian_search(query: str, folder: str = "", limit: int = 15) -> dict[str, Any]:
    if not VAULT_DIR.exists():
        return {"error": "Obsidian vault tidak ditemukan"}
    base = VAULT_DIR / folder if folder else VAULT_DIR
    if not base.exists():
        return {"error": f"folder tidak ditemukan: {folder}"}
    q = (query or "").strip().lower()
    lim = max(1, min(50, int(limit or 15)))
    hits: list[dict[str, Any]] = []
    for p in base.rglob("*.md"):
        rel = p.relative_to(VAULT_DIR).as_posix()
        if q in rel.lower():
            hits.append({"note": rel, "match": "title"})
        elif q:
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
                pos = txt.lower().find(q)
                if pos >= 0:
                    hits.append({"note": rel, "snippet": txt[max(0, pos - 50):pos + 160].strip()})
            except Exception:
                pass
        if len(hits) >= lim:
            break
    return {"vault": str(VAULT_DIR), "query": query, "count": len(hits), "results": hits}


def _run_obsidian_read(note: str, start_line: int = 1, end_line: int = 250) -> dict[str, Any]:
    if not VAULT_DIR.exists():
        return {"error": "Obsidian vault tidak ditemukan"}
    rel = (note or "").strip().lstrip("/\\")
    if not rel:
        return {"error": "nama note wajib diisi"}
    target = (VAULT_DIR / rel).resolve()
    if VAULT_DIR.resolve() not in target.parents and target != VAULT_DIR.resolve():
        return {"error": "path di luar vault ditolak"}
    if not target.exists() and not rel.endswith(".md"):
        alt = (VAULT_DIR / f"{rel}.md").resolve()
        if alt.exists():
            target = alt
    if not target.exists():
        # fallback search by filename stem
        stem = Path(rel).stem.lower()
        found = next((p for p in VAULT_DIR.rglob("*.md") if p.stem.lower() == stem), None)
        if not found:
            return {"error": f"note tidak ditemukan: {note}"}
        target = found
    return _run_read_file(str(target), start_line=start_line, end_line=end_line)


def _run_obsidian_write(note: str, content: str, append: bool = True) -> dict[str, Any]:
    if not VAULT_DIR.exists():
        return {"error": "Obsidian vault tidak ditemukan"}
    rel = (note or "").strip().lstrip("/\\")
    if not rel:
        return {"error": "nama note wajib diisi"}
    if not rel.endswith(".md"):
        rel += ".md"
    target = (VAULT_DIR / rel).resolve()
    if VAULT_DIR.resolve() not in target.parents:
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


def ask_hermes(question: str, session_id: str = "", cwd: str = "", timeout_s: int = 120) -> dict[str, Any]:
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
    qfile = None
    try:
        timeout = max(15, min(240, int(timeout_s or 120)))
        work_dir = _norm_path(cwd) if cwd else _get_term_cwd()
        if not work_dir.is_dir():
            work_dir = Path.home()

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", prefix="gwb-hq-", delete=False) as tf:
            tf.write(q)
            qfile = tf.name

        cmd = [
            exe, "chat",
            "--query-file", qfile,
            "--oneshot", "-Q",
            "--format", "text",
            "--max-turns", "6",
            "--run-budget", str(max(10, timeout - 8)),
        ]
        sid = (session_id or "").strip()
        if sid:
            cmd.extend(["--resume", sid])

        env = os.environ.copy()
        env["GWB_FROM_BRIDGE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=NO_WINDOW,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        m_sid = re.search(r"session_id:\s*([^\s]+)", err)
        new_sid = m_sid.group(1) if m_sid else sid
        if proc.returncode != 0 and not out:
            return {
                "ok": False,
                "error": (err.splitlines()[-1] if err else f"hermes keluar rc={proc.returncode}")[:240],
                "returncode": proc.returncode,
                "session_id": new_sid,
                "ms": ms,
            }
        return {
            "ok": True,
            "answer": out or "(Hermes mengembalikan jawaban kosong)",
            "session_id": new_sid,
            "returncode": proc.returncode,
            "ms": ms,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Hermes timeout setelah {timeout_s} detik", "ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:240], "ms": round((time.perf_counter() - t0) * 1000, 1)}
    finally:
        with _HERMES_LOCK:
            _HERMES_INFLIGHT = max(0, _HERMES_INFLIGHT - 1)
        if qfile:
            try:
                Path(qfile).unlink(missing_ok=True)
            except Exception:
                pass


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
            "description": "Run a terminal command (PowerShell or CMD) on this Windows PC with persistent working directory across calls.",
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
            "description": "Search notes in the user's Obsidian vault (Hermes Memmory).",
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
        return device_reader() if callable(device_reader) else {"error": "device reader unavailable"}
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
    return {"error": f"unknown bridge tool: {name}"}

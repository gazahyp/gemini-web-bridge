"""Auto-detect Hermes installations/profiles and sync Gemini-Web providers + models.

Managed blocks are recognised by:
  - rotating provider: `base_url: http://127.0.0.1:<port>/v1` (`gemini-web`)
  - per-account provider: `base_url: http://127.0.0.1:<port>/a/<akun>/v1` (`gemini-web-<akun>`)
Other providers in Hermes config.yaml are never touched.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

_SYNC_LOCK = threading.Lock()

DEFAULT_MODELS = [
    "gemini-web-auto",
    "gemini-web-hydrogen",
    "gemini-web-neon",
]

_last_key: tuple | None = None
_status: dict = {
    "detected": False,
    "homes": [],
    "configs": [],
    "providers": [],
    "models": list(DEFAULT_MODELS),
    "last_sync": 0.0,
    "error": None,
}


def hermes_health() -> dict:
    homes = _candidate_homes()
    return {
        "detected": bool(_status.get("detected")),
        "homes": len(homes),
        "configs": len(_status.get("configs") or []),
        "last_sync": float(_status.get("last_sync") or 0.0),
    }


def _slug(prefix: str) -> str:
    if not isinstance(prefix, str):
        return "akun"
    return re.sub(r"[^a-z0-9-]+", "-", prefix[:64].lower()).strip("-") or "akun"


def _norm_models(models: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in (models or DEFAULT_MODELS):
        s = (m or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out or list(DEFAULT_MODELS)


def _candidate_homes() -> list[Path]:
    raw: list[Path] = []
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        raw.append(Path(os.path.expandvars(os.path.expanduser(env_home))))
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        raw.append(Path(local) / "hermes")
    else:
        raw.append(Path.home() / "AppData" / "Local" / "hermes")
    roaming = os.environ.get("APPDATA", "").strip()
    if roaming:
        raw.append(Path(roaming) / "hermes")
    raw.append(Path.home() / ".hermes")

    seen: set[str] = set()
    uniq: list[Path] = []
    for p in raw:
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def _is_real_home(root: Path, allow_stub: bool = False) -> bool:
    if not root.is_dir():
        return False
    if (root / "hermes-agent").is_dir() or (root / "sessions").is_dir() or (root / "profiles").is_dir():
        return True
    cfg = root / "config.yaml"
    if cfg.is_file():
        if allow_stub:
            return True
        try:
            if re.search(r"^providers:\s*$", cfg.read_text(encoding="utf-8", errors="ignore"), re.M):
                return True
        except OSError:
            pass
    return False


def discover_targets() -> tuple[list[Path], list[Path]]:
    """Return (hermes_homes, config_yaml_paths) detected on this system."""
    cands = _candidate_homes()
    homes = [h for h in cands if _is_real_home(h, allow_stub=False)]
    if not homes:
        homes = [h for h in cands if _is_real_home(h, allow_stub=True)]

    configs: list[Path] = []
    seen_cfg: set[str] = set()

    def _add_cfg(p: Path):
        try:
            k = str(p.resolve()).lower()
        except OSError:
            k = str(p).lower()
        if k not in seen_cfg:
            seen_cfg.add(k)
            configs.append(p)

    for h in homes:
        main_cfg = h / "config.yaml"
        if main_cfg.is_file() or (h / "hermes-agent").is_dir() or (h / "sessions").is_dir():
            _add_cfg(main_cfg)
        prof_dir = h / "profiles"
        if prof_dir.is_dir():
            for pcfg in sorted(prof_dir.glob("*/config.yaml")):
                if pcfg.is_file():
                    _add_cfg(pcfg)
    return homes, configs


def _root_env_for(cfg_path: Path) -> Path:
    parent = cfg_path.parent
    if parent.parent.name == "profiles":
        root_env = parent.parent.parent / ".env"
        if root_env.exists() or not (parent / ".env").exists():
            return root_env
    return parent / ".env"


def _ensure_key_env(cfg_path: Path, log=print) -> str:
    """Return an API key_env name guaranteed to exist in Hermes .env."""
    candidates = [cfg_path.parent / ".env"]
    root_env = _root_env_for(cfg_path)
    if root_env not in candidates:
        candidates.append(root_env)

    for env_path in candidates:
        if env_path.is_file():
            try:
                txt = env_path.read_text(encoding="utf-8", errors="ignore")
                if re.search(r"(?m)^HERMES_CUSTOM_9ROUTER_API_KEY=", txt):
                    return "HERMES_CUSTOM_9ROUTER_API_KEY"
                if re.search(r"(?m)^HERMES_CUSTOM_GEMINI_WEB_API_KEY=", txt):
                    return "HERMES_CUSTOM_GEMINI_WEB_API_KEY"
            except OSError:
                pass

    target_env = root_env
    try:
        target_env.parent.mkdir(parents=True, exist_ok=True)
        existing = target_env.read_text(encoding="utf-8", errors="ignore") if target_env.is_file() else ""
        if not re.search(r"(?m)^HERMES_CUSTOM_GEMINI_WEB_API_KEY=", existing):
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            with open(target_env, "a", encoding="utf-8") as fh:
                fh.write(f"{sep}HERMES_CUSTOM_GEMINI_WEB_API_KEY=gemini-web-bridge\n")
            log(f"hermes_sync: menambahkan HERMES_CUSTOM_GEMINI_WEB_API_KEY ke {target_env}")
    except OSError as e:
        log(f"hermes_sync: gagal menulis {target_env}: {e}")
    return "HERMES_CUSTOM_GEMINI_WEB_API_KEY"


def _provider_block(pid: str, display_name: str, base_url: str, key_env: str, model_ids: list[str]) -> str:
    default_m = "gemini-web-neon" if "gemini-web-neon" in model_ids else model_ids[0]
    out = (
        f"  {pid}:\n"
        f"    name: {display_name}\n"
        f"    base_url: {base_url}\n"
        f"    key_env: {key_env}\n"
        f"    api_mode: chat_completions\n"
        f"    model: {default_m}\n"
        f"    discover_models: false\n"
        f"    models:\n"
    )
    return out + "".join(f"      {m}: {{}}\n" for m in model_ids)


def _rotating_block(port: int, key_env: str, model_ids: list[str]) -> str:
    return _provider_block(
        "gemini-web",
        "Gemini-Web (rotasi)",
        f"http://127.0.0.1:{port}/v1",
        key_env,
        model_ids,
    )


def _account_block(prefix: str, port: int, key_env: str, model_ids: list[str]) -> str:
    return _provider_block(
        f"gemini-web-{_slug(prefix)}",
        f"Gemini-Web ({prefix})",
        f"http://127.0.0.1:{port}/a/{prefix}/v1",
        key_env,
        model_ids,
    )


def _extract_provider_ids(blocks: list[str], port: int) -> list[str]:
    rot_marker = f"127.0.0.1:{port}/v1"
    acct_marker = f"127.0.0.1:{port}/a/"
    ids: list[str] = []
    for b in blocks:
        if rot_marker in b or acct_marker in b or b.startswith(("  gemini-web:\n", "  gemini-web:\r\n")):
            first = b.splitlines()[0].strip().rstrip(":")
            if first:
                ids.append(first)
    return ids


def _sync_mcp_section(text: str, bridge_dir: Path | None = None) -> str:
    """Ensure Hermes config.yaml registers `gemini_web_bridge` MCP server for direct device/PC tools."""
    bdir = bridge_dir or Path(__file__).resolve().parent
    mcp_script = bdir / "gwb_mcp.py"
    if not mcp_script.is_file():
        return text
    venv_py = bdir / ".venv" / "Scripts" / "python.exe"
    py_exe = str(venv_py if venv_py.is_file() else Path(sys.executable))
    block = (
        "  gemini_web_bridge:\n"
        f"    command: {py_exe}\n"
        "    args:\n"
        f"    - {mcp_script}\n"
        "    enabled: true\n"
    )
    m = re.search(r"^mcp_servers:\s*\n", text, re.M)
    if not m:
        if text and not text.endswith("\n"):
            text += "\n"
        return text + "mcp_servers:\n" + block
    start = m.end()
    nxt = re.search(r"^\S", text[start:], re.M)
    end = start + nxt.start() if nxt else len(text)
    section = text[start:end]
    blocks = [b for b in re.split(r"(?m)^(?=  \S)", section) if b]
    kept = [b for b in blocks if not b.startswith("  gemini_web_bridge:")]
    new_section = "".join([block, *kept])
    if new_section and not new_section.endswith("\n"):
        new_section += "\n"
    return text[:start] + new_section + text[end:]


def _sync_file(cfg_path: Path, prefixes: list[str], port: int, model_ids: list[str], log=print) -> tuple[bool, list[str]]:
    key_env = _ensure_key_env(cfg_path, log=log)
    existed = cfg_path.is_file()
    try:
        raw_text = cfg_path.read_text(encoding="utf-8") if existed else ""
    except OSError as e:
        log(f"hermes_sync read error ({cfg_path}): {e!r}")
        return False, []
    eol = "\r\n" if "\r\n" in raw_text else "\n"
    text = raw_text.replace("\r\n", "\n")

    m = re.search(r"^providers:\s*\n", text, re.M)
    if not m:
        if text and not text.endswith("\n"):
            text += "\n"
        if text and not text.endswith("\n\n"):
            text += "\n"
        text += "providers:\n"
        m = re.search(r"^providers:\s*\n", text, re.M)

    start = m.end()
    nxt = re.search(r"^\S", text[start:], re.M)
    end = start + nxt.start() if nxt else len(text)
    section = text[start:end]

    blocks = [b for b in re.split(r"(?m)^(?=  \S)", section) if b]
    rot_marker = f"127.0.0.1:{port}/v1"
    acct_marker = f"127.0.0.1:{port}/a/"

    def _is_rot(b: str) -> bool:
        return b.startswith("  gemini-web:\n") or rot_marker in b

    def _is_acct(b: str) -> bool:
        return acct_marker in b

    old_rot_idx = next((i for i, b in enumerate(blocks) if _is_rot(b)), None)
    old_first_acct_idx = next((i for i, b in enumerate(blocks) if _is_acct(b)), None)

    rot_block = _rotating_block(port, key_env, model_ids)
    if prefixes:
        kept = [b for b in blocks if not _is_rot(b) and not _is_acct(b)]
        managed = [rot_block] + [_account_block(p, port, key_env, model_ids) for p in prefixes]
    else:
        # Startup before accounts are reported: add/update rotating provider, keep existing per-account blocks
        existing_acct = [b for b in blocks if _is_acct(b)]
        kept = [b for b in blocks if not _is_rot(b) and not _is_acct(b)]
        managed = [rot_block] + existing_acct

    # Find insertion slot: preserve original position, or right after gemini-router, or at end
    insert_before = old_rot_idx if old_rot_idx is not None else old_first_acct_idx
    if insert_before is not None:
        anchor = next((b for b in blocks[insert_before:] if b in kept), None)
        idx = kept.index(anchor) if anchor is not None else len(kept)
    else:
        router_idx = next((i + 1 for i, b in enumerate(kept) if b.startswith("  gemini-router:\n")), None)
        idx = router_idx if router_idx is not None else len(kept)

    final_blocks = kept[:idx] + managed + kept[idx:]
    new_section = "".join(final_blocks)
    if new_section and not new_section.endswith("\n"):
        new_section += "\n"
    new_text = text[:start] + new_section + text[end:]
    new_text = _sync_mcp_section(new_text)
    if eol == "\r\n":
        new_text = new_text.replace("\n", "\r\n")

    provider_ids = _extract_provider_ids(final_blocks, port)
    if existed and new_text == raw_text:
        return False, provider_ids

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if existed:
        bak = cfg_path.with_name(f"config.yaml.bak-gwsync-{time.strftime('%Y%m%d')}")
        try:
            if not bak.exists():
                shutil.copy2(cfg_path, bak)
        except OSError as e:
            log(f"hermes_sync backup warning ({cfg_path}): {e!r}")
    tmp = cfg_path.with_suffix(".yaml.gwsync.tmp")
    for attempt in range(6):
        try:
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(tmp, cfg_path)
            break
        except (PermissionError, OSError) as e:
            if attempt >= 5:
                # Fallback direct in-place write if another Windows process temporarily prevents replace
                try:
                    cfg_path.write_text(new_text, encoding="utf-8")
                except OSError as write_err:
                    log(f"hermes_sync write error ({cfg_path}): {write_err!r}")
                    return False, []
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                break
            if not isinstance(e, PermissionError):
                log(f"hermes_sync temp write retry ({cfg_path}): {e!r}")
            time.sleep(0.08 * (attempt + 1))
    return True, provider_ids


def sync(
    prefixes: list[str] | None = None,
    port: int = 38480,
    log=print,
    models: list[str] | None = None,
    force: bool = False,
) -> dict:
    """Auto-detect Hermes configs and sync `gemini-web` + per-account providers & models."""
    with _SYNC_LOCK:
        global _last_key, _status
        safe_port = port if (isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535) else 38480
        clean_prefixes = list(dict.fromkeys(p.strip() for p in (prefixes or []) if isinstance(p, str) and p.strip()))
        model_ids = _norm_models(models)

        homes, configs = discover_targets()
        key = (tuple(clean_prefixes), safe_port, tuple(model_ids), tuple(str(p) for p in configs))
        if not force and key == _last_key and _status.get("last_sync"):
            return dict(_status)

        if not configs:
            _last_key = key
            _status = {
                "detected": False,
                "homes": [str(h) for h in homes],
                "configs": [],
                "providers": [],
                "models": model_ids,
                "last_sync": time.time(),
                "changed": False,
                "error": None,
            }
            return dict(_status)

        any_changed = False
        all_providers: list[str] = []
        errors: list[str] = []
        for cfg in configs:
            try:
                changed, pids = _sync_file(cfg, clean_prefixes, safe_port, model_ids, log=log)
                any_changed = any_changed or changed
                for pid in pids:
                    if pid not in all_providers:
                        all_providers.append(pid)
            except Exception as e:
                errors.append(f"{cfg.name}: {e}")
                log(f"hermes_sync error ({cfg}): {e!r}")

        _last_key = key
        _status = {
            "detected": True,
            "homes": [str(h) for h in homes],
            "configs": [str(c) for c in configs],
            "providers": all_providers,
            "models": model_ids,
            "last_sync": time.time(),
            "changed": any_changed,
            "error": "; ".join(errors) if errors else None,
        }
        if any_changed:
            acct_info = ", ".join(clean_prefixes) if clean_prefixes else "rotasi"
            log(f"hermes_sync: {len(configs)} config diperbarui ({len(all_providers)} provider, {len(model_ids)} model) -> {acct_info}")
        return dict(_status)


def get_status() -> dict:
    if not _status.get("last_sync"):
        homes, configs = discover_targets()
        return {
            **_status,
            "detected": bool(configs),
            "homes": [str(h) for h in homes],
            "configs": [str(c) for c in configs],
        }
    return dict(_status)

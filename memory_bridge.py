"""Unified persistent memory bridge for Gemini Web Bridge, Hermes memories, and Obsidian."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MEMORY_FILE = HERE / "bridge_memory.json"
HERMES_MEM_DIR = Path.home() / ".hermes" / "memories"
_LOCK = threading.Lock()
_OBS_CACHE: dict[str, Any] = {"ts": 0.0, "vault": "", "notes": []}

_SECRET_PAT = re.compile(
    r"(?:gwb-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|password\s*[:=]\s*\S+|token\s*[:=]\s*\S{12,})",
    re.I,
)
_AUTO_REM_PAT = re.compile(
    r"^(?:tolong\s+)?(?:ingat(?:\s+baik-baik)?|jangan\s+lupa|catat(?:\s+ya)?|mulai\s+sekarang\s+(?:selalu|jangan)|remember(?:\s+that)?|always\s+remember)\b[\s:,-]*(.+)",
    re.I | re.S,
)


def _atomic_write(path: Path, data: Any) -> None:
    try:
        import crashguard
        crashguard.atomic_write_json(path, data, indent=2)
    except Exception:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)


def _obsidian_vault() -> Path | None:
    env_v = os.environ.get("OBSIDIAN_VAULT", "").strip()
    if env_v:
        p = Path(os.path.expandvars(os.path.expanduser(env_v)))
        if p.is_dir():
            return p
    cand = Path.home() / "Documents" / "Hermes Memmory"
    if cand.is_dir():
        return cand
    obs_cfg = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "obsidian" / "obsidian.json"
    if obs_cfg.is_file():
        try:
            d = json.loads(obs_cfg.read_text(encoding="utf-8"))
            vaults = d.get("vaults") or {}
            best = max(vaults.values(), key=lambda x: int(x.get("ts") or 0), default=None)
            if best and best.get("path"):
                vp = Path(best["path"])
                if vp.is_dir():
                    return vp
        except Exception:
            pass
    return None


def _load_bridge_items() -> list[dict[str, Any]]:
    for p in (MEMORY_FILE, MEMORY_FILE.with_suffix(".json.bak")):
        if not p.is_file():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            if isinstance(items, list):
                return [x for x in items if isinstance(x, dict) and str(x.get("text") or "").strip()]
        except Exception:
            continue
    return []


def _save_bridge_items(items: list[dict[str, Any]]) -> None:
    _atomic_write(MEMORY_FILE, {"version": 1, "items": items[-150:]})


def _read_hermes_file(fname: str) -> list[str]:
    fp = HERMES_MEM_DIR / fname
    if not fp.is_file():
        return []
    try:
        raw = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if "\n§\n" in raw or "\r\n§\r\n" in raw:
        parts = re.split(r"\r?\n§\r?\n", raw)
        return [s.strip() for s in parts if s.strip()]
    return [ln.strip() for ln in raw.splitlines() if ln.strip()]


def _write_hermes_file(fname: str, items: list[str]) -> Path:
    HERMES_MEM_DIR.mkdir(parents=True, exist_ok=True)
    fp = HERMES_MEM_DIR / fname
    fp.write_text("\n§\n".join(items) + ("\n" if items else ""), encoding="utf-8")
    return fp


def _scan_obsidian_notes(force: bool = False) -> tuple[str, list[dict[str, Any]]]:
    vp = _obsidian_vault()
    if vp is None:
        return "", []
    now = time.time()
    v_str = str(vp)
    if not force and _OBS_CACHE["vault"] == v_str and now - _OBS_CACHE["ts"] < 60.0:
        return v_str, _OBS_CACHE["notes"]
    notes: list[dict[str, Any]] = []
    targets: list[Path] = []
    for fixed in ("Dashboard.md", "README.md"):
        p = vp / fixed
        if p.is_file():
            targets.append(p)
    for sub in ("01 Projects", "02 Areas", "03 Resources/Claude Memory", "03 Resources/External Memory", "00 Inbox"):
        sd = vp / sub
        if not sd.is_dir():
            continue
        try:
            for p in sorted(sd.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:40]:
                if p.name.lower() == "readme.md":
                    continue
                targets.append(p)
        except OSError:
            continue
    seen: set[Path] = set()
    for p in targets[:90]:
        if p in seen:
            continue
        seen.add(p)
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
            rel = p.relative_to(vp).as_posix()
            # strip YAML frontmatter for compact excerpt
            body = re.sub(r"\A---[\s\S]*?---\s*", "", txt, count=1).strip()
            snippet = " ".join(body.split())[:340]
            notes.append({
                "id": "obs:" + rel,
                "source": "obsidian",
                "title": p.stem,
                "rel": rel,
                "text": f"[{p.stem}] ({rel}): {snippet}",
                "body": body[:900],
                "ts": p.stat().st_mtime,
            })
        except Exception:
            continue
    _OBS_CACHE["ts"] = now
    _OBS_CACHE["vault"] = v_str
    _OBS_CACHE["notes"] = notes
    return v_str, notes


def _clean_memory_text(text: str) -> str:
    txt = " ".join(str(text or "").split()).strip()
    if not txt:
        return ""
    if _SECRET_PAT.search(txt):
        return _SECRET_PAT.sub("[REDACTED_SECRET]", txt)
    return txt[:1200]


def list_entries(scope: str = "all", query: str = "", limit: int = 80) -> list[dict[str, Any]]:
    sc = (scope or "all").strip().lower()
    q = (query or "").strip().lower()
    out: list[dict[str, Any]] = []
    if sc in ("all", "bridge"):
        for it in reversed(_load_bridge_items()):
            out.append({
                "id": it.get("id") or "",
                "source": "bridge",
                "tag": it.get("tag") or "",
                "text": str(it.get("text") or ""),
                "ts": float(it.get("ts") or 0),
                "auto": bool(it.get("auto")),
            })
    if sc in ("all", "hermes", "memory"):
        for idx, txt in enumerate(_read_hermes_file("MEMORY.md")):
            out.append({"id": f"mem:{idx}", "source": "hermes", "tag": "MEMORY", "text": txt, "ts": 0.0, "auto": False})
    if sc in ("all", "hermes", "user"):
        for idx, txt in enumerate(_read_hermes_file("USER.md")):
            out.append({"id": f"usr:{idx}", "source": "user", "tag": "USER", "text": txt, "ts": 0.0, "auto": False})
    if sc in ("all", "obsidian"):
        _, notes = _scan_obsidian_notes()
        for n in notes[:25]:
            out.append({"id": n["id"], "source": "obsidian", "tag": n["title"], "text": n["text"], "ts": n["ts"], "auto": False})
    if q:
        toks = [t for t in re.split(r"\W+", q) if len(t) >= 2]
        if toks:
            out = [e for e in out if any(t in e["text"].lower() or t in str(e.get("tag", "")).lower() for t in toks)]
    return out[:max(1, min(200, int(limit or 80)))]


def add_entry(text: str, target: str = "bridge", tag: str = "", sync_hermes: bool = False, auto: bool = False) -> dict[str, Any]:
    clean = _clean_memory_text(text)
    if not clean:
        return {"ok": False, "error": "isi memori kosong"}
    tgt = (target or "bridge").strip().lower()
    saved_to: list[str] = []
    with _LOCK:
        if tgt in ("bridge", "all", "hermes"):
            items = _load_bridge_items()
            low = clean.lower()
            existing = next((x for x in items if str(x.get("text") or "").strip().lower() == low), None)
            if existing is None:
                entry = {
                    "id": uuid.uuid4().hex[:10],
                    "ts": time.time(),
                    "tag": str(tag or "").strip()[:32],
                    "text": clean,
                    "auto": bool(auto),
                }
                items.append(entry)
                _save_bridge_items(items)
            saved_to.append("bridge")
        if tgt in ("memory", "all", "hermes") or (sync_hermes and tgt == "bridge"):
            h_items = _read_hermes_file("MEMORY.md")
            if clean not in h_items:
                h_items.append(clean)
                _write_hermes_file("MEMORY.md", h_items)
            saved_to.append("MEMORY.md")
        if tgt == "user":
            u_items = _read_hermes_file("USER.md")
            if clean not in u_items:
                u_items.append(clean)
                _write_hermes_file("USER.md", u_items)
            saved_to.append("USER.md")
    return {"ok": True, "text": clean, "saved_to": saved_to, "status": get_status()}


def remove_entry(entry_id: str = "", match: str = "", source: str = "all") -> dict[str, Any]:
    eid = (entry_id or "").strip()
    m = (match or "").strip().lower()
    if not eid and not m:
        return {"ok": False, "error": "id atau kata kunci memori wajib diisi"}
    removed = 0
    src = (source or "all").strip().lower()
    with _LOCK:
        if src in ("all", "bridge"):
            items = _load_bridge_items()
            kept = [x for x in items if not ((eid and x.get("id") == eid) or (m and m in str(x.get("text") or "").lower()))]
            if len(kept) != len(items):
                removed += len(items) - len(kept)
                _save_bridge_items(kept)
        if src in ("all", "hermes", "memory"):
            h_items = _read_hermes_file("MEMORY.md")
            if eid.startswith("mem:") and eid[4:].isdigit():
                idx = int(eid[4:])
                kept_h = [v for i, v in enumerate(h_items) if i != idx]
            elif m:
                kept_h = [v for v in h_items if m not in v.lower()]
            else:
                kept_h = h_items
            if len(kept_h) != len(h_items):
                removed += len(h_items) - len(kept_h)
                _write_hermes_file("MEMORY.md", kept_h)
        if src in ("all", "hermes", "user"):
            u_items = _read_hermes_file("USER.md")
            if eid.startswith("usr:") and eid[4:].isdigit():
                idx = int(eid[4:])
                kept_u = [v for i, v in enumerate(u_items) if i != idx]
            elif m:
                kept_u = [v for v in u_items if m not in v.lower()]
            else:
                kept_u = u_items
            if len(kept_u) != len(u_items):
                removed += len(u_items) - len(kept_u)
                _write_hermes_file("USER.md", kept_u)
    return {"ok": True, "removed": removed, "status": get_status()}


def maybe_auto_remember(user_text: str, source: str = "tab") -> dict[str, Any] | None:
    raw = " ".join(str(user_text or "").split()).strip()
    if not raw or len(raw) > 500:
        return None
    m = _AUTO_REM_PAT.match(raw)
    if not m:
        return None
    fact = m.group(1).strip(" .,:;")
    if len(fact) < 6:
        return None
    return add_entry(fact, target="bridge", tag=source, sync_hermes=True, auto=True)


def build_prompt_context(user_text: str = "", max_chars: int = 1350) -> str:
    """Build compact persistent memory block relevant to the current user request."""
    user_items = _read_hermes_file("USER.md")
    mem_items = _read_hermes_file("MEMORY.md")
    bridge_items = [str(x.get("text") or "").strip() for x in _load_bridge_items()]
    tokens = {t for t in re.findall(r"[A-Za-z0-9_]{3,}", (user_text or "").lower())}

    def _rank(texts: list[str], limit: int) -> list[str]:
        if not texts:
            return []
        scored = []
        for idx, t in enumerate(texts):
            low = t.lower()
            hits = sum(1 for tok in tokens if tok in low)
            scored.append((hits, idx, t))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored[:limit]]

    lines: list[str] = []
    for u in _rank(user_items, 4):
        lines.append(f"- [User] {u[:240]}")
    for b in _rank(bridge_items, 5):
        lines.append(f"- [Bridge] {b[:240]}")
    for m in _rank(mem_items, 4):
        if any(m.lower() in ln.lower() for ln in lines):
            continue
        lines.append(f"- [Hermes] {m[:240]}")

    _, obs_notes = _scan_obsidian_notes()
    if obs_notes and tokens:
        obs_hits: list[tuple[int, dict[str, Any]]] = []
        for n in obs_notes:
            hay = (n["title"] + " " + n["rel"] + " " + n["body"]).lower()
            sc = sum(2 if tok in n["title"].lower() else 1 for tok in tokens if tok in hay)
            if sc > 0:
                obs_hits.append((sc, n))
        obs_hits.sort(key=lambda x: x[0], reverse=True)
        for _sc, n in obs_hits[:2]:
            lines.append(f"- [Obsidian {n['rel']}] {n['body'][:260].replace(chr(10), ' ')}")

    if not lines:
        return ""
    out = "# PERSISTENT MEMORY\n" + "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars - 3].rstrip() + "..."
    return out


def get_status(enabled: bool = True) -> dict[str, Any]:
    bridge_items = _load_bridge_items()
    mem_items = _read_hermes_file("MEMORY.md")
    user_items = _read_hermes_file("USER.md")
    v_str, obs_notes = _scan_obsidian_notes()
    recent = [
        {"id": x.get("id"), "source": "bridge", "tag": x.get("tag") or "", "text": x.get("text"), "ts": x.get("ts"), "auto": bool(x.get("auto"))}
        for x in reversed(bridge_items[-20:])
    ]
    for i, t in enumerate(reversed(mem_items[-10:])):
        idx = len(mem_items) - 1 - i
        recent.append({"id": f"mem:{idx}", "source": "hermes", "tag": "MEMORY", "text": t, "ts": 0.0, "auto": False})
    for i, t in enumerate(reversed(user_items[-6:])):
        idx = len(user_items) - 1 - i
        recent.append({"id": f"usr:{idx}", "source": "user", "tag": "USER", "text": t, "ts": 0.0, "auto": False})
    return {
        "enabled": bool(enabled),
        "bridge_count": len(bridge_items),
        "hermes_count": len(mem_items),
        "user_count": len(user_items),
        "obsidian_detected": bool(v_str),
        "obsidian_vault": v_str,
        "obsidian_count": len(obs_notes),
        "total": len(bridge_items) + len(mem_items) + len(user_items),
        "items": recent[:40],
    }

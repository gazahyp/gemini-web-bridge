"""Unified Obsidian-style persistent memory bridge (PARA folders, [[Wikilinks]], backlinks, Hermes & Bridge)."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import uuid
import webbrowser
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MEMORY_FILE = HERE / "bridge_memory.json"
HERMES_MEM_DIR = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / "memories"
_LOCK = threading.Lock()
_OBS_CACHE: dict[str, Any] = {"ts": 0.0, "vault": "", "notes": [], "backlinks": {}}

_SECRET_PAT = re.compile(
    r"(?:gwb-[A-Za-z0-9_-]{16,}|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|xox[bap]-[A-Za-z0-9-]{16,}|Bearer\s+[A-Za-z0-9._-]{16,}|(?:password|api[_-]?key)\s*[:=]\s*\S+|token\s*[:=]\s*\S{12,})",
    re.I,
)
_AUTO_REM_PAT = re.compile(
    r"^(?:tolong\s+)?(?:ingat(?:\s+baik-baik)?|jangan\s+lupa|catat(?:\s+ya)?|mulai\s+sekarang\s+(?:selalu|jangan)|remember(?:\s+that)?|always\s+remember)\b[\s:,-]*(.+)",
    re.I | re.S,
)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_TAG_RE = re.compile(r"(?:^|\s)(#[A-Za-z0-9_/-]{2,32})")
_PARA_MAP = {
    "00 Inbox": "Inbox",
    "01 Projects": "Project",
    "02 Areas": "Area",
    "03 Resources": "Resource",
    "04 Archives": "Archive",
}


def redact_secrets(text: str) -> str:
    """Mask accidental raw API keys/tokens before persisting memory or notes."""
    return _SECRET_PAT.sub("[REDACTED_SECRET]", str(text or ""))


def _atomic_write(path: Path, data: Any) -> None:
    try:
        import crashguard
        crashguard.atomic_write_json(path, data, indent=2)
    except Exception:
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.05 * (attempt + 1))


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


def _invalidate_obs_cache() -> None:
    _OBS_CACHE["ts"] = 0.0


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
        raw = fp.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    if "\n§\n" in raw or "\r\n§\r\n" in raw:
        parts = re.split(r"\r?\n§\r?\n", raw)
        return [s.strip() for s in parts if s.strip()]
    return [ln.strip() for ln in raw.splitlines() if ln.strip()]


def _write_hermes_file(fname: str, items: list[str]) -> Path:
    HERMES_MEM_DIR.mkdir(parents=True, exist_ok=True)
    fp = HERMES_MEM_DIR / fname
    tmp = fp.with_name(fp.name + ".tmp")
    tmp.write_text("\n§\n".join(items) + ("\n" if items else ""), encoding="utf-8")
    os.replace(tmp, fp)
    return fp


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _scan_obsidian_notes(force: bool = False) -> tuple[str, list[dict[str, Any]], dict[str, list[str]]]:
    vp = _obsidian_vault()
    if vp is None:
        return "", [], {}
    now = time.time()
    v_str = str(vp)
    if not force and _OBS_CACHE["vault"] == v_str and now - _OBS_CACHE["ts"] < 45.0:
        return v_str, _OBS_CACHE["notes"], _OBS_CACHE["backlinks"]

    raw_files: list[Path] = []
    for p in vp.rglob("*.md"):
        try:
            rel = p.relative_to(vp).as_posix()
        except ValueError:
            continue
        if rel.startswith(".obsidian/") or rel.startswith(".trash/") or rel.startswith(".git/") or rel.startswith("Templates/") or p.name.lower() == "readme.md":
            continue
        if "/Claude Memory/" in rel or "/External Skills/" in rel or "/Hermes Skills/" in rel or "/Otak Stubs" in rel or "/Vault Merge" in rel:
            continue
        raw_files.append(p)
    raw_files.sort(key=_safe_mtime, reverse=True)

    notes: list[dict[str, Any]] = []
    backlinks: dict[str, list[str]] = {}
    for p in raw_files[:150]:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
            rel = p.relative_to(vp).as_posix()
            top = rel.split("/", 1)[0]
            para = _PARA_MAP.get(top, "Root" if "/" not in rel else top)
            body = re.sub(r"\A---[\s\S]*?---\s*", "", txt, count=1).strip()
            links = list(dict.fromkeys(m.group(1).strip() for m in _WIKILINK_RE.finditer(txt) if m.group(1).strip()))
            tags = list(dict.fromkeys(m.group(1).strip() for m in _TAG_RE.finditer(txt)))[:8]
            for lk in links:
                backlinks.setdefault(lk.lower(), []).append(p.stem)
            snippet = " ".join(body.split())[:260]
            notes.append({
                "id": "obs:" + rel,
                "source": "obsidian",
                "title": p.stem,
                "rel": rel,
                "para": para,
                "links": links,
                "tags": tags,
                "text": snippet or p.stem,
                "body": body[:1200],
                "ts": p.stat().st_mtime,
            })
        except Exception:
            continue
    for n in notes:
        bls = list(dict.fromkeys(backlinks.get(n["title"].lower(), [])))
        n["backlinks"] = [b for b in bls if b.lower() != n["title"].lower()]

    _OBS_CACHE["ts"] = now
    _OBS_CACHE["vault"] = v_str
    _OBS_CACHE["notes"] = notes
    _OBS_CACHE["backlinks"] = backlinks
    return v_str, notes, backlinks


def _clean_memory_text(text: str) -> str:
    txt = " ".join(str(text or "").split()).strip()
    if not txt:
        return ""
    if _SECRET_PAT.search(txt):
        return _SECRET_PAT.sub("[REDACTED_SECRET]", txt)
    return txt[:1200]


def _auto_wikilink(text: str, notes: list[dict[str, Any]]) -> str:
    """Turn mentions of existing Obsidian note titles into [[Wikilinks]] automatically."""
    out = text
    titles = sorted({n["title"] for n in notes if len(n["title"]) >= 5}, key=len, reverse=True)
    for title in titles[:80]:
        if f"[[{title}" in out:
            continue
        pat = re.compile(rf"(?<!\[\[)\b({re.escape(title)})\b(?!\]\])", re.I)
        if pat.search(out):
            out = pat.sub(f"[[{title}]]", out, count=1)
    return out


def _write_obsidian_entry(clean: str, target: str = "inbox", title: str = "") -> dict[str, Any] | None:
    vp = _obsidian_vault()
    if vp is None:
        return None
    _, notes, _ = _scan_obsidian_notes()
    linked = _auto_wikilink(clean, notes)
    today = time.strftime("%Y-%m-%d")
    hm = time.strftime("%H:%M")

    # Explicit "Judul: isi" or target == "note" creates a standalone note in 00 Inbox/
    parsed_title = title.strip()
    body_txt = linked
    if not parsed_title and target == "note" and ":" in clean:
        head, _, tail = clean.partition(":")
        if 3 <= len(head.strip()) <= 64 and tail.strip():
            parsed_title = head.strip()
            body_txt = _auto_wikilink(tail.strip(), notes)
    if target == "note":
        safe_title = re.sub(r'[<>:"/\\|?*]+', "-", parsed_title or f"Bridge Note {today} {hm.replace(':', '')}").strip(" .-")[:64]
        dest = vp / "00 Inbox" / f"{safe_title}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file():
            content = (
                f"---\ndate: {today}\ntags: [bridge-memory, inbox]\nsource: gemini-web-bridge\n---\n\n"
                f"# {safe_title}\n\n{body_txt}\n\n"
                f"---\nTerkait: [[Dashboard]] · [[Bridge Memory]]\n"
            )
            dest.write_text(content, encoding="utf-8")
        else:
            prev = dest.read_text(encoding="utf-8", errors="replace").rstrip()
            dest.write_text(f"{prev}\n- **{today} {hm}** — {body_txt}\n", encoding="utf-8")
        _invalidate_obs_cache()
        return {"rel": dest.relative_to(vp).as_posix(), "title": safe_title, "linked": body_txt}

    fname = "Preferensi User.md" if target == "user" else "Bridge Memory.md"
    dest = vp / "00 Inbox" / fname
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file():
        hdr_title = "Preferensi User" if target == "user" else "Bridge Memory"
        header = (
            f"---\ndate: {today}\ntags: [bridge-memory, persistent]\nsource: gemini-web-bridge\n---\n\n"
            f"# {hdr_title}\n\n"
            f"> Catatan memori otomatis dari **Gemini Web Bridge**. Terhubung ke [[Dashboard]].\n\n"
            f"## Catatan\n"
        )
        dest.write_text(header + f"- **{today} {hm}** — {linked}\n", encoding="utf-8")
    else:
        prev = dest.read_text(encoding="utf-8", errors="replace").rstrip()
        if clean.lower() not in prev.lower():
            dest.write_text(f"{prev}\n- **{today} {hm}** — {linked}\n", encoding="utf-8")
    _invalidate_obs_cache()
    return {"rel": dest.relative_to(vp).as_posix(), "title": dest.stem, "linked": linked}


def list_entries(scope: str = "all", query: str = "", limit: int = 80) -> list[dict[str, Any]]:
    sc = (scope or "all").strip().lower()
    q = (query or "").strip().lower()
    out: list[dict[str, Any]] = []
    if sc in ("all", "obsidian"):
        _, notes, _ = _scan_obsidian_notes()
        for n in notes:
            out.append({
                "id": n["id"],
                "source": "obsidian",
                "tag": n["para"],
                "title": n["title"],
                "rel": n["rel"],
                "links": len(n["links"]),
                "backlinks": len(n["backlinks"]),
                "text": n["text"],
                "ts": n["ts"],
                "auto": False,
            })
    if sc in ("all", "bridge"):
        for it in reversed(_load_bridge_items()):
            out.append({
                "id": it.get("id") or "",
                "source": "bridge",
                "tag": it.get("tag") or "Inbox",
                "title": "",
                "rel": it.get("obs_rel") or "",
                "text": str(it.get("text") or ""),
                "ts": float(it.get("ts") or 0),
                "auto": bool(it.get("auto")),
            })
    if sc in ("all", "hermes", "memory"):
        for idx, txt in enumerate(_read_hermes_file("MEMORY.md")):
            out.append({"id": f"mem:{idx}", "source": "hermes", "tag": "MEMORY", "title": "", "rel": "", "text": txt, "ts": 0.0, "auto": False})
    if sc in ("all", "hermes", "user"):
        for idx, txt in enumerate(_read_hermes_file("USER.md")):
            out.append({"id": f"usr:{idx}", "source": "user", "tag": "USER", "title": "", "rel": "", "text": txt, "ts": 0.0, "auto": False})
    if q:
        toks = [t for t in re.split(r"[\s,]+", q.lstrip("#")) if len(t) >= 2]
        if toks:
            out = [
                e for e in out
                if all(
                    t in (str(e.get("text") or "") + " " + str(e.get("title") or "") + " " + str(e.get("rel") or "") + " " + str(e.get("tag") or "")).lower()
                    for t in toks
                )
            ]
    return out[:max(1, min(200, int(limit or 80)))]


def add_entry(text: str, target: str = "bridge", tag: str = "", sync_hermes: bool = True, auto: bool = False, title: str = "") -> dict[str, Any]:
    clean = redact_secrets(_clean_memory_text(text))
    if not clean:
        return {"ok": False, "error": "isi memori kosong"}
    tgt = (target or "bridge").strip().lower()
    saved_to: list[str] = []
    obs_res: dict[str, Any] | None = None
    with _LOCK:
        obs_tgt = "user" if tgt == "user" else ("note" if tgt == "note" else "inbox")
        obs_res = _write_obsidian_entry(clean, target=obs_tgt, title=title)
        if obs_res:
            saved_to.append(f"obsidian:{obs_res['rel']}")
        if tgt in ("bridge", "all", "hermes", "inbox", "note", "obsidian"):
            items = _load_bridge_items()
            low = clean.lower()
            if not any(str(x.get("text") or "").strip().lower() == low for x in items):
                items.append({
                    "id": uuid.uuid4().hex[:10],
                    "ts": time.time(),
                    "tag": str(tag or (obs_tgt if obs_tgt != "inbox" else "Inbox")).strip()[:32],
                    "text": clean,
                    "obs_rel": obs_res["rel"] if obs_res else "",
                    "auto": bool(auto),
                })
                _save_bridge_items(items)
            saved_to.append("bridge")
        if tgt in ("memory", "all", "hermes") or (sync_hermes and tgt in ("bridge", "inbox", "note", "obsidian")):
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
    return {"ok": True, "text": clean, "obsidian": obs_res, "saved_to": saved_to, "status": get_status()}


def remove_entry(entry_id: str = "", match: str = "", source: str = "all") -> dict[str, Any]:
    eid = (entry_id or "").strip()
    m = (match or "").strip().lower()
    if not eid and not m:
        return {"ok": False, "error": "id atau kata kunci memori wajib diisi"}
    removed = 0
    src = (source or "all").strip().lower()
    with _LOCK:
        if src in ("all", "obsidian") and eid.startswith("obs:"):
            rel = eid[4:]
            vp = _obsidian_vault()
            if vp is not None:
                p = (vp / rel).resolve()
                # Safety: allow removing quick Inbox notes via UI while guarding core PARA/Dashboard files unless exact explicit rel in Inbox
                if vp.resolve() in p.parents and rel.startswith("00 Inbox/") and p.is_file():
                    p.unlink(missing_ok=True)
                    _invalidate_obs_cache()
                    removed += 1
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


def read_note(rel: str) -> dict[str, Any]:
    vp = _obsidian_vault()
    if vp is None:
        return {"ok": False, "error": "Obsidian vault tidak ditemukan"}
    clean_rel = (rel or "").removeprefix("obs:").strip().replace("\\", "/")
    p = (vp / clean_rel).resolve()
    if vp.resolve() not in p.parents or not p.is_file():
        return {"ok": False, "error": "catatan tidak ditemukan"}
    return {"ok": True, "rel": clean_rel, "title": p.stem, "content": p.read_text(encoding="utf-8", errors="replace")[:16000]}


def open_in_obsidian(rel: str = "") -> dict[str, Any]:
    vp = _obsidian_vault()
    if vp is None:
        return {"ok": False, "error": "Obsidian vault tidak ditemukan"}
    clean_rel = (rel or "").removeprefix("obs:").strip().replace("\\", "/")
    uri = f"obsidian://open?vault={urllib.parse.quote(vp.name)}"
    if clean_rel:
        uri += f"&file={urllib.parse.quote(clean_rel)}"
    try:
        if os.name == "nt":
            os.startfile(uri)
        else:
            webbrowser.open(uri)
        return {"ok": True, "uri": uri}
    except Exception as e:
        return {"ok": False, "error": str(e)[:180]}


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


def build_prompt_context(user_text: str = "", max_chars: int = 1450) -> str:
    """Build compact Obsidian + Wikilink graph + Hermes/Bridge persistent memory block."""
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
    for b in _rank(bridge_items, 4):
        lines.append(f"- [Bridge] {b[:240]}")
    for m in _rank(mem_items, 4):
        if any(m.lower() in ln.lower() for ln in lines):
            continue
        lines.append(f"- [Hermes] {m[:240]}")

    _, obs_notes, _ = _scan_obsidian_notes()
    if obs_notes:
        by_title = {n["title"].lower(): n for n in obs_notes}
        obs_hits: list[tuple[int, dict[str, Any]]] = []
        for n in obs_notes:
            if n["rel"] == "00 Inbox/Bridge Memory.md":
                obs_hits.append((3 + (2 if tokens else 0), n))
                continue
            if not tokens:
                continue
            hay = (n["title"] + " " + n["rel"] + " " + " ".join(n["tags"]) + " " + n["body"]).lower()
            sc = sum(3 if tok in n["title"].lower() else 1 for tok in tokens if tok in hay)
            if sc > 0:
                obs_hits.append((sc, n))
        obs_hits.sort(key=lambda x: (x[0], x[1]["ts"]), reverse=True)
        chosen: list[dict[str, Any]] = []
        seen_rel: set[str] = set()
        for _sc, n in obs_hits[:2]:
            chosen.append(n)
            seen_rel.add(n["rel"])
            # 1-hop [[Wikilink]] graph expansion
            for lk in n["links"][:3]:
                nb = by_title.get(lk.lower())
                if nb and nb["rel"] not in seen_rel and len(chosen) < 3:
                    chosen.append(nb)
                    seen_rel.add(nb["rel"])
        for n in chosen:
            lnk = f" links=[[{']], [['.join(n['links'][:4])}]]" if n["links"] else ""
            lines.append(f"- [Obsidian {n['rel']}{lnk}] {n['body'][:240].replace(chr(10), ' ')}")

    if not lines:
        return ""
    out = "# OBSIDIAN & PERSISTENT MEMORY\n" + "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars - 3].rstrip() + "..."
    return out


def get_status(enabled: bool = True, query: str = "", scope: str = "all") -> dict[str, Any]:
    bridge_items = _load_bridge_items()
    mem_items = _read_hermes_file("MEMORY.md")
    user_items = _read_hermes_file("USER.md")
    v_str, obs_notes, _ = _scan_obsidian_notes()
    unified = list_entries(scope=scope or "all", query=query, limit=60)
    return {
        "enabled": bool(enabled),
        "bridge_count": len(bridge_items),
        "hermes_count": len(mem_items),
        "user_count": len(user_items),
        "obsidian_detected": bool(v_str),
        "obsidian_vault": v_str,
        "obsidian_vault_name": Path(v_str).name if v_str else "",
        "obsidian_count": len(obs_notes),
        "total": len(obs_notes) + len(bridge_items) + len(mem_items) + len(user_items),
        "items": unified,
    }

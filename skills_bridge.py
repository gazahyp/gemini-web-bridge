"""Auto-index all skills from Obsidian vaults (Hermes Skills + External Skills) for Gemini Web Bridge."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()
_CACHE_LOCK_TS = 0.0
_SKILLS: list[dict] = []
_BY_KEY: dict[str, dict] = {}
_STATUS: dict = {
    "detected": False,
    "vault": None,
    "total": 0,
    "resolved": 0,
    "sources": {},
    "last_sync": 0.0,
    "error": None,
}

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "your", "use", "using",
    "used", "how", "can", "are", "you", "all", "any", "not", "but", "via", "also", "more",
    "dan", "yang", "untuk", "dari", "pada", "atau", "dengan", "bisa", "akan", "jika", "saat",
    "skill", "skills", "plugin", "guide", "helper", "tool", "tools", "work", "make", "create",
    "ini", "itu", "ke", "di", "ada", "juga",
}


def _candidate_vaults() -> list[Path]:
    raw: list[Path] = []
    env_v = os.environ.get("OBSIDIAN_VAULT", "").strip()
    if env_v:
        raw.append(Path(os.path.expandvars(os.path.expanduser(env_v))))
    raw.append(Path.home() / "Documents" / "Hermes Memmory")
    raw.append(Path.home() / "Documents" / "Obsidian")
    obs_cfg = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "obsidian" / "obsidian.json"
    if obs_cfg.is_file():
        try:
            data = json.loads(obs_cfg.read_text(encoding="utf-8-sig"))
            vaults = data.get("vaults") if isinstance(data, dict) else None
            if not isinstance(vaults, dict):
                vaults = {}
            # Open vaults first
            ordered = sorted((v for v in vaults.values() if isinstance(v, dict)), key=lambda v: (not v.get("open"), -(v.get("ts") if isinstance(v.get("ts"), (int, float)) else 0)))
            for v in ordered:
                p = v.get("path")
                if p:
                    raw.append(Path(p))
        except Exception:
            pass
    seen: set[str] = set()
    out: list[Path] = []
    for p in raw:
        try:
            k = str(p.resolve()).lower()
        except OSError:
            k = str(p).lower()
        if k not in seen and p.is_dir():
            seen.add(k)
            out.append(p)
    return out


def _detect_vault() -> Path | None:
    for v in _candidate_vaults():
        if (v / "03 Resources" / "Hermes Skills").is_dir() or (v / "03 Resources" / "External Skills").is_dir():
            return v
    return None


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        kv = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.+)$", line)
        if kv:
            k = kv.group(1).strip().lower()
            v = kv.group(2).strip().strip('"').strip("'")
            meta[k] = v
    return meta


def _resolve_skill_md(note_path: Path, text: str, aliases: list[str]) -> Path | None:
    m = re.search(r"\|\s*Lokasi\s*\|\s*`([^`]+)`", text)
    if not m:
        return None
    raw = m.group(1).strip()
    if raw.startswith(("~/", "~\\")):
        loc = Path.home() / raw[2:].replace("\\", "/")
    else:
        loc = Path(os.path.expandvars(raw))
    if loc.is_file():
        return loc
    if loc.is_dir():
        for name in ("SKILL.md", "skill.md"):
            if (loc / name).is_file():
                return loc / name
        for cand in aliases:
            slug = cand.strip().strip('"').strip("'")
            if not slug:
                continue
            for sub in (loc / slug / "SKILL.md", loc / f"{slug}.md"):
                if sub.is_file():
                    return sub
    return None


def _tokenize(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9_-]{1,}", s.lower()) if w not in _STOPWORDS}


def _parse_note(note_path: Path, default_source: str) -> dict | None:
    try:
        text = note_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    meta = _parse_frontmatter(text)
    h1 = re.search(r"^#\s+(.+)$", text, re.M)
    name = (h1.group(1).strip() if h1 else "") or note_path.stem.removeprefix("Skill - ").strip()
    aliases_raw = meta.get("aliases", "")
    aliases = [a.strip().strip('"').strip("'") for a in aliases_raw.strip("[]").split(",") if a.strip()]
    if name not in aliases:
        aliases.insert(0, name)
    summary = meta.get("summary", "").strip()
    if not summary:
        bq = re.search(r"^>\s*(.+)$", text, re.M)
        if bq:
            summary = bq.group(1).strip()
    source = meta.get("agent") or default_source
    category = meta.get("category") or meta.get("plugin") or ""
    skill_md = _resolve_skill_md(note_path, text, aliases)

    headings = " ".join(re.findall(r"^-\s+(.+)$", text, re.M)[:12])
    tokens = _tokenize(f"{name} {' '.join(aliases)} {category} {summary} {headings}")
    slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or name.lower()

    return {
        "name": name,
        "slug": slug,
        "aliases": aliases,
        "source": source,
        "category": category,
        "summary": summary[:260],
        "note_path": str(note_path),
        "skill_md": str(skill_md) if skill_md else None,
        "tokens": tokens,
    }


def reload(force: bool = False) -> dict:
    """Scan Obsidian vault and rebuild in-memory skill index."""
    global _SKILLS, _BY_KEY, _STATUS, _CACHE_LOCK_TS
    if not force and _SKILLS and (time.time() - _CACHE_LOCK_TS < 30):
        return dict(_STATUS)

    vault = _detect_vault()
    if not vault:
        _SKILLS = []
        _BY_KEY = {}
        _STATUS = {
            "detected": False,
            "vault": None,
            "total": 0,
            "resolved": 0,
            "sources": {},
            "last_sync": time.time(),
            "error": "Vault Obsidian tidak ditemukan",
        }
        return dict(_STATUS)

    skills: list[dict] = []
    by_key: dict[str, dict] = {}
    sources: dict[str, int] = {}
    resolved_cnt = 0

    def _add(item: dict | None):
        nonlocal resolved_cnt
        if not item:
            return
        skills.append(item)
        src = item["source"]
        sources[src] = sources.get(src, 0) + 1
        if item["skill_md"]:
            resolved_cnt += 1
        for k in (item["name"].lower(), item["slug"], *(a.lower() for a in item["aliases"])):
            if k and k not in by_key:
                by_key[k] = item
        full_key = f"{src.lower()}:{item['slug']}"
        by_key[full_key] = item

    hermes_dir = vault / "03 Resources" / "Hermes Skills"
    if hermes_dir.is_dir():
        for p in sorted(hermes_dir.glob("Skill - *.md")):
            _add(_parse_note(p, "Hermes"))

    ext_dir = vault / "03 Resources" / "External Skills" / "Skill Notes"
    if ext_dir.is_dir():
        for p in sorted(ext_dir.rglob("*.md")):
            src = p.parent.name if p.parent != ext_dir else "External"
            _add(_parse_note(p, src))

    _SKILLS = skills
    _BY_KEY = by_key
    _CACHE_LOCK_TS = time.time()
    _STATUS = {
        "detected": True,
        "vault": str(vault),
        "total": len(skills),
        "resolved": resolved_cnt,
        "sources": sources,
        "last_sync": _CACHE_LOCK_TS,
        "error": None,
    }
    return dict(_STATUS)


def ensure_loaded() -> dict:
    if not _SKILLS or (time.time() - float(_STATUS.get("last_sync") or 0) > 300):
        return reload(force=True)
    return dict(_STATUS)


def get_status() -> dict:
    st = ensure_loaded()
    return {
        "detected": st["detected"],
        "vault": st["vault"],
        "total": st["total"],
        "resolved": st["resolved"],
        "sources": st["sources"],
        "last_sync": st["last_sync"],
        "error": st["error"],
    }


def search(query: str, limit: int = 10, source: str | None = None) -> list[dict]:
    ensure_loaded()
    q = (query or "").strip().lower()
    src_filter = source.strip().lower() if source else None
    if not q:
        pool = [s for s in _SKILLS if not src_filter or s["source"].lower() == src_filter]
        return [_public(s) for s in pool[:limit]]

    q_toks = _tokenize(q)
    scored: list[tuple[float, dict]] = []
    for s in _SKILLS:
        if src_filter and s["source"].lower() != src_filter:
            continue
        score = 0.0
        nl = s["name"].lower()
        if q == nl or q == s["slug"]:
            score += 100.0
        elif q in nl or q in s["slug"]:
            score += 35.0
        if q in s["summary"].lower():
            score += 12.0
        if q in s["category"].lower():
            score += 10.0
        overlap = len(q_toks & s["tokens"])
        if overlap:
            score += overlap * 6.0
        if s["source"] == "Hermes":
            score += 0.5
        if score > 0:
            scored.append((score, s))
    scored.sort(key=lambda x: (-x[0], x[1]["name"].lower()))
    return [_public(s) for _, s in scored[:limit]]


def match_skills(text: str, limit: int = 2) -> list[dict]:
    """Return only high-confidence skill matches for automatic prompt injection."""
    ensure_loaded()
    t = (text or "").strip().lower()
    if len(t) < 4:
        return []
    q_toks = _tokenize(t)
    if not q_toks:
        return []
    scored: list[tuple[float, dict]] = []
    for s in _SKILLS:
        score = 0.0
        nl = s["name"].lower()
        slug = s["slug"]
        # Strong match if exact skill name/slug appears as a word/phrase in user text
        if len(slug) >= 4 and re.search(rf"(?<![a-z0-9-]){re.escape(slug)}(?![a-z0-9-])", t):
            score += 30.0
        elif len(nl) >= 4 and nl != slug and re.search(rf"(?<![a-z0-9-]){re.escape(nl)}(?![a-z0-9-])", t):
            score += 28.0
        overlap = q_toks & s["tokens"]
        if len(overlap) >= 3:
            score += len(overlap) * 5.0
        if score >= 20.0:
            if s["skill_md"]:
                score += 2.0
            if s["source"] == "Hermes":
                score += 1.0
            scored.append((score, s))
    scored.sort(key=lambda x: (-x[0], x[1]["name"].lower()))
    out: list[dict] = []
    seen_slugs: set[str] = set()
    for _, s in scored:
        if s["slug"] in seen_slugs:
            continue
        seen_slugs.add(s["slug"])
        out.append(s)
        if len(out) >= limit:
            break
    return out


def read_skill(name_or_query: str, max_chars: int = 6000) -> dict:
    ensure_loaded()
    key = (name_or_query or "").strip().lower()
    s = _BY_KEY.get(key)
    if not s:
        hits = search(name_or_query, limit=1)
        if not hits:
            return {"ok": False, "error": f"skill '{name_or_query}' tidak ditemukan di Obsidian"}
        s = _BY_KEY.get(hits[0]["name"].lower()) or _BY_KEY.get(hits[0]["slug"])
    if not s:
        return {"ok": False, "error": f"skill '{name_or_query}' tidak ditemukan"}

    target = Path(s["skill_md"]) if s["skill_md"] else Path(s["note_path"])
    try:
        content = target.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        content = Path(s["note_path"]).read_text(encoding="utf-8", errors="ignore")
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars] + "\n…[truncated]"
    return {
        "ok": True,
        "name": s["name"],
        "source": s["source"],
        "category": s["category"],
        "summary": s["summary"],
        "path": str(target),
        "note_path": s["note_path"],
        "truncated": truncated,
        "content": content,
    }


def _public(s: dict) -> dict:
    return {
        "name": s["name"],
        "slug": s["slug"],
        "source": s["source"],
        "category": s["category"],
        "summary": s["summary"],
        "path": s["skill_md"] or s["note_path"],
    }


def build_prompt_context(user_text: str, compact: bool = False) -> str:
    """Compact Obsidian skill library header + auto-matched skill snippets for a new chat."""
    st = ensure_loaded()
    if not st["detected"] or not st["total"]:
        return ""
    if compact:
        lines = [
            f"# OBSIDIAN SKILLS ({st['total']} in {st['vault']})",
            "Use internal tools `gwb_skill_search(query, limit?)` and `gwb_skill_read(name)` when a specialized domain skill helps.",
        ]
        matched = match_skills(user_text, limit=1)
        if matched:
            data = read_skill(matched[0]["name"], max_chars=900)
            if data.get("ok"):
                lines.append(f"## Matched Skill: [{data['source']}] {data['name']}\n{data['content']}")
        return "\n".join(lines)
    src_str = ", ".join(f"{k} {v}" for k, v in sorted(st["sources"].items(), key=lambda x: -x[1]))
    lines = [
        f"# OBSIDIAN SKILL LIBRARY ({st['total']} skills: {src_str})",
        f"Vault: {st['vault']}",
        "You have full access to all these skills via internal tools `gwb_skill_search(query, limit?)` and `gwb_skill_read(name)`.",
        "Call them using ```tool_call {\"name\":..., \"arguments\":{...}}``` whenever a specialized workflow/domain skill helps.",
    ]
    matched = match_skills(user_text, limit=2)
    if matched:
        lines.append("\n## Auto-Loaded Relevant Skills")
        for s in matched:
            data = read_skill(s["name"], max_chars=2200)
            if data.get("ok"):
                lines.append(f"### [{data['source']}] {data['name']} (`{data['path']}`)\n{data['content']}")
    return "\n".join(lines)

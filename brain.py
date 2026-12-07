"""Otak penyembuh-diri Gemini Web Bridge.

Alur:  lihat (log + probe kesehatan)  ->  kenali (resep bawaan / ingatan / tanya Gemini)
       ->  obati (HANYA aksi aman dari daftar putih)  ->  nilai (berhasil? catat & belajar).

* Resep bawaan: pola error yang sudah dikenal + tangga obat (ringan -> berat).
* Belajar: tiap obat dinilai (error yang sama tidak muncul lagi dalam N menit + request berikutnya sukses
  = berhasil). Obat dengan skor terbaik dipilih duluan untuk error yang sama berikutnya.
* Error baru (belum dikenal): ringkasan error dikirim ke Gemini (lewat bridge sendiri, model ringan,
  dibatasi) untuk memilih SATU aksi dari daftar putih. Jawaban disimpan sebagai resep baru, jadi
  error serupa berikutnya langsung ditangani tanpa bertanya lagi.
* Satpam hang: thread terpisah mem-ping /health; kalau server macet > 90 dtk app di-restart lewat supervisor.
* Otak TIDAK pernah mengubah kode/file program. Aksinya terbatas: reset worker, istirahatkan akun,
  bersihkan chat, perbaiki JSON, hemat RAM, cek jaringan, pulihkan browser, restart app, kabari user.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRAIN_FILE = HERE / "brain.json"

# ------------------------------------------------------------------ daftar aksi aman
ACTIONS = {
    "reset_worker": "Tutup & buat ulang tab Gemini (WebView2) milik akun itu",
    "cooldown_account": "Istirahatkan akun itu 15 menit (request dialihkan ke akun lain)",
    "forget_chats": "Lupakan chat lanjutan supaya request berikutnya memakai chat baru",
    "repair_json": "Perbaiki file pengaturan/JSON yang rusak dari cadangan",
    "free_ram": "Tidurkan worker yang menganggur & rapikan RAM",
    "check_network": "Cek ulang jaringan & koneksi ke Gemini",
    "recover_browser": "Pulihkan mesin browser (bangunkan ulang / restart browser bot)",
    "restart_app": "Restart aplikasi lewat supervisor (paling berat, hanya kalau perlu)",
    "notify_user": "Kabari user karena butuh tindakan manusia (login/CAPTCHA)",
    "wait": "Tidak perlu tindakan, masalah sementara (tunggu saja)",
}

# Resep bawaan: (id, regex, tangga obat, penjelasan singkat)
RECIPES = [
    ("captcha", r"CAPTCHA|unusual traffic|google\.com/sorry", ["notify_user"],
     "Google minta verifikasi CAPTCHA"),
    ("login", r"belum login|needs_login|sign ?in required|ServiceLogin", ["notify_user"],
     "Akun Google keluar / perlu login ulang"),
    ("webview_dead", r"Main window failed to start|CoreWebView2.*(?:fail|gagal)|ProcessFailed|webview2.*crash",
     ["recover_browser", "free_ram", "restart_app"], "Mesin WebView2 mati / gagal start"),
    ("no_input_box", r"kotak ketik Gemini tidak ditemukan|input box not found",
     ["reset_worker", "forget_chats", "cooldown_account"], "Halaman Gemini tidak siap / berubah"),
    ("page_slow", r"lambat / belum siap|tidak siap \(|loaded=False", ["reset_worker", "check_network", "recover_browser"],
     "Halaman Gemini lambat dimuat"),
    ("no_reply", r"Gemini tidak membalas", ["reset_worker", "forget_chats", "cooldown_account"],
     "Gemini tidak mulai menjawab"),
    ("gemini_err", r"error Gemini|something went wrong|hard time fulfilling|encountering an error",
     ["forget_chats", "cooldown_account", "reset_worker"], "Gemini menolak / error di server Google"),
    ("chatgpt_err", r"ChatGPT (?:error|meminta verifikasi)|Kolom input ChatGPT|Timeout menunggu balasan ChatGPT",
     ["forget_chats", "wait"], "Error atau timeout di ChatGPT Web"),
    ("claude_err", r"Claude (?:error|limit|meminta verifikasi)|Kolom input Claude|Timeout menunggu balasan Claude",
     ["forget_chats", "wait"], "Error, limit, atau timeout di Claude Web"),
    ("too_long", r"prompt terlalu panjang|message is too long|pesan tidak terkirim",
     ["forget_chats", "wait"], "Prompt terlalu panjang atau konteks penuh"),
    ("blocking_dialog", r"Pengingat tentang|dialog.*menghalangi|overlay.*block", ["reset_worker", "forget_chats"],
     "Dialog Gemini menghalangi kotak ketik"),
    ("attach_slow", r"lampiran masih diproses", ["wait", "reset_worker"], "Upload lampiran lambat"),
    ("json_bad", r"JSONDecodeError|Expecting value|Unterminated string|settings.*rusak", ["repair_json"],
     "File JSON rusak"),
    ("ram", r"MemoryError|out of memory|RAM (?:penuh|kritis)", ["free_ram", "restart_app"], "RAM hampir habis"),
    ("network", r"getaddrinfo failed|ConnectionResetError|Network is unreachable|net::ERR_|jaringan (?:putus|mati)",
     ["check_network", "wait", "recover_browser"], "Jaringan bermasalah"),
    ("ext_offline", r"ekstensi tidak merespons", ["recover_browser"], "Ekstensi/browser bot tidak merespons"),
]
_COMPILED = [(rid, re.compile(rx, re.I), ladder, why) for rid, rx, ladder, why in RECIPES]

# Baris log yang perlu diperhatikan (kandidat masalah)
TRIGGER = re.compile(r"\bERROR\b|Traceback|Exception|gagal|tidak membalas|tidak ditemukan|error Gemini|"
                     r"tidak siap|lambat|CAPTCHA|belum login|failed|rusak", re.I)
# Baris yang BUKAN masalah (hasil kerja otak sendiri / retry yang sudah sukses / info)
IGNORE = re.compile(r"^\s*(?:\[\d{2}:\d{2}:\d{2}\]\s*)?otak:|anti-gagal: (?:BERHASIL|percobaan|u\d gagal \d+x)|jawaban kalengan|coba ulang|kirim ulang #|"
                    r"crashguard:|trace [0-9a-f]+ \[wv2\]|semua akun gagal|"
                    # provider fallbacks / ChatGPT-Claude limits are already handled by the bridge and name no Gemini
                    # worker; reacting to them reset a healthy Gemini worker (u0/u1) and broke running jobs
                    r"auto-fallback:|kena batas pesan|batas pesan:|\b(?:gpt|claude)\d+ |"
                    r"wvengine: reset worker u\d setelah gagal|dicoba lagi di akun yang sama|pulih setelah worker|tes edit ", re.I)
ACCT_RX = re.compile(r"\bu(\d)\b")
SUCCESS_RX = re.compile(r"\bu(\d) ok \d+s")

COOLDOWN_S = 15 * 60
EVAL_WINDOW_S = 8 * 60
SAME_ISSUE_GAP_S = 45          # error identik dalam jeda ini = satu kejadian
AI_MIN_GAP_S = 2 * 60          # tanya Gemini paling sering tiap 2 mnt (per error baru, hasil diingat)
RESTART_MIN_GAP_S = 30 * 60    # restart app paling sering tiap 30 mnt
HANG_LIMIT = 3                 # 3x /health gagal (tiap 30 dtk) = macet

_srv = None                    # modul server
_log = print
_loop: asyncio.AbstractEventLoop | None = None
_queue: "asyncio.Queue[str] | None" = None
_lock = threading.Lock()
_mem: dict = {}
_recent: deque = deque(maxlen=60)
_cooldown: dict[int, float] = {}
_pending_eval: list[dict] = []
_last_ai = 0.0
_in_ai: contextvars.ContextVar[bool] = contextvars.ContextVar("gwb_brain_ai", default=False)
_started = False


# ------------------------------------------------------------------ memori
def _default_mem() -> dict:
    return {"version": 1, "learned": {}, "scores": {}, "events": [], "totals": {"seen": 0, "healed": 0, "failed": 0,
                                                                                "ai_asked": 0, "restarts": 0}}


def _load() -> dict:
    for p in (BRAIN_FILE, BRAIN_FILE.with_suffix(".json.bak")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                base = _default_mem()
                base.update(d)
                for k, v in _default_mem()["totals"].items():
                    base["totals"].setdefault(k, v)
                # forget lessons learned from lines that are now ignored (e.g. provider auto-fallback notes)
                learned = base.get("learned") if isinstance(base.get("learned"), dict) else {}
                base["learned"] = {s: v for s, v in learned.items()
                                   if not (isinstance(v, dict) and IGNORE.search(str(v.get("example") or "")))}
                return base
        except Exception:
            continue
    return _default_mem()


def _save() -> None:
    try:
        import crashguard
        with _lock:
            _mem["events"] = (_mem.get("events") or [])[-100:]
            if isinstance(_mem.get("learned"), dict) and len(_mem["learned"]) > 200:
                keys = list(_mem["learned"].keys())[-200:]
                _mem["learned"] = {k: _mem["learned"][k] for k in keys}
            snap = json.loads(json.dumps(_mem))
        crashguard.atomic_write_json(BRAIN_FILE, snap, indent=1)
    except Exception as e:  # pragma: no cover
        _log("otak: gagal simpan memori:", repr(e))


def signature(line: str) -> str:
    """Bentuk stabil sebuah error: tanpa jam, angka, id, email, path."""
    s = re.sub(r"^\s*\[\d{2}:\d{2}:\d{2}\]\s*", "", line)
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", s)
    s = re.sub(r"[A-Za-z]:[\\/][^\s'\"]+", "<path>", s)
    s = re.sub(r"0x[0-9a-f]+", "<hex>", s, flags=re.I)
    s = re.sub(r"\b[0-9a-f]{6,}\b", "<id>", s, flags=re.I)
    s = re.sub(r"\d+(?:\.\d+)?", "#", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s[:140]


def _enabled() -> bool:
    try:
        return bool(_srv.S.settings.get("brain", True))
    except Exception:
        return True


def _ai_enabled() -> bool:
    try:
        return bool(_srv.S.settings.get("brain_ai", True))
    except Exception:
        return True


# ------------------------------------------------------------------ input dari log
def observe(line: str) -> None:
    """Dipanggil untuk tiap baris log (dari thread mana pun). Murah & tidak pernah melempar."""
    try:
        if not _started or _in_ai.get():
            return
        m = SUCCESS_RX.search(line)
        if m:
            _note_success(int(m.group(1)))
            return
        if IGNORE.search(line) or not TRIGGER.search(line):
            return
        if _loop is not None and _queue is not None and _queue.qsize() < 64:
            _loop.call_soon_threadsafe(_queue.put_nowait, line)
    except Exception:
        pass


def is_cooling(acct: int) -> bool:
    return _cooldown.get(int(acct), 0) > time.time()


def cooling_left(acct: int) -> int:
    return max(0, int(_cooldown.get(int(acct), 0) - time.time()))


# ------------------------------------------------------------------ diagnosis
def _match_recipe(line: str):
    for rid, rx, ladder, why in _COMPILED:
        if rx.search(line):
            return rid, list(ladder), why
    return None


def _ranked(rid: str, ladder: list[str]) -> list[str]:
    """Urutkan obat: skor belajar tertinggi dulu, sisanya sesuai tangga."""
    sc = _mem["scores"].get(rid, {})

    def score(a: str):
        st = sc.get(a) or {}
        ok = max(0, int(st.get("ok", 0) or 0))
        bad = max(0, int(st.get("bad", 0) or 0))
        val = (ok + 1) / (ok + bad + 2)  # Laplace: belum dicoba = 0.5
        if a == "restart_app":
            val *= 0.5  # obat berat: harus terbukti dulu sebelum didahulukan
        return (val, -ladder.index(a) if a in ladder else -99)
    return sorted(ladder, key=score, reverse=True)


async def _diagnose(line: str):
    hit = _match_recipe(line)
    if hit:
        rid, ladder, why = hit
        return rid, _ranked(rid, ladder), why, "resep"
    sig = signature(line)
    learned = _mem["learned"].get(sig)
    if learned:
        return "ai:" + sig[:40], _ranked("ai:" + sig[:40], learned["ladder"]), learned["why"], "ingatan"
    if _ai_enabled():
        res = await _ask_gemini(line)
        if res:
            ladder, why = res
            with _lock:
                _mem["learned"][sig] = {"ladder": ladder, "why": why, "ts": time.time(), "example": line[-300:]}
            _save()
            return "ai:" + sig[:40], ladder, why, "tanya Gemini"
    # belum dikenal & Gemini belum bisa ditanya -> catat saja (dicoba tanya lagi saat muncul berikutnya)
    return "unknown:" + sig[:40], ["wait"], "Error belum dikenal (dicatat, akan dipelajari)", "dicatat"


async def _ask_gemini(line: str):
    global _last_ai
    if time.time() - _last_ai < AI_MIN_GAP_S:
        return None
    _last_ai = time.time()
    ctx = "\n".join(list(_recent)[-8:])
    acts = "\n".join(f"- {k}: {v}" for k, v in ACTIONS.items())
    prompt = (
        "Kamu adalah modul diagnosa untuk aplikasi 'Gemini Web Bridge' (server Python lokal yang mengendalikan "
        "tab Gemini web di Edge WebView2 untuk melayani Hermes Agent). Muncul error berikut di log:\n\n"
        f"ERROR:\n{line[-600:]}\n\nKONTEKS LOG TERAKHIR:\n{ctx[-1500:]}\n\n"
        f"Pilih maksimal 3 aksi perbaikan dari daftar ini SAJA (urut dari yang paling ringan):\n{acts}\n\n"
        "Balas HANYA JSON satu baris tanpa penjelasan lain, format: "
        '{"why":"penyebab singkat bahasa Indonesia","actions":["aksi1","aksi2"]}'
    )
    tok = _in_ai.set(True)
    try:
        with _lock:
            _mem["totals"]["ai_asked"] += 1
        _log("otak: error baru belum dikenal -> tanya Gemini untuk diagnosa")
        text, _ = await asyncio.wait_for(
            _srv.generate("gemini-web-auto", [{"role": "user", "content": prompt}], None, allow_local=False),
            timeout=150)
        m = re.search(r"\{.*\}", text or "", re.S)
        data = json.loads(m.group(0)) if m else {}
        acts_ok = [a for a in (data.get("actions") or []) if a in ACTIONS][:3]
        if not acts_ok:
            _log("otak: jawaban Gemini tidak bisa dipakai:", (text or "")[:120])
            return None
        why = str(data.get("why") or "diagnosa Gemini")[:160]
        _log(f"otak: Gemini mendiagnosa '{why}' -> {acts_ok}")
        return acts_ok, why
    except Exception as e:
        _log("otak: tanya Gemini gagal:", repr(e)[:160])
        return None
    finally:
        _in_ai.reset(tok)


# ------------------------------------------------------------------ aksi
def _busy(acct: int | None) -> bool:
    try:
        eng = _srv.active_engine()
        if acct is not None:
            return int(acct) in _srv.S.running or (eng is not None and int(acct) in eng.busy_accts)
        return bool(_srv.S.running) or (eng is not None and bool(eng.busy_accts))
    except Exception:
        return False


async def _run_action(action: str, acct: int | None, why: str) -> str:
    srv = _srv
    eng = srv.active_engine()
    if action == "wait":
        return "ditunggu (masalah sementara)"
    if action == "cooldown_account":
        if acct is None:
            return "lewati: akun tidak diketahui"
        others = [a for a in srv.S.settings.get("slots", []) if int(a) != int(acct) and not is_cooling(int(a))]
        if not others:
            return "lewati: tidak ada akun lain yang sehat"
        _cooldown[int(acct)] = time.time() + COOLDOWN_S
        try:
            srv.S.cooldown[int(acct)] = max(float(srv.S.cooldown.get(int(acct), 0) or 0), time.time() + 180)
        except Exception:
            pass
        return f"u{acct} diistirahatkan {COOLDOWN_S // 60} mnt"
    if action == "reset_worker":
        if eng is None:
            return "lewati: mesin bukan WebView2"
        targets = [acct] if acct is not None else list(eng.workers.keys())
        done = []
        for a in targets:
            if a is None or _busy(a):
                continue
            await asyncio.to_thread(eng.drop_worker, int(a))
            done.append(f"u{a}")
        return ("worker " + ", ".join(done) + " dibuat ulang") if done else "lewati: worker sedang dipakai"
    if action == "forget_chats":
        n = len(srv.S.convs)
        if acct is not None:
            srv.S.convs = [c for c in srv.S.convs if int(c.get("account", -1)) != int(acct)]
        else:
            srv.S.convs = []
        try:
            srv.save_convs()
        except Exception:
            pass
        return f"{n - len(srv.S.convs)} chat lanjutan dilupakan"
    if action == "repair_json":
        import crashguard
        fixed = await asyncio.to_thread(crashguard.repair_json_files)
        return f"{len(fixed)} file JSON diperbaiki"
    if action == "free_ram":
        if eng is not None and not _busy(None):
            await asyncio.to_thread(eng._trim_idle_workers, None, True)
        try:
            import wvengine
            await asyncio.to_thread(wvengine.trim_process_ws, True)
        except Exception:
            pass
        try:
            import tempfile
            tmp_dir = Path(tempfile.gettempdir())
            cutoff = time.time() - 3600
            for f in tmp_dir.glob("gwb_*"):
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
        except Exception:
            pass
        return "RAM dirapikan"
    if action == "check_network":
        import connectivity
        r = await asyncio.to_thread(connectivity.probe_network, True, 0.0)
        inet = bool(((r or {}).get("internet") or {}).get("ok"))
        gem = bool(((r or {}).get("gemini") or {}).get("ok"))
        return "jaringan & Gemini OK" if (inet and gem) else ("internet putus" if not inet else "gemini.google.com tidak terjangkau")
    if action == "recover_browser":
        if eng is not None:
            if _busy(None):
                return "lewati: sedang ada job"
            await asyncio.to_thread(eng.sleep_all, "otak: pulihkan")
            await asyncio.to_thread(eng.wake, False)
            return "mesin WebView2 dibangunkan ulang"
        await srv.ensure_bot_browser(force_restart=True)
        return "browser bot direstart"
    if action == "restart_app":
        return request_restart(why)
    if action == "notify_user":
        _notify("Gemini Web Bridge butuh bantuanmu", why)
        srv.S.brain_alert = {"ts": time.time(), "text": why}
        return "user dikabari"
    return "aksi tidak dikenal"


def request_restart(why: str, force: bool = False) -> str:
    last = float(_mem.get("last_restart", 0))
    if not force and time.time() - last < RESTART_MIN_GAP_S:
        return "lewati: baru saja restart"
    if not force and _busy(None):
        return "ditunda: masih ada job berjalan"
    with _lock:
        _mem["last_restart"] = time.time()
        _mem["totals"]["restarts"] += 1
    _save()
    _log(f"otak: RESTART aplikasi ({why}) -> supervisor menyalakan ulang")
    try:
        import crashguard
        crashguard._write_state(exit_reason=f"otak: {why}", doctor=True)
    except Exception:
        pass

    def _die():
        time.sleep(1.5)
        os._exit(75)  # bukan keluar bersih -> supervisor VBS me-restart
    threading.Thread(target=_die, daemon=True).start()
    return "app direstart"


_notify_cb = None


def set_notify_callback(cb) -> None:
    global _notify_cb
    _notify_cb = cb


def _notify(title: str, body: str) -> None:
    try:
        if _notify_cb:
            _notify_cb(title, body)
    except Exception:
        pass


# ------------------------------------------------------------------ penilaian (belajar)
def _note_success(acct: int) -> None:
    now = time.time()
    for ev in _pending_eval:
        if ev.get("acct") in (None, acct) and now - ev["ts"] > 3:
            ev["success_after"] = True


def _score(rid: str, action: str, ok: bool) -> None:
    with _lock:
        st = _mem["scores"].setdefault(rid, {}).setdefault(action, {"ok": 0, "bad": 0})
        st["ok" if ok else "bad"] += 1


async def _evaluate_loop() -> None:
    while True:
        await asyncio.sleep(20)
        now = time.time()
        changed = False
        for ev in list(_pending_eval):
            if ev.get("recurred"):
                _score(ev["rid"], ev["action"], False)
                _finish(ev, False, "error yang sama muncul lagi")
                changed = True
            elif ev.get("success_after") or now - ev["ts"] > EVAL_WINDOW_S:
                _score(ev["rid"], ev["action"], True)
                _finish(ev, True, "request berikutnya sukses" if ev.get("success_after") else "tidak muncul lagi")
                changed = True
        if changed:
            _save()


def _finish(ev: dict, ok: bool, note: str) -> None:
    if ev in _pending_eval:
        _pending_eval.remove(ev)
    with _lock:
        _mem["totals"]["healed" if ok else "failed"] += 1
        for e in reversed(_mem["events"]):
            if e.get("id") == ev["id"]:
                e["result"] = "sembuh" if ok else "kambuh"
                e["result_note"] = note
                break
    _log(f"otak: hasil obat '{ev['action']}' untuk {ev['rid']}: {'BERHASIL' if ok else 'kambuh'} ({note})")


# ------------------------------------------------------------------ loop utama
_last_issue: dict[str, float] = {}
_attempts: dict[str, list] = {}


async def _handle(line: str) -> None:
    _recent.append(line.strip()[-300:])
    diag = await _diagnose(line)
    if not diag:
        return
    rid, ladder, why, source = diag
    am = ACCT_RX.search(line)
    acct = int(am.group(1)) if am else None
    key = f"{rid}:{acct}"
    now = time.time()
    # kejadian yang sama sedang dinilai -> tandai kambuh
    for ev in _pending_eval:
        if ev["rid"] == rid and ev.get("acct") == acct and now - ev["ts"] > 5:
            ev["recurred"] = True
    if now - _last_issue.get(key, 0) < SAME_ISSUE_GAP_S:
        return
    # obat terbaik yang BELUM dicoba untuk masalah ini (episode = kambuh dalam 10 menit)
    if now - _last_issue.get(key, 0) > 600:
        _attempts[key] = []
    _last_issue[key] = now
    tried = _attempts.setdefault(key, [])
    hit = _match_recipe(line)
    heaviest = hit[1][-1] if hit else ladder[-1]
    action = next((a for a in ladder if a not in tried), heaviest)
    tried.append(action)
    with _lock:
        _mem["totals"]["seen"] += 1
    result = await _run_action(action, acct, why)
    ev_id = f"{int(now * 1000):x}"
    rec = {"id": ev_id, "ts": now, "issue": rid, "why": str(why or "")[:160], "source": source, "acct": acct,
           "action": action, "action_text": ACTIONS.get(action, action), "result_now": str(result or "")[:180],
           "line": line.strip()[-220:],
           "result": ("dilewati" if result.startswith("lewati") else "perlu kamu" if action == "notify_user"
                      else "ditunggu" if action == "wait" else "restart" if action == "restart_app" else "dinilai")}
    with _lock:
        if not isinstance(_mem.get("events"), list):
            _mem["events"] = []
        _mem["events"].append(rec)
        _mem["events"] = _mem["events"][-80:]
    if not result.startswith("lewati") and action not in ("notify_user", "wait", "restart_app"):
        _pending_eval.append({"id": ev_id, "ts": now, "rid": rid, "action": action, "acct": acct})
    _log(f"otak: [{source}] {why}{f' (u{acct})' if acct is not None else ''} -> {action}: {result}")
    _save()


async def _main_loop() -> None:
    if _queue is None:
        return
    while True:
        line = await _queue.get()
        if not _enabled():
            continue
        try:
            await _handle(line)
        except Exception as e:  # pragma: no cover
            _log("otak: error internal:", repr(e)[:200])


# ------------------------------------------------------------------ satpam hang + probe berkala
def _hang_guard(port: int) -> None:
    fails, armed = 0, False
    while True:
        time.sleep(30)
        if not _enabled():
            fails = 0
            continue
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"Connection": "close"})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read(256)
                if b'"ok"' not in raw:
                    raise RuntimeError("invalid /health payload")
            fails, armed = 0, True
        except Exception as e:
            if not armed:
                continue
            fails += 1
            _log(f"otak: /health tidak menjawab ({fails}/{HANG_LIMIT}): {repr(e)[:80]}")
            if fails >= HANG_LIMIT:
                fails = 0
                with _lock:
                    _mem["events"].append({"id": f"{int(time.time()*1000):x}", "ts": time.time(), "issue": "hang",
                                           "why": "Server macet (tidak menjawab 90 dtk)", "source": "satpam",
                                           "action": "restart_app", "action_text": ACTIONS["restart_app"],
                                           "result_now": "app direstart", "result": "sembuh", "acct": None})
                _save()
                request_restart("server macet / hang", force=True)  # darurat: job yang ada pun ikut macet


async def _periodic_probe() -> None:
    """Pemeriksaan ringan tiap 2 mnt: RAM sistem, integritas JSON, & bersihkan media lama."""
    while True:
        await asyncio.sleep(120)
        if not _enabled():
            continue
        try:
            import psutil
            vm = psutil.virtual_memory()
            if vm.percent >= 95 and not _busy(None):
                observe(f"RAM kritis {vm.percent:.0f}% (tersisa {vm.available // 2**20} MB)")
        except Exception:
            pass
        try:
            import crashguard
            crashguard.repair_json_files()
        except Exception:
            pass
        try:
            media_dir = getattr(_srv, "MEDIA_DIR", None)
            if isinstance(media_dir, Path) and media_dir.exists():
                cutoff = time.time() - 86400
                for f in media_dir.iterdir():
                    try:
                        if f.is_file() and f.stat().st_mtime < cutoff:
                            f.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass


# ------------------------------------------------------------------ API
def start(server_mod, log_fn=print, port: int = 38480) -> None:
    """Panggil dari startup FastAPI (di dalam event loop)."""
    global _srv, _log, _loop, _queue, _mem, _started
    if _started:
        return
    _srv, _log = server_mod, log_fn
    _mem = _load()
    _loop = asyncio.get_running_loop()
    _queue = asyncio.Queue(maxsize=200)
    _started = True
    _loop.create_task(_main_loop())
    _loop.create_task(_evaluate_loop())
    _loop.create_task(_periodic_probe())
    threading.Thread(target=_hang_guard, args=(port,), daemon=True, name="gwb-brain-hang").start()
    n_learn = len(_mem.get("learned", {}))
    _log(f"otak: aktif ({len(RECIPES)} resep bawaan, {n_learn} pelajaran, "
         f"{_mem['totals']['healed']} perbaikan berhasil sejauh ini)")


def status() -> dict:
    with _lock:
        ev = list(_mem.get("events", []))[-12:][::-1]
        t = dict(_mem.get("totals", {}))
        learned = len(_mem.get("learned", {}))
    return {
        "enabled": _enabled(), "ai": _ai_enabled(), "totals": t, "learned": learned,
        "recipes": len(RECIPES), "events": ev,
        "cooldown": {f"u{a}": cooling_left(a) for a in list(_cooldown) if is_cooling(a)},
        "evaluating": len(_pending_eval),
    }


def reset_memory() -> None:
    global _mem
    with _lock:
        _mem = _default_mem()
    _cooldown.clear()
    _pending_eval.clear()
    _save()

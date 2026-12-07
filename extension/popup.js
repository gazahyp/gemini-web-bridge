/* global icon */
const IS_EXT = typeof chrome !== "undefined" && !!chrome.runtime?.sendMessage;
const BRIDGE = location.protocol.startsWith("http") ? "" : "http://127.0.0.1:38480";
if (!IS_EXT) document.body.classList.add("app-mode");
const $ = (s) => document.querySelector(s);
let state = undefined;
let onlineSince = 0;
let testing = {};
let testResults = {};
let testTimers = {};
const TEST_TTL_MS = 10000;
let menuSlot = null; // slot whose account menu is open
let effortMenuAcct = null;
let openModelsAcct = null;
let probingModes = {}; // account index whose effort menu is open
let addMenuOpen = false;
let connMenuOpen = false;
let splashStart = Date.now();
let splashDone = false;
let splashTimer = null;
let splashSeq = 0;
let bootQuotaKick = false;
let closingAnim = false;
let openAnimTimer = null;
let acctHoldUntil = 0;
let lastBootAcctsKey = "";

// Keep looping CSS spinners/pulses phase-locked to document timeline so DOM updates never stutter
function syncSpinners(root = document) {
  if (!root?.querySelectorAll) return;
  for (const el of root.querySelectorAll(".spin, .qring.q-reloading svg, .boot-step.active .boot-dot, .b-loading, .st-busy .avatar i, .skel-av, .skel-line, .proc-bar span, .acct-name-fx, .tier-pill, .avatar")) {
    let anims = [];
    try { anims = el.getAnimations?.({ subtree: true }) || []; } catch (_) { anims = el.getAnimations?.() || []; }
    for (const a of anims) {
      try { if (a.startTime !== 0) a.startTime = 0; } catch (_) {}
    }
  }
}

function revealCards() {
  const cards = [...document.querySelectorAll("section.card")];
  cards.forEach((c, idx) => {
    c.classList.remove("card-reveal");
    c.style.animationDelay = `${Math.min(idx, 6) * 60}ms`;
    void c.offsetWidth;
    c.classList.add("card-reveal");
  });
  setTimeout(() => cards.forEach((c) => {
    c.classList.remove("card-reveal");
    c.style.animationDelay = "";
  }), 880);
}

function syncModeThumb(instant = false, segSel = "#mode") {
  const seg = $(segSel);
  if (!seg) return;
  let thumb = seg.querySelector(".seg-thumb");
  if (!thumb) {
    thumb = document.createElement("span");
    thumb.className = "seg-thumb";
    seg.prepend(thumb);
    seg.classList.add("has-thumb");
  }
  const active = seg.querySelector("button.active");
  if (!active || !active.offsetWidth) {
    thumb.style.opacity = "0";
    return;
  }
  if (instant) thumb.classList.add("no-anim");
  thumb.style.width = `${active.offsetWidth}px`;
  thumb.style.height = `${active.offsetHeight}px`;
  thumb.style.transform = `translate3d(${active.offsetLeft}px, ${active.offsetTop}px, 0)`;
  thumb.style.opacity = "1";
  if (instant) {
    void thumb.offsetWidth;
    requestAnimationFrame(() => thumb.classList.remove("no-anim"));
  }
}

function syncAcctLockRing(instant = false, wrapSel = "#accounts") {
  const wrap = $(wrapSel);
  if (!wrap) return;
  let ring = wrap.querySelector(".acct-lock-ring");
  if (!ring) {
    ring = document.createElement("span");
    ring.className = "acct-lock-ring";
    ring.setAttribute("aria-hidden", "true");
    wrap.prepend(ring);
  }
  const lockedCard = wrap.querySelector("section.card.locked");
  if (!lockedCard || !lockedCard.offsetHeight) {
    const curY = Number(ring.dataset.y || 0);
    ring.classList.remove("show");
    ring.style.transform = `translateY(${curY}px) scale(.985)`;
    return;
  }
  const top = lockedCard.offsetTop;
  const h = lockedCard.offsetHeight;
  const wasShown = ring.classList.contains("show");
  ring.dataset.y = String(top);
  if (instant || !wasShown) {
    ring.classList.add("no-anim");
    ring.style.height = `${h}px`;
    ring.style.transform = `translateY(${top}px) scale(${wasShown ? 1 : 0.985})`;
    void ring.offsetWidth;
    if (instant) {
      ring.classList.add("show");
      ring.style.transform = `translateY(${top}px) scale(1)`;
      requestAnimationFrame(() => ring.classList.remove("no-anim"));
    } else {
      requestAnimationFrame(() => {
        ring.classList.remove("no-anim");
        ring.classList.add("show");
        ring.style.transform = `translateY(${top}px) scale(1)`;
      });
    }
    return;
  }
  ring.style.height = `${h}px`;
  ring.style.transform = `translateY(${top}px) scale(1)`;
  ring.classList.add("show");
}

function sendExt(msg) {
  if (IS_EXT) {
    try { return Promise.resolve(chrome.runtime.sendMessage(msg)).catch(() => {}); } catch (_) { return Promise.resolve(); }
  }
  return api("/ext/action", { action: "ext_cmd", cmd: msg.type, ...msg }).catch(() => {});
}

// ---------- helpers
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtK = (n) => (n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + "k" : String(n));
const fmtDur = (s) => (s >= 3600 ? Math.round(s / 3600) + "j" : s >= 60 ? Math.round(s / 60) + "m" : s + "d");
const hhmm = (ts) => new Date(ts * 1000).toTimeString().slice(0, 5);
const STATE_TXT = { ready: "siap", busy: "sibuk", limit: "limit", offline: "offline", disabled: "nonaktif" };

function shortName(email, name) {
  if (name) return name.split(/\s+/)[0].slice(0, 12);
  if (!email) return "Akun";
  return email.split("@")[0].slice(0, 12);
}
function displayEmail(email) {
  return String(email || "").replace(/@gmail\.com$/i, "");
}
function acctByIndex(i) {
  return state?.accounts.find((a) => a.index === i) || (state?.google_accounts || []).find((g) => g.index === i);
}
function labelOf(i) {
  if (i === -1 || i === "hermes") return "Hermes";
  const a = acctByIndex(i);
  return a ? shortName(a.email, a.name) : "akun";
}

// quota -> {num, pct, cls, tip}
function quotaView(q) {
  if (!q || !q.items || !q.items.length) return { num: "–", pct: 0, cls: "q-none", tip: q?.error ? `Kuota tidak terbaca: ${q.error}` : "Kuota belum terbaca" };
  const by = {};
  for (const it of q.items) if (!by[it.kind]) by[it.kind] = it;
  const main = by.pro || by.thinking || by.flash || q.items[0];
  const pctLeft = (it) => {
    if (!it) return null;
    if (it.total === 0 && it.remaining === 0) return 100;
    if (typeof it.total === "number" && it.total > 0 && typeof it.remaining === "number") return Math.round((it.remaining / it.total) * 100);
    if (typeof it.usage === "number") return Math.max(0, Math.round(100 - it.usage));
    return null;
  };
  const p = pctLeft(main) ?? 0;
  // always show percent left (0-100); raw credits only in the tooltip
  const num = main.total === 0 && main.remaining === 0 ? "∞" : String(Math.min(100, Math.max(0, p)));
  const line = (k, it) => {
    if (!it) return null;
    const unl = it.total === 0 && it.remaining === 0;
    const val = unl ? "tanpa batas" : (typeof it.remaining === "number" && it.total > 0
      ? `${pctLeft(it)}% sisa (${it.remaining}/${it.total} kredit)` : `${pctLeft(it)}% sisa`);
    const rs = it.reset
      ? (it.reset * 1000 <= Date.now() - 15000
        ? " · waktu reset lewat (memperbarui…)"
        : ` · reset ${new Date(it.reset * 1000).toLocaleString("id-ID", { weekday: "short", hour: "2-digit", minute: "2-digit" })}`)
      : "";
    return `${k}: ${val}${rs}`;
  };
  const tip = ["Kuota Gemini", line("Pro", by.pro), line("Thinking", by.thinking), line("Flash", by.flash)].filter(Boolean).join("\n");
  return { num, pct: p, cls: p > 50 ? "q-good" : p > 20 ? "q-mid" : "q-low", tip };
}
function ring(q) {
  const v = quotaView(q);
  const r = 9, c = 2 * Math.PI * r;
  const off = c * (1 - Math.min(100, Math.max(0, v.pct)) / 100);
  const relCls = quotaReloading ? " q-reloading" : "";
  return `<span class="qring ${v.cls}${relCls}" role="button" data-tip="${esc(v.tip + "\nKlik untuk muat ulang kuota")}">
    <svg viewBox="0 0 24 24"><circle class="qbg" cx="12" cy="12" r="${r}"/><circle class="qfg" cx="12" cy="12" r="${r}" stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${off.toFixed(2)}"/></svg>
    <b>${esc(v.num)}</b></span>`;
}

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2600);
}

async function api(path, body, signal = null) {
  const opt = body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {};
  opt.signal = signal || (typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(15000) : undefined);
  const r = await fetch(BRIDGE + path, opt);
  return r.json();
}

const EFFORT_OPTS = [
  { val: "", label: "Auto", desc: "Ikut pengaturan model", cls: "ef-auto" },
  { val: "low", label: "Rendah", desc: "Cepat & ringan", cls: "ef-low" },
  { val: "medium", label: "Menengah", desc: "Kedalaman seimbang", cls: "ef-med" },
  { val: "high", label: "Tinggi", desc: "Analisis mendalam", cls: "ef-high" },
];
function effortMeta(val) {
  return EFFORT_OPTS.find((x) => x.val === (val || "")) || EFFORT_OPTS[0];
}
function closeEffortMenu() {
  document.querySelectorAll(".effort-menu").forEach((m) => m.remove());
  document.querySelectorAll(".effort-btn.effort-open").forEach((b) => b.classList.remove("effort-open"));
  if (effortMenuAcct !== null) {
    document.querySelectorAll(".card.menu-open").forEach((c) => c.classList.remove("menu-open"));
    effortMenuAcct = null;
  }
}
window.addEventListener("scroll", (ev) => {
  if (effortMenuAcct !== null && !ev.target?.closest?.(".effort-menu")) closeEffortMenu();
}, { passive: true, capture: true });
function openEffortMenu(acctIdx, btn, prov = "gemini") {
  const isGpt = prov === "gpt";
  const isClaude = prov === "claude";
  const isWeb = isGpt || isClaude;
  const key = isWeb ? `${prov}:${acctIdx}` : acctIdx;
  const wasSame = effortMenuAcct === key;
  closeMenu();
  if (wasSame) return;
  const card = btn.closest(".card");
  if (!card) return;
  const curVal = (state?.settings?.[isWeb ? `${prov}_account_efforts` : "account_efforts"] || {})[String(acctIdx)] || "";
  effortMenuAcct = key;
  card.classList.add("menu-open");
  btn.classList.add("effort-open");
  const m = document.createElement("div");
  m.className = `effort-menu${isWeb ? ` ${prov}-menu` : ""}`;
  const who = isGpt ? gptShort((state?.gpt?.accounts || []).find((x) => Number(x.index) === acctIdx) || { index: acctIdx }) : isClaude ? claudeShort((state?.claude?.accounts || []).find((x) => Number(x.index) === acctIdx) || { index: acctIdx }) : labelOf(acctIdx);
  m.innerHTML = `<div class="menu-title">Tingkat Penalaran (${esc(who)})</div>` +
    EFFORT_OPTS.map((o, idx) => {
      const cur = o.val === curVal;
      const desc = isGpt ? (GPT_EFFORT_DESC[o.val] || o.desc) : isClaude ? (CLAUDE_EFFORT_DESC[o.val] || o.desc) : o.desc;
      return `<button type="button" class="effort-opt ${o.cls}${cur ? " cur" : ""}" style="--i:${idx}" data-effort-pick="${esc(o.val)}" data-acct="${acctIdx}" data-prov="${isWeb ? prov : "gemini"}">
        <span class="ef-dot-lg"></span>
        <span class="ef-txt"><b>${esc(o.label)}</b><small>${esc(desc)}</small></span>
        ${cur ? `<span class="ef-chk">${icon("check")}</span>` : ""}
      </button>`;
    }).join("");
  document.body.appendChild(m);
  const br = btn.getBoundingClientRect();
  const mw = m.offsetWidth || 215;
  const mh = m.offsetHeight || 220;
  const left = Math.max(8, Math.min(window.innerWidth - mw - 8, br.right - mw));
  const fitsBelow = br.bottom + 6 + mh <= window.innerHeight - 8;
  const top = fitsBelow ? br.bottom + 6 : Math.max(8, br.top - mh - 6);
  m.style.left = `${Math.round(left)}px`;
  m.style.top = `${Math.round(top)}px`;
  m.style.transformOrigin = fitsBelow ? "top right" : "bottom right";
}

// ---------- account switch & add menu
function closeMenu() {
  document.querySelectorAll(".acct-menu, .effort-menu").forEach((m) => m.remove());
  document.querySelectorAll(".effort-btn.effort-open").forEach((b) => b.classList.remove("effort-open"));
  document.querySelectorAll(".card.menu-open").forEach((c) => c.classList.remove("menu-open"));
  menuSlot = null;
  effortMenuAcct = null;
  addMenuOpen = false;
  render();
}

function openAddAccountMenu() {
  document.querySelectorAll(".acct-menu").forEach((m) => m.remove());
  document.querySelectorAll(".card.menu-open").forEach((c) => c.classList.remove("menu-open"));
  menuSlot = null;
  const card = $("#modeCard");
  if (!card) return;
  const activeSet = new Set((state?.accounts || []).map((a) => a.index));
  const list = [...(state?.google_accounts || [])].sort((a, b) => tierRank(b) - tierRank(a) || a.index - b.index);
  const unused = list.filter((g) => g.email && !activeSet.has(g.index));
  const canAddMore = activeSet.size < 5;
  addMenuOpen = true;
  card.classList.add("menu-open");
  const m = document.createElement("div");
  m.className = "acct-menu add-acct-menu";
  m.innerHTML = `<div class="menu-title">Tambah akun ke slot (${activeSet.size}/5 aktif)</div>` +
    (!canAddMore
      ? `<div class="menu-empty">Sudah penuh 5/5 akun aktif. Hapus salah satu dulu jika ingin mengganti.</div>`
      : unused.map((g) => {
          const tier = tierOf(g);
          const tierTag = tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : "";
          return `<button class="menu-item" data-add-slot="${g.index}">
            <span class="mi-av${tier ? ` tier-${tier.id}` : ""}">${avatarContent(g.photo, esc((g.email || "?")[0].toUpperCase()))}</span>
            <span class="mi-txt"><span class="mi-top"><b>${esc(displayEmail(g.email))}</b>${tierTag}</span><small>sudah login — klik untuk pasang</small></span>
            <span class="mi-add-slot">+ Pasang</span>
          </button>`;
        }).join("") +
        (unused.length ? `<div class="menu-sep"></div>` : "") +
        `<button class="menu-item add" data-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Login akun Google baru…</b><small>tambah akun hingga maksimal 5 akun</small></span></button>`);
  card.appendChild(m);
  if (canAddMore && !openAddAccountMenu._refreshing) {
    openAddAccountMenu._refreshing = true;
    const before = JSON.stringify(list);
    sendExt({ type: "GWB_REGISTER", fresh: true });
    (async () => {
      for (let k = 0; k < 15 && addMenuOpen; k++) {
        await new Promise((r) => setTimeout(r, 1000));
        try { state = await api("/status"); } catch (_) { break; }
        if (JSON.stringify(state.google_accounts || []) !== before && addMenuOpen) {
          openAddAccountMenu();
          break;
        }
      }
      openAddAccountMenu._refreshing = false;
    })();
  }
}

function tierOf(obj) {
  const t = String(obj?.tier || "").toLowerCase();
  if (t === "ultra") return { id: "ultra", label: "ULTRA", rank: 4 };
  if (t === "pro") return { id: "pro", label: "PRO", rank: 3 };
  if (t === "plus") return { id: "plus", label: "PLUS", rank: 2 };
  if (t === "free") return { id: "free", label: "FREE", rank: 1 };
  return null;
}

function tierRank(obj) {
  return tierOf(obj)?.rank || Number(obj?.tier_rank || 0);
}

function avatarContent(photo, fallbackTxt) {
  const fb = `<span class="av-fb">${fallbackTxt}</span>`;
  if (!photo) return fb;
  return `${fb}<img class="av-img" src="${esc(photo)}" alt="" draggable="false" referrerpolicy="no-referrer" onerror="this.remove()" />`;
}

function openMenu(slot, anchor) {
  document.querySelectorAll(".acct-menu").forEach((m) => m.remove());
  document.querySelectorAll(".card.menu-open").forEach((c) => c.classList.remove("menu-open"));
  menuSlot = slot;
  const cur = state.accounts[slot];
  const used = new Map(state.accounts.map((a) => [a.index, a]));
  const list = [...(state.google_accounts || [])].sort((a, b) => tierRank(b) - tierRank(a) || a.index - b.index);
  const m = document.createElement("div");
  m.className = "acct-menu";
  const canRemove = state.accounts.length > 1;
  m.innerHTML = `<div class="menu-title">Pilih atau ganti akun…</div>` +
    (list.length ? "" : `<div class="menu-empty">${icon("loader", "spin")} Membaca akun Google…</div>`) +
    list.map((g) => {
      const isCur = g.index === cur.index;
      const other = used.has(g.index) && !isCur ? used.get(g.index) : null;
      const tier = tierOf(g) || tierOf(used.get(g.index));
      const tierTag = tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : "";
      const sub = isCur ? "sedang dipakai" : other ? `tukar posisi dengan ${shortName(other.email, other.name)}` : "belum dipakai";
      const addSlotBtn = (!isCur && !other && state.accounts.length < 5)
        ? `<span class="mi-add-slot" role="button" tabindex="0" data-add-slot="${g.index}" data-tip="Tambahkan sebagai kartu akun baru">+ Slot</span>`
        : "";
      return `<button class="menu-item ${isCur ? "cur" : ""}" data-pick="${g.index}" ${isCur ? "disabled" : ""}>
        <span class="mi-av${tier ? ` tier-${tier.id}` : ""}">${avatarContent(g.photo, esc((g.email || "?")[0].toUpperCase()))}</span>
        <span class="mi-txt"><span class="mi-top"><b>${esc(displayEmail(g.email))}</b>${tierTag}</span><small>${esc(sub)}</small></span>
        ${addSlotBtn}${isCur ? icon("check", "mi-check") : ""}
      </button>`;
    }).join("") +
    `<div class="menu-sep"></div>` +
    `<button class="menu-item add" data-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Tambah akun Google</b><small>login akun baru di aplikasi</small></span></button>` +
    (canRemove ? `<button class="menu-item danger" data-remove-slot="${cur.index}"><span class="mi-av">${icon("trash")}</span><span class="mi-txt"><b>Hapus akun ini</b><small>copot dari daftar Bridge</small></span></button>` : "");
  const card = anchor.closest(".card");
  card.classList.add("menu-open");
  card.appendChild(m);
  if (!openMenu._refreshing) {
    openMenu._refreshing = true;
    const before = JSON.stringify(list);
    sendExt({ type: "GWB_REGISTER", fresh: true });
    (async () => {
      for (let k = 0; k < 15 && menuSlot === slot; k++) {
        await new Promise((r) => setTimeout(r, 1000));
        try { state = await api("/status"); } catch (_) { break; }
        if (JSON.stringify(state.google_accounts || []) !== before) {
          const btn = document.querySelector(`[data-act=menu][data-slot="${slot}"]`);
          if (menuSlot === slot && btn) openMenu(slot, btn);
          break;
        }
      }
      openMenu._refreshing = false;
    })();
  }
}

async function pickAccount(slot, idx) {
  const slots = state.accounts.map((a) => a.index);
  const from = slots[slot];
  const otherSlot = slots.indexOf(idx);
  if (otherSlot >= 0) slots[otherSlot] = from; // swap places if already used
  slots[slot] = idx;
  const g = (state.google_accounts || []).find((x) => x.index === idx);
  await setSettings({ slots }, `Diganti ke ${g?.email || "akun lain"}`);
  if (otherSlot < 0) sendExt({ type: "GWB_SWAP", from, to: idx });
  else sendExt({ type: "GWB_OPEN", account: idx, focus: false });
  menuSlot = null;
  refresh();
}

// ---------- render
function skeletonAccounts(label = "Memuat akun Gemini…") {
  return `<section class="card loading-card">${icon("loader", "spin")}<span>${esc(label)}</span></section>` +
    [0, 1].map(() => `<section class="card skel-card"><div class="skel-row"><div class="skel-av"></div><div class="skel-lines"><div class="skel-line"></div><div class="skel-line sm"></div></div></div></section>`).join("");
}

const BOOT_CHECK_SVG = `<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 6.3 4.8 8.6 9.5 3.6"/></svg>`;
const BOOT_WARN_SVG = `<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 3.2v3.3M6 8.8h.01"/></svg>`;
const BOOT_ERR_SVG = `<svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3.5 3.5l5 5M8.5 3.5l-5 5"/></svg>`;

function renderBootSplash(s) {
  const splash = $("#bootSplash");
  if (!splash || splashDone) return;
  const sub = $("#bootSub");
  const stepsEl = $("#bootSteps");
  const acctsEl = $("#bootAccts");

  const hasAnyEmail = !!(s && s.accounts.some((a) => !!a.email));
  const needsCaptcha = !!(s && s.needs_captcha);
  const needsLogin = !!(s && s.needs_login && !needsCaptcha);
  const warmingUp = !!(s && !needsLogin && !needsCaptcha && !s.browser_sleeping && (!s.extension_online || (onlineSince && Date.now() - onlineSince < 7000)));
  const emails = s ? s.accounts.filter((a) => !!a.email) : [];
  const isWv = s?.engine === "webview2";

  const steps = [
    s === undefined
      ? { label: "Server bridge", cls: "active", tag: "menghubungkan…" }
      : s === null
        ? { label: "Server bridge", cls: "err", tag: "mati" }
        : { label: "Server bridge", cls: "done", tag: "aktif" },
    !s
      ? { label: isWv ? "Engine WebView2" : "Browser tersembunyi", cls: "pending", tag: "menunggu" }
      : s.browser_sleeping
        ? { label: isWv ? "Engine WebView2" : "Browser tersembunyi", cls: "warn", tag: "mode tidur" }
        : s.extension_online
          ? { label: isWv ? "Engine WebView2" : "Browser tersembunyi", cls: "done", tag: "siap" }
          : { label: isWv ? "Engine WebView2" : "Browser tersembunyi", cls: "active", tag: "menyalakan…" },
    !s
      ? { label: isWv ? "Worker terhubung" : "Ekstensi terhubung", cls: "pending", tag: "menunggu" }
      : s.browser_sleeping
        ? { label: isWv ? "Worker terhubung" : "Ekstensi terhubung", cls: "warn", tag: "tidur" }
        : s.extension_online
          ? { label: isWv ? "Worker terhubung" : "Ekstensi terhubung", cls: "done", tag: "terhubung" }
          : { label: isWv ? "Worker terhubung" : "Ekstensi terhubung", cls: "active", tag: "menunggu…" },
    !s || s.browser_sleeping
      ? { label: "Akun Gemini", cls: s?.browser_sleeping ? "warn" : "pending", tag: s?.browser_sleeping ? "tidur" : "menunggu" }
      : needsCaptcha
        ? { label: "Akun Gemini", cls: "warn", tag: "perlu verifikasi" }
        : hasAnyEmail
          ? { label: "Akun Gemini", cls: "done", tag: bootQuotaKick ? `${emails.length} siap · kuota baru` : `${emails.length} siap` }
          : (!warmingUp || needsLogin)
            ? { label: "Akun Gemini", cls: "warn", tag: "perlu login" }
            : { label: "Akun Gemini", cls: "active", tag: "mendeteksi…" },
  ];

  if (sub) {
    sub.textContent = s === undefined
      ? "Menghubungkan sistem…"
      : s === null
        ? "Server bridge belum berjalan"
        : s.browser_sleeping
          ? "Browser dalam mode tidur hemat RAM"
          : hasAnyEmail
            ? "Semua siap! Membuka kontrol…"
            : s.extension_online
              ? (warmingUp ? "Menghubungkan akun Gemini…" : "Menunggu login akun Google…")
              : "Menyalakan browser & ekstensi…";
  }

  if (stepsEl) {
    if (stepsEl.children.length !== steps.length) {
      stepsEl.innerHTML = steps.map(() =>
        `<div class="boot-step"><span class="boot-dot"></span><span class="boot-step-label"></span><span class="boot-step-tag"></span></div>`
      ).join("");
    }
    steps.forEach((st, idx) => {
      const row = stepsEl.children[idx];
      if (!row) return;
      row.className = `boot-step ${st.cls}`;
      const glyph = st.cls === "done" ? BOOT_CHECK_SVG : st.cls === "warn" ? BOOT_WARN_SVG : st.cls === "err" ? BOOT_ERR_SVG : "";
      const dot = row.children[0];
      if (dot && dot.dataset.cls !== st.cls) {
        dot.dataset.cls = st.cls;
        dot.innerHTML = glyph;
      }
      if (row.children[1] && row.children[1].textContent !== st.label) row.children[1].textContent = st.label;
      if (row.children[2] && row.children[2].textContent !== st.tag) row.children[2].textContent = st.tag;
    });
  }
  const progBar = $("#bootProg span");
  if (progBar) {
    const doneN = steps.filter((x) => x.cls === "done").length;
    const actN = steps.filter((x) => x.cls === "active" || x.cls === "warn").length;
    const pct = Math.min(100, Math.max(14, Math.round(((doneN + actN * 0.45) / steps.length) * 100)));
    progBar.style.width = `${pct}%`;
  }

  if (acctsEl) {
    const key = emails.map((a) => `${a.index}:${a.email}:${a.state}:${a.enabled}`).join("|");
    if (key !== lastBootAcctsKey) {
      lastBootAcctsKey = key;
      acctsEl.innerHTML = emails.map((a, idx) => {
        const cls = a.state === "busy" ? "busy" : (a.state === "offline" || !a.enabled) ? "off" : "";
        return `<span class="boot-acct ${cls}" style="animation-delay:${idx * 100}ms"><i></i>${esc(shortName(a.email, a.name))}</span>`;
      }).join("");
    }
  }
  syncSpinners(splash);

  const elapsed = Date.now() - splashStart;
  const isFast = splash.classList.contains("fast");
  // hold until the logo has fully assembled (sparkle lands ~1.96s normal / ~0.92s fast)
  const minWait = isFast ? 1000 : 2050;
  const maxWait = isFast ? 2600 : 4500;
  const readyToHide =
    elapsed >= maxWait ||
    (elapsed >= minWait && (s === null || s?.browser_sleeping || hasAnyEmail || (s && !warmingUp)));

  clearTimeout(splashTimer);
  if (readyToHide) {
    splashDone = true;
    const seq = splashSeq;
    const good = !!(s && hasAnyEmail);
    if (progBar) progBar.style.width = "100%";
    if (good && sub) sub.textContent = bootQuotaKick ? "Siap! Kuota akun disegarkan" : "Semua siap!";
    splash.classList.add("ready");
    if (good) splash.classList.add("ok");
    setTimeout(() => {
      if (seq !== splashSeq) return;
      splash.classList.add("out");
      revealCards();
      syncCrashAutoTimer();
      requestAnimationFrame(() => { syncModeThumb(true); syncAcctLockRing(true); });
      setTimeout(() => {
        if (seq !== splashSeq) return;
        splash.classList.remove("fast", "ready", "ok");
        syncAcctLockRing(true);
      }, 560);
    }, good ? 420 : 160);
  } else {
    const wait = Math.max(140, (minWait + 40) - elapsed);
    splashTimer = setTimeout(() => renderBootSplash(state), wait);
  }
}

let _bootAudioCtx = null;
let _bootSoundToken = 0;
let _bootActiveOscs = [];

function _bootSoundEnabled() {
  if (state?.settings && typeof state.settings.boot_sound === "boolean") return state.settings.boot_sound;
  try {
    const v = localStorage.getItem("gwb_boot_sound");
    if (v === "0") return false;
  } catch (_) {}
  return true;
}

function stopBootSound() {
  _bootSoundToken++;
  for (const osc of _bootActiveOscs) {
    try { osc.stop(); } catch (_) {}
  }
  _bootActiveOscs = [];
}

function playBootSound(fast = false, force = false) {
  if (!force && document.visibilityState === "hidden") return;
  if (!force && !_bootSoundEnabled()) return;
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return;
  stopBootSound();
  const tok = _bootSoundToken;
  try {
    if (!_bootAudioCtx || _bootAudioCtx.state === "closed") _bootAudioCtx = new AC();
    const ctx = _bootAudioCtx;
    const trigger = () => {
      if (tok !== _bootSoundToken || ctx.state !== "running") return;
      const t0 = ctx.currentTime + 0.02;
      const master = ctx.createGain();
      master.gain.setValueAtTime(0.24, t0);

      const lpf = ctx.createBiquadFilter();
      lpf.type = "lowpass";
      lpf.frequency.setValueAtTime(4200, t0);

      // Gentle airy echo tail
      const delay = ctx.createDelay(0.4);
      delay.delayTime.setValueAtTime(fast ? 0.085 : 0.125, t0);
      const fb = ctx.createGain();
      fb.gain.setValueAtTime(0.22, t0);
      const wet = ctx.createGain();
      wet.gain.setValueAtTime(0.28, t0);
      const delayLpf = ctx.createBiquadFilter();
      delayLpf.type = "lowpass";
      delayLpf.frequency.setValueAtTime(2200, t0);

      lpf.connect(master);
      lpf.connect(delay);
      delay.connect(delayLpf);
      delayLpf.connect(fb);
      fb.connect(delay);
      delayLpf.connect(wet);
      wet.connect(master);
      master.connect(ctx.destination);

      const note = (freq, startOff, dur, vol, type = "sine", slideFrom = null) => {
        const s = t0 + startOff;
        const osc = ctx.createOscillator();
        const g = ctx.createGain();
        osc.type = type;
        if (slideFrom) {
          osc.frequency.setValueAtTime(slideFrom, s);
          osc.frequency.exponentialRampToValueAtTime(freq, s + Math.min(0.08, dur * 0.35));
        } else {
          osc.frequency.setValueAtTime(freq, s);
        }
        g.gain.setValueAtTime(0.0001, s);
        g.gain.linearRampToValueAtTime(vol, s + Math.min(0.028, dur * 0.2));
        g.gain.exponentialRampToValueAtTime(0.0001, s + dur);
        osc.connect(g);
        g.connect(lpf);
        osc.start(s);
        osc.stop(s + dur + 0.03);
        _bootActiveOscs.push(osc);
      };

      const k = fast ? 0.46 : 1.0;
      // 1) Warm tile swell
      note(261.63, 0.02 * k, 0.95 * k, 0.14, "sine", 220.0);
      note(392.00, 0.06 * k, 0.95 * k, 0.09, "sine");

      // 2) Crystalline logo assembly notes (ears -> bridge)
      note(659.25, 0.34 * k, 0.42 * k, 0.13, "sine");
      note(1318.51, 0.34 * k, 0.30 * k, 0.025, "triangle");
      note(783.99, 0.48 * k, 0.45 * k, 0.14, "sine");
      note(987.77, 0.82 * k, 0.48 * k, 0.13, "sine");
      note(1174.66, 1.06 * k, 0.48 * k, 0.14, "sine");

      // 3) Sparkle & shockwave bloom chord (Cmaj9 shimmer)
      const hit = 1.30 * k;
      const tail = fast ? 0.85 : 1.25;
      note(523.25, hit, tail, 0.13, "sine");
      note(783.99, hit + 0.01, tail, 0.11, "sine");
      note(1318.51, hit + 0.02, tail * 0.95, 0.10, "sine");
      note(1567.98, hit + 0.03, tail * 0.85, 0.075, "sine");
      note(1572.50, hit + 0.03, tail * 0.85, 0.045, "sine");
      note(2093.00, hit + 0.05, tail * 0.72, 0.032, "triangle");
    };
    if (ctx.state === "running") {
      trigger();
    } else {
      ctx.resume().then(trigger).catch(() => {});
    }
  } catch (_) {}
}

function playBootSplash(force = false, fast = false) {
  const splash = $("#bootSplash");
  if (!splash) return;
  if (!force && splashDone) return;
  if (force) lastBootAcctsKey = "";
  splashSeq++;
  splashDone = false;
  splashStart = Date.now();
  splash.classList.remove("out", "play", "fast", "ready", "ok");
  if (fast) splash.classList.add("fast");
  void splash.offsetWidth;
  splash.classList.add("play");
  playBootSound(fast, false);
  renderBootSplash(state);
}

window.__gwbPlayOpen = (withSplash = false, fastSplash = false, skipBodyFade = false) => {
  closingAnim = false;
  document.body.style.opacity = "1";
  document.body.classList.remove("app-closing", "app-opening", "app-reloading");
  if (!skipBodyFade) {
    void document.body.offsetWidth;
    document.body.classList.add("app-opening");
    clearTimeout(openAnimTimer);
    openAnimTimer = setTimeout(() => document.body.classList.remove("app-opening"), 340);
  }
  const hasReady = !!(state?.accounts?.some((a) => !!a.email));
  if ((withSplash || !splashDone) && !hasReady) {
    playBootSplash(withSplash, fastSplash);
  } else {
    splashDone = true;
    $("#bootSplash")?.classList.add("out");
    revealCards();
    requestAnimationFrame(() => { syncModeThumb(true); syncAcctLockRing(true); });
  }
};

function closeWithAnim(notifyNative = true) {
  if (closingAnim) return;
  closingAnim = true;
  stopBootSound();
  closeSelects();
  closeConnMenu();
  if (menuSlot !== null) closeMenu();
  document.body.classList.remove("app-opening");
  document.body.classList.add("app-closing");
  if (notifyNative) {
    if (window.pywebview?.api?.hide) window.pywebview.api.hide();
    else if (IS_EXT) setTimeout(() => window.close(), 160);
  }
}

window.__gwbStartClose = () => closeWithAnim(false);
window.__gwbResetClose = () => {
  closingAnim = false;
  document.body.classList.remove("app-closing", "app-opening");
};

function fmtWhen(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000), now = new Date();
  const hm = d.toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return "hari ini " + hm;
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return "kemarin " + hm;
  return d.toLocaleDateString("id-ID", { day: "numeric", month: "short" }) + " " + hm;
}
function fmtSpan(sec) {
  sec = Math.round(sec || 0);
  if (sec < 90) return sec + " dtk";
  if (sec < 5400) return Math.round(sec / 60) + " mnt";
  return (sec / 3600).toFixed(1).replace(".", ",") + " jam";
}

const CRASH_AUTO_HIDE_MS = 6000;
let crashKey = "";
let crashDismissedKey = "";
let crashAutoTimer = 0;
let crashRemainMs = 0;
let crashArmedAt = 0;
let crashHover = false;
let crashLeaving = false;

function dismissCrashBanner() {
  const ban = $("#crashBanner");
  clearTimeout(crashAutoTimer);
  crashAutoTimer = 0;
  crashRemainMs = 0;
  if (crashKey) crashDismissedKey = crashKey;
  if (!ban || ban.hidden || crashLeaving) return;
  crashLeaving = true;
  ban.classList.remove("is-counting");
  ban.classList.add("is-leaving");
  setTimeout(async () => {
    ban.hidden = true;
    ban.classList.remove("is-leaving");
    crashLeaving = false;
    try { await api("/ext/action", { action: "crash_ack" }); } catch (_) {}
    refresh();
  }, 270);
}

function syncCrashAutoTimer() {
  const ban = $("#crashBanner");
  if (!ban || ban.hidden || crashLeaving || !crashKey || crashKey === crashDismissedKey) return;
  const canRun = splashDone && !document.hidden && !crashHover;
  if (!canRun) {
    if (crashAutoTimer) {
      clearTimeout(crashAutoTimer);
      crashAutoTimer = 0;
      crashRemainMs = Math.max(0, crashRemainMs - Math.max(0, Date.now() - crashArmedAt));
    }
    return;
  }
  if (!crashAutoTimer && crashRemainMs > 0) {
    if (!ban.classList.contains("is-counting")) {
      void ban.offsetWidth;
      ban.classList.add("is-counting");
    }
    crashArmedAt = Date.now();
    crashAutoTimer = setTimeout(() => {
      crashAutoTimer = 0;
      dismissCrashBanner();
    }, crashRemainMs);
  }
}

document.addEventListener("visibilitychange", syncCrashAutoTimer);

let brainOpen = false;
let lastBrainData = null;
let memOpen = false;
let lastMemData = null;
let memTargetMode = "bridge";
let memFilterScope = "all";

function renderMemory(m) {
  if (m) lastMemData = m;
  const sub = $("#memSub"), btn = $("#memPanelBtn");
  if (!sub) return;
  if (btn && !btn.innerHTML) btn.innerHTML = icon("brain") + "Kelola";
  if (btn) {
    btn.classList.toggle("on", memOpen);
    btn.setAttribute("aria-expanded", String(memOpen));
  }
  const mb = $("#memoryBridge");
  if (mb && m) mb.checked = m.enabled !== false;
  const vb = $("#memVaultBtn");
  if (vb) vb.hidden = !(m && m.obsidian_detected);
  if (!m) { sub.textContent = "tidak aktif (backend lama)"; return; }
  const parts = [`${m.total || 0} memori`];
  if (m.obsidian_detected) parts.push(`Obsidian (${m.obsidian_count || 0} note)`);
  else parts.push(`Hermes + Bridge`);
  sub.textContent = m.enabled === false ? "dimatikan — memori tidak disuntikkan" : parts.join(" · ");
  const list = $("#memList");
  if (!memOpen || !list) return;
  const q = ($("#memSearch")?.value || "").trim().toLowerCase();
  const toks = q ? q.replace(/^#/, "").split(/[\s,]+/).filter((t) => t.length >= 2) : [];
  let items = m.items || [];
  if (memFilterScope === "obsidian") items = items.filter((it) => it.source === "obsidian");
  else if (memFilterScope === "hermes") items = items.filter((it) => it.source === "hermes" || it.source === "user" || it.source === "bridge");
  if (toks.length) {
    items = items.filter((it) => {
      const hay = `${it.title || ""} ${it.rel || ""} ${it.tag || ""} ${it.text || ""}`.toLowerCase();
      return toks.every((t) => hay.includes(t));
    });
  }
  if (!items.length) {
    list.innerHTML = `<div class="brain-empty">${q ? "Tidak ada catatan yang cocok." : 'Belum ada memori tersimpan. Tulis di atas atau katakan "ingat..." di chat.'}</div>`;
    return;
  }
  list.innerHTML = items.slice(0, 45).map((it) => {
    const src = it.source || "bridge";
    const isObs = src === "obsidian";
    const lbl = isObs ? (it.tag || "Vault") : (src === "user" ? "USER" : (src === "hermes" ? "HERMES" : "INBOX"));
    const linkCnt = (it.links || 0) + (it.backlinks || 0);
    const titleHtml = it.title
      ? `<div class="mem-title-row"><button type="button" class="mem-title-btn" data-memread="${esc(it.rel || "")}">[[${esc(it.title)}]]</button>${linkCnt ? `<span class="mem-links">↔ ${linkCnt}</span>` : ""}</div>`
      : "";
    const openBtn = it.rel ? `<button type="button" class="mem-open" data-memopen="${esc(it.rel)}" title="Buka di Obsidian">↗</button>` : "";
    const canDel = !isObs || String(it.rel || "").startsWith("00 Inbox/");
    const delBtn = canDel ? `<button type="button" class="mem-del" data-memdel="${esc(it.id || "")}" data-memsrc="${esc(src)}" title="Hapus memori">&times;</button>` : "";
    return `<div class="mem-item"><span class="mem-tag ${esc(src)}">${esc(lbl)}</span>` +
      `<div class="mem-main">${titleHtml}<span class="mem-txt">${esc(it.text || "")}</span></div>` +
      `${openBtn}${delBtn}</div>`;
  }).join("");
}
const BRAIN_SRC = { resep: "resep", ingatan: "ingatan", "tanya Gemini": "tanya Gemini", satpam: "satpam hang", dicatat: "belum dikenal" };
function renderBrain(b) {
  if (b) lastBrainData = b;
  const sub = $("#brainSub"), row = sub?.closest(".brain-row"), btn = $("#brainLogBtn");
  if (!sub) return;
  if (btn && !btn.innerHTML) btn.innerHTML = icon("activity") + "Riwayat";
  if (btn) {
    btn.classList.toggle("on", brainOpen);
    btn.setAttribute("aria-expanded", String(brainOpen));
  }
  if (!b) { sub.textContent = "tidak aktif (backend lama)"; return; }
  $("#brainOn").checked = !!b.enabled;
  $("#brainAi").checked = !!b.ai;
  const t = b.totals || {};
  const cool = Object.entries(b.cooldown || {}).map(([a, s]) => `${a} istirahat ${Math.ceil(s / 60)}m`);
  const parts = b.enabled
    ? [`${t.healed || 0} diperbaiki`, `${b.learned || 0} dipelajari`, ...(t.failed ? [`${t.failed} kambuh`] : []), ...(b.evaluating ? [`${b.evaluating} dinilai`] : []), ...cool]
    : ["mati — error tidak ditangani otomatis"];
  sub.textContent = parts.join(" · ");
  row.dataset.tip = `Otak memantau log & kesehatan bridge, mencocokkan error dengan ${b.recipes} resep, memilih obat yang paling sering berhasil, dan bertanya ke Gemini untuk error baru (lalu diingat). Aksinya hanya yang aman: reset tab, istirahatkan akun, chat baru, perbaiki JSON, hemat RAM, pulihkan browser, restart app.`;
  row.classList.toggle("is-working", !!b.evaluating);
  const list = $("#brainList");
  if (!brainOpen || !list) return;
  const ev = b.events || [];
  if (!ev.length) { list.innerHTML = `<div class="brain-empty">Belum ada masalah yang perlu diobati. Aman.</div>`; return; }
  const cls = { sembuh: "ok", kambuh: "bad", dinilai: "wait", "perlu kamu": "user", restart: "wait", ditunggu: "", dilewati: "" };
  list.innerHTML = ev.map((e) => {
    const res = e.result || "";
    return `<div class="brain-ev ${cls[res] || ""}"><span class="dot"></span>` +
      `<span><b>${esc(e.why || e.issue)}</b>${e.acct != null ? ` · u${e.acct}` : ""}</span>` +
      `<time>${fmtWhen(e.ts)}</time>` +
      `<span class="act">${esc(e.action_text || e.action)} — ${esc(e.result_now || "")}` +
      ` · <i>${esc(res)}</i> · ${esc(BRAIN_SRC[e.source] || e.source || "")}</span></div>`;
  }).join("");
}

function renderCrash(cg) {
  const sub = $("#crashSub"), ban = $("#crashBanner");
  if (!ban.dataset.boundAuto) {
    ban.dataset.boundAuto = "1";
    ban.addEventListener("pointerenter", () => { crashHover = true; syncCrashAutoTimer(); });
    ban.addEventListener("pointerleave", () => { crashHover = false; syncCrashAutoTimer(); });
  }
  if (!cg) {
    clearTimeout(crashAutoTimer); crashAutoTimer = 0; crashRemainMs = 0; crashLeaving = false;
    ban.classList.remove("is-counting", "is-leaving");
    sub.textContent = "tidak aktif (backend lama)"; ban.hidden = true; return;
  }
  const parts = [`${cg.total}x mati mendadak`];
  if (cg.total) parts.push(`laptop ${cg.power} · crash ${cg.crash}`);
  if (cg.restarts) parts.push(`restart otomatis ${cg.restarts}`);
  if (cg.update_restarts) parts.push(`restart update ${cg.update_restarts}`);
  if (cg.doctor_restarts) parts.push(`restart oleh otak ${cg.doctor_restarts}`);
  sub.textContent = parts.join(" · ");
  const last = cg.last;
  sub.parentElement.dataset.tip = last
    ? `Terakhir: ${last.reason_text}, ${fmtWhen(last.last_alive)} (jalan ${fmtSpan(last.uptime_s)}). Tiap 15 dtk status disimpan; kalau sesi berikutnya menemukan status masih "jalan", itu dihitung mati mendadak. Shutdown Windows normal & tombol Keluar tidak dihitung.`
    : "Belum pernah mati mendadak. Shutdown Windows normal & tombol Keluar tidak dihitung.";
  const show = !!(cg.unseen && last);
  if (!show) {
    clearTimeout(crashAutoTimer); crashAutoTimer = 0; crashRemainMs = 0; crashLeaving = false;
    ban.classList.remove("is-counting", "is-leaving");
    ban.hidden = true;
    return;
  }
  const key = String(last.ts);
  if (crashLeaving || key === crashDismissedKey) return;
  ban.hidden = false;
  if (key !== crashKey) {
    crashKey = key;
    clearTimeout(crashAutoTimer); crashAutoTimer = 0;
    crashRemainMs = CRASH_AUTO_HIDE_MS;
    ban.classList.remove("is-counting", "is-leaving");
    const isPower = last.reason === "power";
    $("#crashIc").innerHTML = icon(isPower ? "power" : "bug");
    ban.classList.toggle("is-crash", !isPower);
    $("#crashTitle").textContent = isPower ? "Laptop sempat mati mendadak" : "Aplikasi sempat crash";
    const fixed = (last.repaired || []).length;
    $("#crashText").textContent =
      `Terakhir hidup ${fmtWhen(last.last_alive)} (jalan ${fmtSpan(last.uptime_s)}). ` +
      `Bridge sudah dipulihkan otomatis` + (fixed ? `, ${fixed} file data diperbaiki.` : ", data aman.") +
      ` Total ${cg.total}x.`;
  }
  syncCrashAutoTimer();
}

let updateDismissedKey = "";
let updateErrDismissed = false;
let updatingNow = false;
let updateRestartingDown = false;
let updateDoneHold = false;
let updateLocalStage = null;

function fmtBytes(n) {
  if (!n || n <= 0) return "0 KB";
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}
function fmtSpeed(bps) {
  if (!bps || bps <= 0) return "";
  if (bps < 1024 * 1024) return `${(bps / 1024).toFixed(0)} KB/s`;
  return `${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
}

function renderUpdate(upd) {
  const ban = $("#updateBanner"), rowTxt = $("#updateRowTxt");
  const availRow = $("#updateAvailRow"), liveBox = $("#updateLiveBox");
  const applyRowBtn = $("#applyUpdateBtn"), checkBtn = $("#checkUpdateBtn");
  const applyBanBtn = $("#updateApplyBtn");
  if (!upd && !updatingNow && !updateDoneHold) {
    if (ban) { ban.hidden = true; ban.className = "card update-banner"; }
    if (applyRowBtn) applyRowBtn.hidden = true;
    if (rowTxt) rowTxt.textContent = "tidak aktif";
    return;
  }
  const u = upd || updateLocalStage || {};
  const curSha = u.current_sha ? u.current_sha.slice(0, 7) : "lokal";
  const curVer = u.current_version ? `v${u.current_version}` : "";
  const remSha = u.remote_sha ? u.remote_sha.slice(0, 7) : "";
  const key = u.remote_sha || u.remote_version || "";
  const phase = updateDoneHold ? "done" : (u.phase || (u.applying || updatingNow ? "downloading" : ""));
  const isError = !updatingNow && !updateDoneHold && phase === "error" && !!u.error && !updateErrDismissed;
  const isActive = !!(updateDoneHold || updatingNow || u.applying || isError);

  if (rowTxt) {
    if (updateDoneHold) {
      rowTxt.textContent = "Pembaruan selesai, memuat ulang…";
    } else if (u.applying || updatingNow) {
      const pctTxt = u.progress > 0 ? ` (${u.progress}%)` : "";
      rowTxt.textContent = `${u.stage || "Mengunduh & memasang update…"}${pctTxt}`;
    } else if (u.checking) {
      rowTxt.textContent = "Memeriksa pembaruan…";
    } else if (isError) {
      rowTxt.textContent = `Gagal pasang update · ${String(u.error).slice(0, 32)}`;
    } else if (u.available) {
      const msg = (u.commit_message || "").split("\n")[0].slice(0, 48);
      rowTxt.textContent = `Baru ${remSha}${msg ? " · " + msg : ""}`;
    } else if (u.error) {
      rowTxt.textContent = `${curVer} (${curSha}) · gagal cek`;
    } else if (u.last_check) {
      rowTxt.textContent = `${curVer} (${curSha}) · terbaru`;
    } else {
      rowTxt.textContent = `${curVer} (${curSha}) · belum dicek`;
    }
  }
  if (applyRowBtn) applyRowBtn.hidden = !(u.available && !u.checking && !isActive);
  if (checkBtn) checkBtn.disabled = !!(u.checking || u.applying || updatingNow || updateDoneHold);

  const showAvail = !isActive && !!(u.available && !u.checking && updateDismissedKey !== key);
  if (ban) {
    ban.hidden = !(isActive || showAvail);
    ban.classList.toggle("is-applying", isActive && !updateDoneHold && !isError);
    ban.classList.toggle("is-done", !!updateDoneHold);
    ban.classList.toggle("is-error", !!isError);
    if (availRow) availRow.hidden = !showAvail;
    if (liveBox) liveBox.hidden = !isActive;

    if (showAvail) {
      const icEl = $("#updateIc");
      if (icEl) icEl.innerHTML = icon("download");
      const titleEl = $("#updateTitle");
      if (titleEl) titleEl.textContent = "Update tersedia";
      const verPill = $("#updateVerPill");
      if (verPill) {
        const tag = u.remote_version ? `v${u.remote_version}${remSha ? " · " + remSha : ""}` : remSha;
        verPill.hidden = !tag;
        verPill.textContent = tag;
      }
      const textEl = $("#updateText");
      const note = (u.commit_message || "").split("\n")[0];
      if (textEl) textEl.textContent = note || `Pembaruan dari ${u.repo || "GitHub"} siap dipasang.`;
      if (applyBanBtn) { applyBanBtn.disabled = false; applyBanBtn.innerHTML = icon("download") + "Unduh & Pasang"; }
    } else if (isActive && liveBox) {
      const pct = updateDoneHold ? 100 : Math.max(0, Math.min(100, Number(u.progress || (updatingNow ? 6 : 0))));
      const icEl = $("#updLiveIc");
      if (icEl) {
        const icName = updateDoneHold ? "check" : isError ? "alert" : "loader";
        const icCls = updateDoneHold || isError ? "" : "spin";
        const sig = `${icName}:${icCls}`;
        if (icEl.dataset.sig !== sig) {
          icEl.dataset.sig = sig;
          icEl.innerHTML = icon(icName, icCls);
        }
      }
      const titleEl = $("#updLiveTitle");
      if (titleEl) {
        titleEl.textContent = updateDoneHold
          ? "Pembaruan selesai dipasang!"
          : isError
            ? "Gagal memasang pembaruan"
            : (phase === "verifying" || phase === "extracting")
              ? "Memeriksa & mengekstrak arsip…"
              : (phase === "installing" || phase === "restarting" || updateRestartingDown)
                ? "Memasang & memulai ulang…"
                : "Mengunduh pembaruan…";
      }
      const verEl = $("#updLiveVer");
      if (verEl) {
        const vTxt = remSha ? (u.remote_version ? `v${u.remote_version} · ${remSha}` : remSha) : "";
        verEl.hidden = !vTxt;
        verEl.textContent = vTxt;
      }
      const pctEl = $("#updPctPill");
      if (pctEl) pctEl.textContent = isError ? "Gagal" : `${pct}%`;
      const fillEl = $("#updProgFill");
      if (fillEl) fillEl.style.width = `${isError ? 100 : pct}%`;
      const stageEl = $("#updStageTxt");
      if (stageEl) {
        stageEl.textContent = updateDoneHold
          ? "Menyinkronkan tampilan versi terbaru…"
          : isError
            ? String(u.error || "Terjadi kesalahan saat memperbarui")
            : updateRestartingDown
              ? "Menyalin berkas & menyambung kembali ke bridge…"
              : (u.stage || "Mengunduh paket pembaruan dari GitHub…");
      }
      const statsEl = $("#updStatsTxt");
      const speedEl = $("#updSpeedTxt");
      if (statsEl && speedEl) {
        if (updateDoneHold) {
          statsEl.textContent = "Semua berkas berhasil diperbarui";
          speedEl.textContent = "100%";
        } else if (isError) {
          statsEl.textContent = "Pembaruan dibatalkan";
          speedEl.textContent = "";
        } else if (phase === "downloading") {
          const dlB = Number(u.dl_bytes || 0);
          const dlT = Number(u.dl_total || 0);
          statsEl.textContent = dlT > 0 ? `${fmtBytes(dlB)} / ${fmtBytes(dlT)}` : dlB > 0 ? `${fmtBytes(dlB)} diunduh` : "Menghubungkan ke codeload.github.com…";
          speedEl.textContent = fmtSpeed(u.dl_speed);
        } else if (phase === "verifying" || phase === "extracting") {
          statsEl.textContent = u.dl_bytes > 0 ? `Arsip ${fmtBytes(u.dl_bytes)} terverifikasi` : "Memvalidasi paket ZIP…";
          speedEl.textContent = "Langkah 2/3";
        } else {
          statsEl.textContent = "Pengaturan, akun & riwayat tetap aman";
          speedEl.textContent = "Langkah 3/3";
        }
      }
      // Step pipeline states: dl -> ext -> inst
      const stepMap = {
        dl: updateDoneHold ? "done" : isError ? "err" : (phase === "downloading" || !phase) ? "active" : "done",
        ext: updateDoneHold ? "done" : (phase === "verifying" || phase === "extracting") ? "active" : (phase === "installing" || phase === "restarting") ? "done" : "",
        inst: updateDoneHold ? "done" : (phase === "installing" || phase === "restarting" || updateRestartingDown) ? "active" : "",
      };
      if (isError) {
        if (u.progress >= 70 && u.progress < 90) { stepMap.dl = "done"; stepMap.ext = "err"; }
        else if (u.progress >= 90) { stepMap.dl = "done"; stepMap.ext = "done"; stepMap.inst = "err"; }
      }
      $("#updSteps")?.querySelectorAll(".upd-step").forEach((st) => {
        const k = st.dataset.step;
        const stCls = stepMap[k] || "";
        st.classList.toggle("active", stCls === "active");
        st.classList.toggle("done", stCls === "done");
        st.classList.toggle("err", stCls === "err");
      });
      const errActs = $("#updErrActs");
      if (errActs) errActs.hidden = !isError;
    }
  }

  const dr = $("#updateNotesDrawer"), nBtn = $("#updateNotesBtn");
  if (nBtn) nBtn.classList.toggle("on", !!(dr && !dr.hidden));
  if (dr && !dr.hidden) {
    const statusTxt = (u.applying || updatingNow)
      ? `${u.stage || "Memasang update…"}${u.progress ? ` (${u.progress}%)` : ""}`
      : u.checking
        ? "Mengecek…"
        : u.available
          ? `Update ada (${u.remote_version ? "v" + u.remote_version : remSha || "baru"})`
          : u.error
            ? "Gagal cek"
            : u.last_check
              ? "Versi terbaru"
              : "Belum dicek";
    const cDate = u.commit_date ? new Date(u.commit_date).toLocaleString("id-ID", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
    const lastChk = u.last_check ? hhmm(u.last_check) : "-";
    const noteBody = u.error
      ? `<div class="upd-msg err">${esc(u.error)}</div>`
      : u.commit_message
        ? `<div class="upd-msg">${esc(u.commit_message)}</div>`
        : `<div class="upd-msg">${u.available ? "Update siap dipasang." : "Belum ada update baru."}</div>`;
    const drawerBtn = (u.available && !isActive && !u.checking)
      ? `<div class="upd-drawer-foot"><button class="mini-btn primary" id="drawerApplyBtn">${icon("download")}Unduh &amp; Pasang</button></div>`
      : "";
    const drHtml =
      `<div class="upd-kv">` +
      `<span><b>Status:</b> ${esc(statusTxt)}</span>` +
      `<span><b>Terpasang:</b> ${esc(curVer || "-")} (${esc(curSha)})</span>` +
      (remSha ? `<span><b>GitHub:</b> ${esc(u.remote_version ? "v" + u.remote_version + " · " : "")}${esc(remSha)}</span>` : "") +
      `</div>` +
      noteBody +
      `<div class="upd-meta">${esc(u.repo || "github")} (${esc(u.branch || "main")})${cDate ? " · Commit " + esc(cDate) : ""} · Dicek ${esc(lastChk)}</div>` +
      drawerBtn;
    if (dr.dataset.sig !== drHtml) {
      dr.dataset.sig = drHtml;
      dr.innerHTML = drHtml;
    }
  }
}

async function doApplyUpdate() {
  if (updatingNow || updateDoneHold) return;
  updatingNow = true;
  updateErrDismissed = false;
  updateRestartingDown = false;
  updateLocalStage = {
    ...(state?.update || {}),
    applying: true,
    phase: "downloading",
    progress: 3,
    stage: "Menghubungi GitHub…",
    error: null,
  };
  renderUpdate(updateLocalStage);
  try {
    const r = await api("/ext/action", { action: "apply_update" });
    if (r && r.ok === false) {
      updatingNow = false;
      updateLocalStage = r.update || { phase: "error", error: r.error || "Gagal memulai update" };
      toast("Gagal update: " + (r.error || "error"));
      return refresh();
    }
    if (r?.update) {
      updateLocalStage = r.update;
      renderUpdate(r.update);
    }
  } catch (e) {
    updatingNow = false;
    updateLocalStage = { ...(state?.update || {}), phase: "error", error: String(e?.message || "Server tidak merespons") };
    renderUpdate(updateLocalStage);
    return;
  }

  let tries = 0;
  let pollTimer = 0;
  let stopped = false;
  const stopPoll = () => { stopped = true; clearTimeout(pollTimer); };
  const finishAndReload = () => {
    stopPoll();
    updatingNow = false;
    updateRestartingDown = false;
    updateDoneHold = true;
    renderUpdate({ ...(state?.update || updateLocalStage || {}), progress: 100 });
    setTimeout(async () => {
      try { sessionStorage.setItem("gwb_soft_reload", "1"); } catch (_) {}
      for (let w = 0; w < 12; w++) {
        try {
          const hr = await fetch(`${BASE}/health`, { cache: "no-store" });
          if (hr.ok) break;
        } catch (_) {}
        await new Promise((r) => setTimeout(r, 300));
      }
      location.reload();
    }, 550);
  };
  const stepPoll = async () => {
    if (stopped) return;
    tries++;
    try {
      const ctrl = new AbortController();
      const tid = setTimeout(() => ctrl.abort(), 2200);
      const res = await fetch(`${BASE}/update/status`, { cache: "no-store", signal: ctrl.signal });
      clearTimeout(tid);
      if (!res.ok) throw new Error("not ok");
      const data = await res.json();
      const u = data?.update || {};
      if (u.applying) {
        if (!updateRestartingDown) {
          const prevP = Number(updateLocalStage?.progress || 0);
          updateLocalStage = { ...u, progress: Math.max(prevP, Number(u.progress || 0)) };
          renderUpdate(updateLocalStage);
        }
      } else if (updateRestartingDown) {
        return finishAndReload();
      } else if (u.phase === "error" || u.error) {
        stopPoll();
        updatingNow = false;
        updateLocalStage = u;
        toast("Gagal update: " + (u.error || "error"));
        renderUpdate(u);
        return;
      } else if (tries > 4 && !u.applying) {
        return finishAndReload();
      }
    } catch (_) {
      if (!updateRestartingDown) {
        updateRestartingDown = true;
        updateLocalStage = {
          ...(updateLocalStage || state?.update || {}),
          applying: true,
          phase: "restarting",
          progress: Math.max(96, Number(updateLocalStage?.progress || 0)),
          stage: "Menyalin berkas & menyambung kembali ke bridge…",
        };
        setConnPill("memulai ulang…", "warn", "Sedang memasang pembaruan & memulai ulang");
        renderUpdate(updateLocalStage);
      }
    }
    if (tries > 180) {
      stopPoll();
      updatingNow = false;
      renderUpdate({ ...(updateLocalStage || {}), phase: "error", error: "Waktu tunggu restart habis, silakan cek ulang." });
      return;
    }
    pollTimer = setTimeout(stepPoll, 250);
  };
  pollTimer = setTimeout(stepPoll, 220);
}

function setConnPill(text, cls = "", tip = "Klik untuk ganti status atau engine") {
  const conn = $("#conn");
  const lbl = $("#connLbl");
  if (!conn) return;
  if (lbl) lbl.textContent = text;
  else conn.textContent = text;
  conn.className = "pill pill-btn" + (cls ? " " + cls : "");
  conn.dataset.tip = tip;
}

function renderConnMenu() {
  const m = $("#connMenu");
  if (!m || !connMenuOpen) return;
  const s = state;
  if (!s) {
    m.innerHTML = `<div class="conn-sec">Bridge offline</div><div class="menu-empty">Server belum aktif.</div>`;
    return;
  }
  const paused = !!s.settings?.paused;
  const sleeping = !!s.browser_sleeping;
  const eng = s.engine_mode || s.engine || "webview2";
  const wvAvail = s.webview2_available !== false;
  const opt = (act, ic, title, sub, active, disabled = false) => `
    <button type="button" class="conn-opt${active ? " active" : ""}" data-cm="${act}" role="menuitemradio" aria-checked="${active}"${disabled ? " disabled" : ""}>
      <span class="conn-ic">${icon(ic)}</span>
      <span class="conn-txt"><b>${esc(title)}</b><small>${esc(sub)}</small></span>
      <span class="conn-chk">${active ? icon("check") : ""}</span>
    </button>`;
  m.innerHTML = `
    <div class="conn-sec">Status Bridge</div>
    ${opt("status:active", "power", "Aktif (Terhubung)", "Bangunkan & terima job Hermes", !paused && !sleeping)}
    ${opt("status:sleep", "moon", "Mode Tidur (0 MB)", "Parkir worker saat tidak dipakai", !paused && sleeping)}
    ${opt("status:pause", "pause", "Jeda (Pause)", "Tolak request baru sementara", paused)}
    <div class="conn-sep"></div>
    <div class="conn-sec">Engine Browser</div>
    ${opt("engine:webview2", "sparkles", "WebView2 (Terintegrasi)", wvAvail ? "Lebih ringan RAM · tanpa Brave" : "Hanya di aplikasi desktop", eng !== "brave", !wvAvail)}
    ${opt("engine:brave", "globe", "Brave (Headless)", "Pakai profil Brave terpisah", eng === "brave")}`;
}

function openConnMenu() {
  const conn = $("#conn");
  const m = $("#connMenu");
  if (!conn || !m) return;
  closeSelects();
  if (menuSlot !== null) closeMenu();
  connMenuOpen = true;
  conn.setAttribute("aria-expanded", "true");
  renderConnMenu();
  const r = conn.getBoundingClientRect();
  m.style.top = `${Math.round(r.bottom + 6)}px`;
  m.style.right = `${Math.max(8, Math.round(window.innerWidth - r.right))}px`;
  m.hidden = false;
  requestAnimationFrame(() => m.classList.add("open"));
}

function closeConnMenu() {
  if (!connMenuOpen) return;
  connMenuOpen = false;
  const conn = $("#conn");
  const m = $("#connMenu");
  conn?.setAttribute("aria-expanded", "false");
  if (!m) return;
  m.classList.remove("open");
  setTimeout(() => { if (!connMenuOpen) m.hidden = true; }, 170);
}

function render() {
  const s = state;
  try { if (typeof renderGptPanel === "function") renderGptPanel(); } catch (_) {}
  try { if (typeof renderClaudePanel === "function") renderClaudePanel(); } catch (_) {}
  if (s !== undefined) ensureClaudeWebView();
  if (s === undefined) {
    setConnPill("memuat…", "", "Menghubungkan ke bridge…");
    $("#loginBanner").hidden = true;
    $("#accounts").innerHTML = skeletonAccounts("Menghubungkan ke bridge…");
    renderBootSplash(s);
    if (connMenuOpen) renderConnMenu();
    return;
  }
  if (!s) {
    onlineSince = 0;
    if (updatingNow || updateDoneHold) {
      setConnPill("memulai ulang…", "warn", "Sedang memasang pembaruan & memulai ulang");
      renderUpdate(updateLocalStage);
      return;
    }
    setConnPill("server mati", "off", "Server bridge tidak aktif");
    $("#loginBanner").hidden = true;
    $("#accounts").innerHTML = `<div class="card offline-box">Server bridge tidak jalan.<br/>Jalankan <code>Start-Gemini-Web-Bridge.vbs</code></div>`;
    renderBootSplash(s);
    if (connMenuOpen) renderConnMenu();
    return;
  }
  if (s.extension_online && !s.browser_sleeping) {
    if (!onlineSince) onlineSince = Date.now();
  } else {
    onlineSince = 0;
  }
  renderBootSplash(s);
  const engName = (s.engine_mode || s.engine) === "brave" ? "Brave" : "WebView2";
  const subEl = $("#sub");
  if (subEl) subEl.textContent = activeProvider === "chatgpt"
    ? `Hermes ↔ ChatGPT · ${engName}`
    : activeProvider === "claude"
      ? `Hermes ↔ Claude · ${engName}`
      : `Hermes ↔ Gemini · ${engName}`;
  if (s.settings.paused) {
    setConnPill("dijeda", "warn", `Dijeda · Engine: ${engName} · klik untuk ganti mode`);
  } else if (s.browser_sleeping) {
    setConnPill("mode tidur", "sleep", `Mode tidur (0 MB) · Engine: ${engName} · klik untuk ganti`);
  } else if (s.extension_online) {
    setConnPill("terhubung", "on", `Terhubung · Engine: ${engName} · klik untuk ganti mode`);
  } else {
    setConnPill("menunggu…", "off", `Menunggu ${engName}… · klik untuk ganti mode`);
  }
  if (connMenuOpen) renderConnMenu();

  $("#active").checked = !s.settings.paused;
  const ph = $("#pauseHint");
  const actJob = s.active_jobs?.[0];
  ph.classList.toggle("busy-hint", !s.settings.paused && !!actJob);
  ph.textContent = s.settings.paused
    ? "Di-pause — Hermes akan dapat error"
    : actJob
      ? `Memproses (${labelOf(actJob.account)}): ${actJob.stage || "bekerja…"} · ${actJob.elapsed_s ?? 0}d`
      : s.browser_sleeping
        ? `Tidur hemat RAM (0 MB) · ${s.conversations} sesi`
        : `Aktif · ${s.conversations} sesi · antrian ${s.queue}`;

  const h = s.hermes;
  const hh = $("#hermesHint");
  if (h?.detected) {
    hh.className = "hint hermes-hint ok";
    hh.innerHTML = `<i></i><span>Hermes · ${h.providers.length} provider · ${h.models.length} model</span>`;
    hh.dataset.tip = (h.configs || []).join("\n");
  } else {
    hh.className = "hint hermes-hint";
    hh.innerHTML = `<i></i><span>Hermes belum terdeteksi</span>`;
    hh.dataset.tip = "Folder konfigurasi Hermes belum ditemukan";
  }

  const hasAnyEmail = s.accounts.some((a) => !!a.email);
  const needsCaptcha = !!s.needs_captcha;
  const needsLogin = !!s.needs_login && !needsCaptcha;
  const warmingUp = !needsLogin && !needsCaptcha && !s.browser_sleeping && (!s.extension_online || (onlineSince && Date.now() - onlineSince < 7000));
  const lb = $("#loginBanner");
  const showBanner = needsCaptcha || (s.extension_online && !hasAnyEmail && (!warmingUp || needsLogin));
  lb.hidden = !showBanner;
  if (showBanner) {
    const lbl = lb.querySelector(".label");
    const hint = lb.querySelector(".hint");
    const btn = $("#loginBtn");
    if (needsCaptcha) {
      if (lbl) lbl.textContent = "Verifikasi Google diperlukan";
      if (hint) hint.textContent = "Google menampilkan verifikasi (sorry/index). Buka jendela Gemini dan selesaikan.";
      if (btn) btn.innerHTML = icon("eye") + "Verifikasi";
    } else {
      if (lbl) lbl.textContent = "Login Google diperlukan";
      if (hint) hint.textContent = "Belum ada akun Google yang login di aplikasi.";
      if (btn) btn.innerHTML = icon("user") + "Login Akun";
    }
  }
  renderCrash(s.crashguard);
  renderBrain(s.brain);
  renderMemory(s.memory);
  if (s.brain_alert && s.brain_alert.ts !== window.__brainAlertTs) {
    window.__brainAlertTs = s.brain_alert.ts;
    toast("Otak: " + s.brain_alert.text + " — perlu kamu cek", 6000);
  }
  renderUpdate(s.update);
  const au = $("#autoUpdate");
  if (au) au.checked = s.settings.auto_update !== false;
  const as = $("#autostart");
  if (as) as.checked = !!s.settings.autostart;
  const ct = $("#compactThreshold");
  if (ct && document.activeElement !== ct) ct.value = String(s.settings.compact_threshold ?? 14000);
  const nt = $("#noThoughtTimeout");
  if (nt && document.activeElement !== nt) nt.value = String(s.settings.no_thought_timeout_s ?? 45);
  const pMode = s.settings.preset_mode || "balanced";
  const pSeg = $("#presetSeg");
  if (pSeg) {
    pSeg.querySelectorAll("button[data-preset]").forEach((btn) => {
      btn.classList.toggle("on", btn.dataset.preset === pMode);
    });
    requestAnimationFrame(() => syncPresetThumb(pSeg));
  }
  const cSet = s.client_setup || {};
  $("#cfgPresetBar")?.querySelectorAll("button[data-cfg]").forEach((btn) => {
    btn.classList.toggle("is-done", !!cSet[btn.dataset.cfg]);
  });
  const dn = $("#doneNotify");
  if (dn) dn.checked = s.settings.done_notify !== false;
  const ds = $("#doneSound");
  if (ds) ds.checked = s.settings.done_sound !== false;
  $("#hiddenBrowser").checked = s.settings.hidden_browser !== false;
  $("#lowRam").checked = s.settings.low_ram !== false;
  $("#localTools").checked = s.settings.local_tools !== false;
  const la = $("#lanAccess");
  if (la) la.checked = !!s.settings.lan_access;
  $("#autoRecover").checked = s.settings.auto_recover !== false;
  const bs = $("#bootSound");
  const bsOn = s.settings.boot_sound !== false;
  if (bs) bs.checked = bsOn;
  try { localStorage.setItem("gwb_boot_sound", bsOn ? "1" : "0"); } catch (_) {}
  $("#obsidianSkills").checked = s.settings.obsidian_skills !== false;
  const mb = $("#memoryBridge");
  if (mb) mb.checked = s.settings.memory_bridge !== false;
  const cn = s.connectivity;
  const staleBanner = $("#connStale");
  if (staleBanner) staleBanner.hidden = !!cn;
  if (cn) {
    const net = cn.network || {};
    const inet = net.internet || {};
    const gem = net.gemini || {};
    const tl = cn.tools || {};
    const toolsOpen = !($("#toolsDrawer")?.hidden);
    const chips = [
      {
        id: "net",
        name: "Net",
        cls: inet.ok === true ? "ok" : inet.ok === false ? "err" : "warn",
        val: inet.ok === true ? `${inet.ms ?? 0} ms` : inet.ok === false ? "putus" : "cek…",
        tip: (inet.ok === true ? `Internet tersambung (${inet.ms} ms)` : (inet.error || "Mengecek koneksi internet…")) + "\nKlik untuk cek ulang",
      },
      {
        id: "gemini",
        name: "Gemini",
        cls: gem.ok === true ? "ok" : gem.ok === false ? "err" : "warn",
        val: gem.ok === true ? `${gem.ms ?? 0} ms` : gem.ok === false ? "gagal" : "cek…",
        tip: (gem.ok === true ? `gemini.google.com terjangkau (${gem.ms} ms)` : (gem.error || "Mengecek akses Gemini…")) + "\nKlik untuk cek ulang",
      },
      {
        id: "browser",
        name: "Browser",
        cls: s.browser_sleeping ? "warn" : s.extension_online ? "ok" : "err",
        val: s.browser_sleeping ? "tidur" : (s.engine === "webview2" ? "webview" : s.browser_mode === "visible" ? "terlihat" : s.extension_online ? "siap" : "offline"),
        tip: `Engine: ${s.engine || "brave"} · Mode: ${s.browser_mode || "stopped"} · Klik untuk hubungkan ulang`,
      },
      {
        id: "tools",
        name: "Tools",
        cls: (s.settings.local_tools === false ? "warn" : "ok") + (toolsOpen ? " active" : ""),
        val: s.settings.local_tools === false ? "mati" : `${tl.tool_count || 13} Tool` + (tl.mcp_count ? ` +${tl.mcp_count}` : ""),
        tip: "Klik untuk lihat daftar Tool Lokal, Terminal, Obsidian & log eksekusi",
      },
    ];
    const cc = $("#connChips");
    if (cc) {
      if (cc.children.length !== chips.length || !cc.querySelector("[data-chip]")) {
        cc.innerHTML = chips.map((c) => `<button type="button" class="conn-chip ${c.cls}" data-chip="${c.id}" data-tip="${esc(c.tip)}"><span class="conn-top"><i></i>${esc(c.name)}</span><span class="conn-val">${esc(c.val)}</span></button>`).join("");
      } else {
        chips.forEach((c, idx) => {
          const btn = cc.children[idx];
          if (!btn) return;
          const nextCls = `conn-chip ${c.cls}`;
          if (btn.className !== nextCls) btn.className = nextCls;
          if (btn.dataset.chip !== c.id) btn.dataset.chip = c.id;
          if (btn.dataset.tip !== c.tip) btn.dataset.tip = c.tip;
          const valEl = btn.querySelector(".conn-val");
          if (valEl && valEl.textContent !== String(c.val)) valEl.textContent = String(c.val);
        });
      }
    }
    const td = $("#toolsDrawer");
    if (td && !td.hidden) {
      const mcps = (tl.mcp_servers || []).map((m) => `<span class="mcp">MCP: ${esc(m)}</span>`).join("");
      const tlogs = Array.isArray(s.tool_logs) ? s.tool_logs.slice(0, 6) : [];
      const logsHtml = tlogs.length
        ? `<div class="tools-logs">${tlogs.map((l) => {
            const st = l.ok ? "ok" : "err";
            const desc = l.summary || (l.err || "-");
            const ms = Number.isFinite(l.ms) ? `${Math.round(l.ms)}ms` : "";
            return `<div class="tools-log-row ${st}" title="${esc(l.err || desc)}"><i></i><span class="tools-log-name">${esc((l.tool || "").replace(/^gwb_/, ""))}</span><span class="tools-log-sum">${esc(desc)}</span><span class="tools-log-ms">${esc(ms)}</span></div>`;
          }).join("")}</div>`
        : `<div class="tools-log-empty">Belum ada eksekusi tool lokal di sesi ini</div>`;
      const privTxt = tl.is_admin ? "Hak: Admin" : `Hak: User · <button type="button" class="link" id="reqAdminBtn" data-tip="Buka ulang AI Web Bridge sebagai Administrator via dialog UAC resmi Windows">Jalankan Admin (UAC)</button>`;
      const tdHtml = `<div><b>Bridge Tool (${s.settings.local_tools === false ? "nonaktif" : `${tl.tool_count || 34} aktif`})</b> · ${privTxt} · Obsidian: ${tl.obsidian_exists ? "terhubung" : "tidak ada"}</div>` +
        (tl.cwd ? `<div class="tools-cwd" title="${esc(tl.cwd)}">CWD: <span>${esc(tl.cwd)}</span></div>` : "") +
        `<div class="tools-tags"><span>File &amp; Folder</span><span>Terminal &amp; Python</span><span>Services &amp; Tasks</span><span>Registry &amp; Startup</span><span>Hardware &amp; Power</span><span>Winget &amp; Env</span><span>Mouse &amp; Keyboard</span><span>Git &amp; Archive</span><span>Web &amp; Fetch</span><span>Screenshot &amp; OCR</span><span>Obsidian &amp; Hermes</span>${mcps || '<span>0 MCP</span>'}</div>` +
        logsHtml;
      if (td.dataset.sig !== tdHtml) {
        td.dataset.sig = tdHtml;
        td.innerHTML = tdHtml;
      }
    }
    const locEl = $("#localUrlText");
    if (locEl && cn.local_url) locEl.textContent = cn.local_url;
    const lanRow = $("#lanRow");
    const lanTxt = $("#lanUrlText");
    const lanToggleBtn = $("#lanToggleBtn");
    const lanBar = $("#lanBar");
    const lanEnabled = !!cn.lan_access;
    if (lanRow && lanTxt) {
      lanRow.classList.toggle("off", !lanEnabled);
      lanTxt.textContent = lanEnabled ? (cn.lan_url || "Tidak ada IP Wi-Fi/LAN") : (cn.lan_url ? `${cn.lan_ip} (nonaktif)` : "Mati (PC ini saja)");
      if (lanToggleBtn) {
        lanToggleBtn.textContent = lanEnabled ? "Matikan" : "Aktifkan";
        lanToggleBtn.classList.toggle("on", lanEnabled);
      }
      if (lanBar) lanBar.hidden = !lanEnabled;
      if (!lanEnabled) {
        const qd = $("#qrDrawer");
        if (qd) qd.hidden = true;
        $("#toggleQr")?.classList.remove("on");
      }
    }
    const lanSub = $("#lanSub");
    if (lanSub) lanSub.textContent = lanEnabled ? (cn.lan_url || "0.0.0.0 aktif") : "Khusus localhost";
    const toolsSub = $("#toolsSub");
    if (toolsSub) {
      const mCnt = tl.mcp_count || 0;
      toolsSub.textContent = s.settings.local_tools === false
        ? "Dimatikan"
        : `Edit File · Kelola Folder · PS/CMD${mCnt ? ` · ${mCnt} MCP` : ""}`;
      toolsSub.dataset.tip = mCnt ? `MCP terdeteksi: ${(tl.mcp_servers || []).join(", ")}` : `Obsidian vault: ${tl.obsidian_vault || ""}`;
    }
  } else {
    const cc = $("#connChips");
    if (cc) {
      cc.innerHTML = `<button type="button" class="conn-chip warn" data-chip="net"><span class="conn-top"><i></i>Net</span><span class="conn-val">restart</span></button>` +
        `<button type="button" class="conn-chip warn" data-chip="gemini"><span class="conn-top"><i></i>Gemini</span><span class="conn-val">restart</span></button>` +
        `<button type="button" class="conn-chip ${s.extension_online ? "ok" : "err"}" data-chip="browser"><span class="conn-top"><i></i>Browser</span><span class="conn-val">${s.extension_online ? "siap" : "offline"}</span></button>` +
        `<button type="button" class="conn-chip warn" data-chip="tools"><span class="conn-top"><i></i>Tools</span><span class="conn-val">restart</span></button>`;
    }
  }
  const sk = s.skills;
  const skEl = $("#skillsCount");
  if (skEl) {
    if (sk?.detected) {
      const srcs = Object.entries(sk.sources || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
      skEl.textContent = `${sk.total.toLocaleString("id-ID")} skill aktif`;
      skEl.dataset.tip = `${sk.vault}\n${srcs}`;
    } else {
      skEl.textContent = "vault belum ditemukan";
      if (sk?.error) skEl.dataset.tip = sk.error;
      else delete skEl.dataset.tip;
    }
  }
  $("#idleSleep").value = String(s.settings.idle_sleep_min ?? 5);
  const rp = $("#ramProfile"); if (rp) rp.value = String(s.settings.ram_profile || "eco");
  const rl = $("#ramLimitMb"); if (rl) rl.value = String(s.settings.ram_limit_mb ?? 600);
  const pa = $("#parkAfterS"); if (pa) pa.value = String(s.settings.park_after_s ?? 0);
  const rsSub = $("#ramSavedSub");
  if (rsSub && s.ram_stats) {
    const tf = Number(s.ram_stats.total_freed_mb || 0), tc = Number(s.ram_stats.trim_count || 0), pk = Number(s.ram_stats.peak_mb || 0);
    rsSub.textContent = tc ? `Dihemat ${tf.toFixed(0)} MB (${tc}×) · Puncak ${pk.toFixed(0)} MB` : (pk ? `Puncak sesi: ${pk.toFixed(0)} MB` : "Siap menghemat RAM");
  }

  // mode segment: Auto + one button per account (responsive neat pill/grid layout for 1..5 accounts)
  const seg = $("#mode");
  const modeCard = $("#modeCard");
  const count = s.accounts.length;
  const totalBtns = 1 + count;
  const segKey = s.accounts.map((a) => `${a.index}:${a.email}:${tierOf(a)?.id || ""}`).join(",");
  const rebuiltSeg = seg.dataset.key !== segKey;
  if (rebuiltSeg) {
    seg.dataset.key = segKey;
    seg.innerHTML = `<span class="seg-thumb"></span><button data-mode="auto">${icon("sparkles")}<span>Auto</span></button>` +
      s.accounts.map((a) => {
        const tier = tierOf(a);
        const tipTxt = a.email ? `${a.email}${tier ? ` (${tier.label})` : ""}` : "";
        return `<button data-mode="u${a.index}"${tipTxt ? ` data-tip="${esc(tipTxt)}"` : ""}><span class="seg-dot" aria-hidden="true"></span><span>${esc(shortName(a.email, a.name))}</span></button>`;
      }).join("");
    seg.className = `seg has-thumb${totalBtns > 3 ? " grid-multi" : ""} grid-${Math.min(6, Math.max(2, totalBtns))}`;
    seg.style.gridTemplateColumns = "";
  }
  const busyAccts = s.accounts.filter((a) => a.state === "busy" || !!testing[a.index]);
  const busyModes = new Set(busyAccts.map((a) => `u${a.index}`));
  const hasBusy = busyAccts.length > 0;
  if (modeCard) modeCard.classList.toggle("has-busy", hasBusy);
  seg.classList.toggle("has-busy", hasBusy);
  const addBtn = $("#addAcctBtn");
  if (addBtn) {
    addBtn.disabled = count >= 5;
    addBtn.innerHTML = count >= 5
      ? `${icon("check")}<span>5/5</span>`
      : `${icon("plus")}<span>Tambah (${count}/5)</span>`;
  }
  document.querySelectorAll("#mode button").forEach((b) => {
    const modeVal = b.dataset.mode;
    b.classList.toggle("active", modeVal === s.settings.mode);
    b.classList.toggle("is-busy", busyModes.has(modeVal));
    b.classList.toggle("is-auto-busy", modeVal === "auto" && hasBusy && s.settings.mode === "auto");
  });
  const segThumb = seg.querySelector(".seg-thumb");
  if (segThumb) segThumb.classList.toggle("is-busy", hasBusy && (s.settings.mode === "auto" || busyModes.has(s.settings.mode)));
  syncModeThumb(rebuiltSeg);
  const lockedAcct = s.accounts.find((a) => `u${a.index}` === s.settings.mode);
  const modeHintEl = $("#modeHint");
  if (modeHintEl) {
    modeHintEl.classList.toggle("is-live", hasBusy);
    if (hasBusy) {
      const labels = busyAccts.map((a) => {
        const nm = shortName(a.email, a.name);
        const stg = String(a.progress?.stage || "").replace(/\.+$/, "");
        return busyAccts.length === 1 && stg ? `${nm} (${stg})` : nm;
      });
      const liveSig = labels.join("|");
      if (modeHintEl.dataset.liveSig !== liveSig) {
        modeHintEl.dataset.liveSig = liveSig;
        modeHintEl.innerHTML = `<span class="mode-live-pill"><i aria-hidden="true"></i>Bertugas</span><span class="mode-live-txt">${esc(labels.join(", "))}</span>`;
      }
    } else {
      delete modeHintEl.dataset.liveSig;
      modeHintEl.textContent = s.settings.mode === "auto"
        ? "Otomatis pilih akun dengan kuota terbanyak + pindah kalau kena limit"
        : `Semua job Hermes dikunci ke ${displayEmail(lockedAcct?.email) || "satu akun"}`;
    }
  }
  if (menuSlot !== null || addMenuOpen) return; // keep open menu stable
  $("#pinTabs").checked = !!s.settings.pin_tabs;
  $("#cooldown").value = String(s.settings.cooldown_min);
  syncSelects();

  if (Date.now() < acctHoldUntil) return;
  const wrap = $("#accounts");
  if (!s.accounts.length || (!hasAnyEmail && warmingUp)) {
    delete wrap.dataset.acctsKey;
    const skelLabel = s.extension_online ? "Mendeteksi akun Gemini…" : "Menunggu browser bridge siap…";
    if (wrap.dataset.skel !== skelLabel) {
      wrap.dataset.skel = skelLabel;
      wrap.innerHTML = skeletonAccounts(skelLabel);
      syncSpinners(wrap);
    }
  } else {
    const acctsKey = s.accounts.map((a) => a.index).join(",");
    const rebuiltAccts = wrap.dataset.acctsKey !== acctsKey || !!wrap.dataset.skel;
    delete wrap.dataset.skel;
    wrap.dataset.acctsKey = acctsKey;
    if (rebuiltAccts) wrap.innerHTML = "";
    for (const a of s.accounts) {
      const tier = tierOf(a);
      const locked = s.settings.mode === `u${a.index}`;
      const loadingAcct = !a.email && warmingUp;
      const cls = `card acct-card st-${a.state}${tier ? ` tier-${tier.id}` : ""}${locked ? " locked" : ""}`;
      let el = rebuiltAccts ? null : wrap.querySelector(`section.card[data-acct="${a.index}"]`);
      if (!el) {
        el = document.createElement("section");
        el.dataset.acct = String(a.index);
        wrap.appendChild(el);
      }
      if (el.className !== cls) el.className = cls;
      const extra = a.state === "limit" ? ` ${fmtDur(a.cooldown_s)}` : a.state === "busy" ? ` ${a.busy_s}d` : "";
      const badgeHtml = loadingAcct
        ? `<span class="badge b-loading">memuat…</span>`
        : `<span class="badge b-${a.state}" data-role="state-badge">${STATE_TXT[a.state]}<span data-role="state-extra">${extra}</span></span>`;
      const acctEffort = (s.settings.account_efforts || {})[String(a.index)] || "";
      const tr = testResults[a.index];
      const testSig = tr ? `${tr._shownAt}:${tr.ok}:${tr.secs}:${tr.tools}:${tr.text}:${tr.error}` : "";
      const qExpired = (a.quota?.items || []).some((it) => it?.reset && it.reset * 1000 <= Date.now() - 15000);
      const coreSig = JSON.stringify([a.index, a.slot, a.email, a.photo || "", tier?.id || "", loadingAcct, a.state, a.enabled, acctEffort, openModelsAcct === a.index, !!probingModes[a.index], a.modes?.ts || 0, locked, s.extension_online, s.needs_captcha, !!testing[a.index], a.stats.ok, a.stats.fail, a.stats.avg_s ?? null, a.stats.last_note || "", a.quota, qExpired, testSig]);
      if (el.dataset.sig !== coreSig && !tr?._leaving) {
        const shownName = displayEmail(a.email);
        const avInner = loadingAcct ? icon("loader", "spin") : avatarContent(a.photo, esc(a.email ? a.email[0].toUpperCase() : "?"));
        const totReq = (a.stats.ok || 0) + (a.stats.fail || 0);
        const rateStr = totReq >= 2 ? ` · ${Math.round(((a.stats.ok || 0) / totReq) * 100)}%` : "";
        const avgStr = a.stats.avg_s ? ` · ~${a.stats.avg_s}d` : "";
        const html = `
      <div class="acct">
        <div class="avatar">${avInner}<i></i></div>
        <div class="acct-main">
          <div class="name-row">
            <div class="email ${loadingAcct ? "acct-loading" : ""}"${a.email ? ` data-tip="${esc(a.email)}"` : ""}><span class="mq">${a.email && !loadingAcct ? `<span class="acct-name-fx ${tier ? `t-${tier.id}` : ""}" data-text="${esc(shownName)}">${esc(shownName)}</span>` : esc(loadingAcct ? "Memuat akun…" : "Belum terdeteksi")}</span></div>
            ${ring(a.quota)}
            ${s.needs_captcha ? `<button class="swap verify" data-act="verify" data-i="${a.index}" data-tip="Google minta verifikasi CAPTCHA, klik untuk menyelesaikan">${icon("alert")}</button>` : ""}
            <button class="swap" data-act="menu" data-slot="${a.slot}" data-tip="Ganti ke akun Google lain">${icon("swap")}</button>
          </div>
          <div class="meta">
            ${badgeHtml}
            ${tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : ""}
            ${locked ? '<span class="badge b-locked">dikunci</span>' : ""}
            <span>${a.stats.ok} ok${a.stats.fail ? ` · ${a.stats.fail} gagal` : ""}${rateStr}${avgStr}</span>
            ${(a.stats.ok || a.stats.fail) ? `<button type="button" class="stats-rst" data-act="reset-stats" data-i="${a.index}" data-tip="Reset statistik akun ini">${icon("refresh")}</button>` : ""}</div>
          ${a.stats.last_note && a.stats.fail ? `<div class="acct-note" title="${esc(a.stats.last_note)}">${esc(a.stats.last_note)}</div>` : ""}
        </div>
        <label class="switch sm" data-tip="Aktif/nonaktif di mode Auto"><input type="checkbox" ${a.enabled ? "checked" : ""} data-en="${a.index}"/><span></span></label>
      </div>
      ${(() => {
        const efMeta = effortMeta(acctEffort);
        const mOpen = openModelsAcct === a.index;
        return `<div class="acct-effort-row">
          <span class="effort-lbl">${icon("sparkles")}<span>Effort &amp; Model</span></span>
          <div class="acct-effort-right">
            <button type="button" class="models-btn${mOpen ? " on" : ""}" data-act="acct-models" data-i="${a.index}" data-tip="Lihat model yang tersedia di akun ini">
              <span>Model</span><span class="ef-chev">▾</span>
            </button>
            <button type="button" class="effort-btn ${efMeta.cls}${effortMenuAcct === a.index ? " effort-open" : ""}" data-act="effort-menu" data-i="${a.index}" data-tip="Pilih tingkat penalaran default untuk akun ini">
              <i class="ef-dot"></i><span>${esc(efMeta.label)}</span><span class="ef-chev">▾</span>
            </button>
          </div>
        </div>${mOpen ? (() => {
          const handle = a.email ? a.email.split("@")[0] : `u${a.index}`;
          const probed = a.modes?.models;
          const isProbing = !!probingModes[a.index];
          let mItems = [];
          if (Array.isArray(probed) && probed.length) {
            for (const pm of probed) {
              const baseId = `gemini-web-${pm.key}`;
              mItems.push({ id: baseId, label: pm.label, ok: !!pm.unlocked, raw: pm.raw_label });
              if (pm.unlocked && Array.isArray(pm.efforts) && pm.efforts.length) {
                for (const ef of pm.efforts) {
                  const efLbl = ef === "low" ? "Low" : ef === "medium" ? "Med" : "High";
                  mItems.push({ id: `${baseId}-${ef}`, label: `${pm.label} ${efLbl}`, ok: true });
                }
              }
            }
          } else {
            const paid = (a.tier_rank || 0) >= 2 || ["plus", "pro", "ultra"].includes(String(a.tier || "").toLowerCase());
            mItems = [
              { id: "gemini-web-auto", label: "Auto", ok: true },
              { id: "gemini-web-hydrogen", label: "Hydrogen", ok: paid },
              { id: "gemini-web-neon", label: "Neon", ok: paid },
            ];
          }
          const qTxt = (a.quota?.items || []).map((it) => `${it.kind === "pro" ? "Pro" : "Flash"}: ${it.remaining ?? "?"}/${it.total ?? "?"}`).join(" · ");
          const epUrl = `http://127.0.0.1:38480/a/u${a.index}/v1`;
          const headTxt = isProbing
            ? "Memindai model langsung dari akun…"
            : probed
            ? `Terdeteksi langsung · Tier ${esc((tier?.label || a.tier || "FREE").toUpperCase())}`
            : `Estimasi tier ${esc((tier?.label || a.tier || "FREE").toUpperCase())} (belum di-scan)`;
          return `<div class="acct-models-drawer">
            <div class="amd-head">
              <span>${headTxt}${qTxt ? ` · <b class="amd-q">${esc(qTxt)}</b>` : ""}</span>
              <button type="button" class="amd-scan" data-act="probe-modes" data-i="${a.index}" ${isProbing || !s.extension_online ? "disabled" : ""} data-tip="Scan ulang model langsung dari tab Gemini akun ini">${isProbing ? icon("loader", "spin") : icon("refresh")}<span>${isProbing ? "Scan…" : "Scan"}</span></button>
            </div>
            <div class="amd-grid">
              ${mItems.length && mItems.some((m) => m.ok)
                ? mItems.map((m, idx) => `<button type="button" class="amd-chip ${m.ok ? "ok" : "locked"}" style="--i:${idx}" data-act="copy-model" data-model="${esc(m.id)}@${esc(handle)}" data-tip="${m.ok ? `Klik salin: ${esc(m.id)}@${esc(handle)}` : "Model tidak tersedia di akun Anda"}"><i></i><span>${esc(m.label)}</span></button>`).join("")
                : `<div class="hint">Model tidak tersedia di akun Anda</div>`}
            </div>
            <div class="amd-foot">
              <code class="amd-ep">${esc(epUrl)}</code>
              <button type="button" class="mini-pill" data-act="copy-acct-ep" data-ep="${esc(epUrl)}" data-tip="Salin endpoint khusus akun ini">Salin URL</button>
            </div>
          </div>`;
        })() : ""}`;
      })()}
      <div class="acct-actions">
        <button data-act="use" data-i="${a.index}" class="${locked ? "on" : ""}">${locked ? icon("sparkles") + "Auto" : icon("pin") + "Pakai"}</button>
        <button data-act="open" data-i="${a.index}">${icon("link")}Tab</button>
        <button data-act="chats" data-i="${a.index}" ${!s.extension_online ? "disabled" : ""}>${icon("chat")}Sesi</button>
        <button data-act="probe-modes" data-i="${a.index}" ${probingModes[a.index] || !s.extension_online ? "disabled" : ""} data-tip="Cek ulang status &amp; model Gemini">${probingModes[a.index] ? icon("loader", "spin") + "Cek…" : icon("refresh") + "Cek"}</button>
        <button data-act="test" data-i="${a.index}" ${testing[a.index] || !s.extension_online ? "disabled" : ""}>${testing[a.index] ? icon("loader", "spin") + "Tes…" : icon("flask") + "Tes"}</button>
        ${a.state === "limit" ? `<button data-act="reset" data-i="${a.index}">${icon("rotate")}Reset</button>` : ""}
      </div>
      ${a.state === "busy" ? (() => {
        const pr = a.progress || {};
        const stg = pr.stage || "Sedang memproses di Gemini…";
        const det = pr.detail || "Menunggu respons dari halaman Gemini Web…";
        return `<div class="proc-box" data-proc-acct="${a.index}">
          <div class="proc-head">
            <span class="proc-title">${icon("loader", "spin")}<b>${esc(stg)}</b></span>
            <div class="proc-right">
              <span class="proc-sec">${esc(a.busy_s)}d</span>
              <button class="proc-stop" data-act="stop-acct" data-i="${a.index}" data-tip="Hentikan proses">${icon("square")}<span>Stop</span></button>
            </div>
          </div>
          <div class="proc-desc">${esc(det)}</div>
          <div class="proc-bar"><span></span></div>
        </div>`;
      })() : ""}
      ${(() => {
        if (!tr) return "";
        const elapsed = Math.max(0, Date.now() - (tr._shownAt || 0));
        const entering = elapsed < 320 && !tr._leaving;
        const d = tr.device;
        const chips = d ? [
          d.host ? `<span><b>Host</b> ${esc(d.host)}</span>` : "",
          d.os ? `<span><b>OS</b> ${esc(d.os.replace(/\s*\(Build[^)]*\)\s*\w*/i, ""))}</span>` : "",
          d.ram_total_gb != null ? `<span><b>RAM</b> ${esc(d.ram_avail_gb)}/${esc(d.ram_total_gb)} GB</span>` : "",
          d.disk_free_gb != null ? `<span><b>Disk</b> ${esc(d.disk_free_gb)} GB</span>` : "",
          d.battery ? `<span><b>Daya</b> ${esc(d.battery.replace(/\s*\([^)]*\)/, ""))}</span>` : "",
          tr.c_count != null ? `<span><b>C:\\</b> ${esc(tr.c_count)} item</span>` : "",
        ].filter(Boolean).join("") : "";
        const spent = Math.max(0, TEST_TTL_MS - testRemain(tr));
        return `<div class="test-box ${tr.ok ? "" : "fail"}${entering ? " entering" : ""}${tr._leaving ? " leaving" : ""}" data-test-acct="${a.index}" style="--t-delay:-${Math.round(spent)}ms">
          <div class="test-head">
            <span class="test-title">${tr.ok ? icon("check") + "Tes OK" : icon("alert") + "Tes Gagal"}<em class="test-sec">${esc(tr.secs ?? "–")}d${tr.tools ? ` · ${esc(tr.tools)} tool` : ""}</em></span>
            <button class="test-x" data-act="close-test" data-i="${a.index}" data-tip="Tutup">${icon("x")}</button>
          </div>
          ${chips ? `<div class="test-chips">${chips}</div>` : ""}
          <div class="test-reply">
            <div class="test-who">${icon("sparkles")}<span>Gemini</span></div>
            <div class="test-txt">${esc(tr.ok ? tr.text : (tr.error || "Gagal"))}</div>
          </div>
          <div class="test-bar"></div>
        </div>`;
      })()}`;
        el.dataset.sig = coreSig;
        el.innerHTML = html;
        syncSpinners(el);
      } else {
        const extraEl = el.querySelector('[data-role="state-extra"]');
        if (extraEl && extraEl.textContent !== extra) extraEl.textContent = extra;
        const pb = el.querySelector('.proc-box');
        if (pb && a.state === "busy") {
          const pr = a.progress || {};
          const stg = pr.stage || "Sedang memproses di Gemini…";
          const det = pr.detail || "Menunggu respons dari halaman Gemini Web…";
          const tEl = pb.querySelector('.proc-title b');
          const sEl = pb.querySelector('.proc-sec');
          const dEl = pb.querySelector('.proc-desc');
          if (tEl && tEl.textContent !== stg) tEl.textContent = stg;
          if (sEl && sEl.textContent !== `${a.busy_s}d`) sEl.textContent = `${a.busy_s}d`;
          if (dEl && dEl.textContent !== det) dEl.textContent = det;
        }
      }
    }
    syncAcctLockRing(rebuiltAccts);
  }

  const ex = s.extra_stats || {};
  const onGpt = document.body.classList.contains("provider-gpt");
  const tot = onGpt
    ? (s.gpt?.accounts || []).reduce(
      (o, a) => ({ ok: o.ok + (a.stats?.ok || 0), fail: o.fail + (a.stats?.fail || 0), tools: o.tools + (a.stats?.tools || 0), out: o.out + (a.stats?.chars_out || 0) }),
      { ok: 0, fail: 0, tools: 0, out: 0 })
    : s.accounts.reduce(
      (o, a) => ({ ok: o.ok + (a.stats?.ok || 0), fail: o.fail + (a.stats?.fail || 0), tools: o.tools + (a.stats?.tools || 0), out: o.out + (a.stats?.chars_out || 0) }),
      { ok: ex.ok || 0, fail: ex.fail || 0, tools: ex.tools || 0, out: ex.chars_out || 0 }
    );
  const statsEl = $("#stats");
  const statVals = [String(tot.ok), String(tot.fail), String(tot.tools), fmtK(tot.out)];
  if (statsEl.dataset.init !== "1") {
    statsEl.dataset.init = "1";
    statsEl.innerHTML = `
    <div><b>${statVals[0]}</b><span>job ok</span></div>
    <div><b>${statVals[1]}</b><span>gagal</span></div>
    <div><b>${statVals[2]}</b><span>tool call</span></div>
    <div><b>${statVals[3]}</b><span>char balasan</span></div>`;
  } else {
    statsEl.querySelectorAll("b").forEach((bEl, idx) => {
      if (bEl.textContent !== statVals[idx]) bEl.textContent = statVals[idx];
    });
  }

  const log = $("#log");
  const curProv = typeof activeProvider === "string" ? activeProvider : "gemini";
  const filteredAct = (s.activity || []).filter((e) => {
    const rawP = String(e.provider || (e.kind === "hermes-mcp" ? "mcp" : "gemini")).toLowerCase();
    const p = rawP.includes("gpt") ? "chatgpt" : rawP.includes("claude") ? "claude" : rawP === "mcp" ? "mcp" : "gemini";
    if (curProv === "chatgpt") return p === "chatgpt";
    if (curProv === "claude") return p === "claude";
    return p === "gemini" || p === "mcp";
  });
  const logSig = curProv + "::" + JSON.stringify(filteredAct.map((e) => [e.ts, e.account, e.provider, e.ok, e.tools, e.secs, e.kind, e.note]));
  if (log.dataset.sig !== logSig) {
    log.dataset.sig = logSig;
    const provTitle = curProv === "chatgpt" ? "ChatGPT" : curProv === "claude" ? "Claude" : "Gemini";
    log.innerHTML = filteredAct.length ? "" : `<li class="empty">Belum ada aktivitas ${provTitle}</li>`;
    for (const e of filteredAct) {
      const li = document.createElement("li");
      if (!e.ok) li.className = "fail";
      const rawProv = String(e.provider || (e.kind === "hermes-mcp" ? "mcp" : "gemini")).toLowerCase();
      const prov = rawProv.includes("gpt") ? "chatgpt" : rawProv.includes("claude") ? "claude" : rawProv === "mcp" ? "mcp" : "gemini";
      const provLbl = prov === "chatgpt" ? "GPT" : prov === "claude" ? "CLD" : prov === "mcp" ? "MCP" : "GEM";
      li.dataset.prov = prov;
      const ic = e.ok ? (e.tools ? "wrench" : "chat") : "alert";
      li.innerHTML = `<span class="t">${hhmm(e.ts)}</span><span class="log-prov p-${prov}">${provLbl}</span><span class="a">${icon(ic)}</span><span class="n"></span><span class="s">${e.secs}d</span>`;
      const acctLbl = prov === "chatgpt" ? `GPT #${Number(e.account) + 1}` : prov === "claude" ? `Claude #${Number(e.account) + 1}` : labelOf(e.account);
      li.querySelector(".n").textContent = `${acctLbl} · ${e.kind} · ${e.note}`;
      if (e.note && !/^(ok|gagal)$/i.test(String(e.note).trim())) li.dataset.tip = e.note;
      log.appendChild(li);
    }
  }
}

async function loadQrSvg() {
  const box = $("#qrBox");
  if (!box) return;
  box.innerHTML = icon("loader", "spin");
  try {
    const r = await fetch(BRIDGE + "/connectivity/qr.svg", { cache: "no-store" });
    if (!r.ok) throw new Error("http " + r.status);
    box.innerHTML = await r.text();
  } catch (_) {
    box.innerHTML = `<span style="color:#333;font-size:11px">QR gagal dimuat</span>`;
  }
}

let fastPollTimer = 0;
let lastExpiredQuotaKick = 0;
let lastManualQuotaKick = 0;
let quotaReloading = false;
// klik ring kuota = baca ulang kuota/token semua akun (tanpa matikan-nyalakan akun)
async function reloadQuota(ringEl) {
  if (!state?.extension_online || state?.browser_sleeping) { toast("Browser sedang tidur — bangunkan dulu untuk cek kuota"); return; }
  if (Date.now() - lastManualQuotaKick < 4000) return;
  lastManualQuotaKick = Date.now();
  lastExpiredQuotaKick = Date.now();
  quotaReloading = true;
  document.querySelectorAll("#accounts .qring").forEach((r) => r.classList.add("q-reloading"));
  syncSpinners($("#accounts"));
  toast("Memperbarui kuota akun…");
  try {
    await sendExt({ type: "GWB_REGISTER", fresh: true });
    for (let i = 0; i < 6; i++) {
      await new Promise((res) => setTimeout(res, 700));
      await refresh();
    }
  } finally {
    quotaReloading = false;
    document.querySelectorAll("#accounts .qring.q-reloading").forEach((r) => r.classList.remove("q-reloading"));
  }
}
async function refresh() {
  if (updatingNow || updateDoneHold) return;
  clearTimeout(fastPollTimer);
  fastPollTimer = 0;
  try { state = await api("/status"); } catch (_) { state = null; }
  if (state) {
    if (state.ui_rev) {
      if (!window.__gwbUiRev) window.__gwbUiRev = state.ui_rev;
      else if (window.__gwbUiRev !== state.ui_rev) { location.reload(); return; }
    }
    const mtE = $("#mtEngine"), mtJ = $("#mtJobs"), mtR = $("#mtRam");
    if (mtE) mtE.textContent = state.engine === "webview2" ? "WebView2" : "Brave CDP";
    const gptBusy = (state.gpt?.accounts || []).filter((a) => a.busy).length;
    const claudeBusy = (state.claude?.accounts || []).filter((a) => a.busy).length;
    const jobsN = (state.active_jobs || []).length + gptBusy + claudeBusy;
    if (mtJ) {
      if (jobsN > 0) {
        mtJ.textContent = `${jobsN} job aktif`;
      } else if (state.engine === "webview2" && typeof state.wv_workers === "number") {
        mtJ.textContent = `${state.wv_workers} worker`;
      } else {
        mtJ.textContent = "0 job";
      }
      mtJ.classList.toggle("is-busy", jobsN > 0);
    }
    if (mtR) {
      const mb = Math.round(state.ram_mb || 0);
      mtR.textContent = state.browser_sleeping ? "0 MB tidur" : (mb ? `${mb} MB` : "Siap");
      mtR.style.color = mb >= 750 ? "#f87171" : mb >= 420 ? "#fbbf24" : (mb > 0 ? "#4ade80" : "");
      const bd = state.ram_breakdown || {};
      const rs = state.ram_stats || {};
      mtR.dataset.tip = [
        `Python: ${bd.python_mb ?? 0} MB · WebView2: ${bd.webview2_mb ?? 0} MB`,
        `GPT: ${bd.gpt_worker_mb ?? 0} MB · Claude: ${bd.claude_worker_mb ?? 0} MB`,
        bd.sys_pct ? `RAM PC: ${bd.sys_pct}% (sisa ${bd.sys_avail_gb ?? 0} GB)` : "",
        rs.total_freed_mb ? `Dihemat sesi ini: ${rs.total_freed_mb} MB (${rs.trim_count || 0}×)` : "",
      ].filter(Boolean).join("\n");
    }
  }
  render();
  maybeResumeAskSession(state);
  if (hermesBusy && $("#hermesAnsBox")?.classList.contains("is-loading")) {
    const askPr = (state?.ask_hermes?.status === "running" && state.ask_hermes.progress)
      || (state?.active_jobs?.[0] ? { ...state.active_jobs[0], account: state.active_jobs[0].account } : null);
    updateAskLoadingProgress(askPr, state?.ask_hermes?.elapsed_ms ?? null);
  }
  if (
    state?.extension_online && !state?.browser_sleeping && !state?.needs_captcha && !state?.active_jobs?.length
    && Date.now() - lastExpiredQuotaKick > 75000
    && (state.accounts || []).some((a) => (a.quota?.items || []).some((it) => it?.reset && it.reset * 1000 <= Date.now() - 10000))
  ) {
    lastExpiredQuotaKick = Date.now();
    sendExt({ type: "GWB_REGISTER", fresh: true });
  }
  if (hermesBusy || state?.active_jobs?.length || state?.ask_hermes?.status === "running" || Object.values(testing).some(Boolean) || state?.update?.applying || updatingNow) {
    fastPollTimer = setTimeout(refresh, (state?.update?.applying || updatingNow) ? 250 : 300);
  }
}

async function setSettings(patch, msg) {
  try {
    await api("/ext/settings", patch);
    if (msg) toast(msg);
  } catch (_) { toast("Server bridge mati"); }
  refresh();
}

// static icons in the html
function paintStatic() {
  $("#openAll").innerHTML = icon("layers") + "Buka tab semua akun";
  $("#resetSessions").innerHTML = icon("refresh") + "Reset sesi chat";
  $("#clearLog").innerHTML = icon("trash") + "bersihkan";
  $("#winReload").innerHTML = icon("refresh");
  $("#winClose").innerHTML = icon("x");
  $("#syncHermes").innerHTML = icon("refresh");
  $("#syncSkills").innerHTML = icon("refresh");
  $("#crashReset").innerHTML = icon("refresh") + "Reset";
  const uab = $("#updateApplyBtn");
  if (uab) uab.innerHTML = icon("download") + "Unduh &amp; Pasang";
  const urb = $("#updateRetryBtn");
  if (urb) urb.innerHTML = icon("refresh") + "Coba Lagi";
  const aub = $("#applyUpdateBtn");
  if (aub) aub.innerHTML = icon("download") + "Pasang";
  const cub = $("#checkUpdateBtn");
  if (cub) cub.innerHTML = icon("refresh") + "Cek";
  const unb = $("#updateNotesBtn");
  if (unb) unb.innerHTML = icon("info") + "Info";
  $("#checkConn").innerHTML = icon("activity") + "Cek";
  $("#reconnectBtn").innerHTML = icon("plug") + "Sambung";
  $("#copyLocalUrl").innerHTML = icon("copy") + "Salin";
  $("#copyLanUrl").innerHTML = icon("copy") + "URL";
  $("#copyLanKey").innerHTML = icon("key") + "Key";
  $("#regenLanKey").innerHTML = icon("refresh") + "Baru";
  $("#toggleQr").innerHTML = icon("qr") + "QR";
  $("#loginBtn").innerHTML = icon("user") + "Login Akun";
  const hs = $("#hermesSend");
  if (hs) hs.innerHTML = icon("send") + "Kirim";
  const swMic = $('#askInputSwitch button[data-imode="mic"]');
  if (swMic) swMic.innerHTML = icon("mic") + "Mic";
  const swFile = $('#askInputSwitch button[data-imode="file"]');
  if (swFile) swFile.innerHTML = icon("paperclip") + "File";
  syncAskInputMode(false);
  const hc = $("#hermesCopy");
  if (hc) hc.innerHTML = icon("copy");
  const hcl = $("#hermesClear");
  if (hcl) hcl.innerHTML = icon("x");
}

function closeSelects(except = null) {
  document.querySelectorAll(".csel.open").forEach((w) => {
    if (w === except) return;
    w.classList.remove("open");
    const card = w.closest(".card");
    if (card && !card.querySelector(".acct-menu")) card.classList.remove("menu-open");
  });
}

function syncSelects() {
  document.querySelectorAll(".csel").forEach((w) => {
    const sel = w.querySelector("select");
    const opt = sel.options[sel.selectedIndex] || sel.options[0];
    const lbl = w.querySelector(".csel-lbl");
    if (lbl && opt) lbl.textContent = opt.textContent;
    w.querySelectorAll(".csel-opt").forEach((b) => {
      const act = b.dataset.val === sel.value;
      b.classList.toggle("active", act);
      const chk = b.querySelector(".ic");
      if (chk) chk.style.visibility = act ? "visible" : "hidden";
    });
  });
}

function initSelects() {
  document.querySelectorAll("select").forEach((sel) => {
    if (sel.closest(".csel")) return;
    const wrap = document.createElement("div");
    wrap.className = "csel";
    sel.parentNode.insertBefore(wrap, sel);
    wrap.appendChild(sel);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "csel-btn";
    btn.innerHTML = `<span class="csel-lbl"></span>${icon("chevronDown")}`;

    const menu = document.createElement("div");
    menu.className = "csel-menu";
    menu.innerHTML = [...sel.options].map((o) =>
      `<button type="button" class="csel-opt" data-val="${esc(o.value)}"><span>${esc(o.textContent)}</span>${icon("check")}</button>`
    ).join("");

    wrap.append(btn, menu);
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (menuSlot !== null) closeMenu();
      const willOpen = !wrap.classList.contains("open");
      closeSelects(willOpen ? wrap : null);
      if (!willOpen) return closeSelects();
      const btnRect = btn.getBoundingClientRect();
      const menuH = menu.scrollHeight || 150;
      menu.classList.toggle("up", btnRect.bottom + 8 + menuH > window.innerHeight - 8);
      wrap.closest(".card")?.classList.add("menu-open");
      requestAnimationFrame(() => wrap.classList.add("open"));
    });
    menu.addEventListener("click", (ev) => {
      const item = ev.target.closest(".csel-opt");
      if (!item) return;
      ev.stopPropagation();
      sel.value = item.dataset.val;
      syncSelects();
      closeSelects();
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    });
  });
  syncSelects();
}

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") {
    const hadOverlay = document.querySelector(".csel.open") || menuSlot !== null || connMenuOpen || attachMenuOpen;
    closeSelects();
    closeConnMenu();
    closeAttachMenu();
    if (menuSlot !== null) closeMenu();
    if (!hadOverlay && !IS_EXT && window.pywebview?.api?.hide) closeWithAnim(true);
  }
});

let dragActive = false;
let dragReady = false;
let dragBusy = false;
let dragTarget = null;
let dragPointerId = null;

function stopDrag() {
  if (!dragActive) return;
  dragActive = false;
  dragReady = false;
  if (dragTarget && dragPointerId !== null) {
    try { dragTarget.releasePointerCapture(dragPointerId); } catch (_) {}
  }
  dragTarget = null;
  dragPointerId = null;
  window.pywebview?.api?.drag_end?.().catch?.(() => {});
}

document.addEventListener("pointerdown", async (ev) => {
  if (ev.button !== 0 || ev.target.closest("button")) return;
  const region = ev.target.closest(".pywebview-drag-region");
  if (!region || !window.pywebview?.api?.drag_begin) return;
  dragActive = true;
  dragReady = false;
  dragTarget = region;
  dragPointerId = ev.pointerId;
  try { region.setPointerCapture(ev.pointerId); } catch (_) {}
  try {
    await window.pywebview.api.drag_begin();
    if (dragActive) dragReady = true;
  } catch (_) {
    stopDrag();
  }
});

document.addEventListener("pointermove", async (ev) => {
  if (!dragActive || !dragReady || dragBusy) return;
  if ((ev.buttons & 1) === 0) { stopDrag(); return; }
  dragBusy = true;
  try {
    const ok = await window.pywebview.api.drag_move();
    if (!ok) stopDrag();
  } catch (_) {
    stopDrag();
  } finally {
    dragBusy = false;
  }
});

document.addEventListener("pointerup", stopDrag);
document.addEventListener("pointercancel", stopDrag);
document.addEventListener("lostpointercapture", stopDrag);
window.addEventListener("blur", () => { stopDrag(); closeConnMenu(); });

// ---- klik logo: pop + percikan bintang, lalu logo merakit ulang sambil cek koneksi live
let logoBusy = false;
function burstSparkles(el) {
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  const n = 10;
  for (let i = 0; i < n; i++) {
    const s = document.createElement("span");
    s.className = "logo-spark";
    const ang = (Math.PI * 2 * i) / n + Math.random() * 0.5;
    const dist = 26 + Math.random() * 22;
    s.style.left = cx + "px";
    s.style.top = cy + "px";
    s.style.setProperty("--dx", Math.cos(ang) * dist + "px");
    s.style.setProperty("--dy", Math.sin(ang) * dist + "px");
    s.style.setProperty("--sz", 5 + Math.random() * 6 + "px");
    s.style.setProperty("--d", 520 + Math.random() * 260 + "ms");
    document.body.appendChild(s);
    s.addEventListener("animationend", () => s.remove());
  }
}
async function onLogoClick() {
  const btn = $("#logoBtn");
  if (!btn || logoBusy) return;
  logoBusy = true;
  btn.classList.remove("pop");
  void btn.offsetWidth;
  btn.classList.add("pop");
  burstSparkles(btn);
  const chk = api("/ext/action", { action: "check_connectivity" }).catch(() => null);
  setTimeout(() => playBootSplash(true), 420);
  const res = await chk;
  await refresh();
  setTimeout(() => {
    btn.classList.remove("pop");
    logoBusy = false;
    if (!res) toast("Server bridge tidak merespons");
    else {
      const net = res.network || {};
      const ms = (x) => (x && x.ok && x.ms != null ? `${Math.round(x.ms)} ms` : "putus");
      toast(`Net ${ms(net.internet || net.net)} · Gemini ${ms(net.gemini)} · worker ${res.extension_online ? "online" : (state && state.browser_sleeping ? "tidur (hemat RAM)" : "offline")}`);
    }
  }, 2900);
}
document.getElementById("logoBtn")?.addEventListener("click", onLogoClick);

const _hdr = document.querySelector("header");
const _syncScroll = () => _hdr?.classList.toggle("stuck", window.scrollY > 4);
window.addEventListener("scroll", _syncScroll, { passive: true });
window.addEventListener("resize", () => {
  syncModeThumb(true);
  syncAcctLockRing(true);
  if (activeProvider === "chatgpt") gptSyncThumbs();
  else if (activeProvider === "claude") claudeSyncThumbs();
}, { passive: true });
_syncScroll();

document.addEventListener("click", async (ev) => {
  if (!ev.target.closest(".csel")) closeSelects();
  if (connMenuOpen && !ev.target.closest("#connMenu") && !ev.target.closest("#conn")) closeConnMenu();
  if (attachMenuOpen && !ev.target.closest("#attachPickMenu") && !ev.target.closest("#hermesMic") && !ev.target.closest("#hermesAttachMore")) closeAttachMenu();
  const qr = ev.target.closest("#accounts .qring");
  if (qr) return reloadQuota(qr);
  const b = ev.target.closest("button");
  if ((menuSlot !== null || addMenuOpen || effortMenuAcct !== null) && !ev.target.closest(".acct-menu, .effort-menu") && b?.dataset.act !== "menu" && b?.dataset.act !== "effort-menu" && b?.id !== "addAcctBtn") { closeMenu(); if (!b) return; }
  if (!b) return;
  if (b.dataset.act === "effort-menu") {
    return openEffortMenu(Number(b.dataset.i), b, b.dataset.prov || "gemini");
  }
  if (b.dataset.effortPick !== undefined) {
    const idx = Number(b.dataset.acct);
    const val = b.dataset.effortPick;
    const meta = effortMeta(val);
    acctHoldUntil = Date.now() + 450;
    closeEffortMenu();
    if (b.dataset.prov === "gpt" || b.dataset.prov === "claude") {
      const p = b.dataset.prov;
      await setSettings({ [`${p}_account_efforts`]: { [String(idx)]: val } }, `Effort ${p === "gpt" ? "ChatGPT" : "Claude"} #${idx + 1}: ${meta.label}`);
      return refresh();
    }
    await setSettings({ account_efforts: { [String(idx)]: val } }, `Effort ${labelOf(idx)}: ${meta.label}`);
    return refresh();
  }
  if (b.id === "addAcctBtn") {
    return addMenuOpen ? closeMenu() : openAddAccountMenu();
  }
  if (b.id === "conn") {
    if (connMenuOpen) closeConnMenu();
    else openConnMenu();
    return;
  }
  if (b.dataset.cm) {
    const act = b.dataset.cm;
    closeConnMenu();
    try {
      if (act === "status:active") {
        await api("/ext/action", { action: "wake_browser" });
        toast("Bridge aktif · mode terhubung");
      } else if (act === "status:sleep") {
        if (state?.settings?.paused) await setSettings({ paused: false });
        await api("/ext/action", { action: "sleep_browser" });
        toast("Worker masuk mode tidur (0 MB RAM)");
      } else if (act === "status:pause") {
        await setSettings({ paused: true }, "Bridge dijeda");
      } else if (act === "engine:webview2") {
        await setSettings({ engine_mode: "webview2" }, "Engine diubah ke WebView2");
      } else if (act === "engine:brave") {
        await setSettings({ engine_mode: "brave" }, "Engine diubah ke Brave (memulai browser…)");
      }
    } catch (_) { toast("Gagal mengubah mode: server tidak merespons"); }
    return refresh();
  }
  if (b.id === "winReload") {
    if (b.dataset.busy) return;
    b.dataset.busy = "1";
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    try {
      const [r] = await Promise.all([
        fetch(BRIDGE + "/health", { cache: "no-store" }),
        new Promise((res) => setTimeout(res, 180)),
      ]);
      if (r.ok) {
        windowReloading = true;
        saveAskUiState();
        try { sessionStorage.setItem("gwb_soft_reload", "1"); } catch (_) {}
        document.body.classList.add("app-reloading");
        setTimeout(() => location.reload(), 275);
        return;
      }
    } catch (_) {}
    delete b.dataset.busy;
    ic?.classList.remove("spin");
    toast("Server bridge mati");
    return refresh();
  }
  if (b.id === "winClose") { closeWithAnim(true); return; }
  if (b.id === "syncHermes") {
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    try {
      const r = await api("/ext/action", { action: "sync_hermes" });
      const h = r?.hermes;
      toast(h?.detected
        ? `Hermes tersinkron: ${h.providers.length} provider · ${h.models.length} model (${h.configs.length} config)`
        : "Folder Hermes belum ditemukan");
    } catch (_) { toast("Gagal sinkron: server mati"); }
    ic?.classList.remove("spin");
    return refresh();
  }
  if (b.id === "syncSkills") {
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    try {
      const r = await api("/ext/action", { action: "sync_skills" });
      const sk = r?.skills;
      toast(sk?.detected
        ? `${sk.total.toLocaleString("id-ID")} skill Obsidian dimuat`
        : "Vault Obsidian tidak ditemukan");
    } catch (_) { toast("Gagal muat skill: server mati"); }
    ic?.classList.remove("spin");
    return refresh();
  }
  if (b.dataset.chip) {
    const cid = b.dataset.chip;
    if (cid === "net" || cid === "gemini") {
      $("#checkConn")?.click();
      return;
    }
    if (cid === "browser") {
      $("#reconnectBtn")?.click();
      return;
    }
    if (cid === "tools") {
      const td = $("#toolsDrawer");
      if (td) {
        td.hidden = !td.hidden;
        render();
      }
      return;
    }
  }
  if (b.id === "reqAdminBtn") {
    toast("Memunculkan dialog UAC Windows resmi…");
    try {
      const r = await api("/ext/action", { action: "request_admin" });
      toast(r?.ok ? "Dialog UAC ditampilkan — ikuti konfirmasi Windows" : (r?.error || r?.note || "UAC dibatalkan"));
    } catch (_) { toast("Gagal memicu dialog UAC"); }
    return;
  }
  if (b.id === "lanToggleBtn") {
    const next = !(state?.connectivity?.lan_access);
    await setSettings({ lan_access: next }, next ? "Akses LAN diaktifkan" : "Akses LAN dimatikan");
    setTimeout(refresh, 550);
    return;
  }
  if (b.id === "checkConn") {
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    try {
      const r = await api("/ext/action", { action: "check_connectivity" });
      const inet = r?.network?.internet;
      const gem = r?.network?.gemini;
      toast(inet?.ok ? `Internet ${inet.ms}ms · Gemini ${gem?.ok ? gem.ms + "ms" : "gagal"}` : "Internet terputus");
    } catch (_) { toast("Cek koneksi gagal: server mati"); }
    ic?.classList.remove("spin");
    return refresh();
  }
  if (b.id === "reconnectBtn") {
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    toast("Menghubungkan ulang bridge…");
    try {
      const r = await api("/ext/action", { action: "reconnect" });
      toast(r?.extension_online ? "Tersambung ulang & tersinkron" : "Browser dinyalakan, menunggu ekstensi…");
    } catch (_) { toast("Gagal reconnect: server mati"); }
    ic?.classList.remove("spin");
    return refresh();
  }
  if (b.id === "copyLocalUrl") {
    const url = state?.connectivity?.local_url || "http://127.0.0.1:38480/v1";
    await navigator.clipboard.writeText(url).catch(() => {});
    toast("URL Lokal disalin");
    return;
  }
  if (b.id === "copyLanUrl") {
    const url = state?.connectivity?.lan_url;
    if (!url) return toast("IP LAN tidak terdeteksi");
    await navigator.clipboard.writeText(url).catch(() => {});
    toast("URL LAN disalin");
    return;
  }
  if (b.id === "copyLanKey") {
    const key = state?.connectivity?.lan_token;
    if (!key) return toast("API Key LAN belum siap");
    await navigator.clipboard.writeText(key).catch(() => {});
    toast("API Key LAN disalin");
    return;
  }
  if (b.id === "regenLanKey") {
    const ic = b.querySelector(".ic");
    ic?.classList.add("spin");
    try {
      await api("/ext/action", { action: "regen_lan_token" });
      toast("API Key LAN baru dibuat");
      if (!$("#qrDrawer")?.hidden) await loadQrSvg();
    } catch (_) { toast("Gagal buat API Key baru"); }
    ic?.classList.remove("spin");
    return refresh();
  }
  if (b.id === "toggleQr") {
    const qd = $("#qrDrawer");
    if (!qd) return;
    const willOpen = qd.hidden;
    qd.hidden = !willOpen;
    b.classList.toggle("on", willOpen);
    if (willOpen) await loadQrSvg();
    return;
  }
  if (b.id === "loginBtn") {
    if (state?.needs_captcha) {
      toast("Membuka Gemini untuk verifikasi…");
      await api("/ext/action", { action: "show_browser", url: "https://gemini.google.com/u/0/app" });
    } else {
      toast("Membuka jendela login akun…");
      await api("/ext/action", { action: "show_browser", url: "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fgemini.google.com%2Fapp" });
    }
    return refresh();
  }
  if (b.dataset.act === "menu") {
    const slot = Number(b.dataset.slot);
    return menuSlot === slot ? closeMenu() : openMenu(slot, b);
  }
  if (ev.target.closest("[data-add-slot]")) {
    const addBtn = ev.target.closest("[data-add-slot]");
    const idx = Number(addBtn.dataset.addSlot);
    const slots = state.accounts.map((a) => a.index);
    if (!slots.includes(idx) && slots.length < 5) {
      slots.push(idx);
      closeMenu();
      await setSettings({ slots }, `Slot ${labelOf(idx)} ditambahkan`);
      sendExt({ type: "GWB_OPEN", account: idx, focus: false });
      return refresh();
    }
    return;
  }
  if (b.dataset.pick !== undefined) return pickAccount(menuSlot, Number(b.dataset.pick));
  if (b.dataset.add) { sendExt({ type: "GWB_ADD_ACCOUNT" }); return closeMenu(); }
  if (b.dataset.removeSlot !== undefined) {
    const idx = Number(b.dataset.removeSlot);
    const lbl = labelOf(idx);
    closeMenu();
    try {
      const r = await api("/ext/action", { action: "remove_account", account: idx });
      toast(r?.ok ? `${lbl} dihapus dari Bridge` : (r?.error || "Gagal hapus akun"));
    } catch (_) { toast("Gagal hapus akun: server mati"); }
    return refresh();
  }
  if (b.dataset.mode) {
    const m = b.dataset.mode;
    if (state?.settings) state.settings.mode = m;
    render();
    return setSettings({ mode: m }, m === "auto" ? "Mode Auto" : `Dikunci ke ${labelOf(Number(m.slice(1)))}`);
  }
  const i = Number(b.dataset.i);
  switch (b.dataset.act) {
    case "open":
      toast(`Membuka tab ${labelOf(i)}…`);
      sendExt({ type: "GWB_OPEN", account: i, focus: true }).then((r) => {
        if (r && r.ok === false) toast(`Gagal buka tab: ${r.error || "error"}`);
      });
      return;
    case "use": {
      const on = state?.settings.mode === `u${i}`;
      const nm = on ? "auto" : `u${i}`;
      if (state?.settings) state.settings.mode = nm;
      render();
      return setSettings({ mode: nm }, on ? "Mode Auto" : `Pakai ${labelOf(i)}`);
    }
    case "reset":
      await api("/ext/action", { action: "reset_cooldown", account: i });
      toast(`Limit ${labelOf(i)} direset`);
      return refresh();
    case "chats":
      return openChats(i);
    case "verify":
      toast("Membuka Gemini untuk verifikasi…");
      await api("/ext/action", { action: "show_browser", url: `https://gemini.google.com/u/${i}/app` });
      return refresh();
    case "close-test":
      dismissTestResult(i);
      return;
    case "stop-acct": {
      b.disabled = true;
      toast(`Menghentikan ${labelOf(i)}…`);
      try {
        const r = await api("/ext/action", { action: "stop_account", account: i });
        toast(r.ok ? `${labelOf(i)} dihentikan` : `Gagal stop ${labelOf(i)}`);
      } catch (_) { toast("Gagal stop: server mati"); }
      return refresh();
    }
    case "acct-models": {
      if (openModelsAcct === i) {
        const drw = b.closest(".card")?.querySelector(".acct-models-drawer");
        if (drw) {
          drw.classList.add("closing");
          b.classList.remove("on");
          setTimeout(() => { openModelsAcct = null; render(); }, 150);
          return;
        }
        openModelsAcct = null;
      } else {
        openModelsAcct = i;
        const acctObj = (state?.accounts || []).find((x) => x.index === i);
        if (acctObj && !acctObj.modes && state?.extension_online && !probingModes[i]) {
          probingModes[i] = true;
          api("/ext/action", { action: "probe_modes", account: i })
            .then((r) => { if (r?.ok) toast(`Model ${labelOf(i)} terdeteksi`); })
            .catch(() => {})
            .finally(() => { probingModes[i] = false; refresh(); });
        }
      }
      render();
      return;
    }
    case "probe-modes": {
      if (probingModes[i]) return;
      probingModes[i] = true;
      render();
      toast(`Memindai model ${labelOf(i)}…`);
      try {
        const r = await api("/ext/action", { action: "probe_modes", account: i });
        toast(r?.ok ? `Model ${labelOf(i)} diperbarui` : (r?.error || "Gagal scan model"));
      } catch (_) { toast("Gagal scan model"); }
      probingModes[i] = false;
      return refresh();
    }
    case "copy-model": {
      if (b.classList.contains("locked")) {
        toast("Model tidak tersedia di akun Anda", true);
        return;
      }
      const mid = b.dataset.model || "";
      if (mid) {
        await navigator.clipboard.writeText(mid).catch(() => {});
        b.classList.add("copied");
        setTimeout(() => b.classList.remove("copied"), 1300);
        toast(`Model ID disalin: ${mid}`);
      }
      return;
    }
    case "copy-acct-ep": {
      const ep = b.dataset.ep || "";
      if (ep) {
        await navigator.clipboard.writeText(ep).catch(() => {});
        b.classList.add("copied");
        setTimeout(() => b.classList.remove("copied"), 1300);
        toast(`Endpoint akun disalin: ${ep}`);
      }
      return;
    }
    case "reset-stats": {
      b.disabled = true;
      try {
        const r = await api("/ext/action", { action: "reset_acct_stats", account: i });
        toast(r?.ok ? `Statistik ${labelOf(i)} direset` : "Gagal reset statistik");
      } catch (_) { toast("Gagal reset statistik"); }
      return refresh();
    }
    case "test": {
      testing[i] = true;
      render();
      toast(`Tes perangkat ${labelOf(i)}…`);
      try {
        const r = await api("/ext/action", { action: "test", account: i });
        showTestResult(i, r);
        toast(r.ok ? `${labelOf(i)} OK (${r.secs}d)` : `${labelOf(i)} gagal: ${r.error}`);
      } catch (_) { toast("Tes gagal: server mati"); }
      testing[i] = false;
      return refresh();
    }
  }
  if (b.id === "openAll") { sendExt({ type: "GWB_OPEN_ALL" }); toast("Membuka tab semua akun…"); }
  if (b.id === "resetSessions") { await api("/ext/action", { action: "reset_sessions" }); toast("Sesi chat direset"); refresh(); }
  if (b.id === "crashAck") {
    dismissCrashBanner(); return;
  }
  if (b.id === "brainLogBtn") {
    brainOpen = !brainOpen;
    if (brainOpen && lastBrainData) renderBrain(lastBrainData);
    const panel = $("#brainPanel");
    if (panel) {
      panel.classList.toggle("is-open", brainOpen);
      panel.setAttribute("aria-hidden", String(!brainOpen));
    }
    b.classList.toggle("on", brainOpen);
    b.setAttribute("aria-expanded", String(brainOpen));
    if (brainOpen) refresh();
    return;
  }
  if (b.id === "memPanelBtn") {
    memOpen = !memOpen;
    if (memOpen && lastMemData) renderMemory(lastMemData);
    const panel = $("#memPanel");
    if (panel) {
      panel.classList.toggle("is-open", memOpen);
      panel.setAttribute("aria-hidden", String(!memOpen));
    }
    b.classList.toggle("on", memOpen);
    b.setAttribute("aria-expanded", String(memOpen));
    if (memOpen) refresh();
    return;
  }
  if (b.dataset.memtgt) {
    memTargetMode = b.dataset.memtgt;
    document.querySelectorAll("[data-memtgt]").forEach((x) => x.classList.toggle("on", x.dataset.memtgt === memTargetMode));
    const inp = $("#memInput");
    if (inp) inp.placeholder = memTargetMode === "note" ? "Judul: isi catatan Obsidian baru (otomatis [[Wikilink]])…" : (memTargetMode === "user" ? "Preferensi profil user…" : "Tulis fakta untuk 00 Inbox Obsidian + Hermes…");
    return;
  }
  if (b.dataset.memflt) {
    memFilterScope = b.dataset.memflt;
    document.querySelectorAll("[data-memflt]").forEach((x) => x.classList.toggle("on", x.dataset.memflt === memFilterScope));
    if (lastMemData) renderMemory(lastMemData);
    return;
  }
  if (b.id === "memVaultBtn") {
    api("/ext/memory", { action: "open", rel: "" }).catch(() => {});
    return;
  }
  if (b.dataset.memread) {
    const prev = $("#memPreview");
    if (!prev) return;
    try {
      const r = await api("/ext/memory", { action: "read", rel: b.dataset.memread });
      if (r?.ok) {
        let raw = String(r.content || "");
        const tags = [];
        const fm = raw.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/);
        if (fm) {
          for (const ln of fm[1].split(/\r?\n/)) {
            const tm = ln.match(/^\s*-\s+([A-Za-z0-9_/-]+)/);
            if (tm && !tm[1].includes(" ")) tags.push(tm[1]);
          }
          raw = raw.slice(fm[0].length).trimStart();
        }
        const tagsHtml = tags.length
          ? `<div class="mem-preview-tags">${tags.slice(0, 8).map((t) => `<span class="mem-preview-tag">#${esc(t)}</span>`).join("")}</div>`
          : "";
        prev.hidden = false;
        prev.innerHTML = `<div class="mem-preview-head"><span class="mem-preview-title">[[${esc(r.title)}]]</span><span class="mem-preview-acts"><button type="button" class="mem-open" data-memopen="${esc(r.rel)}">Buka ↗</button><button type="button" class="mem-del" id="memPrevClose">&times;</button></span></div>${tagsHtml}<div class="mem-preview-body">${esc(raw)}</div>`;
      } else toast(r?.error || "Gagal membaca catatan");
    } catch (_) { toast("Gagal membaca catatan"); }
    return;
  }
  if (b.id === "memPrevClose") {
    const prev = $("#memPreview");
    if (prev) prev.hidden = true;
    return;
  }
  if (b.dataset.memopen !== undefined) {
    api("/ext/memory", { action: "open", rel: b.dataset.memopen }).catch(() => {});
    return;
  }
  if (b.id === "memAddBtn") {
    const inp = $("#memInput");
    const txt = (inp?.value || "").trim();
    if (!txt) return toast("Isi memori dulu");
    try {
      const r = await api("/ext/memory", { action: "add", text: txt, target: memTargetMode || "bridge", sync_hermes: true });
      if (r?.ok) {
        if (inp) inp.value = "";
        if (r.status) renderMemory(r.status);
        toast(r.obsidian ? `Tersimpan ke Obsidian (${r.obsidian.rel})` : "Memori disimpan");
      } else {
        toast(r?.error || "Gagal menyimpan memori");
      }
    } catch (_) { toast("Gagal menghubungi server"); }
    return refresh();
  }
  if (b.dataset.memdel) {
    try {
      const r = await api("/ext/memory", { action: "remove", id: b.dataset.memdel, source: b.dataset.memsrc || "all" });
      if (r?.status) renderMemory(r.status);
      toast("Memori dihapus");
    } catch (_) { toast("Gagal menghapus memori"); }
    return refresh();
  }
  if (b.id === "brainReset") {
    await api("/ext/action", { action: "brain_reset" }); toast("Pelajaran otak dihapus"); return refresh();
  }
  if (b.id === "crashReset") {
    await api("/ext/action", { action: "crash_reset" }); toast("Penghitung mati mendadak direset"); return refresh();
  }
  if (b.id === "checkUpdateBtn") {
    b.disabled = true;
    updateErrDismissed = false;
    const rowTxt = $("#updateRowTxt");
    if (rowTxt) rowTxt.textContent = "Memeriksa pembaruan…";
    const r = await api("/ext/action", { action: "check_update" });
    b.disabled = false;
    const u = r?.update;
    if (u?.available) {
      updateDismissedKey = "";
      toast(`Update tersedia (${(u.remote_sha || "").slice(0, 7)})`);
    } else if (u?.error) {
      toast("Gagal cek update: " + u.error);
    } else {
      toast("Aplikasi sudah versi terbaru");
    }
    return refresh();
  }
  if (b.id === "updateApplyBtn" || b.id === "applyUpdateBtn" || b.id === "drawerApplyBtn" || b.id === "updateRetryBtn") return doApplyUpdate();
  if (b.id === "updateErrCloseBtn") {
    updateErrDismissed = true;
    renderUpdate(state?.update);
    return;
  }
  if (b.id === "updateNotesBtn") {
    const dr = $("#updateNotesDrawer");
    if (dr) {
      dr.hidden = !dr.hidden;
      b.classList.toggle("on", !dr.hidden);
      renderUpdate(state?.update);
    }
    return;
  }
  if (b.id === "updateDismiss") {
    updateDismissedKey = state?.update?.remote_sha || state?.update?.remote_version || "1";
    $("#updateBanner").hidden = true;
    return;
  }
  if (b.id === "hermesSend") return hermesBusy ? stopAskHermes() : sendAskHermes();
  if (b.dataset.imode) {
    if (recState && b.dataset.imode !== "mic") { toast("Selesaikan atau batalkan rekaman suara dulu"); return; }
    setAskInputMode(b.dataset.imode, true);
    return;
  }
  if (b.dataset.pickAttach) {
    const kind = b.dataset.pickAttach;
    closeAttachMenu();
    if (kind === "image") $("#hermesImageInput")?.click();
    else if (kind === "video") $("#hermesVideoInput")?.click();
    else if (kind === "folder") $("#hermesFolderInput")?.click();
    else $("#hermesFileInput")?.click();
    return;
  }
  if (b.id === "hermesAttachMore") { toggleAttachMenu(b); return; }
  if (b.dataset.rmAtt) {
    pendingAttachments = pendingAttachments.filter((a) => a.id !== b.dataset.rmAtt);
    renderPendingAttachments();
    syncAskInputMode(false);
    return;
  }
  if (b.id === "hermesMic") {
    if (recState) return toggleVoiceRecord();
    if (askInputMode === "file") { toggleAttachMenu(b); return; }
    return toggleVoiceRecord();
  }
  if (b.id === "hermesRecSend") return toggleVoiceRecord();
  if (b.id === "hermesRecCancel") return cancelVoiceRecord();
  if (b.id === "hermesCopy") {
    const txt = hermesFullAnswer || $("#hermesAnsText")?.textContent || "";
    if (txt) {
      navigator.clipboard?.writeText(txt).catch(() => {});
      b.innerHTML = icon("check");
      b.classList.add("copied");
      setTimeout(() => { b.innerHTML = icon("copy"); b.classList.remove("copied"); }, 1200);
      toast("Jawaban disalin");
    }
    return;
  }
  if (b.id === "hermesClear" || b.id === "hermesEndSess") return endAskSession();
  if (b.dataset.openMedia) {
    api("/ext/action", { action: "open_path", path: b.dataset.openMedia }).catch(() => {});
    return;
  }
  if (b.id === "clarifyPrev" && clarifyState) {
    if (clarifyState.idx > 0) { clarifyState.idx--; renderClarify(); }
    return;
  }
  if (b.id === "clarifyNext" && clarifyState) {
    if (clarifyState.idx < clarifyState.questions.length - 1) { clarifyState.idx++; renderClarify(); }
    return;
  }
  if (b.dataset.cidx !== undefined && clarifyState) {
    const i = clarifyState.idx, ci = Number(b.dataset.cidx);
    const qObj = clarifyState.questions[i];
    const multi = !!qObj.multi_select;
    const sel = clarifyState.selected[i] || (clarifyState.selected[i] = new Set());
    if (multi) {
      if (sel.has(ci)) sel.delete(ci); else sel.add(ci);
    } else {
      sel.clear();
      sel.add(ci);
      clarifyState.otherText[i] = "";
    }
    renderClarify();
    return;
  }
  if (b.id === "clarifySkip" && clarifyState) return submitClarify(true);
  if (b.id === "clarifyContinue" && clarifyState) return submitClarify(false);
  if (b.id === "clearLog") { await api("/ext/action", { action: "clear_log" }); refresh(); }
});

const ASK_STORE_KEY = "gwb_ask_state_v1";
const ASK_INPUT_MODE_KEY = "gwb_ask_input_mode";
let askInputMode = (() => { try { return localStorage.getItem(ASK_INPUT_MODE_KEY) === "file" ? "file" : "mic"; } catch (_) { return "mic"; } })();
let pendingAttachments = [];
let windowReloading = false;
let askBootChecked = false;
let askRestoring = false;
let askPollTimer = 0;
let askPollingReqId = "";
let askVoiceMeta = null;
let lastAskMedia = null;
let hermesSessionId = "";
let hermesConvoMsgs = [];
let hermesBusy = false;
let hermesFullAnswer = "";
let hermesTypeTimer = null;
let hermesAbort = null;
let hermesReqId = "";
let hermesCancelled = false;
let clarifyState = null;
let recState = null;

function trimMsgsForStore(msgs) {
  if (!Array.isArray(msgs)) return [];
  return msgs.slice(-24).map((m) => {
    if (!m || typeof m !== "object") return m;
    if (!Array.isArray(m.content)) return m;
    return {
      ...m,
      content: m.content.map((p) => {
        if (!p || typeof p !== "object") return p;
        if (p.type === "audio") return { type: "text", text: `[Voice note: ${p.filename || "audio"}]` };
        if (p.type === "image_url") return { type: "text", text: "[Gambar terlampir]" };
        if (p.type === "file" || p.type === "video" || p.type === "input_file" || p.type === "document") {
          return { type: "text", text: `[Lampiran: ${p.filename || p.name || "file"}]` };
        }
        return p;
      }),
    };
  });
}

function readAskUiState() {
  try {
    const raw = sessionStorage.getItem(ASK_STORE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

function saveAskUiState(extra = {}) {
  try {
    const box = $("#hermesAnsBox");
    const clar = clarifyState ? {
      call_id: clarifyState.call_id,
      assistant_text: clarifyState.assistant_text,
      tool_calls: clarifyState.tool_calls,
      messages: trimMsgsForStore(clarifyState.messages),
      questions: clarifyState.questions,
      idx: clarifyState.idx,
      selected: (clarifyState.selected || []).map((s) => [...s]),
      otherText: clarifyState.otherText || [],
    } : null;
    const payload = {
      req_id: hermesReqId || "",
      busy: !!hermesBusy,
      session_id: hermesSessionId || "",
      question: $("#hermesQ")?.value || "",
      meta: $("#hermesAnsMeta")?.textContent || "",
      answer: hermesFullAnswer || "",
      media: extra.media !== undefined ? extra.media : lastAskMedia,
      voice: extra.voice !== undefined ? extra.voice : askVoiceMeta,
      is_err: !!box?.classList.contains("is-err"),
      box_open: !!(box && !box.hidden && !box.classList.contains("leaving")),
      clarify: clar,
      convo_msgs: trimMsgsForStore(hermesConvoMsgs),
    };
    sessionStorage.setItem(ASK_STORE_KEY, JSON.stringify(payload));
  } catch (_) {}
}

window.addEventListener("beforeunload", () => {
  windowReloading = true;
  saveAskUiState();
});

function syncAskActionBtns() {
  const btn = $("#hermesSend"), endBtn = $("#hermesEndSess");
  const hasSess = !!(hermesSessionId || hermesConvoMsgs.length);
  if (btn) {
    btn.disabled = false;
    btn.classList.toggle("is-stop", hermesBusy);
    btn.innerHTML = hermesBusy ? (icon("square") + "Hentikan") : (icon("send") + "Kirim");
    btn.dataset.tip = hermesBusy ? "Hentikan proses percakapan" : "Kirim (Ctrl+Enter)";
  }
  if (endBtn) endBtn.hidden = hermesBusy || !hasSess;
}

function stopAskHermes() {
  if (!hermesBusy) return;
  hermesCancelled = true;
  hermesBusy = false;
  clearTimeout(hermesTypeTimer);
  clearTimeout(askPollTimer);
  askPollTimer = 0;
  askPollingReqId = "";
  const reqId = hermesReqId;
  try { hermesAbort?.abort(); } catch (_) {}
  hermesAbort = null;
  api("/ext/action", { action: "stop_ask_hermes", req_id: reqId }).catch(() => {});
  const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText");
  if (box) {
    box.classList.remove("is-loading", "is-arriving");
    box.classList.add("is-err");
  }
  if (meta) meta.textContent = "Percakapan dihentikan";
  if (body && body.querySelector(".ask-think-skel")) body.textContent = "Proses dihentikan oleh pengguna.";
  if ($("#hermesQ")) $("#hermesQ").disabled = false;
  syncAskActionBtns();
  saveAskUiState();
  toast("Percakapan dihentikan");
}

function endAskSession() {
  clearTimeout(askPollTimer);
  askPollTimer = 0;
  askPollingReqId = "";
  const prevReq = hermesReqId;
  if (hermesBusy) {
    hermesCancelled = true;
    try { hermesAbort?.abort(); } catch (_) {}
    api("/ext/action", { action: "stop_ask_hermes", req_id: prevReq }).catch(() => {});
    hermesBusy = false;
  }
  api("/ext/action", { action: "ask_hermes_clear", req_id: prevReq }).catch(() => {});
  clearTimeout(hermesTypeTimer);
  hermesReqId = "";
  hermesSessionId = "";
  hermesConvoMsgs = [];
  askVoiceMeta = null;
  lastAskMedia = null;
  clarifyState = null;
  try { sessionStorage.removeItem(ASK_STORE_KEY); } catch (_) {}
  if ($("#hermesQ")) $("#hermesQ").disabled = false;
  pendingAttachments = [];
  renderPendingAttachments();
  syncAskInputMode(false);
  syncAskActionBtns();
  hidePanelSmooth($("#clarifyBox"));
  hidePanelSmooth($("#hermesAnsBox"), () => {
    hermesFullAnswer = "";
    if ($("#hermesAnsText")) $("#hermesAnsText").textContent = "";
    if ($("#hermesAnsMedia")) { $("#hermesAnsMedia").innerHTML = ""; $("#hermesAnsMedia").hidden = true; }
    if ($("#hermesVoiceUser")) $("#hermesVoiceUser").hidden = true;
    const vp = $("#hermesVoicePlayer");
    if (vp) {
      vp.querySelectorAll(".vn-player").forEach((pl) => { try { pl._audio?.pause(); } catch (_) {} });
      delete vp.dataset.src;
      vp.innerHTML = "";
      vp.hidden = true;
    }
    if ($("#hermesVoiceTxt")) $("#hermesVoiceTxt").textContent = "";
  });
  toast("Sesi percakapan dihentikan & direset");
}

function setRecUi(active, sec = 0, voiceDetected = false, liveText = "") {
  const mic = $("#hermesMic"), bar = $("#hermesRecBar"), secEl = $("#hermesRecSec");
  const stEl = $("#hermesRecStatus"), badgeEl = $("#hermesRecBadge"), liveEl = $("#hermesRecLive");
  if (mic) {
    mic.classList.toggle("rec", active);
    mic.classList.toggle("is-voice", active && voiceDetected);
    if (active) {
      mic.classList.remove("is-file-mode");
      mic.innerHTML = icon("square");
      mic.dataset.tip = "Selesai rekam & kirim voice note";
    } else {
      syncAskInputMode(false);
    }
  }
  if (bar) {
    bar.hidden = !active;
    bar.classList.toggle("is-voice", active && voiceDetected);
  }
  if (stEl) stEl.textContent = voiceDetected ? "Suara terdeteksi" : "Menunggu suara…";
  if (badgeEl) badgeEl.textContent = voiceDetected ? "Suara aktif" : "Senyap";
  if (liveEl) {
    const cleanLive = String(liveText || "").trim();
    liveEl.hidden = !active || !cleanLive;
    if (cleanLive) liveEl.textContent = `"${cleanLive}"`;
  }
  if (secEl) {
    const m = Math.floor(sec / 60), s = String(sec % 60).padStart(2, "0");
    secEl.textContent = `${m}:${s}`;
  }
  if (!active) {
    $("#hermesRecWave")?.querySelectorAll("span").forEach((sp) => { sp.style.transform = "scaleY(0.24)"; });
  }
}

function stopRecMeter(st) {
  if (!st) return;
  if (st.raf) cancelAnimationFrame(st.raf);
  st.raf = 0;
  try { st.recog?.stop(); } catch (_) {}
  st.recog = null;
  try { st.audioCtx?.close(); } catch (_) {}
  st.audioCtx = null;
}

function cancelVoiceRecord() {
  if (!recState) return;
  recState.cancelled = true;
  clearInterval(recState.timer);
  stopRecMeter(recState);
  try { if (recState.mr.state !== "inactive") recState.mr.stop(); } catch (_) {}
  try { recState.stream.getTracks().forEach((t) => t.stop()); } catch (_) {}
  recState = null;
  setRecUi(false);
}

function encodeWavBase64(audioBuf, targetRate = 16000) {
  const srcRate = audioBuf.sampleRate || 48000;
  const chCount = Math.max(1, audioBuf.numberOfChannels || 1);
  const srcLen = audioBuf.length;
  const rawMono = new Float32Array(srcLen);
  for (let c = 0; c < chCount; c++) {
    const data = audioBuf.getChannelData(c);
    for (let i = 0; i < srcLen; i++) rawMono[i] += data[i] / chCount;
  }
  // 1-pole high-pass (~80Hz) to remove DC offset & low-frequency fan/AC rumble
  const mono = new Float32Array(srcLen);
  const hpAlpha = Math.exp(-2 * Math.PI * 80 / srcRate);
  let prevX = 0, prevY = 0;
  for (let i = 0; i < srcLen; i++) {
    const x = rawMono[i];
    const y = hpAlpha * (prevY + x - prevX);
    prevX = x;
    prevY = y;
    mono[i] = y;
  }
  let peakAmp = 0;
  for (let i = 0; i < srcLen; i++) {
    const a = Math.abs(mono[i]);
    if (a > peakAmp) peakAmp = a;
  }
  // Auto-trim leading & trailing silence while preserving 160ms padding
  const silThresh = Math.max(0.008, peakAmp * 0.045);
  let startIdx = 0, endIdx = srcLen - 1;
  while (startIdx < srcLen && Math.abs(mono[startIdx]) < silThresh) startIdx++;
  while (endIdx > startIdx && Math.abs(mono[endIdx]) < silThresh) endIdx--;
  const padSamples = Math.floor(srcRate * 0.16);
  if (startIdx < endIdx) {
    startIdx = Math.max(0, startIdx - padSamples);
    endIdx = Math.min(srcLen - 1, endIdx + padSamples);
  } else {
    startIdx = 0;
    endIdx = srcLen - 1;
  }
  const trimmedLen = Math.max(1, endIdx - startIdx + 1);
  const boost = (peakAmp > 0.004 && peakAmp < 0.35) ? Math.min(4.5, 0.78 / peakAmp) : 1.0;
  const rate = srcRate > targetRate ? targetRate : srcRate;
  const ratio = srcRate / rate;
  const outLen = Math.max(1, Math.floor(trimmedLen / ratio));
  const buf = new ArrayBuffer(44 + outLen * 2);
  const view = new DataView(buf);
  const wStr = (off, s) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)); };
  wStr(0, "RIFF");
  view.setUint32(4, 36 + outLen * 2, true);
  wStr(8, "WAVE");
  wStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  wStr(36, "data");
  view.setUint32(40, outLen * 2, true);
  let pos = 44;
  for (let i = 0; i < outLen; i++) {
    // Box-filter averaging across [w0..w1) prevents downsampling aliasing
    const w0 = startIdx + Math.floor(i * ratio);
    const w1 = Math.min(endIdx + 1, Math.max(w0 + 1, startIdx + Math.floor((i + 1) * ratio)));
    let acc = 0;
    for (let k = w0; k < w1; k++) acc += mono[k];
    const avg = acc / Math.max(1, w1 - w0);
    const boosted = avg * boost;
    const s = Math.abs(boosted) > 0.85 ? Math.tanh(boosted) : boosted;
    const clamped = Math.max(-1, Math.min(1, s));
    view.setInt16(pos, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true);
    pos += 2;
  }
  const bytes = new Uint8Array(buf);
  let bin = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return { dataUrl: `data:audio/wav;base64,${btoa(bin)}`, peakAmp };
}

async function blobToVoiceAttach(blob, mimeHint = "") {
  const ts = Date.now();
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (Ctx) {
      const ctx = new Ctx();
      try {
        const ab = await blob.arrayBuffer();
        const decoded = await ctx.decodeAudioData(ab);
        const enc = encodeWavBase64(decoded);
        return { audio_data: enc.dataUrl, audio_name: `voice_${ts}.wav`, peak_amp: enc.peakAmp };
      } finally {
        try { await ctx.close(); } catch (_) {}
      }
    }
  } catch (_) {}
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onloadend = () => {
      const dataUrl = String(reader.result || "");
      if (dataUrl.startsWith("data:")) {
        const ext = (mimeHint || blob.type || "").includes("ogg") ? "ogg" : "webm";
        resolve({ audio_data: dataUrl, audio_name: `voice_${ts}.${ext}` });
      } else {
        resolve(null);
      }
    };
    reader.readAsDataURL(blob);
  });
}

const MIC_DEVICE_KEY = "gwb_mic_device_id";
const VIRTUAL_MIC_RE = /steam streaming|stereo mix|vb-audio|cable|virtual|wave extensible|loopback|what u hear/i;

function scoreMicDevice(d) {
  const lbl = String(d?.label || "");
  let s = 0;
  if (!lbl) return 0;
  if (VIRTUAL_MIC_RE.test(lbl)) s -= 100;
  if (/array|built-?in|internal/i.test(lbl)) s += 30;
  if (/headset|usb|fifine|yeti|rode|blue|logitech|hyperx|razer/i.test(lbl)) s += 25;
  if (/realtek/i.test(lbl)) s += 10;
  if (d.deviceId === "communications") s -= 5;
  if (d.deviceId === "default") s -= 2;
  return s;
}

async function listAudioInputs() {
  try {
    const all = await navigator.mediaDevices.enumerateDevices();
    return all.filter((d) => d.kind === "audioinput");
  } catch (_) {
    return [];
  }
}

function populateMicSelect(devices, activeId = "", activeLabel = "") {
  const row = $("#hermesRecDevRow");
  const sel = $("#hermesRecDev");
  if (!row || !sel) return;
  const usable = (devices || []).filter((d) => d.deviceId);
  if (!usable.length) {
    row.hidden = true;
    return;
  }
  sel.innerHTML = usable.map((d, idx) => {
    const raw = d.label || `Mikrofon ${idx + 1}`;
    const short = raw.replace(/\s*\([0-9a-f]{4}:[0-9a-f]{4}\)\s*$/i, "").trim();
    const isSel = (activeId && d.deviceId === activeId) || (!activeId && activeLabel && d.label === activeLabel);
    return `<option value="${esc(d.deviceId)}"${isSel ? " selected" : ""}>${esc(short)}</option>`;
  }).join("");
  row.hidden = false;
}

async function openMicStream(preferredId = "") {
  const baseAudio = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
  if (preferredId && preferredId !== "default") {
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: { ...baseAudio, deviceId: { exact: preferredId } } });
    } catch (_) {}
  }
  try {
    return await navigator.mediaDevices.getUserMedia({ audio: baseAudio });
  } catch (_) {
    return await navigator.mediaDevices.getUserMedia({ audio: true });
  }
}

async function acquireBestMicStream(forcedId = "") {
  let savedId = forcedId;
  if (!savedId) {
    try { savedId = localStorage.getItem(MIC_DEVICE_KEY) || ""; } catch (_) {}
  }
  let devices = await listAudioInputs();
  if (!forcedId && !savedId && devices.some((d) => d.label)) {
    const sorted = [...devices].sort((a, b) => scoreMicDevice(b) - scoreMicDevice(a));
    if (sorted[0] && scoreMicDevice(sorted[0]) > 0 && sorted[0].deviceId !== "default") {
      savedId = sorted[0].deviceId;
    }
  }
  let stream = await openMicStream(savedId);
  devices = await listAudioInputs();
  const track = stream.getAudioTracks()[0];
  const curLabel = String(track?.label || "");
  const curId = String(track?.getSettings?.()?.deviceId || "");

  // If no explicit mic was forced and a higher-priority hardware mic (e.g. Microphone Array over empty jack or virtual mic) exists, switch cleanly.
  if (!forcedId) {
    const curScore = scoreMicDevice({ label: curLabel, deviceId: curId });
    const betterCand = [...devices]
      .filter((d) => d.label && !VIRTUAL_MIC_RE.test(d.label) && d.deviceId && d.deviceId !== curId && scoreMicDevice(d) > curScore + 5)
      .sort((a, b) => scoreMicDevice(b) - scoreMicDevice(a))[0];
    if (betterCand) {
      try {
        const better = await openMicStream(betterCand.deviceId);
        stream.getTracks().forEach((t) => t.stop());
        stream = better;
        try { localStorage.setItem(MIC_DEVICE_KEY, betterCand.deviceId); } catch (_) {}
      } catch (_) {}
    }
  }
  const finalTrack = stream.getAudioTracks()[0];
  const finalId = String(finalTrack?.getSettings?.()?.deviceId || savedId || "");
  const finalLabel = String(finalTrack?.label || "");
  populateMicSelect(devices, finalId, finalLabel);
  return stream;
}

async function toggleVoiceRecord(forcedDeviceId = "") {
  const devId = typeof forcedDeviceId === "string" ? forcedDeviceId : "";
  if (hermesBusy) return;
  if (recState && !devId) {
    clearInterval(recState.timer);
    stopRecMeter(recState);
    try { recState.mr.requestData?.(); } catch (_) {}
    try { recState.mr.stop(); } catch (_) { cancelVoiceRecord(); }
    return;
  }
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
    toast("Perekam mikrofon tidak tersedia di browser ini");
    return;
  }
  if (recState && devId) cancelVoiceRecord();
  try {
    const stream = await acquireBestMicStream(devId);
    const track = stream.getAudioTracks()[0];
    if (track && track.muted) track.enabled = true;
    const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
      ? "audio/webm;codecs=opus"
      : (MediaRecorder.isTypeSupported("audio/webm") ? "audio/webm" : "");
    const mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    const chunks = [];
    const st = { mr, stream, chunks, sec: 0, cancelled: false, timer: null, audioCtx: null, raf: 0, lastVoiceAt: 0, isVoice: false, recog: null, liveText: "", maxSignal: 0 };
    recState = st;

    // Live audio level & voice detection meter (resume suspended AudioContext + check both RMS time-domain & FFT bands)
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        const audioCtx = new Ctx();
        if (audioCtx.state === "suspended") {
          try { await audioCtx.resume(); } catch (_) {}
        }
        const src = audioCtx.createMediaStreamSource(stream);
        const analyser = audioCtx.createAnalyser();
        analyser.fftSize = 256;
        analyser.smoothingTimeConstant = 0.58;
        src.connect(analyser);
        st.audioCtx = audioCtx;
        const bins = new Uint8Array(analyser.frequencyBinCount);
        const tdBins = new Uint8Array(analyser.fftSize);
        const spans = [...document.querySelectorAll("#hermesRecWave span")];
        const bandRanges = [[2, 5], [5, 10], [10, 17], [17, 26], [26, 38]];
        const tickMeter = () => {
          if (!recState || recState !== st || st.cancelled) return;
          if (audioCtx.state === "suspended") audioCtx.resume().catch(() => {});
          analyser.getByteFrequencyData(bins);
          analyser.getByteTimeDomainData(tdBins);
          let peak = 0, sum = 0, cnt = 0;
          for (let i = 2; i < 42 && i < bins.length; i++) {
            const v = bins[i];
            if (v > peak) peak = v;
            sum += v;
            cnt++;
          }
          let sqSum = 0, ampPeak = 0;
          for (let i = 0; i < tdBins.length; i++) {
            const d = (tdBins[i] - 128) / 128;
            const ad = Math.abs(d);
            if (ad > ampPeak) ampPeak = ad;
            sqSum += d * d;
          }
          const rms = Math.sqrt(sqSum / Math.max(1, tdBins.length));
          if (ampPeak > st.maxSignal) st.maxSignal = ampPeak;
          const avg = cnt ? sum / cnt : 0;
          const detectedNow = rms > 0.011 || ampPeak > 0.04 || peak > 14 || avg > 8;
          if (detectedNow) st.lastVoiceAt = Date.now();
          const voiceOn = detectedNow || (Date.now() - st.lastVoiceAt < 420);
          if (voiceOn !== st.isVoice) {
            st.isVoice = voiceOn;
            setRecUi(true, st.sec, voiceOn, st.liveText);
          }
          const rmsBoost = Math.min(1.0, rms * 10);
          spans.forEach((sp, idx) => {
            const [lo, hi] = bandRanges[idx % bandRanges.length];
            let bSum = 0;
            for (let k = lo; k < hi && k < bins.length; k++) bSum += bins[k];
            const bAvg = bSum / Math.max(1, hi - lo);
            const lvl = Math.min(1.28, Math.max(0.22, 0.22 + Math.max(bAvg / 125, rmsBoost) * 1.05));
            sp.style.transform = `scaleY(${lvl.toFixed(2)})`;
          });
          st.raf = requestAnimationFrame(tickMeter);
        };
        st.raf = requestAnimationFrame(tickMeter);
      }
    } catch (_) {}

    // Optional browser SpeechRecognition after mic stream is established (auto-restarts if it stops mid-recording)
    setTimeout(() => {
      if (!recState || recState !== st || st.cancelled) return;
      try {
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        if (SR) {
          let committed = "";
          const startRecog = () => {
            if (!recState || recState !== st || st.cancelled) return;
            const recog = new SR();
            recog.lang = "id-ID";
            recog.continuous = true;
            recog.interimResults = true;
            recog.onresult = (ev) => {
              if (!recState || recState !== st || st.cancelled) return;
              let finals = "", interim = "";
              for (let i = 0; i < ev.results.length; i++) {
                const seg = ev.results[i][0]?.transcript || "";
                if (ev.results[i].isFinal) finals += seg + " ";
                else interim += seg + " ";
              }
              const joined = (committed + " " + finals + " " + interim).replace(/\s+/g, " ").trim();
              if (finals) committed = (committed + " " + finals).replace(/\s+/g, " ").trim();
              st.liveText = joined;
              setRecUi(true, st.sec, st.isVoice, st.liveText);
            };
            recog.onerror = () => {};
            recog.onend = () => {
              if (recState && recState === st && !st.cancelled && st.sec < 88) {
                setTimeout(startRecog, 180);
              }
            };
            recog.start();
            st.recog = recog;
          };
          startRecog();
        }
      } catch (_) {}
    }, 140);

    mr.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) chunks.push(ev.data); };
    mr.onstop = async () => {
      clearInterval(st.timer);
      stopRecMeter(st);
      try { stream.getTracks().forEach((t) => t.stop()); } catch (_) {}
      const wasCancelled = st.cancelled;
      recState = null;
      setRecUi(false);
      if (wasCancelled) return;
      if (!chunks.length) {
        toast("Rekaman terlalu singkat — bicara lebih lama sedikit");
        return;
      }
      const blob = new Blob(chunks, { type: mr.mimeType || "audio/webm" });
      const attach = await blobToVoiceAttach(blob, mr.mimeType || "");
      if (attach) {
        if (typeof attach.peak_amp === "number" && attach.peak_amp < 0.001) {
          toast("Suara tidak masuk (0% sinyal) — cek izin/pilihan Mic");
          return;
        }
        sendAskHermes(null, { ...attach, dur_sec: st.sec, live_text: st.liveText });
      }
    };
    mr.start(200);
    setRecUi(true, 0, false, "");
    st.timer = setInterval(() => {
      if (!recState) return;
      recState.sec++;
      setRecUi(true, recState.sec, recState.isVoice, recState.liveText);
      const stEl = $("#hermesRecStatus");
      if (recState.sec >= 3 && recState.maxSignal < 0.005) {
        if (stEl && !recState.isVoice) stEl.textContent = "Mic senyap — cek pilihan Mic";
      } else if (recState.sec >= 82 && stEl) {
        stEl.textContent = `Hampir batas 90s (${90 - recState.sec}d)…`;
      }
      // Smart VAD auto-send: after user clearly spoke, auto-send after 2.6s continuous silence
      if (recState.sec >= 2 && recState.maxSignal >= 0.035 && recState.lastVoiceAt > 0 && (Date.now() - recState.lastVoiceAt) >= 2600) {
        toggleVoiceRecord();
        return;
      }
      if (recState.sec >= 90) toggleVoiceRecord();
    }, 1000);
  } catch (e) {
    setRecUi(false);
    toast("Izin mikrofon ditolak / tidak ada mic");
  }
}

document.addEventListener("keydown", (ev) => {
  if (!recState) return;
  if (ev.key === "Escape") {
    ev.preventDefault();
    cancelVoiceRecord();
  } else if (ev.key === "Enter" && !ev.shiftKey && ev.target?.id !== "hermesQ") {
    ev.preventDefault();
    toggleVoiceRecord();
  }
});

document.addEventListener("change", (ev) => {
  if (ev.target?.id === "hermesRecDev") {
    const devId = String(ev.target.value || "");
    if (!devId) return;
    try { localStorage.setItem(MIC_DEVICE_KEY, devId); } catch (_) {}
    if (recState) {
      toast("Mengganti mikrofon…");
      toggleVoiceRecord(devId);
    }
  }
});

function hidePanelSmooth(el, afterFn = null) {
  if (!el || el.hidden) {
    if (afterFn) afterFn();
    return;
  }
  clearTimeout(el._hideT);
  el.classList.remove("is-loading", "is-arriving", "leaving");
  void el.offsetWidth;
  el.classList.add("leaving");
  el._hideT = setTimeout(() => {
    el.hidden = true;
    el.classList.remove("leaving");
    if (afterFn) afterFn();
  }, 230);
}

function showPanelSmooth(el) {
  if (!el) return;
  clearTimeout(el._hideT);
  el.classList.remove("leaving");
  if (el.hidden) {
    el.hidden = false;
  } else {
    el.style.animation = "none";
    void el.offsetWidth;
    el.style.animation = "";
  }
}

const VN_BAR_HEIGHTS = [35, 65, 90, 50, 75, 100, 60, 45, 85, 70, 55, 95, 65, 40, 80, 55, 72, 48, 88, 62, 44, 78, 52, 38];
function voicePlayerHtml(src, durSec = 0) {
  const durHint = durSec > 0 ? durSec : 0;
  return `<div class="vn-player" data-src="${esc(src)}"${durHint ? ` data-dur="${durHint}"` : ""}>` +
    `<button type="button" class="vn-play" aria-label="Putar / jeda">${icon("play")}</button>` +
    `<div class="vn-mid">` +
      `<div class="vn-track">${VN_BAR_HEIGHTS.map((h, bi) => `<span class="vn-bar" style="height:${h}%;animation-delay:${(bi % 5) * 90}ms"></span>`).join("")}</div>` +
      `<div class="vn-sub"><span class="vn-time">0:00 / ${fmtSecClock(durHint)}</span></div>` +
    `</div>` +
    `<button type="button" class="vn-spd">1x</button>` +
  `</div>`;
}

function renderAnswerMedia(mediaBox, rawText, serverMedia) {
  if (!mediaBox) return;
  let items = Array.isArray(serverMedia) ? serverMedia.slice() : [];
  if (!items.length && rawText) {
    const re = /(?:^|\n)[ \t]*MEDIA:[ \t]*"?([^\n"]+)"?/g;
    let m;
    while ((m = re.exec(rawText)) !== null) {
      const p = m[1].trim();
      if (!p) continue;
      const name = p.split(/[\\/]/).pop() || "file";
      const ext = (name.includes(".") ? name.split(".").pop() : "").toLowerCase();
      const kind = ["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(ext) ? "image"
        : ["mp4", "webm", "mov"].includes(ext) ? "video"
        : ["mp3", "wav", "ogg", "m4a"].includes(ext) ? "audio" : "file";
      items.push({ name, path: p, url: `/media-local?path=${encodeURIComponent(p)}`, kind });
    }
  }
  if (!items.length) {
    mediaBox.innerHTML = "";
    mediaBox.hidden = true;
    return;
  }
  mediaBox.hidden = false;
  mediaBox.innerHTML = items.map((it) => {
    const src = BRIDGE + (it.url || "");
    const preview = it.kind === "image"
      ? `<img class="ask-media-img" src="${esc(src)}" alt="${esc(it.name)}" data-open-media="${esc(it.path)}" />`
      : it.kind === "video"
        ? `<video class="ask-media-video" controls playsinline src="${esc(src)}"></video>`
        : it.kind === "audio"
          ? voicePlayerHtml(src)
          : "";
    return `<div class="ask-media-item">${preview}<div class="ask-media-bar"><span class="ask-media-name" title="${esc(it.path)}">${esc(it.name)}</span><button type="button" class="ask-media-open" data-open-media="${esc(it.path)}">Buka</button></div></div>`;
  }).join("");
  bindVoicePlayers(mediaBox);
}

function fmtSecClock(s) {
  if (!Number.isFinite(s) || s < 0) return "0:00";
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, "0")}`;
}

function bindVoicePlayers(root) {
  for (const pl of root.querySelectorAll(".vn-player")) {
    const src = pl.dataset.src;
    if (!src) continue;
    const audio = new Audio(src);
    audio.preload = "auto";
    audio.muted = false;
    audio.volume = 1;
    pl._audio = audio;
    const playBtn = pl.querySelector(".vn-play");
    const spdBtn = pl.querySelector(".vn-spd");
    const track = pl.querySelector(".vn-track");
    const timeEl = pl.querySelector(".vn-time");
    const bars = [...pl.querySelectorAll(".vn-bar")];
    const rates = [1, 1.5, 2];
    let rIdx = 0;

    const paint = () => {
      const cur = audio.currentTime || 0;
      const hintDur = Number(pl.dataset.dur || 0);
      const dur = (Number.isFinite(audio.duration) && audio.duration > 0) ? audio.duration : hintDur;
      if (timeEl) timeEl.textContent = `${fmtSecClock(cur)} / ${fmtSecClock(dur)}`;
      const ratio = dur > 0 ? cur / dur : 0;
      const lit = Math.round(ratio * bars.length);
      bars.forEach((b, idx) => b.classList.toggle("played", idx < lit));
    };

    audio.addEventListener("loadedmetadata", paint);
    audio.addEventListener("timeupdate", paint);
    audio.addEventListener("ended", () => {
      pl.classList.remove("playing");
      if (playBtn) playBtn.innerHTML = icon("play");
      paint();
    });

    playBtn?.addEventListener("click", () => {
      if (audio.paused) {
        document.querySelectorAll(".vn-player").forEach((other) => {
          if (other !== pl && other._audio && !other._audio.paused) {
            try { other._audio.pause(); } catch (_) {}
            other.classList.remove("playing");
            const ob = other.querySelector(".vn-play");
            if (ob) ob.innerHTML = icon("play");
          }
        });
        if (audio.ended || (Number.isFinite(audio.duration) && audio.duration > 0 && audio.currentTime >= audio.duration - 0.05)) {
          try { audio.currentTime = 0; } catch (_) {}
        }
        audio.muted = false;
        audio.volume = 1;
        audio.play().then(() => {
          pl.classList.add("playing");
          playBtn.innerHTML = icon("pause");
        }).catch(() => toast("Gagal memutar audio"));
      } else {
        audio.pause();
        pl.classList.remove("playing");
        playBtn.innerHTML = icon("play");
      }
    });

    spdBtn?.addEventListener("click", () => {
      rIdx = (rIdx + 1) % rates.length;
      audio.playbackRate = rates[rIdx];
      spdBtn.textContent = `${rates[rIdx]}x`;
    });

    track?.addEventListener("click", (ev) => {
      const rect = track.getBoundingClientRect();
      if (!rect.width || !Number.isFinite(audio.duration) || audio.duration <= 0) return;
      const pct = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
      audio.currentTime = pct * audio.duration;
      paint();
    });
  }
}

function streamAnswerText(el, fullText, instant = false) {
  if (!el) return;
  clearTimeout(hermesTypeTimer);
  hermesFullAnswer = fullText || "";
  const cleaned = hermesFullAnswer.replace(/(?:^|\n)[ \t]*MEDIA:[ \t]*"?[^\n"]+"?/g, "").trim();
  const txt = cleaned || (hermesFullAnswer ? "Media siap ditampilkan:" : "");
  if (instant || !txt || txt.length < 4) {
    el.classList.remove("typing");
    el.textContent = txt;
    return;
  }
  const tokens = txt.match(/\S+\s*|\n+/g) || [txt];
  const steps = Math.min(26, Math.max(8, Math.ceil(tokens.length / 2)));
  const perTick = Math.max(1, Math.ceil(tokens.length / steps));
  let idx = 0;
  el.textContent = "";
  el.classList.add("typing");
  const tick = () => {
    idx = Math.min(tokens.length, idx + perTick);
    el.textContent = tokens.slice(0, idx).join("");
    el.scrollTop = el.scrollHeight;
    if (idx < tokens.length) {
      hermesTypeTimer = setTimeout(tick, 22);
    } else {
      el.classList.remove("typing");
    }
  };
  tick();
}

function openClarify(r) {
  const c = r.clarify || {};
  const qs = Array.isArray(c.questions) ? c.questions : [];
  if (!qs.length) return;
  clarifyState = {
    call_id: c.call_id || "call_clarify",
    assistant_text: c.assistant_text || "",
    tool_calls: c.tool_calls || [],
    messages: Array.isArray(r.messages) ? r.messages : [],
    questions: qs,
    idx: 0,
    selected: qs.map(() => new Set()),
    otherText: qs.map(() => ""),
  };
  hidePanelSmooth($("#hermesAnsBox"));
  showPanelSmooth($("#clarifyBox"));
  renderClarify();
}

function renderClarify() {
  const box = $("#clarifyBox");
  if (!box || !clarifyState) return;
  const qs = clarifyState.questions, i = clarifyState.idx, q = qs[i];
  $("#clarifyTitle").textContent = q.question || "";
  const multi = !!q.multi_select;
  $("#clarifyMultiBadge").hidden = !multi;
  const nav = $("#clarifyNav");
  nav.hidden = qs.length <= 1;
  if (qs.length > 1) {
    $("#clarifyIdx").textContent = `${i + 1}/${qs.length}`;
    $("#clarifyPrev").disabled = i <= 0;
    $("#clarifyNext").disabled = i >= qs.length - 1;
  }
  const list = $("#clarifyChoices");
  const choices = Array.isArray(q.choices) ? q.choices : [];
  const sel = clarifyState.selected[i] || new Set();
  const otherVal = clarifyState.otherText[i] || "";
  let html = choices.map((ch, ci) => {
    const label = (choices.length >= 2 && ci === 0 && !/\(Recommended\)/i.test(ch)) ? `${ch} (Recommended)` : ch;
    return `<button type="button" class="clarify-opt${sel.has(ci) ? " on" : ""}" style="animation-delay:${ci * 42}ms" data-cidx="${ci}">` +
      `<span class="clarify-num">${ci + 1}</span>` +
      `<span class="clarify-opt-txt">${esc(label)}</span>` +
      `</button>`;
  }).join("");
  const otherNum = choices.length + 1;
  html += `<div class="clarify-other-wrap${otherVal.trim() ? " on" : ""}" style="animation-delay:${choices.length * 42}ms">` +
    `<span class="clarify-num">${otherNum}</span>` +
    `<input type="text" id="clarifyOtherInput" placeholder="Other (write your answer)" value="${esc(otherVal)}" />` +
    `</div>`;
  list.innerHTML = html;
  const contBtn = $("#clarifyContinue");
  if (contBtn) contBtn.textContent = (i < qs.length - 1) ? "Next →" : "Continue ↵";
}

async function submitClarify(skipped) {
  if (!clarifyState || hermesBusy) return;
  if (!skipped && clarifyState.idx < clarifyState.questions.length - 1) {
    clarifyState.idx++;
    renderClarify();
    return;
  }
  const st = clarifyState;
  const responses = st.questions.map((q, idx) => {
    const choices = Array.isArray(q.choices) ? q.choices : [];
    if (skipped) return { question: q.question, choices_offered: choices, status: "skipped", user_response: null };
    const picked = [...(st.selected[idx] || [])].sort((a, b) => a - b).map((ci) => choices[ci]).filter(Boolean);
    const typed = (st.otherText[idx] || "").trim();
    if (typed) picked.push(typed);
    if (!picked.length) return { question: q.question, choices_offered: choices, status: "skipped", user_response: null };
    return {
      question: q.question,
      choices_offered: choices,
      status: "answered",
      user_response: q.multi_select ? picked : picked[0],
    };
  });
  const toolResult = { responses, outcome: skipped ? "cancelled" : "submitted" };
  const msgs = [
    ...st.messages,
    { role: "assistant", content: st.assistant_text || "", tool_calls: st.tool_calls },
    { role: "tool", tool_call_id: st.call_id, name: "clarify", content: JSON.stringify(toolResult) },
  ];
  clarifyState = null;
  hidePanelSmooth($("#clarifyBox"));
  await sendAskHermes(msgs);
}

function syncVoiceUserBanner(voice, isCont = false) {
  const hasAudio = !!voice?.has_audio;
  if (!isCont) {
    askVoiceMeta = hasAudio ? {
      has_audio: true,
      dur_sec: Number(voice?.dur_sec || 0),
      live_text: String(voice?.live_text || ""),
      audio_data: voice?.audio_data || "",
    } : null;
  }
  const vuBox = $("#hermesVoiceUser"), vuTag = $("#hermesVoiceTag"), vuPlayer = $("#hermesVoicePlayer"), vuTxt = $("#hermesVoiceTxt");
  if (!vuBox || isCont) return;
  if (!hasAudio) {
    vuBox.hidden = true;
    if (vuPlayer) {
      vuPlayer.querySelectorAll(".vn-player").forEach((pl) => { try { pl._audio?.pause(); } catch (_) {} });
      delete vuPlayer.dataset.src;
      vuPlayer.innerHTML = "";
      vuPlayer.hidden = true;
    }
    return;
  }
  vuBox.hidden = false;
  const ds = Number(voice?.dur_sec || 0);
  const durLbl = ds > 0 ? ` (${Math.floor(ds / 60)}:${String(ds % 60).padStart(2, "0")})` : "";
  if (vuTag) vuTag.innerHTML = icon("mic") + `Suara kamu${durLbl}`;
  if (vuPlayer) {
    if (voice?.audio_data) {
      if (vuPlayer.dataset.src !== voice.audio_data) {
        vuPlayer.querySelectorAll(".vn-player").forEach((pl) => { try { pl._audio?.pause(); } catch (_) {} });
        vuPlayer.dataset.src = voice.audio_data;
        vuPlayer.innerHTML = voicePlayerHtml(voice.audio_data, ds);
        bindVoicePlayers(vuPlayer);
      }
      vuPlayer.hidden = false;
    } else {
      delete vuPlayer.dataset.src;
      vuPlayer.innerHTML = "";
      vuPlayer.hidden = true;
    }
  }
  if (vuTxt) {
    const lt = String(voice?.live_text || "").trim();
    vuTxt.classList.toggle("is-pending", !lt);
    vuTxt.textContent = lt ? `"${lt}"` : "Mengenali ucapan suara…";
  }
}

let askStartedAt = 0;
let askMetaHasAudio = false;
let askLiveAttachCount = 0;

function updateAskLoadingProgress(pr = null, elapsedMs = null) {
  const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText");
  if (!box || !box.classList.contains("is-loading") || !body) return;
  const secNum = elapsedMs != null && isFinite(elapsedMs)
    ? Math.max(0, elapsedMs / 1000)
    : (askStartedAt ? Math.max(0, (Date.now() - askStartedAt) / 1000) : 0);
  const secTxt = `${secNum.toFixed(1).replace(".", ",")}d`;
  const who = pr?.email ? ` · ${displayEmail(pr.email)}` : (pr?.account != null ? ` · ${labelOf(pr.account)}` : "");
  const pLbl = (typeof curProv !== "undefined" && curProv === "chatgpt") ? "ChatGPT" : (typeof curProv !== "undefined" && curProv === "claude") ? "Claude" : "Gemini";
  const stage = pr?.stage || (askMetaHasAudio ? `Mengirim voice note ke ${pLbl}…` : (askLiveAttachCount ? `Mengirim ${askLiveAttachCount} lampiran ke ${pLbl}…` : `Menyiapkan permintaan ke ${pLbl}…`));
  const detail = pr?.detail || (askMetaHasAudio ? `Mengunggah rekaman audio agar didengarkan ${pLbl}…` : (askLiveAttachCount ? `Menyiapkan & mengunggah lampiran ke sesi ${pLbl} Web…` : `Menghubungkan ke akun ${pLbl} & ruang chat…`));
  if (meta) {
    meta.textContent = `${askMetaHasAudio ? `Voice note → ${pLbl}` : `${pLbl} → Hermes`}${who} · ${secTxt}`;
  }
  let stat = body.querySelector(".ask-live-stat");
  if (!stat) {
    body.innerHTML = `<div class="ask-live-stat"><div class="ask-live-row"><span class="ask-live-stage">${icon("loader", "spin")}<b></b></span><span class="ask-live-sec"></span></div><div class="ask-live-detail"></div></div><div class="ask-think-skel"><span></span><span></span></div>`;
    stat = body.querySelector(".ask-live-stat");
    syncSpinners(stat);
  }
  const stEl = stat.querySelector(".ask-live-stage b");
  const secEl = stat.querySelector(".ask-live-sec");
  const detEl = stat.querySelector(".ask-live-detail");
  if (stEl && stEl.textContent !== stage) stEl.textContent = stage;
  if (secEl && secEl.textContent !== secTxt) secEl.textContent = secTxt;
  if (detEl && detEl.textContent !== detail) detEl.textContent = detail;
}

function setAskLoadingUi({ reqId, isCont = false, voice = null, attachCount = 0 } = {}) {
  const qEl = $("#hermesQ");
  const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText"), mediaEl = $("#hermesAnsMedia");
  clearTimeout(hermesTypeTimer);
  hermesBusy = true;
  hermesCancelled = false;
  askStartedAt = Date.now();
  askMetaHasAudio = !!voice?.has_audio;
  askLiveAttachCount = Number(attachCount || 0);
  if (reqId) hermesReqId = reqId;
  if (!isCont) { clarifyState = null; hidePanelSmooth($("#clarifyBox")); }
  syncAskActionBtns();
  if (qEl) qEl.disabled = true;
  showPanelSmooth(box);
  if (box) {
    box.classList.remove("is-err", "is-arriving");
    box.classList.add("is-loading");
  }
  if (mediaEl) { mediaEl.innerHTML = ""; mediaEl.hidden = true; }
  syncVoiceUserBanner(voice, isCont);
  if (body) {
    body.classList.remove("typing");
    body.innerHTML = "";
  }
  updateAskLoadingProgress(null, 0);
  syncSpinners($("#askHermesCard"));
  saveAskUiState({ voice: askVoiceMeta });
}

let _chimeCtx = null;
let lastChimeReqId = "";

function unlockAudioChime() {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    if (!_chimeCtx || _chimeCtx.state === "closed") _chimeCtx = new Ctx();
    if (_chimeCtx.state === "suspended") _chimeCtx.resume().catch(() => {});
    return _chimeCtx;
  } catch (_) {
    return null;
  }
}

function playDoneChime(kind = "ok", reqId = "") {
  if (state?.settings?.done_sound === false) return;
  if (reqId && reqId === lastChimeReqId) return;
  if (reqId) lastChimeReqId = reqId;
  const ctx = unlockAudioChime();
  if (!ctx) return;
  const notes = kind === "err"
    ? [[329.63, 0, 0.14], [246.94, 0.12, 0.22]]
    : kind === "clarify"
      ? [[587.33, 0, 0.12], [880.0, 0.1, 0.22]]
      : [[523.25, 0, 0.11], [659.25, 0.085, 0.13], [783.99, 0.17, 0.28]];
  const startPlay = () => {
    const t0 = ctx.currentTime + 0.015;
    notes.forEach(([freq, off, dur]) => {
      try {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = kind === "err" ? "triangle" : "sine";
        osc.frequency.setValueAtTime(freq, t0 + off);
        gain.gain.setValueAtTime(0.0001, t0 + off);
        gain.gain.exponentialRampToValueAtTime(kind === "err" ? 0.06 : 0.075, t0 + off + 0.018);
        gain.gain.exponentialRampToValueAtTime(0.0001, t0 + off + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(t0 + off);
        osc.stop(t0 + off + dur + 0.02);
      } catch (_) {}
    });
  };
  if (ctx.state === "suspended") ctx.resume().then(startPlay).catch(() => {});
  else startPlay();
}

function applyAskResult(r, { isCont = false, hasAudio = false, voiceMeta = null, instant = false, clearInput = true } = {}) {
  const qEl = $("#hermesQ");
  const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText"), mediaEl = $("#hermesAnsMedia");
  if (hasAudio && voiceMeta && box?.hidden) syncVoiceUserBanner(voiceMeta, isCont);
  const vuTxt = $("#hermesVoiceTxt");
  if (hermesCancelled || r?.cancelled) {
    showPanelSmooth(box);
    if (box) { box.classList.remove("is-loading", "is-arriving"); box.classList.add("is-err"); }
    if (meta) meta.textContent = "Percakapan dihentikan";
    if (body && (body.querySelector(".ask-think-skel") || !body.textContent)) body.textContent = "Proses dihentikan oleh pengguna.";
    saveAskUiState();
    return;
  }
  if (box) box.classList.remove("is-loading");
  if (!r || !r.ok) {
    showPanelSmooth(box);
    if (hasAudio && vuTxt && vuTxt.classList.contains("is-pending")) {
      vuTxt.textContent = "(gagal memproses audio)";
    }
    if (box) {
      box.classList.add("is-err");
      if (!instant) box.classList.add("is-arriving");
    }
    const pLblErr = (typeof curProv !== "undefined" && curProv === "chatgpt") ? "ChatGPT" : (typeof curProv !== "undefined" && curProv === "claude") ? "Claude" : "Gemini";
    if (meta) meta.textContent = `Gagal lewat ${pLblErr} → Hermes`;
    if (body) body.textContent = r?.error || "Tidak ada respons";
    if (!instant) playDoneChime("err", hermesReqId);
    saveAskUiState();
    return;
  }
  if (hasAudio && vuTxt) {
    const trTxt = String(r.transcript || voiceMeta?.live_text || "").trim();
    vuTxt.classList.remove("is-pending");
    vuTxt.textContent = trTxt ? `"${trTxt}"` : "(audio terkirim)";
    if (askVoiceMeta) askVoiceMeta.live_text = trTxt;
  }
  if (r.clarify && Array.isArray(r.clarify.questions) && r.clarify.questions.length) {
    if (clearInput && qEl && !isCont) qEl.value = "";
    if (Array.isArray(r.messages)) hermesConvoMsgs = r.messages;
    openClarify(r);
    if (!instant) {
      playDoneChime("clarify", hermesReqId);
      refresh();
    }
    saveAskUiState();
    return;
  }
  showPanelSmooth(box);
  if (Array.isArray(r.messages)) hermesConvoMsgs = r.messages;
  const viaGem = r.via_gemini !== false;
  if (!viaGem && r.session_id) hermesSessionId = r.session_id;
  const secs = r.ms ? ` (${(r.ms / 1000).toFixed(1).replace(".", ",")}d)` : "";
  const sess = ((!viaGem && hermesSessionId) || (viaGem && hermesConvoMsgs.length)) ? " · sesi aktif" : "";
  const pLblRes = (typeof curProv !== "undefined" && curProv === "chatgpt") ? "ChatGPT" : (typeof curProv !== "undefined" && curProv === "claude") ? "Claude" : "Gemini";
  if (meta) meta.textContent = (viaGem ? `${pLblRes} → Hermes` : "Hermes") + secs + sess;
  if (box && !instant) {
    box.classList.remove("is-arriving");
    void box.offsetWidth;
    box.classList.add("is-arriving");
  }
  streamAnswerText(body, r.answer || "(kosong)", instant);
  renderAnswerMedia(mediaEl, r.answer || "", r.media);
  lastAskMedia = Array.isArray(r.media) ? r.media : null;
  if (clearInput && qEl && !isCont) qEl.value = "";
  saveAskUiState({ media: lastAskMedia });
  if (!instant) {
    playDoneChime("ok", hermesReqId);
    refresh();
  }
}

function pollAskJob(reqId, voiceMeta = null) {
  if (!reqId || askPollingReqId === reqId) return;
  clearTimeout(askPollTimer);
  askPollingReqId = reqId;
  const step = async () => {
    if (windowReloading || askPollingReqId !== reqId) return;
    try {
      const st = await api("/ext/action", { action: "ask_hermes_status", req_id: reqId });
      if (windowReloading || askPollingReqId !== reqId) return;
      if (!st || !st.found) {
        askPollingReqId = "";
        hermesBusy = false;
        if ($("#hermesQ")) $("#hermesQ").disabled = false;
        syncAskActionBtns();
        return;
      }
      if (st.status === "running") {
        updateAskLoadingProgress(st.progress, st.elapsed_ms);
        askPollTimer = setTimeout(step, 650);
        return;
      }
      askPollingReqId = "";
      hermesBusy = false;
      hermesAbort = null;
      const vm = {
        has_audio: !!st.has_audio,
        live_text: st.live_text || voiceMeta?.live_text || "",
        dur_sec: st.dur_sec || voiceMeta?.dur_sec || 0,
      };
      applyAskResult(st.result || { ok: false, error: "Sesi selesai tanpa respons" }, {
        hasAudio: !!st.has_audio,
        voiceMeta: vm,
        instant: false,
      });
      syncAskActionBtns();
      if ($("#hermesQ")) $("#hermesQ").disabled = false;
    } catch (_) {
      if (!windowReloading && askPollingReqId === reqId) {
        askPollTimer = setTimeout(step, 1000);
      }
    }
  };
  askPollTimer = setTimeout(step, 500);
}

async function maybeResumeAskSession(s) {
  const srvAsk = s?.ask_hermes;
  if (!askBootChecked) {
    if (!s || askRestoring) return;
    askRestoring = true;
    try {
      askBootChecked = true;
      const stored = readAskUiState();
      if (srvAsk?.req_id) {
        const st = await api("/ext/action", { action: "ask_hermes_status", req_id: srvAsk.req_id }).catch(() => null);
        if (st && st.found) {
          hermesReqId = st.req_id;
          if (Array.isArray(stored?.convo_msgs) && stored.convo_msgs.length) hermesConvoMsgs = stored.convo_msgs;
          if (stored?.session_id) hermesSessionId = stored.session_id;
          const vm = {
            has_audio: !!st.has_audio,
            dur_sec: st.dur_sec || stored?.voice?.dur_sec || 0,
            live_text: st.live_text || stored?.voice?.live_text || "",
          };
          if (st.status === "running") {
            const qEl = $("#hermesQ");
            if (qEl && (stored?.question || st.question)) qEl.value = stored?.question || st.question;
            setAskLoadingUi({ reqId: st.req_id, voice: vm });
            if (st.elapsed_ms) askStartedAt = Date.now() - Number(st.elapsed_ms);
            updateAskLoadingProgress(st.progress, st.elapsed_ms);
            pollAskJob(st.req_id, vm);
            return;
          }
          if (st.result) {
            const alreadySeen = !!(stored && stored.req_id === st.req_id && !stored.busy);
            applyAskResult(st.result, {
              hasAudio: !!st.has_audio,
              voiceMeta: vm,
              instant: alreadySeen,
              clearInput: !alreadySeen || !(stored?.question),
            });
            if (alreadySeen && stored?.question && $("#hermesQ") && !$("#hermesQ").value) {
              $("#hermesQ").value = stored.question;
            }
            syncAskActionBtns();
            return;
          }
        }
      }
      if (stored && !stored.busy) {
        if (stored.req_id) hermesReqId = stored.req_id;
        if (Array.isArray(stored.convo_msgs)) hermesConvoMsgs = stored.convo_msgs;
        if (stored.session_id) hermesSessionId = stored.session_id;
        if (stored.question && $("#hermesQ")) $("#hermesQ").value = stored.question;
        if (stored.clarify && Array.isArray(stored.clarify.questions) && stored.clarify.questions.length) {
          const c = stored.clarify;
          clarifyState = {
            call_id: c.call_id || "call_clarify",
            assistant_text: c.assistant_text || "",
            tool_calls: c.tool_calls || [],
            messages: c.messages || [],
            questions: c.questions,
            idx: Number(c.idx || 0),
            selected: (c.selected || []).map((arr) => new Set(arr)),
            otherText: c.otherText || c.questions.map(() => ""),
          };
          showPanelSmooth($("#clarifyBox"));
          renderClarify();
        } else if (stored.box_open && stored.answer) {
          const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText"), mediaEl = $("#hermesAnsMedia");
          if (stored.voice?.has_audio) syncVoiceUserBanner(stored.voice);
          showPanelSmooth(box);
          if (box) box.classList.toggle("is-err", !!stored.is_err);
          if (meta && stored.meta) meta.textContent = stored.meta;
          streamAnswerText(body, stored.answer, true);
          renderAnswerMedia(mediaEl, stored.answer, stored.media);
        }
        syncAskActionBtns();
      }
    } finally {
      askRestoring = false;
    }
    return;
  }
  if (!hermesBusy && srvAsk?.status === "running" && srvAsk.req_id && askPollingReqId !== srvAsk.req_id && !askRestoring) {
    hermesReqId = srvAsk.req_id;
    setAskLoadingUi({ reqId: srvAsk.req_id, voice: { has_audio: !!srvAsk.has_audio } });
    if (srvAsk.elapsed_ms) askStartedAt = Date.now() - Number(srvAsk.elapsed_ms);
    updateAskLoadingProgress(srvAsk.progress, srvAsk.elapsed_ms);
    pollAskJob(srvAsk.req_id);
  }
}

let attachMenuOpen = false;
let attachMenuAnchor = null;

function closeAttachMenu() {
  if (!attachMenuOpen) return;
  attachMenuOpen = false;
  attachMenuAnchor = null;
  const m = $("#attachPickMenu");
  if (!m) return;
  m.classList.remove("open");
  setTimeout(() => { if (!attachMenuOpen) m.hidden = true; }, 170);
}

function toggleAttachMenu(anchor) {
  const m = $("#attachPickMenu");
  if (!m || !anchor) return;
  if (attachMenuOpen && attachMenuAnchor === anchor) { closeAttachMenu(); return; }
  closeSelects();
  closeConnMenu();
  if (menuSlot !== null) closeMenu();
  attachMenuOpen = true;
  attachMenuAnchor = anchor;
  m.innerHTML = `
    <button type="button" class="conn-opt" data-pick-attach="image" role="menuitem">
      <span class="conn-ic">${icon("image")}</span>
      <span class="conn-txt"><b>Gambar</b><small>PNG, JPG, WebP, GIF…</small></span>
    </button>
    <button type="button" class="conn-opt" data-pick-attach="video" role="menuitem">
      <span class="conn-ic">${icon("video")}</span>
      <span class="conn-txt"><b>Video</b><small>MP4, WebM, MOV…</small></span>
    </button>
    <button type="button" class="conn-opt" data-pick-attach="file" role="menuitem">
      <span class="conn-ic">${icon("file")}</span>
      <span class="conn-txt"><b>File</b><small>PDF, audio, dokumen, kode, ZIP…</small></span>
    </button>
    <button type="button" class="conn-opt" data-pick-attach="folder" role="menuitem">
      <span class="conn-ic">${icon("folder")}</span>
      <span class="conn-txt"><b>Folder</b><small>Kemas otomatis jadi .zip</small></span>
    </button>`;
  m.hidden = false;
  m.style.right = "auto";
  m.style.left = "0px";
  m.style.top = "0px";
  const r = anchor.getBoundingClientRect();
  const mw = m.offsetWidth || 212;
  const mh = m.offsetHeight || 200;
  const left = Math.max(8, Math.min(window.innerWidth - mw - 8, Math.round(r.right - mw)));
  const openUp = r.bottom + mh + 10 > window.innerHeight && r.top - mh - 8 > 8;
  m.style.transformOrigin = openUp ? "bottom right" : "top right";
  m.style.left = `${left}px`;
  m.style.top = `${Math.round(openUp ? (r.top - mh - 6) : (r.bottom + 6))}px`;
  requestAnimationFrame(() => m.classList.add("open"));
}

function syncAskInputMode(animate = false) {
  const sw = $("#askInputSwitch");
  const hm = $("#hermesMic");
  const qEl = $("#hermesQ");
  const isFile = askInputMode === "file";
  if (!isFile) closeAttachMenu();
  if (sw) {
    sw.classList.toggle("is-file", isFile);
    sw.querySelectorAll("button[data-imode]").forEach((btn) => btn.classList.toggle("on", btn.dataset.imode === askInputMode));
  }
  if (hm && !recState) {
    hm.classList.toggle("is-file-mode", isFile);
    const n = pendingAttachments.length;
    const badge = n > 0 ? `<span class="ask-mic-badge">${n}</span>` : "";
    hm.innerHTML = icon(isFile ? "paperclip" : "mic") + badge;
    hm.dataset.tip = isFile
      ? "Tambah file atau folder (klik kanan = ganti ke Mic)"
      : "Rekam voice note suara (klik kanan = ganti ke File & Folder)";
    if (animate) {
      hm.classList.remove("mode-pop");
      void hm.offsetWidth;
      hm.classList.add("mode-pop");
    }
  }
  if (qEl) {
    qEl.placeholder = isFile
      ? "Tanya soal file / folder…"
      : "Tanya Gemini (bisa ke Hermes)…";
  }
}

function setAskInputMode(mode, animate = true) {
  askInputMode = mode === "file" ? "file" : "mic";
  try { localStorage.setItem(ASK_INPUT_MODE_KEY, askInputMode); } catch (_) {}
  syncAskInputMode(animate);
}

function fmtFileSize(bytes) {
  const b = Number(bytes || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${Math.round(b / 1024)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1).replace(".", ",")} MB`;
}

function renderPendingAttachments() {
  const bar = $("#hermesAttachBar");
  if (!bar) return;
  if (!pendingAttachments.length) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  const chips = pendingAttachments.map((att) => {
    const isImg = String(att.mime || "").startsWith("image/");
    const ext = (att.name.split(".").pop() || "FILE").toUpperCase().slice(0, 4);
    const thumb = att.isFolder
      ? `<span class="attach-ext">${icon("folder")}</span>`
      : isImg
        ? `<img class="attach-thumb" src="${esc(att.data)}" alt="" />`
        : `<span class="attach-ext">${esc(ext)}</span>`;
    const sub = att.metaText || fmtFileSize(att.size);
    return `<div class="attach-chip${att.isFolder ? " is-folder" : ""}">${thumb}<div class="attach-meta"><span class="attach-name">${esc(att.name)}</span><span class="attach-sz">${esc(sub)}</span></div><button type="button" class="attach-x" data-rm-att="${esc(att.id)}" aria-label="Hapus lampiran">${icon("x")}</button></div>`;
  }).join("");
  const addMore = pendingAttachments.length < 6
    ? `<button type="button" class="attach-add-btn" id="hermesAttachMore">${icon("plus")}Tambah</button>`
    : "";
  bar.innerHTML = chips + addMore;
}

const _ZIP_CRC_TBL = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    t[i] = c >>> 0;
  }
  return t;
})();

function _crc32(u8) {
  let c = 0xffffffff;
  for (let i = 0; i < u8.length; i++) c = _ZIP_CRC_TBL[(c ^ u8[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function _dosTimeDate(ms) {
  const d = new Date(ms || Date.now());
  const time = ((d.getHours() & 0x1f) << 11) | ((d.getMinutes() & 0x3f) << 5) | ((d.getSeconds() >> 1) & 0x1f);
  const yr = Math.max(1980, d.getFullYear()) - 1980;
  const date = ((yr & 0x7f) << 9) | (((d.getMonth() + 1) & 0x0f) << 5) | (d.getDate() & 0x1f);
  return { time, date };
}

async function _deflateRaw(u8) {
  if (typeof CompressionStream === "undefined" || u8.length < 32) return null;
  try {
    const cs = new CompressionStream("deflate-raw");
    const stream = new Blob([u8]).stream().pipeThrough(cs);
    const out = new Uint8Array(await new Response(stream).arrayBuffer());
    return out.length < u8.length ? out : null;
  } catch (_) {
    return null;
  }
}

async function _buildZipBytes(entries) {
  const enc = new TextEncoder();
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const ent of entries) {
    const nameBytes = enc.encode(ent.relPath);
    const raw = ent.bytes;
    const crc = _crc32(raw);
    const deflated = await _deflateRaw(raw);
    const method = deflated ? 8 : 0;
    const body = deflated || raw;
    const { time, date } = _dosTimeDate(ent.mtime);

    const lh = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(lh.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true);
    lv.setUint16(8, method, true);
    lv.setUint16(10, time, true);
    lv.setUint16(12, date, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, body.length, true);
    lv.setUint32(22, raw.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    lh.set(nameBytes, 30);
    locals.push(lh, body);

    const ch = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(ch.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, method, true);
    cv.setUint16(12, time, true);
    cv.setUint16(14, date, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, body.length, true);
    cv.setUint32(24, raw.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    ch.set(nameBytes, 46);
    centrals.push(ch);

    offset += lh.length + body.length;
  }
  const cdSize = centrals.reduce((s, a) => s + a.length, 0);
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, cdSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  const totalLen = offset + cdSize + eocd.length;
  const out = new Uint8Array(totalLen);
  let pos = 0;
  for (const part of locals) { out.set(part, pos); pos += part.length; }
  for (const part of centrals) { out.set(part, pos); pos += part.length; }
  out.set(eocd, pos);
  return out;
}

const _SKIP_FOLDER_RE = /(?:^|\/)(?:node_modules|\.git|\.venv|venv|__pycache__|\.next|\.nuxt|dist|build|target|\.cache)(?:\/|$)/i;

async function packFolderToAttachment(folderName, items) {
  if (pendingAttachments.length >= 6) { toast("Maksimal 6 lampiran sekaligus"); return; }
  const cleanName = (folderName || "folder").replace(/[\\/:*?"<>|]+/g, "_").trim() || "folder";
  const all = (items || []).filter((x) => x && x.file);
  if (!all.length) { toast(`Folder "${cleanName}" kosong`); return; }

  let filtered = all.filter((x) => !_SKIP_FOLDER_RE.test(x.relPath || x.file.name || ""));
  const skippedAuto = all.length - filtered.length;
  if (!filtered.length) filtered = all; // if user explicitly selected e.g. a build/dist folder itself

  const MAX_FILES = 200;
  const MAX_ZIP_BYTES = 18 * 1024 * 1024;
  let capped = false;
  if (filtered.length > MAX_FILES) {
    filtered = filtered.slice(0, MAX_FILES);
    capped = true;
  }

  toast(`Mengemas folder "${cleanName}" (${filtered.length} file)…`);
  const entries = [];
  let rawSum = 0;
  let skippedBig = 0;
  for (const it of filtered) {
    const f = it.file;
    if (f.size > 15 * 1024 * 1024 || rawSum + f.size > 48 * 1024 * 1024) {
      skippedBig++;
      continue;
    }
    const rel = String(it.relPath || `${cleanName}/${f.name}`).replace(/^\/+/, "").replace(/\\/g, "/");
    const bytes = new Uint8Array(await f.arrayBuffer());
    rawSum += bytes.length;
    entries.push({ relPath: rel, bytes, mtime: f.lastModified || Date.now() });
  }
  if (!entries.length) {
    toast(`Tidak ada file yang bisa dikemas di "${cleanName}" (> 15 MB)`);
    return;
  }

  const zipBytes = await _buildZipBytes(entries);
  if (zipBytes.length > MAX_ZIP_BYTES) {
    toast(`Folder "${cleanName}" terlalu besar (${fmtFileSize(zipBytes.length)}, maks 18 MB)`);
    return;
  }
  const data = await new Promise((resolve) => {
    const rd = new FileReader();
    rd.onload = () => resolve(String(rd.result || ""));
    rd.onerror = () => resolve("");
    rd.readAsDataURL(new Blob([zipBytes], { type: "application/zip" }));
  });
  if (!data) { toast("Gagal mengemas folder"); return; }

  pendingAttachments.push({
    id: `att_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    name: `${cleanName}.zip`,
    mime: "application/zip",
    size: zipBytes.length,
    isFolder: true,
    metaText: `${entries.length} file · ${fmtFileSize(zipBytes.length)}`,
    data,
  });
  renderPendingAttachments();
  syncAskInputMode(false);
  const notes = [];
  if (skippedAuto) notes.push(`${skippedAuto} file cache/deps dilewati`);
  if (capped) notes.push(`dibatasi ${MAX_FILES} file`);
  if (skippedBig) notes.push(`${skippedBig} file terlalu besar`);
  toast(`Folder "${cleanName}" siap (${entries.length} file · ${fmtFileSize(zipBytes.length)})${notes.length ? ` — ${notes.join(", ")}` : ""}`);
}

async function addFolderFilesToAsk(fileList) {
  const files = [...(fileList || [])].filter(Boolean);
  if (!files.length) return;
  const firstRel = String(files[0].webkitRelativePath || "").replace(/\\/g, "/");
  const rootName = firstRel.includes("/") ? firstRel.split("/")[0] : "folder";
  const items = files.map((f) => ({
    file: f,
    relPath: String(f.webkitRelativePath || `${rootName}/${f.name}`).replace(/\\/g, "/"),
  }));
  await packFolderToAttachment(rootName, items);
}

async function _readDirEntry(dirEntry, prefix) {
  const out = [];
  const reader = dirEntry.createReader();
  while (true) {
    const batch = await new Promise((resolve) => reader.readEntries(resolve, () => resolve([])));
    if (!batch || !batch.length) break;
    for (const ent of batch) {
      if (ent.isFile) {
        const file = await new Promise((resolve) => ent.file(resolve, () => resolve(null)));
        if (file) out.push({ file, relPath: `${prefix}/${ent.name}` });
      } else if (ent.isDirectory) {
        if (_SKIP_FOLDER_RE.test(`${prefix}/${ent.name}/`)) continue;
        const sub = await _readDirEntry(ent, `${prefix}/${ent.name}`);
        out.push(...sub);
      }
    }
  }
  return out;
}

function addFilesToAsk(fileList) {
  const incoming = [...(fileList || [])].filter(Boolean);
  if (!incoming.length) return;
  const room = Math.max(0, 6 - pendingAttachments.length);
  if (!room) { toast("Maksimal 6 lampiran sekaligus"); return; }
  const picked = incoming.slice(0, room);
  if (incoming.length > room) toast(`Hanya ${room} file tambahan yang dimuat (maks 6)`);
  let skipped = 0;
  for (const f of picked) {
    if (f.size > 20 * 1024 * 1024) { skipped++; continue; }
    const reader = new FileReader();
    reader.onload = () => {
      const data = String(reader.result || "");
      if (!data) return;
      pendingAttachments.push({
        id: `att_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        name: f.name || "lampiran",
        mime: f.type || "",
        size: f.size || 0,
        data,
      });
      renderPendingAttachments();
      syncAskInputMode(false);
    };
    reader.readAsDataURL(f);
  }
  if (skipped) toast("File > 20 MB dilewati");
}

document.addEventListener("change", (ev) => {
  if (ev.target?.id === "hermesFileInput" || ev.target?.id === "hermesImageInput" || ev.target?.id === "hermesVideoInput") {
    addFilesToAsk(ev.target.files);
    ev.target.value = "";
  } else if (ev.target?.id === "hermesFolderInput") {
    addFolderFilesToAsk(ev.target.files);
    ev.target.value = "";
  }
});

document.addEventListener("contextmenu", (ev) => {
  const hm = ev.target?.closest?.("#hermesMic");
  if (!hm || recState) return;
  ev.preventDefault();
  const next = askInputMode === "file" ? "mic" : "file";
  setAskInputMode(next, true);
  toast(next === "file" ? "Mode: Tambah File & Gambar" : "Mode: Rekam Mikrofon");
});

document.addEventListener("paste", (ev) => {
  if (ev.target?.id !== "hermesQ") return;
  const files = [...(ev.clipboardData?.files || [])];
  if (!files.length) return;
  ev.preventDefault();
  addFilesToAsk(files);
  toast(`${files.length} lampiran ditempel`);
});

(() => {
  let dragDepth = 0;
  document.addEventListener("dragenter", (ev) => {
    const card = ev.target?.closest?.("#askHermesCard");
    if (!card || !ev.dataTransfer?.types?.includes?.("Files")) return;
    dragDepth++;
    card.classList.add("drop-active");
  });
  document.addEventListener("dragover", (ev) => {
    const card = ev.target?.closest?.("#askHermesCard");
    if (!card || !ev.dataTransfer?.types?.includes?.("Files")) return;
    ev.preventDefault();
  });
  document.addEventListener("dragleave", (ev) => {
    const card = ev.target?.closest?.("#askHermesCard");
    if (!card) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) card.classList.remove("drop-active");
  });
  document.addEventListener("drop", async (ev) => {
    const card = $("#askHermesCard");
    dragDepth = 0;
    card?.classList.remove("drop-active");
    if (!ev.target?.closest?.("#askHermesCard")) return;
    // Capture entries synchronously before DataTransfer clears across awaits
    const entries = [...(ev.dataTransfer?.items || [])]
      .map((it) => it.webkitGetAsEntry?.())
      .filter(Boolean);
    const fallbackFiles = [...(ev.dataTransfer?.files || [])];
    if (!entries.length && !fallbackFiles.length) return;
    ev.preventDefault();
    if (!recState && askInputMode !== "file") setAskInputMode("file", false);
    if (!entries.length) {
      addFilesToAsk(fallbackFiles);
      return;
    }
    const normalFiles = [];
    for (const ent of entries) {
      if (ent.isFile) {
        const f = await new Promise((resolve) => ent.file(resolve, () => resolve(null)));
        if (f) normalFiles.push(f);
      } else if (ent.isDirectory) {
        const sub = await _readDirEntry(ent, ent.name);
        await packFolderToAttachment(ent.name, sub);
      }
    }
    if (normalFiles.length) addFilesToAsk(normalFiles);
  });
})();

async function sendAskHermes(contMessages = null, voiceAttach = null) {
  if (hermesBusy) return;
  unlockAudioChime();
  const qEl = $("#hermesQ");
  const isCont = Array.isArray(contMessages) && contMessages.length > 0;
  const hasAudio = !!(voiceAttach && voiceAttach.audio_data);
  const filesToSend = !isCont && pendingAttachments.length
    ? pendingAttachments.map(({ name, mime, data }) => ({ name, mime, data }))
    : [];
  const hasFiles = filesToSend.length > 0;
  const q = isCont ? "" : (qEl?.value || "").trim();
  if (!isCont && !q && !hasAudio && !hasFiles) {
    toast(askInputMode === "file" ? "Tulis pertanyaan atau pilih file/gambar dulu" : "Tulis pertanyaan atau rekam suara dulu");
    qEl?.focus();
    return;
  }
  if (hasFiles) {
    pendingAttachments = [];
    renderPendingAttachments();
    syncAskInputMode(false);
  }
  clearTimeout(askPollTimer);
  askPollingReqId = "";
  const reqId = `req_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
  hermesAbort = new AbortController();
  const voiceMeta = hasAudio ? {
    has_audio: true,
    dur_sec: Number(voiceAttach?.dur_sec || 0),
    live_text: String(voiceAttach?.live_text || ""),
    audio_data: voiceAttach?.audio_data || "",
  } : null;
  setAskLoadingUi({ reqId, isCont, voice: voiceMeta, attachCount: filesToSend.length });
  const box = $("#hermesAnsBox"), meta = $("#hermesAnsMeta"), body = $("#hermesAnsText");
  const kickProgress = setTimeout(() => { if (hermesBusy) refresh(); }, 350);
  try {
    let followMsgs = null;
    if (!isCont && hermesConvoMsgs.length) {
      let uContent = q;
      if (hasAudio) {
        const txtInstr = (q ? `${q}\n\n` : "") +
          "Dengarkan voice note audio terlampir ini dengan seksama. Pada BARIS PERTAMA balasanmu, WAJIB tuliskan transkrip ucapan suara pengguna dengan format persis:\n[TRANSKRIP]: \"<kata-kata yang diucapkan di audio>\"\nLalu di baris baru setelahnya tuliskan tanggapanmu secara jelas.";
        uContent = [
          { type: "text", text: txtInstr },
          { type: "audio", filename: voiceAttach.audio_name, file_data: voiceAttach.audio_data },
        ];
      } else if (hasFiles) {
        uContent = q || `Periksa dan tanggapi lampiran berikut dengan jelas: ${filesToSend.map((f) => f.name).join(", ")}`;
      }
      followMsgs = [...hermesConvoMsgs, { role: "user", content: uContent }];
    }
    const baseAudio = hasAudio ? {
      audio_data: voiceAttach.audio_data,
      audio_name: voiceAttach.audio_name,
      live_text: voiceAttach.live_text || "",
      dur_sec: Number(voiceAttach.dur_sec || 0),
    } : {};
    const baseFiles = hasFiles ? { attachments: filesToSend } : {};
    const selModel = ($("#hermesModelSel")?.value || "").trim();
    const modelExtra = selModel ? { model: selModel } : {};
    const payload = isCont
      ? { action: "ask_hermes", via_gemini: true, req_id: hermesReqId, messages: contMessages, ...modelExtra }
      : followMsgs
        ? { action: "ask_hermes", via_gemini: true, req_id: hermesReqId, messages: followMsgs, ...baseAudio, ...baseFiles, ...modelExtra }
        : { action: "ask_hermes", question: q, via_gemini: true, req_id: hermesReqId, ...baseAudio, ...baseFiles, ...modelExtra };
    const r = await api("/ext/action", payload, hermesAbort.signal);
    if (windowReloading) return;
    applyAskResult(r, { isCont, hasAudio, voiceMeta });
  } catch (e) {
    if (windowReloading) return;
    if (hermesCancelled || e?.name === "AbortError") {
      if (box) { box.classList.remove("is-loading", "is-arriving"); box.classList.add("is-err"); }
      if (meta) meta.textContent = "Percakapan dihentikan";
      if (body && body.querySelector(".ask-think-skel")) body.textContent = "Proses dihentikan oleh pengguna.";
    } else {
      if (box) {
        box.classList.remove("is-loading");
        box.classList.add("is-err", "is-arriving");
      }
      if (meta) meta.textContent = "Gagal menghubungi server";
      if (body) body.textContent = String(e || "error");
    }
    saveAskUiState();
  } finally {
    clearTimeout(kickProgress);
    if (!windowReloading) {
      hermesBusy = false;
      hermesAbort = null;
      syncAskActionBtns();
      if (qEl) qEl.disabled = false;
    }
  }
}

document.addEventListener("input", (ev) => {
  if (ev.target?.id === "clarifyOtherInput" && clarifyState) {
    const i = clarifyState.idx;
    clarifyState.otherText[i] = ev.target.value;
    const qObj = clarifyState.questions[i];
    if (!qObj?.multi_select && ev.target.value.trim()) {
      clarifyState.selected[i].clear();
      document.querySelectorAll("#clarifyChoices .clarify-opt.on").forEach((el) => el.classList.remove("on"));
    }
    ev.target.closest(".clarify-other-wrap")?.classList.toggle("on", !!ev.target.value.trim());
  }
});

document.addEventListener("input", (ev) => {
  if (ev.target?.id === "memSearch" && lastMemData) renderMemory(lastMemData);
  if (ev.target?.id === "hermesQ") {
    const q = ev.target;
    q.style.height = "auto";
    q.style.height = Math.min(140, Math.max(46, q.scrollHeight)) + "px";
    const cc = $("#hermesCharCount");
    if (cc) {
      const n = (q.value || "").length;
      cc.hidden = n < 100;
      cc.textContent = n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
      cc.classList.toggle("warn", n >= 12000);
    }
  }
});

document.addEventListener("keydown", (ev) => {
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
    ev.preventDefault();
    const memOpen = $("#memPanel")?.getAttribute("aria-hidden") === "false";
    const tgt = memOpen ? $("#memSearch") : $("#hermesQ");
    tgt?.focus();
    return;
  }
  if (ev.key === "Escape") {
    const cm = $("#connMenu"); if (cm && !cm.hidden) cm.hidden = true;
    const am = $("#attachPickMenu"); if (am && !am.hidden) am.hidden = true;
    const qr = $("#qrDrawer"); if (qr && !qr.hidden) qr.hidden = true;
    const td = $("#toolsDrawer"); if (td && !td.hidden) td.hidden = true;
    const ud = $("#updateNotesDrawer"); if (ud && !ud.hidden) ud.hidden = true;
  }
  if (ev.target?.classList?.contains("ptab") && (ev.key === "ArrowLeft" || ev.key === "ArrowRight")) {
    const tabs = [...document.querySelectorAll("#providerTabs .ptab")];
    const idx = tabs.indexOf(ev.target);
    if (idx >= 0 && tabs.length > 1) {
      ev.preventDefault();
      const nxt = tabs[(idx + (ev.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
      nxt.focus();
      nxt.click();
    }
  }
  if (ev.target?.id === "hermesQ" && ev.key === "Enter" && (ev.ctrlKey || !ev.shiftKey)) {
    ev.preventDefault();
    sendAskHermes();
  }
  if (ev.target?.id === "clarifyOtherInput" && ev.key === "Enter") {
    ev.preventDefault();
    submitClarify(false);
  }
  if (ev.target?.id === "memInput" && ev.key === "Enter") {
    ev.preventDefault();
    $("#memAddBtn")?.click();
  }
});

document.addEventListener("change", (ev) => {
  const t = ev.target;
  if (t.dataset.en !== undefined) {
    acctHoldUntil = Date.now() + 450;
    return setSettings({ enabled: { [t.dataset.en]: t.checked } }, `${labelOf(Number(t.dataset.en))} ${t.checked ? "aktif" : "nonaktif"}`);
  }
  if (t.dataset.effort !== undefined) {
    acctHoldUntil = Date.now() + 450;
    const lbl = { "": "Auto (ikut model)", low: "Rendah", medium: "Menengah", high: "Tinggi" }[t.value] || t.value;
    return setSettings({ account_efforts: { [t.dataset.effort]: t.value } }, `Effort ${labelOf(Number(t.dataset.effort))}: ${lbl}`);
  }
  if (t.id === "active") return setSettings({ paused: !t.checked }, t.checked ? "Bridge aktif" : "Bridge di-pause");
  if (t.id === "hiddenBrowser") return setSettings({ hidden_browser: t.checked }, t.checked ? "Browser mode tersembunyi" : "Browser mode terlihat");
  if (t.id === "lowRam") return setSettings({ low_ram: t.checked }, t.checked ? "Mode hemat RAM aktif" : "Mode hemat RAM nonaktif");
  if (t.id === "ramProfile") return setSettings({ ram_profile: t.value }, `Profil RAM: ${t.options[t.selectedIndex]?.text || t.value}`);
  if (t.id === "ramLimitMb") return setSettings({ ram_limit_mb: Number(t.value) }, Number(t.value) ? `Batas RAM otomatis: ${t.value} MB` : "Batas RAM otomatis dimatikan");
  if (t.id === "parkAfterS") return setSettings({ park_after_s: Number(t.value) }, Number(t.value) ? `Parkir worker: ${t.value} dtk` : "Parkir worker ikut profil");
  if (t.id === "localTools") return setSettings({ local_tools: t.checked }, t.checked ? "Tool lokal langsung aktif" : "Tool lokal langsung mati");
  if (t.id === "lanAccess") {
    setSettings({ lan_access: t.checked }, t.checked ? "Akses LAN aktif (pakai API Key)" : "Akses LAN dimatikan");
    setTimeout(refresh, 550);
    return;
  }
  if (t.id === "autoRecover") return setSettings({ auto_recover: t.checked }, t.checked ? "Pulihkan otomatis aktif" : "Pulihkan otomatis mati");
  if (t.id === "bootSound") {
    try { localStorage.setItem("gwb_boot_sound", t.checked ? "1" : "0"); } catch (_) {}
    if (t.checked) playBootSound(true, true);
    else stopBootSound();
    return setSettings({ boot_sound: t.checked }, t.checked ? "Suara animasi awal aktif" : "Suara animasi awal dimatikan");
  }
  if (t.id === "brainOn") return setSettings({ brain: t.checked }, t.checked ? "Otak perbaikan otomatis aktif" : "Otak perbaikan otomatis mati");
  if (t.id === "brainAi") return setSettings({ brain_ai: t.checked }, t.checked ? "Otak boleh tanya Gemini untuk error baru" : "Otak hanya pakai resep & ingatan");
  if (t.id === "autoUpdate") return setSettings({ auto_update: t.checked }, t.checked ? "Cek update otomatis aktif" : "Cek update otomatis mati");
  if (t.id === "autostart") return setSettings({ autostart: t.checked }, t.checked ? "Startup otomatis Windows aktif" : "Startup otomatis Windows dimatikan");
  if (t.id === "doneNotify") return setSettings({ done_notify: t.checked }, t.checked ? "Notifikasi selesai aktif" : "Notifikasi selesai mati");
  if (t.id === "doneSound") {
    if (t.checked) {
      if (!state) state = { settings: {} };
      if (!state.settings) state.settings = {};
      state.settings.done_sound = true;
      playDoneChime("ok");
    }
    return setSettings({ done_sound: t.checked }, t.checked ? "Suara efek selesai aktif" : "Suara efek selesai mati");
  }
  if (t.id === "obsidianSkills") return setSettings({ obsidian_skills: t.checked }, t.checked ? "Skill Obsidian aktif" : "Skill Obsidian nonaktif");
  if (t.id === "memoryBridge") return setSettings({ memory_bridge: t.checked }, t.checked ? "Memori jangka panjang aktif" : "Memori jangka panjang mati");
  if (t.id === "idleSleep") return setSettings({ idle_sleep_min: Number(t.value) }, Number(t.value) ? `Tidur otomatis setelah ${t.value} mnt` : "Tidur otomatis dimatikan");
  if (t.id === "pinTabs") return setSettings({ pin_tabs: t.checked });
  if (t.id === "cooldown") return setSettings({ cooldown_min: Number(t.value) }, "Jeda limit disimpan");
  if (t.id === "compactThreshold") return setSettings({ compact_threshold: Number(t.value) }, `Batas pemadatan: ${Math.round(Number(t.value) / 1000)}k`);
  if (t.id === "noThoughtTimeout") return setSettings({ no_thought_timeout_s: Number(t.value) }, `Failover macet: ${t.value} dtk`);
});

function initSmoothScroll() {
  const anims = new WeakMap();
  const pickScroller = (target, dy) => {
    const t = target && target.nodeType === 1 ? target : target?.parentElement || null;
    // sessions sheet open: only its list may scroll, never the page behind it
    const sheet = document.getElementById("chatSheet");
    if (sheet) {
      const list = sheet.querySelector(".cs-list");
      if (!list) return null;
      const max = list.scrollHeight - list.clientHeight;
      return max > 1 && ((dy > 0 && list.scrollTop < max - 1) || (dy < 0 && list.scrollTop > 1)) ? list : "block";
    }
    let el = t ? t.closest("#log, .acct-menu, .csel-menu, .effort-menu, .conn-menu, .tools-drawer, #hermesAnsText, #hermesQ, #hermesRecLive, .clarify-list, #brainList, #memList, #memPreview") : null;
    while (el) {
      const max = el.scrollHeight - el.clientHeight;
      if (max > 2 && ((dy > 0 && el.scrollTop < max - 1) || (dy < 0 && el.scrollTop > 1))) return el;
      el = null;
    }
    return document.scrollingElement || document.documentElement;
  };
  window.addEventListener("wheel", (ev) => {
    if (ev.ctrlKey || !ev.deltaY) return;
    const scroller = pickScroller(ev.target, ev.deltaY);
    if (scroller === "block") { ev.preventDefault(); return; }
    if (!scroller) return;
    const max = scroller.scrollHeight - scroller.clientHeight;
    if (max <= 1) return;
    ev.preventDefault();
    const step = ev.deltaMode === 1 ? ev.deltaY * 32 : ev.deltaMode === 2 ? ev.deltaY * scroller.clientHeight : ev.deltaY;
    let st = anims.get(scroller);
    if (!st) {
      st = { cur: scroller.scrollTop, dst: scroller.scrollTop, raf: 0 };
      anims.set(scroller, st);
    }
    if (!st.raf) st.cur = scroller.scrollTop;
    if (!st.raf) st.dst = scroller.scrollTop;
    st.dst = Math.max(0, Math.min(max, st.dst + step * 0.92));
    if (st.raf) return;
    const tick = () => {
      const diff = st.dst - st.cur;
      if (Math.abs(diff) < 0.6) {
        scroller.scrollTo({ top: st.dst, behavior: "instant" });
        st.cur = st.dst;
        st.raf = 0;
        return;
      }
      st.cur += diff * 0.24;
      scroller.scrollTo({ top: st.cur, behavior: "instant" });
      st.raf = requestAnimationFrame(tick);
    };
    st.raf = requestAnimationFrame(tick);
  }, { passive: false });
}

function dismissTestResult(i) {
  clearTimeout(testTimers[i]);
  delete testTimers[i];
  const tr = testResults[i];
  if (!tr || tr._leaving) return;
  tr._leaving = true;
  const box = document.querySelector(`.test-box[data-test-acct="${i}"]`);
  if (box) {
    box.style.maxHeight = `${box.scrollHeight}px`;
    void box.offsetHeight;
    box.classList.add("leaving");
    const t0 = performance.now();
    const followRing = () => {
      syncAcctLockRing(true);
      if (performance.now() - t0 < 380 && box.isConnected) requestAnimationFrame(followRing);
    };
    requestAnimationFrame(followRing);
  }
  setTimeout(() => {
    if (testResults[i] === tr) {
      delete testResults[i];
      render();
    }
  }, 380);
}

// Sisa waktu kotak hasil tes dihitung di JS supaya bar tetap mulus walau popup re-render tiap 1,5 dtk.
// Bar & timer SELALU jalan (kursor di atas kotak tidak menjeda) — preferensi user.
function testRemain(tr) {
  if (!tr) return 0;
  return Math.max(0, tr._remain - (tr._runSince ? Date.now() - tr._runSince : 0));
}

function scheduleTestDismiss(i) {
  clearTimeout(testTimers[i]);
  const tr = testResults[i];
  if (!tr || tr._leaving) return;
  testTimers[i] = setTimeout(() => {
    if (testResults[i] !== tr) return;
    dismissTestResult(i);
  }, Math.max(300, testRemain(tr)));
}

function showTestResult(i, r) {
  const tr = { ...r, _shownAt: Date.now(), _leaving: false, _remain: TEST_TTL_MS, _runSince: Date.now() };
  testResults[i] = tr;
  scheduleTestDismiss(i);
}

function initTooltips() {
  const tip = document.createElement("div");
  tip.className = "gwb-tip";
  tip.id = "gwbTip";
  document.body.appendChild(tip);

  let cur = null;
  let showTimer = 0;

  const hide = () => {
    clearTimeout(showTimer);
    cur = null;
    tip.classList.remove("show");
  };

  const place = (el) => {
    const txt = el?.dataset?.tip;
    if (!txt) return hide();
    tip.textContent = txt.length > 420 ? txt.slice(0, 420) + "…" : txt;
    tip.style.left = "10px";
    tip.style.top = "10px";
    const er = el.getBoundingClientRect();
    const tr = tip.getBoundingClientRect();
    const pad = 10;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let x = er.left + (er.width - tr.width) / 2;
    x = Math.max(pad, Math.min(vw - tr.width - pad, x));
    let y = er.top - tr.height - 6;
    if (y < 8) y = Math.min(vh - tr.height - 8, er.bottom + 6);
    y = Math.max(8, y);
    tip.style.left = `${Math.round(x)}px`;
    tip.style.top = `${Math.round(y)}px`;
    tip.classList.add("show");
  };

  document.addEventListener("pointerover", (ev) => {
    if (effortMenuAcct !== null || menuSlot !== null || addMenuOpen || connMenuOpen) return hide();
    const el = ev.target?.closest?.("[data-tip]");
    if (!el || !el.dataset.tip) return;
    if (el === cur) return;
    clearTimeout(showTimer);
    cur = el;
    const delay = el.matches(".win-btn, .win-close, .sync-btn, .test-x, .swap") ? 90 : 180;
    showTimer = setTimeout(() => { if (cur === el && el.isConnected) place(el); }, delay);
  });

  document.addEventListener("pointerout", (ev) => {
    if (!cur) return;
    const next = ev.relatedTarget?.closest?.("[data-tip]");
    if (next !== cur) hide();
  });

  document.addEventListener("pointerdown", hide);
  window.addEventListener("scroll", hide, { passive: true, capture: true });
  window.addEventListener("blur", hide);
}

function syncPresetThumb(seg) {
  if (!seg) return;
  const thumb = seg.querySelector(".preset-thumb");
  const active = seg.querySelector("button.on");
  if (!thumb || !active) return;
  if (!active.offsetWidth) {
    setTimeout(() => syncPresetThumb(seg), 120);
    return;
  }
  thumb.style.width = `${active.offsetWidth}px`;
  thumb.style.transform = `translateX(${active.offsetLeft - 3}px)`;
}

$("#presetSeg")?.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-preset]");
  if (!btn) return;
  const val = btn.dataset.preset;
  const seg = $("#presetSeg");
  seg.querySelectorAll("button[data-preset]").forEach((b) => b.classList.toggle("on", b === btn));
  syncPresetThumb(seg);
  const lbl = { coding: "Preset: Coding Otonom", balanced: "Preset: Seimbang", research: "Preset: Riset Mendalam" }[val] || "Preset disimpan";
  setSettings({ preset_mode: val }, lbl);
});

$("#cfgPresetBar")?.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-cfg]");
  if (!btn || btn.disabled) return;
  const kind = btn.dataset.cfg;
  btn.disabled = true;
  try {
    const r = await api("/ext/action", { action: "setup_client", client: kind });
    if (r?.ok) {
      btn.classList.add("copied");
      setTimeout(() => btn.classList.remove("copied"), 1500);
      toast(r.message || `${btn.textContent.trim()} berhasil disetup`);
      if (kind === "hermes") refresh();
    } else {
      toast(r?.error || `Gagal setup ${btn.textContent.trim()}`);
    }
  } catch (_) {
    toast(`Gagal setup ${btn.textContent.trim()}: server tidak merespons`);
  } finally {
    btn.disabled = false;
  }
});

paintStatic();
initSelects();
initTooltips();
initSmoothScroll();
initAccountDrag();
window.addEventListener("resize", () => {
  syncPtabThumb(true);
  syncModeThumb(true); syncAcctLockRing(true); syncPresetThumb($("#presetSeg"));
  if (document.body.classList.contains("provider-gpt")) { syncModeThumb(true, "#gptModeSeg"); syncPresetThumb($("#gptPresetSeg")); }
});
let isSoftReload = false;
const isTrayPreload = location.search.includes("tray=1");
if (isTrayPreload) {
  try { history.replaceState(null, "", location.pathname); } catch (_) {}
}
try {
  isSoftReload = sessionStorage.getItem("gwb_soft_reload") === "1";
  if (isSoftReload) sessionStorage.removeItem("gwb_soft_reload");
} catch (_) {}
if (isTrayPreload) {
  splashDone = true;
  $("#bootSplash")?.classList.add("out");
} else {
  // reload (tombol ↻) memutar animasi pembuka penuh, bukan versi cepat
  window.__gwbPlayOpen(true, false, isSoftReload);
}
render();
// Hard safety net: never allow the dark boot splash to hang over the UI
setTimeout(() => {
  if (!splashDone) {
    splashSeq++;
    $("#bootSplash")?.classList.remove("ready", "ok");
    splashDone = true;
    $("#bootSplash")?.classList.add("out");
    revealCards();
    syncCrashAutoTimer();
    requestAnimationFrame(() => { syncModeThumb(true); syncAcctLockRing(true); });
  }
}, 5200);
refresh().then(() => {
  if (!state?.accounts?.some((a) => a.email) && !state?.needs_captcha) {
    sendExt({ type: "GWB_REGISTER" });
  } else if (isSoftReload && state?.extension_online && !state?.browser_sleeping && !state?.needs_captcha) {
    // reload = baca ulang kuota/token semua akun, tanpa perlu matikan-nyalakan akun
    bootQuotaKick = true;
    lastExpiredQuotaKick = Date.now();
    sendExt({ type: "GWB_REGISTER", fresh: true });
  }
});
setInterval(refresh, 850);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    document.body.classList.remove("app-closing", "app-reloading");
    document.body.style.opacity = "1";
    refresh();
  }
});
window.addEventListener("pageshow", () => {
  document.body.classList.remove("app-closing", "app-reloading");
  document.body.style.opacity = "1";
});
window.addEventListener("focus", () => { refresh(); });


// ---------- Gemini chat sessions (list + delete) — its own sheet, independent of render()
const chatSheet = { acct: null, provider: "gemini", chats: [], sel: new Set(), unlocked: new Set(), q: "", filter: "all", sort: "recent", busy: false, confirm: null, err: "", del: null };

function fmtAgo(ts) {
  if (!ts) return "";
  const d = Date.now() / 1000 - ts;
  if (d < 60) return "baru saja";
  if (d < 3600) return `${Math.floor(d / 60)} mnt lalu`;
  if (d < 86400) return `${Math.floor(d / 3600)} jam lalu`;
  if (d < 86400 * 30) return `${Math.floor(d / 86400)} hari lalu`;
  return new Date(ts * 1000).toLocaleDateString("id-ID", { day: "numeric", month: "short", year: "2-digit" });
}

async function openChats(i, prov = "gemini") {
  Object.assign(chatSheet, { provider: prov, acct: i, chats: [], sel: new Set(), unlocked: new Set(), q: "", filter: "all", sort: "recent", busy: true, confirm: null, err: "" });
  drawChats();
  try {
    const action = prov === "chatgpt" ? "gpt_list_chats" : (prov === "claude" ? "claude_list_chats" : "list_chats");
    const r = await api("/ext/action", { action, account: i, limit: 200 });
    chatSheet.chats = r.chats || [];
    chatSheet.err = r.ok === false ? (r.error || "gagal membaca daftar chat") : "";
  } catch (_) { chatSheet.err = "server bridge mati"; }
  chatSheet.busy = false;
  if (chatSheet.acct === i) drawChats();
}

function closeChats() {
  const el = document.getElementById("chatSheet");
  if (!el) return;
  el.classList.remove("show");
  document.body.classList.remove("cs-lock");
  setTimeout(() => el.remove(), 220);
  chatSheet.acct = null;
}

function visibleChats() {
  const q = chatSheet.q.trim().toLowerCase();
  const f = chatSheet.filter || "all";
  let arr = chatSheet.chats.filter((c) => {
    if (q && !(c.title || "").toLowerCase().includes(q)) return false;
    if (f === "bridge" && !c.bridge) return false;
    if (f === "in_use" && !c.in_use) return false;
    return true;
  });
  if (chatSheet.sort === "az") {
    arr = [...arr].sort((a, b) => String(a.title || "").localeCompare(String(b.title || ""), "id"));
  }
  return arr;
}

function drawChats() {
  let el = document.getElementById("chatSheet");
  if (!el) {
    el = document.createElement("div");
    el.id = "chatSheet";
    el.innerHTML = `<div class="cs-backdrop" data-cs="close"></div><div class="cs-panel"></div>`;
    document.body.appendChild(el);
    el.addEventListener("click", onChatsClick);
    el.addEventListener("input", (ev) => {
      if (ev.target.id === "csSearch") { chatSheet.q = ev.target.value; drawChats(); }
      if (ev.target.dataset.cid) {
        ev.target.checked ? chatSheet.sel.add(ev.target.dataset.cid) : chatSheet.sel.delete(ev.target.dataset.cid);
        chatSheet.confirm = null; drawChats();
      }
    });
    document.body.classList.add("cs-lock");
    requestAnimationFrame(() => el.classList.add("show"));
    setTimeout(() => el.classList.add("show"), 40);  // rAF is paused in hidden/minimised windows
  }
  const prov = chatSheet.provider || "gemini";
  const isGem = prov === "gemini";
  const provLabel = prov === "chatgpt" ? "ChatGPT" : (prov === "claude" ? "Claude" : "Gemini");
  const i = chatSheet.acct;
  const provAccts = prov === "chatgpt" ? (state?.gpt?.accounts || []) : (prov === "claude" ? (state?.claude?.accounts || []) : []);
  const provAcct = provAccts.find((a) => Number(a.index) === Number(i));
  const name = isGem
    ? (typeof labelOf === "function" ? labelOf(i) : `akun ${i}`)
    : (provAcct?.email || provAcct?.name || `${provLabel} #${Number(i) + 1}`);
  const isLocked = (c) => !!c?.in_use && !chatSheet.unlocked?.has(c.cid);
  const isDeletable = (c) => !isLocked(c);
  chatSheet.chats.forEach((c) => { if (!isDeletable(c)) chatSheet.sel.delete(c.cid); });
  const list = visibleChats();
  const delList = list.filter(isDeletable);
  const inUseList = chatSheet.chats.filter((c) => c.in_use);
  const nInUse = inUseList.length;
  const nUnlocked = inUseList.filter((c) => chatSheet.unlocked.has(c.cid)).length;
  const allInUseUnlocked = nInUse > 0 && nUnlocked === nInUse;
  const nBridge = chatSheet.chats.filter((c) => c.bridge && isDeletable(c)).length;
  const nSel = chatSheet.sel.size;
  const allVis = delList.length && delList.every((c) => chatSheet.sel.has(c.cid));
  const loading = chatSheet.busy && !chatSheet.chats.length;
  const focusSearch = document.activeElement?.id === "csSearch";
  const caret = focusSearch ? document.activeElement.selectionStart : null;
  const scrollTop = el.querySelector(".cs-list")?.scrollTop || 0;
  const confirmBtn = (key, label, n, cls = "") => chatSheet.confirm === key
    ? `<button class="cs-danger sure ${cls}" data-cs="do-${key}" ${chatSheet.busy ? "disabled" : ""}>${icon("alert")}Yakin hapus ${n}?</button>`
    : `<button class="cs-danger ${cls}" data-cs="ask-${key}" ${!n || chatSheet.busy ? "disabled" : ""}>${icon("trash")}${label}${n ? ` (${n})` : ""}</button>`;
  const chatUrlOf = (c) => c.url || (prov === "chatgpt" ? `https://chatgpt.com/c/${c.cid}` : prov === "claude" ? `https://claude.ai/chat/${c.cid}` : `https://gemini.google.com/u/${i}/app/${String(c.cid || "").replace(/^c_/, "")}`);
  el.querySelector(".cs-panel").innerHTML = `
    <div class="cs-head">
      <div class="cs-title"><span class="cs-badge">${icon("chat")}</span><div><b>Sesi ${provLabel}</b><small>${esc(name)} · ${loading ? "memuat…" : `${chatSheet.chats.length} chat${nBridge ? ` · ${nBridge} bridge` : ""}${nInUse ? ` · ${nInUse} dipakai` : ""}`}</small></div></div>
      <div class="cs-head-acts">
        <button class="cs-pill-btn" data-cs="new-chat" data-tip="Buka chat baru ${provLabel}" ${chatSheet.busy ? "disabled" : ""}>+ Baru</button>
        <button class="cs-x" data-cs="close" data-tip="Tutup">${icon("x")}</button>
      </div>
    </div>
    <div class="cs-tools">
      <input id="csSearch" placeholder="Cari judul chat…" value="${esc(chatSheet.q)}" ${loading ? "disabled" : ""}/>
      <button class="cs-pill-btn" data-cs="sort" data-tip="Urutkan: ${chatSheet.sort === "az" ? "A-Z" : "Terbaru"}" ${loading ? "disabled" : ""}>${chatSheet.sort === "az" ? "A–Z" : "Terbaru"}</button>
      <button class="cs-ghost" data-cs="refresh" data-tip="Muat ulang" ${chatSheet.busy ? "disabled" : ""}>${icon("refresh", chatSheet.busy ? "spin" : "")}</button>
    </div>
    <div class="cs-filters">
      <button type="button" class="cs-fchip ${chatSheet.filter === "all" ? "on" : ""}" data-cs="filter" data-f="all">Semua (${chatSheet.chats.length})</button>
      <button type="button" class="cs-fchip ${chatSheet.filter === "bridge" ? "on" : ""}" data-cs="filter" data-f="bridge">Bridge (${nBridge})</button>
      <button type="button" class="cs-fchip ${chatSheet.filter === "in_use" ? "on" : ""}" data-cs="filter" data-f="in_use">Dipakai (${nInUse})</button>
    </div>
    <div class="cs-sel">
      <label><input type="checkbox" data-cs="all" ${allVis ? "checked" : ""} ${!delList.length ? "disabled" : ""}/> Pilih ${chatSheet.q ? "hasil cari" : "semua"}</label>
      <div class="cs-sel-acts">
        ${nInUse ? `<button class="cs-link" data-cs="unlock-toggle">${allInUseUnlocked ? `Kunci lagi (${nInUse})` : `Buka kunci (${nInUse - nUnlocked})`}</button>` : ""}
        <button class="cs-link" data-cs="pick-bridge" ${!nBridge ? "disabled" : ""}>Buatan bridge (${nBridge})</button>
      </div>
    </div>
    <div class="cs-list">
      ${chatSheet.err ? `<div class="cs-empty err">${icon("alert")} ${esc(chatSheet.err)} <button type="button" class="cs-link" data-cs="refresh">Coba lagi</button></div>` : ""}
      ${loading ? `<div class="cs-empty">${icon("loader", "spin")} Membaca riwayat chat…</div>` : ""}
      ${!chatSheet.busy && !chatSheet.err && !list.length ? `<div class="cs-empty">${chatSheet.q || chatSheet.filter !== "all" ? "Tidak ada yang cocok" : "Belum ada chat"}</div>` : ""}
      ${list.map((c) => isLocked(c) ? `
        <div class="cs-item locked" data-cs="unlock" data-ucid="${esc(c.cid)}" data-tip="Sesi sedang dipakai — klik untuk buka kunci agar bisa dipilih">
          <span class="cs-lock">${icon("lock")}</span>
          <span class="cs-t"><b>${esc(c.title)}</b><small>${c.pinned ? `${icon("pin")} disematkan · ` : ""}${c.ts ? fmtAgo(c.ts) : provLabel}${c.bridge ? ` <em>bridge</em>` : ""}<em class="live">sedang dipakai</em></small></span>
          <button type="button" class="cs-open-btn" data-cs="open-url" data-url="${esc(chatUrlOf(c))}" data-tip="Buka di tab ${provLabel}">${icon("link")}</button>
          <span class="cs-unlock-pill">${icon("unlock")}Buka</span>
        </div>` : `
        <label class="cs-item ${chatSheet.sel.has(c.cid) ? "on" : ""} ${c.in_use ? "unlocked-live" : ""} ${chatSheet.del?.pending.has(c.cid) ? "deleting" : ""}">
          ${chatSheet.del?.pending.has(c.cid) ? `<span class="cs-spin">${icon("loader", "spin")}</span>` : `<input type="checkbox" data-cid="${esc(c.cid)}" ${chatSheet.sel.has(c.cid) ? "checked" : ""} ${chatSheet.busy ? "disabled" : ""}/>`}
          <span class="cs-t"><b>${esc(c.title)}</b><small>${c.pinned ? `${icon("pin")} disematkan · ` : ""}${c.ts ? fmtAgo(c.ts) : provLabel}${c.bridge ? ` <em>bridge</em>` : ""}${c.in_use ? `<em class="live">sedang dipakai</em>` : ""}</small></span>
          <button type="button" class="cs-open-btn" data-cs="open-url" data-url="${esc(chatUrlOf(c))}" data-tip="Buka di tab ${provLabel}">${icon("link")}</button>
          ${c.in_use ? `<button type="button" class="cs-relock" data-cs="relock" data-ucid="${esc(c.cid)}" data-tip="Kunci kembali sesi ini" aria-label="Kunci kembali">${icon("unlock")}</button>` : ""}
        </label>`).join("")}
    </div>
    <div class="cs-foot">
      ${chatSheet.del ? (() => {
        const d = chatSheet.del, pct = d.total ? Math.round((d.done + d.fail) / d.total * 100) : 0;
        return `<div class="cs-prog">
          <div class="cs-prog-top">${icon("loader", "spin")}<span>Menghapus <b>${d.done + d.fail}</b> / ${d.total} chat${d.fail ? ` · <em>${d.fail} gagal</em>` : ""}</span><span class="cs-pct">${pct}%</span></div>
          <div class="cs-bar"><i style="width:${pct}%"></i></div>
        </div>`;
      })() : `${confirmBtn("sel", "Hapus", nSel)}
      ${confirmBtn("bridge", "Buatan bridge", nBridge, "soft")}`}
    </div>`;
  el.querySelector(".cs-list").scrollTop = scrollTop;
  if (focusSearch) {
    const inp = el.querySelector("#csSearch");
    inp.focus();
    try { inp.setSelectionRange(caret, caret); } catch (_) {}
  }
}

async function onChatsClick(ev) {
  ev.stopPropagation();
  const t = ev.target.closest("[data-cs]");
  if (!t) return;
  const a = t.dataset.cs;
  if (a === "close") return closeChats();
  if (a === "refresh") return openChats(chatSheet.acct, chatSheet.provider || "gemini");
  if (a === "open-url") {
    ev.preventDefault();
    const url = t.dataset.url;
    const prov = chatSheet.provider || "gemini";
    const act = prov === "chatgpt" ? "gpt_open" : (prov === "claude" ? "claude_open" : "open");
    const acct = chatSheet.acct;
    closeChats();
    if (url) await api("/ext/action", { action: act, account: acct, url, focus: true });
    return;
  }
  if (a === "new-chat") {
    const prov = chatSheet.provider || "gemini";
    const act = prov === "chatgpt" ? "gpt_open" : (prov === "claude" ? "claude_open" : "open");
    const url = prov === "chatgpt" ? "https://chatgpt.com/" : (prov === "claude" ? "https://claude.ai/new" : `https://gemini.google.com/u/${chatSheet.acct}/app`);
    const acct = chatSheet.acct;
    closeChats();
    await api("/ext/action", { action: act, account: acct, url, focus: true });
    return;
  }
  if (a === "filter") {
    chatSheet.filter = t.dataset.f || "all";
    drawChats();
    return;
  }
  if (a === "sort") {
    chatSheet.sort = chatSheet.sort === "az" ? "recent" : "az";
    drawChats();
    return;
  }
  const isLocked = (c) => !!c?.in_use && !chatSheet.unlocked?.has(c.cid);
  if (a === "unlock") {
    const ucid = t.dataset.ucid;
    if (ucid) { chatSheet.unlocked.add(ucid); chatSheet.confirm = null; drawChats(); }
    return;
  }
  if (a === "relock") {
    ev.preventDefault();
    const ucid = t.dataset.ucid;
    if (ucid) { chatSheet.unlocked.delete(ucid); chatSheet.sel.delete(ucid); chatSheet.confirm = null; drawChats(); }
    return;
  }
  if (a === "unlock-toggle") {
    const inUse = chatSheet.chats.filter((c) => c.in_use);
    const allOpen = inUse.length && inUse.every((c) => chatSheet.unlocked.has(c.cid));
    if (allOpen) {
      inUse.forEach((c) => { chatSheet.unlocked.delete(c.cid); chatSheet.sel.delete(c.cid); });
    } else {
      inUse.forEach((c) => chatSheet.unlocked.add(c.cid));
    }
    chatSheet.confirm = null;
    return drawChats();
  }
  if (a === "all") {
    const list = visibleChats().filter((c) => !isLocked(c));
    const on = list.length && list.every((c) => chatSheet.sel.has(c.cid));
    list.forEach((c) => (on ? chatSheet.sel.delete(c.cid) : chatSheet.sel.add(c.cid)));
    chatSheet.confirm = null;
    return drawChats();
  }
  if (a === "pick-bridge") {
    chatSheet.sel = new Set(chatSheet.chats.filter((c) => c.bridge && !isLocked(c)).map((c) => c.cid));
    chatSheet.confirm = null;
    return drawChats();
  }
  if (a.startsWith("ask-")) {
    const key = a.slice(4);
    chatSheet.confirm = key;
    drawChats();
    setTimeout(() => { if (chatSheet.confirm === key) { chatSheet.confirm = null; drawChats(); } }, 5000);
    return;
  }
  if (a.startsWith("do-")) {
    const cids = a === "do-bridge"
      ? chatSheet.chats.filter((c) => c.bridge && !isLocked(c)).map((c) => c.cid)
      : [...chatSheet.sel].filter((cid) => !isLocked(chatSheet.chats.find((c) => c.cid === cid)));
    if (!cids.length) { toast("Buka kunci atau pilih sesi dulu untuk dihapus"); return; }
    const acct = chatSheet.acct;
    const forceCids = cids.filter((cid) => chatSheet.unlocked.has(cid));
    chatSheet.busy = true;
    chatSheet.confirm = null;
    chatSheet.del = { total: cids.length, done: 0, fail: 0, protected: 0, pending: new Set(cids) };
    drawChats();
    const CH = 8;
    let serverDown = false;
    for (let k = 0; k < cids.length && chatSheet.acct === acct; k += CH) {
      const part = cids.slice(k, k + CH);
      const partForce = part.filter((cid) => forceCids.includes(cid));
      const prov = chatSheet.provider || "gemini";
      const delAct = prov === "chatgpt" ? "gpt_delete_chats" : (prov === "claude" ? "claude_delete_chats" : "delete_chats");
      try {
        const r = await api("/ext/action", { action: delAct, account: acct, cids: part, ...(partForce.length ? { force_cids: partForce } : {}) });
        const gone = new Set(r.deleted || []);
        const prot = new Set(r.protected || []);
        chatSheet.chats = chatSheet.chats.filter((c) => !gone.has(c.cid)).map((c) => prot.has(c.cid) ? { ...c, in_use: true } : c);
        gone.forEach((c) => { chatSheet.sel.delete(c); chatSheet.unlocked.delete(c); });
        prot.forEach((c) => { chatSheet.sel.delete(c); chatSheet.unlocked.delete(c); });
        chatSheet.del.done += gone.size;
        chatSheet.del.protected += prot.size;
        chatSheet.del.fail += Math.max(0, part.length - gone.size - prot.size);
      } catch (_) {
        chatSheet.del.fail += part.length;
        serverDown = true;
      }
      part.forEach((c) => chatSheet.del.pending.delete(c));
      if (chatSheet.acct === acct) drawChats();
      if (serverDown) break;
    }
    const pLblDel = prov === "chatgpt" ? "ChatGPT" : (prov === "claude" ? "Claude" : "Gemini");
    const d = chatSheet.del;
    toast(serverDown ? "Gagal: server bridge mati"
      : d.fail ? `${d.done} terhapus, ${d.fail} gagal`
      : d.protected ? `${d.done} terhapus, ${d.protected} sedang dipakai dilindungi`
      : `${d.done} chat terhapus dari ${pLblDel}`);
    chatSheet.del = null;
    chatSheet.busy = false;
    if (chatSheet.acct === acct) drawChats();
  }
}

document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && chatSheet.acct !== null) closeChats(); });

(() => {
  const stBtn = $("#scrollTopBtn");
  if (stBtn) {
    const onScroll = () => { stBtn.hidden = window.scrollY < 260; };
    window.addEventListener("scroll", onScroll, { passive: true });
    stBtn.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
    onScroll();
  }
  const askCard = $("#askHermesCard");
  if (askCard) {
    askCard.addEventListener("dragover", (e) => { e.preventDefault(); askCard.classList.add("drag-over"); });
    askCard.addEventListener("dragleave", (e) => {
      if (!askCard.contains(e.relatedTarget)) askCard.classList.remove("drag-over");
    });
    askCard.addEventListener("drop", () => askCard.classList.remove("drag-over"));
  }

  // 2. Collapsible settings groups
  let collapsedSet = {};
  try { collapsedSet = JSON.parse(localStorage.getItem("gwb_set_collapsed") || "{}") || {}; } catch (_) {}
  document.querySelectorAll(".settings-card .set-group").forEach((grp, idx) => {
    const panel = grp.nextElementSibling;
    if (!panel || !panel.classList.contains("set-panel")) return;
    grp.classList.add("is-collapsible");
    const chev = document.createElement("span");
    chev.className = "set-chev";
    chev.textContent = "▾";
    grp.appendChild(chev);
    const key = String(idx);
    const setOpen = (closed) => {
      grp.classList.toggle("is-collapsed", closed);
      panel.classList.toggle("is-collapsed", closed);
    };
    if (collapsedSet[key]) setOpen(true);
    grp.addEventListener("click", () => {
      const next = !grp.classList.contains("is-collapsed");
      setOpen(next);
      collapsedSet[key] = next;
      try { localStorage.setItem("gwb_set_collapsed", JSON.stringify(collapsedSet)); } catch (_) {}
    });
  });

  // 3. Activity log filter + search
  let logFilter = "all";
  const applyLogFilter = () => {
    const q = ($("#logSearch")?.value || "").trim().toLowerCase();
    const list = $("#log");
    if (!list) return;
    list.querySelectorAll("li").forEach((li) => {
      if (li.classList.contains("empty")) return;
      const txt = (li.innerText || li.textContent || "").toLowerCase();
      let okKind = true;
      const prov = li.dataset.prov || "";
      if (logFilter === "err") okKind = li.classList.contains("fail") || /err|gagal|timeout|limit|fail|blokir/i.test(txt);
      else if (logFilter === "tool") okKind = prov === "mcp" || /tool|hermes-mcp|gwb_/i.test(txt);
      else if (logFilter === "chat") okKind = /\bok\b|baru|lanjut|chat/i.test(txt) && prov !== "mcp";
      const okSearch = !q || txt.includes(q);
      li.style.display = (okKind && okSearch) ? "" : "none";
    });
  };
  document.querySelectorAll("#logFilterBar .log-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      logFilter = btn.dataset.lflt || "all";
      document.querySelectorAll("#logFilterBar .log-pill").forEach((b) => b.classList.toggle("on", b === btn));
      applyLogFilter();
    });
  });
  $("#logSearch")?.addEventListener("input", applyLogFilter);
  const logEl = $("#log");
  if (logEl && typeof MutationObserver === "function") {
    new MutationObserver(() => applyLogFilter()).observe(logEl, { childList: true });
  }

  // 4. Copy Diagnostics button
  $("#trimRamBtn")?.addEventListener("click", async () => {
  const btn = $("#trimRamBtn");
  if (btn) btn.disabled = true;
  try {
    const r = await api("/ram/trim", { method: "POST", body: "{}" });
    toast(`RAM dibebaskan: ${r.freed_mb ?? 0} MB (${Math.round(r.before_mb || 0)} → ${Math.round(r.after_mb || 0)} MB)`);
    await refresh();
  } catch (e) {
    toast("Gagal membebaskan RAM: " + e.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("#pruneCacheBtn")?.addEventListener("click", async () => {
  const btn = $("#pruneCacheBtn");
  if (btn) btn.disabled = true;
  try {
    const r = await api("/ram/trim", { method: "POST", body: JSON.stringify({ deep: true }) });
    toast(`Cache dibersihkan: -${r.cache_freed_mb ?? 0} MB · RAM -${r.freed_mb ?? 0} MB`);
    await refresh();
  } catch (e) {
    toast("Gagal membersihkan cache: " + e.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("#copyDiagBtn")?.addEventListener("click", async () => {
    try {
      const diag = await api("/diagnostics");
      const txt = JSON.stringify(diag, null, 2);
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(txt);
      toast("Diagnostik JSON disalin ke clipboard");
    } catch (e) {
      toast(`Gagal ambil diagnostik: ${e?.message || e}`);
    }
  });
})();


// ---------- long account names scroll sideways (ping-pong), phase kept across re-renders
const MQ_SPEED = 28;   // px per second
function applyMarquee() {
  document.querySelectorAll(".name-row .email").forEach((box) => {
    const mq = box.querySelector(".mq");
    if (!mq) return;
    const over = Math.ceil(mq.scrollWidth - box.clientWidth);
    if (over > 3) {
      const move = over / MQ_SPEED;                 // seconds moving one way
      const total = (move + 1.6) * 2;               // + pause at each end
      box.classList.add("marquee");
      mq.style.setProperty("--mq-dist", `-${over + 2}px`);
      mq.style.animationDuration = `${total.toFixed(2)}s`;
      mq.style.animationDelay = `-${((Date.now() / 1000) % total).toFixed(2)}s`;
    } else {
      box.classList.remove("marquee");
      mq.style.removeProperty("--mq-dist");
    }
  });
}
new MutationObserver(() => requestAnimationFrame(applyMarquee)).observe(document.getElementById("accounts") || document.body, { childList: true, subtree: true });
window.addEventListener("resize", applyMarquee);

// ---------- click-and-hold vertical swipe reorder on account cards
function initAccountDrag(opt = {}) {
  const wrap = $(opt.wrap || "#accounts");
  if (!wrap) return;
  const CARD_SEL = opt.card || "section.card.acct-card[data-acct]";
  const idOf = opt.idOf || ((c) => Number(c.dataset.acct));
  const menuOpen = opt.menuOpen || (() => menuSlot !== null);
  const countOf = opt.count || (() => state?.accounts?.length || 0);
  const isGemini = !opt.onDone;
  const HOLD_MS = 220;
  const ARM_MS = 65;
  const CANCEL_DIST = 8;
  let ses = null;
  let suppressClickUntil = 0;

  wrap.addEventListener("click", (ev) => {
    if (Date.now() < suppressClickUntil) {
      ev.preventDefault();
      ev.stopPropagation();
    }
  }, true);
  wrap.addEventListener("dragstart", (ev) => ev.preventDefault());

  const clearTimers = (s) => {
    clearTimeout(s.armTimer);
    clearTimeout(s.holdTimer);
  };

  const buildPerm = (cards, startIdx, targetIdx) => {
    const perm = cards.filter((_, idx) => idx !== startIdx);
    perm.splice(targetIdx, 0, cards[startIdx]);
    return perm;
  };

  const measurePerm = (cards, rects, idxMap, gap, startIdx, k) => {
    const perm = buildPerm(cards, startIdx, k);
    const tops = new Map();
    let y = rects[0].top;
    let dragMid = 0;
    for (const c of perm) {
      const h = rects[idxMap.get(c)].height;
      tops.set(c, y);
      if (c === cards[startIdx]) dragMid = y + h / 2;
      y += h + gap;
    }
    return { perm, tops, dragMid };
  };

  const applyShifts = (s, nextTarget) => {
    s.targetIdx = nextTarget;
    const { tops } = s.layouts[nextTarget];
    for (let i = 0; i < s.cards.length; i++) {
      const c = s.cards[i];
      if (i === s.startIdx) continue;
      const shift = tops.get(c) - s.rects[i].top;
      c.style.transform = Math.abs(shift) > 0.5 ? `translateY(${shift.toFixed(1)}px)` : "";
    }
  };

  const updateDrag = (clientY) => {
    if (!ses || !ses.dragging) return;
    const rawDy = clientY - ses.startY;
    const dy = Math.max(ses.minDy, Math.min(ses.maxDy, rawDy));
    ses.dragCard.style.transform = `translateY(${dy.toFixed(1)}px) scale(1.015)`;
    const curMid = ses.startMid + dy;
    let bestIdx = ses.targetIdx;
    let bestScore = Math.abs(curMid - ses.layouts[bestIdx].dragMid);
    for (let k = 0; k < ses.layouts.length; k++) {
      const dist = Math.abs(curMid - ses.layouts[k].dragMid) + (k === ses.targetIdx ? 0 : 6);
      if (dist < bestScore) {
        bestScore = dist;
        bestIdx = k;
      }
    }
    if (bestIdx !== ses.targetIdx) applyShifts(ses, bestIdx);
  };

  const activateDrag = () => {
    if (!ses || ses.dragging) return;
    const cards = [...wrap.querySelectorAll(CARD_SEL)].filter((c) => c.parentElement === wrap);
    const startIdx = cards.indexOf(ses.dragCard);
    if (cards.length < 2 || startIdx < 0 || menuOpen()) {
      ses.dragCard.classList.remove("is-holding");
      ses = null;
      return;
    }
    const rects = cards.map((c) => c.getBoundingClientRect());
    const idxMap = new Map(cards.map((c, idx) => [c, idx]));
    const gap = cards.length >= 2 ? Math.max(0, rects[1].top - rects[0].bottom) : 10;
    const layouts = cards.map((_, k) => measurePerm(cards, rects, idxMap, gap, startIdx, k));

    ses.dragging = true;
    ses.cards = cards;
    ses.rects = rects;
    ses.startIdx = startIdx;
    ses.targetIdx = startIdx;
    ses.layouts = layouts;
    ses.startMid = rects[startIdx].top + rects[startIdx].height / 2;
    ses.minDy = rects[0].top - rects[startIdx].top - 14;
    ses.maxDy = rects[cards.length - 1].bottom - rects[startIdx].bottom + 14;

    ses.dragCard.classList.remove("is-holding");
    ses.dragCard.classList.add("is-dragging");
    for (let i = 0; i < cards.length; i++) {
      if (i !== startIdx) cards[i].classList.add("is-shifting");
    }
    document.body.classList.add("acct-reordering");
    document.getElementById("gwbTip")?.classList.remove("show");
    try { window.getSelection?.()?.removeAllRanges?.(); } catch (_) {}
    if (isGemini) acctHoldUntil = Date.now() + 30000;
    else opt.hold?.(30000);
    try { ses.dragCard.setPointerCapture(ses.pointerId); } catch (_) {}
    updateDrag(ses.curY);
  };

  const finishDrag = async (cancelled) => {
    const s = ses;
    if (!s) return;
    ses = null;
    clearTimers(s);
    s.dragCard.classList.remove("is-holding");
    if (!s.dragging) return;

    suppressClickUntil = Date.now() + 220;
    try { s.dragCard.releasePointerCapture(s.pointerId); } catch (_) {}
    document.body.classList.remove("acct-reordering");

    const moved = !cancelled && s.targetIdx !== s.startIdx;
    if (moved) {
      const perm = s.layouts[s.targetIdx].perm;
      const newSlots = perm.map(idOf);
      const visualTop = s.dragCard.getBoundingClientRect().top;

      for (const c of s.cards) {
        c.style.transition = "none";
        if (c !== s.dragCard) {
          c.classList.remove("is-shifting");
          c.style.transform = "";
        }
      }
      s.dragCard.classList.remove("is-dragging");

      for (let pos = 0; pos < perm.length; pos++) {
        const c = perm[pos];
        wrap.appendChild(c);
        const swapBtn = c.querySelector('.swap[data-act="menu"]');
        if (swapBtn) swapBtn.dataset.slot = String(pos);
      }
      wrap.dataset.acctsKey = newSlots.join(",");

      const newTop = s.dragCard.getBoundingClientRect().top;
      const delta = visualTop - newTop;
      s.dragCard.style.transform = `translateY(${delta.toFixed(1)}px) scale(1.012)`;
      void s.dragCard.offsetWidth;
      for (const c of s.cards) c.style.transition = "";
      s.dragCard.classList.add("is-dropping");
      requestAnimationFrame(() => { s.dragCard.style.transform = ""; });
      setTimeout(() => { s.dragCard.classList.remove("is-dropping"); }, 220);

      if (!isGemini) {
        opt.hold?.(400);
        await opt.onDone(newSlots);
        return;
      }
      if (state?.accounts?.length) {
        const byIdx = new Map(state.accounts.map((a) => [a.index, { ...a }]));
        const reordered = newSlots.map((idx, pos) => {
          const item = byIdx.get(idx);
          if (item) item.slot = pos;
          return item;
        }).filter(Boolean);
        if (reordered.length === newSlots.length) state.accounts = reordered;
      }

      acctHoldUntil = Date.now() + 260;
      syncAcctLockRing(false);
      await setSettings({ slots: newSlots }, "Urutan akun diperbarui");
      return;
    }

    s.dragCard.classList.remove("is-dragging");
    s.dragCard.classList.add("is-dropping");
    for (const c of s.cards) c.style.transform = "";
    if (isGemini) {
      acctHoldUntil = Date.now() + 220;
      syncAcctLockRing(false);
    } else opt.hold?.(220);
    setTimeout(() => {
      for (const c of s.cards) c.classList.remove("is-shifting", "is-dropping");
    }, 220);
  };

  wrap.addEventListener("pointerdown", (ev) => {
    if (ses) return;
    if (ev.pointerType === "mouse" && ev.button !== 0) return;
    if (menuOpen() || countOf() < 2) return;
    if (ev.target?.closest?.("button, input, label, a, select, textarea, .switch, .acct-menu, .qring, .effort-menu")) return;
    const card = ev.target?.closest?.(CARD_SEL);
    if (!card || card.parentElement !== wrap) return;

    const s = {
      dragCard: card,
      pointerId: ev.pointerId,
      startX: ev.clientX,
      startY: ev.clientY,
      curY: ev.clientY,
      dragging: false,
      armTimer: 0,
      holdTimer: 0,
    };
    s.armTimer = setTimeout(() => { if (ses === s && !s.dragging) card.classList.add("is-holding"); }, ARM_MS);
    s.holdTimer = setTimeout(() => { if (ses === s) activateDrag(); }, HOLD_MS);
    ses = s;
  });

  window.addEventListener("pointermove", (ev) => {
    if (!ses || ev.pointerId !== ses.pointerId) return;
    ses.curY = ev.clientY;
    if (!ses.dragging) {
      if (Math.hypot(ev.clientX - ses.startX, ev.clientY - ses.startY) > CANCEL_DIST) {
        clearTimers(ses);
        ses.dragCard.classList.remove("is-holding");
        ses = null;
      }
      return;
    }
    updateDrag(ev.clientY);
  }, { passive: true });

  window.addEventListener("pointerup", (ev) => {
    if (ses && ev.pointerId === ses.pointerId) finishDrag(false);
  });
  window.addEventListener("pointercancel", (ev) => {
    if (ses && ev.pointerId === ses.pointerId) finishDrag(true);
  });
  window.addEventListener("lostpointercapture", (ev) => {
    if (ses && ses.dragging && ev.pointerId === ses.pointerId) finishDrag(false);
  });
  window.addEventListener("blur", () => { if (ses) finishDrag(true); });
}

// ---------- Multi-provider switcher (Gemini | ChatGPT | Claude soon)
let activeProvider = "gemini";
try { activeProvider = localStorage.getItem("gwb_provider") || "gemini"; } catch (_) {}
if (!["gemini", "chatgpt", "claude"].includes(activeProvider)) activeProvider = "gemini";
let lastGptModelsKey = "";
let gptAutoProbed = false;
let claudeAutoProbed = false;
function ensureClaudeWebView() {
  const c = state?.claude;
  const accts = Array.isArray(c?.accounts) ? c.accounts : [];
  const anyReady = !!c?.logged_in || accts.some((a) => a.logged_in);
  if (activeProvider !== "claude" || claudeAutoProbed || !state || anyReady || c?.busy || c?.last_seen) return;
  claudeAutoProbed = true;
  api("/ext/action", { action: "claude_refresh", account: 0 })
    .then(() => { if (typeof refresh === "function") refresh(); })
    .catch(() => {});
}

function syncPtabThumb(instant = false) {
  const thumb = $("#ptabThumb");
  const active = $("#providerTabs .ptab.on");
  if (!thumb || !active) return;
  if (instant) thumb.style.transition = "none";
  thumb.style.width = `${active.offsetWidth}px`;
  thumb.style.transform = `translateX(${active.offsetLeft}px)`;
  if (instant) {
    void thumb.offsetWidth;
    thumb.style.transition = "";
  }
}

function applyProviderTab(prov) {
  const order = ["gemini", "chatgpt", "claude"];
  const next = ["chatgpt", "claude"].includes(prov) ? prov : "gemini";
  const prev = activeProvider;
  const changed = next !== prev;
  activeProvider = next;
  try { localStorage.setItem("gwb_provider", activeProvider); } catch (_) {}
  document.body.classList.toggle("provider-gpt", activeProvider === "chatgpt");
  document.body.classList.toggle("provider-claude", activeProvider === "claude");
  if (changed) {
    const dirCls = order.indexOf(next) >= order.indexOf(prev) ? "prov-next" : "prov-prev";
    document.body.classList.remove("prov-anim", "prov-next", "prov-prev");
    void document.body.offsetWidth;
    document.body.classList.add("prov-anim", dirCls);
    clearTimeout(window.__provAnimT);
    window.__provAnimT = setTimeout(() => document.body.classList.remove("prov-anim", "prov-next", "prov-prev"), 520);
  }
  const panel = $("#gptPanel");
  if (panel) panel.hidden = activeProvider !== "chatgpt";
  const claudePanel = $("#claudePanel");
  if (claudePanel) claudePanel.hidden = activeProvider !== "claude";
  if (changed && typeof state === "object" && state) {
    try { render(); } catch (_) {}
  }
  const logoBtn = $("#logoBtn");
  const logoImg = $("#logoBtn img.logo");
  const setLogoImgs = (src) => {
    document.querySelectorAll("#logoBtn img.logo, #logoBtn .ls").forEach((im) => {
      if (im.getAttribute("src") !== src) im.setAttribute("src", src);
    });
  };
  if (logoImg) {
    const nextSrc = activeProvider === "chatgpt"
      ? "icons/gpt-48.png"
      : activeProvider === "claude"
        ? "icons/claude-48.png"
        : "icons/gemini-48.png";
    if (changed && logoBtn) {
      logoBtn.classList.remove("switching");
      void logoBtn.offsetWidth;
      logoBtn.classList.add("switching");
      clearTimeout(window.__logoSwapT);
      clearTimeout(window.__logoAnimT);
      window.__logoSwapT = setTimeout(() => setLogoImgs(nextSrc), 215);
      window.__logoAnimT = setTimeout(() => logoBtn.classList.remove("switching"), 640);
    } else {
      setLogoImgs(nextSrc);
    }
  }
  document.querySelectorAll("#providerTabs .ptab").forEach((b) => {
    b.classList.toggle("on", b.dataset.prov === activeProvider);
  });
  requestAnimationFrame(() => syncPtabThumb(!changed));
  const sub = $("#sub");
  const engName = (state?.engine_mode || state?.engine) === "brave" ? "Brave" : "WebView2";
  if (sub) sub.textContent = activeProvider === "chatgpt"
    ? `Hermes ↔ ChatGPT · ${engName}`
    : activeProvider === "claude"
      ? `Hermes ↔ Claude · ${engName}`
      : `Hermes ↔ Gemini · ${engName}`;
  const hq = $("#hermesQ");
  if (hq && !hq.value) {
    const pLblQ = activeProvider === "chatgpt" ? "ChatGPT" : (activeProvider === "claude" ? "Claude" : "Gemini");
    hq.placeholder = `Tanya ${pLblQ} (bisa ke Hermes)…`;
  }
  lastGptAcctsKey = "";
  if (changed && state) { try { render(); } catch (_) {} }
  renderGptPanel();
  renderClaudePanel();
  // thumbs measured while hidden are 0-wide: re-measure after the panel becomes visible
  requestAnimationFrame(() => {
    if (activeProvider === "chatgpt") gptSyncThumbs();
    else if (activeProvider === "claude") claudeSyncThumbs();
    else { syncModeThumb(true); syncPresetThumb($("#presetSeg")); syncAcctLockRing(true); }
  });
  ensureClaudeWebView();
  if (activeProvider === "chatgpt" && !gptAutoProbed && state && !state.gpt?.logged_in && !state.gpt?.busy) {
    gptAutoProbed = true;
    api("/ext/action", { action: "gpt_refresh", account: 0 }).then(() => { if (typeof refresh === "function") refresh(); }).catch(() => {});
  }
}

let lastGptAcctsKey = "";
let gptHoldUntil = 0;
let openGptModelsAcct = null;
let gptProbing = {};
let gptTesting = {};
let gptTestResults = {};
let gptPreset = "balanced";

const GPT_EFFORT_DESC = {
  "": "Model default ChatGPT",
  low: "Instant: cepat & ringan",
  medium: "Auto ChatGPT seimbang",
  high: "Thinking: penalaran mendalam",
};

function gptShort(a) {
  return (a?.email ? a.email.split("@")[0] : (a?.name || `gpt${Number(a?.index || 0) + 1}`)).slice(0, 14);
}

function gptState(a) {
  if (a.enabled === false) return "disabled";
  if (a.busy || gptTesting[Number(a.index || 0)]) return "busy";
  if (a.cooldown_s > 0) return "limit";
  if (a.logged_in) return "ready";
  return "offline";
}

// ChatGPT Web tidak memberi angka kuota resmi: ring = estimasi sisa sesi dari pemakaian + jeda limit
// Update the quota ring + Cek/Scan buttons of a ChatGPT/Claude card in place (no card rebuild = no blink).
function patchProbeBits(card, ringHtml, probing, kind) {
  const ring = card.querySelector(`.qring[data-${kind}-ring]`);
  if (ring) {
    const tmp = document.createElement("template");
    tmp.innerHTML = ringHtml.trim();
    const nr = tmp.content.firstElementChild;
    if (nr) {
      if (ring.className !== nr.className) ring.className = nr.className;
      const tip = nr.getAttribute("data-tip") || "";
      if (ring.getAttribute("data-tip") !== tip) ring.setAttribute("data-tip", tip);
      const b = ring.querySelector("b"), nb = nr.querySelector("b");
      if (b && nb && b.textContent !== nb.textContent) b.textContent = nb.textContent;
      const fg = ring.querySelector(".qfg"), nfg = nr.querySelector(".qfg");
      const off = nfg?.getAttribute("stroke-dashoffset");
      if (fg && off != null && fg.getAttribute("stroke-dashoffset") !== off) fg.setAttribute("stroke-dashoffset", off);
    }
  }
  for (const btn of card.querySelectorAll(`[data-${kind}-scan]`)) {
    if (btn.disabled === !!probing) continue;
    btn.disabled = !!probing;
    btn.innerHTML = btn.classList.contains("amd-scan")
      ? `${probing ? icon("loader", "spin") : icon("refresh")}<span>${probing ? "Scan…" : "Scan"}</span>`
      : (probing ? icon("loader", "spin") + "Cek…" : icon("refresh") + "Cek");
  }
}

const GPT_FEAT_LABEL = { reason: "Thinking", image_gen: "Buat gambar", file_upload: "Upload file", deep_research: "Deep research", paste_text_to_file: "Tempel teks jadi file" };
function gptRing(a) {
  const st = a.stats || {};
  const okN = Number(st.ok || 0);
  const isPaid = ["plus", "pro", "team", "enterprise"].includes(String(a.tier || "").toLowerCase());
  const usedPct = Math.min(92, Math.round(okN * (isPaid ? 1 : 2.5)));
  const pct = !a.logged_in ? 0 : a.cooldown_s > 0 ? Math.max(5, 100 - Math.round(a.cooldown_s / 18)) : Math.max(8, 100 - usedPct);
  const cls = !a.logged_in ? "q-none" : pct > 50 ? "q-good" : pct > 20 ? "q-mid" : "q-low";
  const feats = (a.usage?.features || []).filter((f) => f && f.key);
  const featLines = feats.map((f) => `${GPT_FEAT_LABEL[f.key] || f.key}: sisa ${f.remaining ?? "?"}${f.reset ? ` · reset ${fmtResetAt(f.reset)}` : ""}`);
  const blocked = (a.usage?.blocked || []).map((b) => GPT_FEAT_LABEL[b] || b);
  const tip = !a.logged_in
    ? "Belum login ChatGPT"
    : [
      a.cooldown_s > 0 ? `Kena limit, siap lagi ±${fmtDur(a.cooldown_s)}` : `Pesan biasa: estimasi ~${pct}% (${okN} job ok) — ChatGPT tidak membuka angka kuota pesan`,
      featLines.length ? "Kuota resmi ChatGPT:" : "",
      ...featLines,
      blocked.length ? `Terblokir: ${blocked.join(", ")}` : "",
    ].filter(Boolean).join("\n");
  const r = 9, c = 2 * Math.PI * r;
  const off = c * (1 - pct / 100);
  return `<span class="qring ${cls}${gptProbing[Number(a.index || 0)] ? " q-reloading" : ""}" role="button" data-gpt-ring="${Number(a.index || 0)}" data-tip="${esc(tip + "\nKlik untuk cek ulang akun")}">
    <svg viewBox="0 0 24 24"><circle class="qbg" cx="12" cy="12" r="${r}"/><circle class="qfg" cx="12" cy="12" r="${r}" stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${off.toFixed(2)}"/></svg>
    <b>${a.logged_in ? pct : "–"}</b></span>`;
}

function gptSyncThumbs() {
  syncModeThumb(true, "#gptModeSeg");
  syncPresetThumb($("#gptPresetSeg"));
  syncAcctLockRing(true, "#gptAccounts");
}

function renderGptPanel() {
  const g = state?.gpt || {};
  const accts = Array.isArray(g.accounts) && g.accounts.length
    ? g.accounts
    : [{ index: 0, logged_in: g.logged_in, name: g.name, email: g.email, tier: g.tier, models: g.models || [], enabled: true, busy: g.busy, error: g.error }];
  const anyReady = accts.some((a) => a.logged_in);
  if (activeProvider === "chatgpt" && !gptAutoProbed && state && !anyReady && !g.busy && !g.last_seen) {
    gptAutoProbed = true;
    api("/ext/action", { action: "gpt_refresh", account: 0 }).then(() => { if (typeof refresh === "function") refresh(); }).catch(() => {});
  }
  const dot = $("#gptTabDot");
  if (dot) {
    dot.classList.toggle("ok", anyReady && !g.needs_captcha);
    dot.classList.toggle("warn", !!(g.needs_login || g.needs_captcha));
  }
  const settings = state?.settings || {};
  const gptMode = String(g.mode || settings.gpt_mode || "auto");
  gptPreset = String(settings.gpt_preset_mode || gptPreset || "balanced");
  const efforts = settings.gpt_account_efforts || {};
  const count = accts.length;

  const addBtn = $("#gptAddBtn");
  if (addBtn) {
    addBtn.disabled = count >= 5;
    const html = count >= 5 ? `${icon("check")}<span>5/5</span>` : `${icon("plus")}<span>Tambah (${count}/5)</span>`;
    if (addBtn.innerHTML !== html) addBtn.innerHTML = html;
  }

  const busyAccts = accts.filter((a) => gptState(a) === "busy");
  const modeCard = $("#gptModeCard");
  if (modeCard) modeCard.classList.toggle("has-busy", busyAccts.length > 0);
  const modeHint = $("#gptModeHint");
  if (modeHint) {
    modeHint.classList.toggle("is-live", busyAccts.length > 0);
    if (busyAccts.length) {
      const labels = busyAccts.map((a) => {
        const stg = String(a.progress?.stage || "").replace(/\.+$/, "");
        return busyAccts.length === 1 && stg ? `${gptShort(a)} (${stg})` : gptShort(a);
      });
      const liveSig = labels.join("|");
      if (modeHint.dataset.liveSig !== liveSig) {
        modeHint.dataset.liveSig = liveSig;
        modeHint.innerHTML = `<span class="mode-live-pill"><i aria-hidden="true"></i>Bertugas</span><span class="mode-live-txt">${esc(labels.join(", "))}</span>`;
      }
    } else {
      delete modeHint.dataset.liveSig;
      const pinned = accts.find((a) => `u${Number(a.index || 0)}` === gptMode);
      modeHint.textContent = gptMode === "auto"
        ? "Otomatis pilih akun ChatGPT siap + pindah kalau kena limit"
        : `Semua job ChatGPT dikunci ke ${pinned?.email || gptShort(pinned) || "satu akun"}`;
    }
  }

  document.querySelectorAll("#gptPresetSeg button[data-gpreset]").forEach((b) => {
    b.classList.toggle("on", b.dataset.gpreset === gptPreset);
  });

  const modeSeg = $("#gptModeSeg");
  if (modeSeg) {
    const segKey = accts.map((a) => `${a.index}:${a.email || ""}:${a.tier || ""}`).join(",");
    if (modeSeg.dataset.key !== segKey) {
      modeSeg.dataset.key = segKey;
      const total = 1 + count;
      modeSeg.innerHTML = `<span class="seg-thumb"></span><button type="button" data-gmode="auto">${icon("sparkles")}<span>Auto</span></button>` +
        accts.map((a) => {
          const idx = Number(a.index || 0);
          const tier = tierOf(a);
          const tipTxt = a.email ? `${a.email}${tier ? ` (${tier.label})` : ""}` : `ChatGPT #${idx + 1}`;
          return `<button type="button" data-gmode="u${idx}" data-tip="${esc(tipTxt)}"><span class="seg-dot" aria-hidden="true"></span><span>${esc(gptShort(a))}</span></button>`;
        }).join("");
      modeSeg.className = `seg has-thumb${total > 3 ? " grid-multi" : ""} grid-${Math.min(6, Math.max(2, total))}`;
    }
    const busyModes = new Set(busyAccts.map((a) => `u${Number(a.index || 0)}`));
    modeSeg.querySelectorAll("button[data-gmode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.gmode === gptMode);
      b.classList.toggle("is-busy", busyModes.has(b.dataset.gmode));
      b.classList.toggle("is-auto-busy", b.dataset.gmode === "auto" && busyAccts.length > 0 && gptMode === "auto");
    });
    modeSeg.classList.toggle("has-busy", busyAccts.length > 0);
  }
  if (activeProvider === "chatgpt") requestAnimationFrame(gptSyncThumbs);
  if (activeProvider === "claude") requestAnimationFrame(claudeSyncThumbs);

  if (gptMenu) return; // keep an open add/switch menu stable (same as Gemini)
  if (Date.now() < gptHoldUntil) return; // mid-drag: don't rebuild cards
  const wrap = $("#gptAccounts");
  if (!wrap) return;
  const aKey = JSON.stringify({
    // live fields (seconds, stage text, cooldown) are patched in place below — rebuilding every tick made the card flicker
    accts: accts.map((a) => [a.index, !!a.logged_in, a.name || "", a.email || "", a.photo || "", a.tier || "", (a.models || []).length, a.enabled !== false, gptState(a), Math.ceil((a.cooldown_s || 0) / 60), a.stats || null, a.error || ""]),
    open: openGptModelsAcct, test: gptTesting, res: gptTestResults,
    mode: gptMode, efforts, captcha: !!g.needs_captcha, menu: effortMenuAcct,
  });
  if (aKey === lastGptAcctsKey) {
    for (const a of accts) {
      const card = wrap.querySelector(`section[data-gpt-acct="${Number(a.index || 0)}"]`);
      if (card) patchProbeBits(card, gptRing(a), !!gptProbing[Number(a.index || 0)], "gpt");
      const pb = card?.querySelector(".proc-box");
      if (!pb) continue;
      const pr = a.progress || {};
      const sec = `${a.busy_s || 0}d`;
      const sEl = pb.querySelector(".proc-sec");
      if (sEl && sEl.textContent !== sec) sEl.textContent = sec;
      const tEl = pb.querySelector(".proc-title b");
      const stg = pr.stage || "Sedang memproses di ChatGPT…";
      if (tEl && tEl.textContent !== stg) tEl.textContent = stg;
      const dEl = pb.querySelector(".proc-desc");
      const det = pr.detail || "Menunggu respons dari halaman ChatGPT Web…";
      if (dEl && dEl.textContent !== det) dEl.textContent = det;
    }
    return;
  }
  lastGptAcctsKey = aKey;

  const prevRing = wrap.querySelector(".acct-lock-ring");
  wrap.innerHTML = accts.map((a, pos) => {
    const idx = Number(a.index || 0);
    const st = gptState(a);
    const tier = tierOf(a);
    const locked = gptMode === `u${idx}`;
    const shownName = gptShort(a);
    const initial = esc((a.email || a.name || "G")[0].toUpperCase());
    const extra = st === "limit" ? ` ${fmtDur(a.cooldown_s)}` : "";
    const stats = a.stats || {};
    const okN = Number(stats.ok || 0), failN = Number(stats.fail || 0);
    const totReq = okN + failN;
    const rateStr = totReq >= 2 ? ` · ${Math.round((okN / totReq) * 100)}%` : "";
    const avgStr = stats.avg_s ? ` · ~${stats.avg_s}d` : "";
    const efVal = efforts[String(idx)] || "";
    const efMeta = effortMeta(efVal);
    const mOpen = openGptModelsAcct === idx;
    const tr = gptTestResults[idx];
    const rawModels = !a.logged_in
      ? []
      : (Array.isArray(a.models) && a.models.length
        ? a.models.filter((m) => !String(m).includes("reserved_gate"))
        : (a.last_seen ? [] : ["auto", "gpt-5", "gpt-5-thinking", "gpt-4o", "o3", "o4-mini"]));
    const chipIds = rawModels.map((m) => (m === "auto" ? "gpt-web-auto" : String(m).startsWith("gpt-web-") ? m : `gpt-web-${m}`));
    const cls = `card acct-card gpt-card st-${st}${tier ? ` tier-${tier.id}` : ""}${locked ? " locked" : ""}${effortMenuAcct === `gpt:${idx}` ? " menu-open" : ""}`;

    const procBox = st === "busy" && a.busy ? (() => {
      const pr = a.progress || {};
      return `<div class="proc-box">
        <div class="proc-head">
          <span class="proc-title">${icon("loader", "spin")}<b>${esc(pr.stage || "Sedang memproses di ChatGPT…")}</b></span>
          <div class="proc-right">
            <span class="proc-sec">${esc(a.busy_s || 0)}d</span>
            <button type="button" class="proc-stop" data-gpt-stop="${idx}" data-tip="Hentikan proses">${icon("square")}<span>Stop</span></button>
          </div>
        </div>
        <div class="proc-desc">${esc(pr.detail || "Menunggu respons dari halaman ChatGPT Web…")}</div>
        <div class="proc-bar"><span></span></div>
      </div>`;
    })() : "";

    const testBox = tr ? `<div class="test-box ${tr.ok ? "" : "fail"}">
      <div class="test-head">
        <span class="test-title">${tr.ok ? icon("check") + "Tes OK" : icon("alert") + "Tes Gagal"}<em class="test-sec">${esc(tr.dt ?? "–")}d</em></span>
        <button type="button" class="test-x" data-gpt-close-test="${idx}" data-tip="Tutup">${icon("x")}</button>
      </div>
      <div class="test-reply">
        <div class="test-who">${icon("sparkles")}<span>ChatGPT</span></div>
        <div class="test-txt">${esc(tr.ok ? (tr.reply || "OK") : (tr.error || "Gagal"))}</div>
      </div>
      <div class="test-bar"></div>
    </div>` : "";

    return `<section class="${cls}" data-gpt-acct="${idx}">
      <div class="acct">
        <div class="avatar">${avatarContent(a.photo, initial)}<i></i></div>
        <div class="acct-main">
          <div class="name-row">
            <div class="email"${a.email ? ` data-tip="${esc(a.email)}"` : ""}><span class="mq">${a.email || a.logged_in
              ? `<span class="acct-name-fx ${tier ? `t-${tier.id}` : ""}" data-text="${esc(shownName)}">${esc(shownName)}</span>`
              : "Belum login — klik Tab"}</span></div>
            ${gptRing(a)}
            ${g.needs_captcha ? `<button type="button" class="swap verify" data-gpt-open="${idx}" data-tip="ChatGPT minta verifikasi, klik untuk menyelesaikan">${icon("alert")}</button>` : ""}
            <button type="button" class="swap" data-gpt-menu="${idx}" data-tip="Ganti / tukar akun ChatGPT">${icon("swap")}</button>
          </div>
          <div class="meta">
            <span class="badge b-${st}">${STATE_TXT[st]}<span>${esc(extra)}</span></span>
            ${tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : ""}
            ${locked ? '<span class="badge b-locked">dikunci</span>' : ""}
            <span>${okN} ok${failN ? ` · ${failN} gagal` : ""}${rateStr}${avgStr}</span>
            ${totReq ? `<button type="button" class="stats-rst" data-gpt-rst="${idx}" data-tip="Reset statistik akun ini">${icon("refresh")}</button>` : ""}
          </div>
          ${stats.last_note && failN ? `<div class="acct-note" title="${esc(stats.last_note)}">${esc(stats.last_note)}</div>` : ""}
          ${a.error && !a.logged_in ? `<div class="acct-note" title="${esc(a.error)}">${esc(a.error)}</div>` : ""}
        </div>
        <label class="switch sm" data-tip="Aktif/nonaktif di mode Auto"><input type="checkbox" ${a.enabled !== false ? "checked" : ""} data-gpt-toggle="${idx}"/><span></span></label>
      </div>
      <div class="acct-effort-row">
        <span class="effort-lbl">${icon("sparkles")}<span>Effort &amp; Model</span></span>
        <div class="acct-effort-right">
          <button type="button" class="models-btn${mOpen ? " on" : ""}" data-gpt-models="${idx}" data-tip="Lihat model ChatGPT yang tersedia">
            <span>Model</span><span class="ef-chev">▾</span>
          </button>
          <button type="button" class="effort-btn ${efMeta.cls}${effortMenuAcct === `gpt:${idx}` ? " effort-open" : ""}" data-act="effort-menu" data-prov="gpt" data-i="${idx}" data-tip="Pilih tingkat penalaran default untuk akun ini">
            <i class="ef-dot"></i><span>${esc(efMeta.label)}</span><span class="ef-chev">▾</span>
          </button>
        </div>
      </div>
      ${mOpen ? `<div class="acct-models-drawer">
        <div class="amd-head">
          <span>Model ChatGPT · ${esc(shownName)} (${chipIds.length})</span>
          <button type="button" class="amd-scan" data-gpt-scan="${idx}" ${gptProbing[idx] ? "disabled" : ""} data-tip="Cek ulang login &amp; model akun ini">${gptProbing[idx] ? icon("loader", "spin") : icon("refresh")}<span>${gptProbing[idx] ? "Scan…" : "Scan"}</span></button>
        </div>
        <div class="amd-grid">
          ${chipIds.length
            ? chipIds.map((id, i) => `<button type="button" class="amd-chip ok" style="--i:${i}" data-gpt-copy="${esc(id)}" data-tip="Klik salin: ${esc(id)}"><i></i><span>${esc(id)}</span></button>`).join("")
            : `<div class="hint">Model tidak tersedia di akun Anda</div>`}
        </div>
        <div class="amd-foot">
          <code class="amd-ep">http://127.0.0.1:38480/v1</code>
          ${idx > 0 ? `<button type="button" class="mini-pill" data-gpt-del="${idx}" data-tip="Hapus akun ChatGPT ini dari Bridge">Hapus</button>` : ""}
        </div>
      </div>` : ""}
      <div class="acct-actions">
        <button type="button" data-gpt-pin="${idx}" class="${locked ? "on" : ""}">${locked ? icon("sparkles") + "Auto" : icon("pin") + "Pakai"}</button>
        <button type="button" data-gpt-open="${idx}">${icon("link")}Tab</button>
        <button type="button" data-gpt-chats="${idx}" data-tip="Lihat daftar sesi chat ChatGPT">${icon("chat")}Sesi</button>
        <button type="button" data-gpt-scan="${idx}" ${gptProbing[idx] ? "disabled" : ""} data-tip="Cek ulang sesi login & model ChatGPT">${gptProbing[idx] ? icon("loader", "spin") + "Cek…" : icon("refresh") + "Cek"}</button>
        <button type="button" data-gpt-test="${idx}" ${gptTesting[idx] ? "disabled" : ""}>${gptTesting[idx] ? icon("loader", "spin") + "Tes…" : icon("flask") + "Tes"}</button>
        ${st === "limit" ? `<button type="button" data-gpt-reset-cd="${idx}">${icon("rotate")}Reset</button>` : ""}
      </div>
      ${procBox}
      ${testBox}
    </section>`;
  }).join("");
  if (prevRing) wrap.prepend(prevRing);
  syncSpinners(wrap);
  syncAcctLockRing(!prevRing, "#gptAccounts");
}

// one delegated handler for every ChatGPT card / mode control (same actions as Gemini cards)
async function gptAct(action, body = {}, okMsg = "") {
  try {
    const r = await api("/ext/action", { action, ...body });
    if (r && r.ok === false && r.error) toast(r.error);
    else if (okMsg) toast(okMsg);
    return r;
  } catch (e) {
    toast("Gagal: " + (e?.message || e));
    return null;
  } finally {
    if (typeof refresh === "function") await refresh();
  }
}

$("#gptModeSeg")?.addEventListener("click", async (ev) => {
  const b = ev.target.closest("button[data-gmode]");
  if (!b) return;
  $("#gptModeSeg").querySelectorAll("button[data-gmode]").forEach((x) => x.classList.toggle("active", x === b));
  syncModeThumb(false, "#gptModeSeg");
  if (state?.gpt) state.gpt.mode = b.dataset.gmode;
  $("#gptAccounts")?.querySelectorAll("section[data-gpt-acct]").forEach((card) => {
    card.classList.toggle("locked", b.dataset.gmode === `u${card.dataset.gptAcct}`);
  });
  syncAcctLockRing(false, "#gptAccounts");
  await gptAct("gpt_mode", { mode: b.dataset.gmode }, b.dataset.gmode === "auto" ? "Mode ChatGPT: Auto" : `Mode ChatGPT: ${b.textContent.trim()}`);
});

$("#gptPresetSeg")?.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-gpreset]");
  if (!btn) return;
  const seg = $("#gptPresetSeg");
  seg.querySelectorAll("button[data-gpreset]").forEach((b) => b.classList.toggle("on", b === btn));
  syncPresetThumb(seg);
  gptPreset = btn.dataset.gpreset;
  const lbl = { coding: "Preset ChatGPT: Coding Otonom", balanced: "Preset ChatGPT: Seimbang", research: "Preset ChatGPT: Riset Mendalam" }[gptPreset] || "Preset disimpan";
  setSettings({ gpt_preset_mode: gptPreset }, lbl);
});

$("#gptAccounts")?.addEventListener("change", async (ev) => {
  const cb = ev.target.closest("input[data-gpt-toggle]");
  if (!cb) return;
  const idx = Number(cb.dataset.gptToggle);
  await gptAct("gpt_toggle", { account: idx, enabled: cb.checked }, `ChatGPT #${idx + 1} ${cb.checked ? "aktif" : "nonaktif"}`);
});

$("#gptPanel")?.addEventListener("click", async (ev) => {
  const ringEl = ev.target.closest("[data-gpt-ring]");
  const b = ringEl || ev.target.closest("button");
  if (!b || b.disabled) return;
  const d = b.dataset;
  const accts = state?.gpt?.accounts || [];
  if (d.gptMenu !== undefined) return openGptAcctMenu(Number(d.gptMenu), b);
  const fromMenu = !!b.closest(".gpt-acct-menu");
  if (fromMenu) closeGptMenu(false);
  if (d.gptAdd !== undefined) {
    const r = await gptAct("gpt_add_account", {}, "");
    if (r?.ok) toast(`Slot ChatGPT #${Number(r.account) + 1} dibuat — login di jendela yang terbuka`);
    return;
  }
  if (d.gptSwapWith !== undefined) {
    const a1 = Number(d.gptSwap), a2 = Number(d.gptSwapWith);
    const cur = accts.map((x) => Number(x.index));
    const p1 = cur.indexOf(a1), p2 = cur.indexOf(a2);
    if (p1 < 0 || p2 < 0) return;
    [cur[p1], cur[p2]] = [cur[p2], cur[p1]];
    return gptAct("gpt_reorder", { slots: cur }, "Posisi akun ChatGPT ditukar");
  }
  if (d.gptRing !== undefined || d.gptScan !== undefined) {
    const idx = Number(d.gptRing ?? d.gptScan);
    if (gptProbing[idx]) return;
    gptProbing[idx] = true;
    renderGptPanel();
    try {
      const r = await api("/ext/action", { action: "gpt_refresh", account: idx });
      toast(r?.ok ? `ChatGPT #${idx + 1}: ${r.email || r.name || "Siap"}${r.tier ? ` (${String(r.tier).toUpperCase()})` : ""}` : (r?.error || "Belum login"));
    } catch (e) { toast("Gagal cek: " + (e?.message || e)); }
    finally { delete gptProbing[idx]; renderGptPanel(); if (typeof refresh === "function") await refresh(); }
    return;
  }
  if (d.gptPin !== undefined) {
    const idx = Number(d.gptPin);
    const next = String(state?.gpt?.mode || "auto") === `u${idx}` ? "auto" : `u${idx}`;
    if (state?.gpt) state.gpt.mode = next;
    $("#gptAccounts")?.querySelectorAll("section[data-gpt-acct]").forEach((card) => {
      card.classList.toggle("locked", next === `u${card.dataset.gptAcct}`);
    });
    $("#gptModeSeg")?.querySelectorAll("button[data-gmode]").forEach((x) => x.classList.toggle("active", x.dataset.gmode === next));
    syncModeThumb(false, "#gptModeSeg");
    syncAcctLockRing(false, "#gptAccounts");
    return gptAct("gpt_mode", { mode: next }, next === "auto" ? "Mode ChatGPT kembali ke Auto" : `Semua job ChatGPT dikunci ke #${idx + 1}`);
  }
  if (d.gptOpen !== undefined) return gptAct("gpt_open", { account: Number(d.gptOpen) }, `Tab ChatGPT #${Number(d.gptOpen) + 1} dibuka`);
  if (d.gptChats !== undefined) return openChats(Number(d.gptChats), "chatgpt");
  if (d.gptStop !== undefined) return gptAct("gpt_stop", { account: Number(d.gptStop) }, "Proses ChatGPT dihentikan");
  if (d.gptRst !== undefined) return gptAct("gpt_reset_stats", { account: Number(d.gptRst) }, "Statistik akun direset");
  if (d.gptResetCd !== undefined) return gptAct("gpt_reset_cooldown", { account: Number(d.gptResetCd) }, "Jeda limit direset");
  if (d.gptDel !== undefined) {
    openGptModelsAcct = null;
    return gptAct("gpt_remove_account", { account: Number(d.gptDel) }, `Akun ChatGPT #${Number(d.gptDel) + 1} dihapus`);
  }
  if (d.gptUp !== undefined) {
    const idx = Number(d.gptUp);
    const cur = accts.map((x) => Number(x.index));
    const pos = cur.indexOf(idx);
    if (pos > 0) {
      [cur[pos - 1], cur[pos]] = [cur[pos], cur[pos - 1]];
      return gptAct("gpt_reorder", { slots: cur }, "Urutan akun ChatGPT diperbarui");
    }
    return;
  }
  if (d.gptModels !== undefined) {
    const idx = Number(d.gptModels);
    if (openGptModelsAcct === idx) {
      const drw = b.closest(".card")?.querySelector(".acct-models-drawer");
      if (drw) {
        drw.classList.add("closing");
        b.classList.remove("on");
        setTimeout(() => { openGptModelsAcct = null; renderGptPanel(); }, 150);
        return;
      }
      openGptModelsAcct = null;
    } else {
      openGptModelsAcct = idx;
    }
    return renderGptPanel();
  }
  if (d.gptCopy !== undefined) {
    try { await navigator.clipboard.writeText(d.gptCopy); } catch (_) {}
    b.classList.add("copied");
    toast(`Disalin: ${d.gptCopy}`);
    setTimeout(() => b.classList.remove("copied"), 1100);
    return;
  }
  if (d.gptCloseTest !== undefined) {
    delete gptTestResults[Number(d.gptCloseTest)];
    return renderGptPanel();
  }
  if (d.gptTest !== undefined) {
    const idx = Number(d.gptTest);
    gptTesting[idx] = true;
    renderGptPanel();
    try {
      const r = await api("/ext/action", { action: "gpt_test", account: idx });
      gptTestResults[idx] = { ok: !!r?.ok, dt: r?.dt || 0, reply: r?.reply || "", error: r?.error || "" };
      toast(r?.ok ? `Tes ChatGPT #${idx + 1} OK (${r.dt}d)` : `Tes ChatGPT #${idx + 1} gagal: ${r?.error || "error"}`);
    } catch (e) {
      gptTestResults[idx] = { ok: false, dt: 0, error: e?.message || String(e) };
    } finally {
      delete gptTesting[idx];
      renderGptPanel();
      if (typeof refresh === "function") await refresh();
    }
  }
});

$("#gptAutoBtn")?.addEventListener("click", async () => {
  await api("/ext/action", { action: "gpt_mode", mode: "auto" });
  if (typeof refresh === "function") await refresh();
  toast("Rotasi ChatGPT diatur ke Auto");
});

document.querySelectorAll("#providerTabs .ptab[data-prov]").forEach((b) => {
  b.addEventListener("click", () => {
    if (!b.disabled) applyProviderTab(b.dataset.prov);
  });
});

// ---------- ChatGPT account menus (same look & flow as the Gemini add / switch menus)
let gptMenu = null; // { kind: "add" } | { kind: "acct", idx }

function closeGptMenu(rerender = true) {
  document.querySelectorAll(".acct-menu.gpt-acct-menu").forEach((m) => m.remove());
  document.querySelectorAll("#gptPanel .card.menu-open").forEach((c) => c.classList.remove("menu-open"));
  const was = gptMenu;
  gptMenu = null;
  if (was && rerender) { lastGptAcctsKey = ""; renderGptPanel(); }
}

function gptMenuAvatar(a) {
  const tier = tierOf(a);
  return `<span class="mi-av${tier ? ` tier-${tier.id}` : ""}">${avatarContent(a.photo, esc((a.email || a.name || "G")[0].toUpperCase()))}</span>`;
}
function gptMenuName(a) {
  const tier = tierOf(a);
  const nm = a.email ? displayEmail(a.email) : `Slot ChatGPT #${Number(a.index || 0) + 1}`;
  return `<span class="mi-top"><b>${esc(nm)}</b>${tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : ""}</span>`;
}

function openGptAddMenu() {
  const accts = state?.gpt?.accounts || [];
  const wasOpen = gptMenu?.kind === "add";
  closeGptMenu(false);
  if (wasOpen) return;
  const card = $("#gptModeCard");
  if (!card) return;
  gptMenu = { kind: "add" };
  card.classList.add("menu-open");
  const pending = accts.filter((a) => !a.logged_in);
  const canAdd = accts.length < 5;
  const m = document.createElement("div");
  m.className = "acct-menu add-acct-menu gpt-acct-menu";
  m.innerHTML = `<div class="menu-title">Tambah akun ke slot (${accts.length}/5 aktif)</div>` +
    pending.map((a) => `<button class="menu-item" data-gpt-open="${Number(a.index || 0)}">
        ${gptMenuAvatar(a)}
        <span class="mi-txt">${gptMenuName(a)}<small>belum login — klik untuk login</small></span>
        <span class="mi-add-slot">Login</span>
      </button>`).join("") +
    (pending.length ? `<div class="menu-sep"></div>` : "") +
    (canAdd
      ? `<button class="menu-item add" data-gpt-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Login akun ChatGPT baru…</b><small>tambah akun hingga maksimal 5 akun</small></span></button>`
      : `<div class="menu-empty">Sudah penuh 5/5 akun aktif. Hapus salah satu dulu jika ingin mengganti.</div>`);
  card.appendChild(m);
}

function openGptAcctMenu(idx, anchor) {
  const accts = state?.gpt?.accounts || [];
  const wasSame = gptMenu?.kind === "acct" && gptMenu.idx === idx;
  closeGptMenu(false);
  if (wasSame) { lastGptAcctsKey = ""; renderGptPanel(); return; }
  const card = anchor.closest(".card");
  if (!card) return;
  gptMenu = { kind: "acct", idx };
  card.classList.add("menu-open");
  const m = document.createElement("div");
  m.className = "acct-menu gpt-acct-menu";
  m.innerHTML = `<div class="menu-title">Pilih atau ganti akun…</div>` +
    accts.map((a) => {
      const ai = Number(a.index || 0);
      const isCur = ai === idx;
      const sub = isCur ? "sedang dipakai di slot ini" : `tukar posisi dengan ${gptShort(a)}${a.logged_in ? "" : " (belum login)"}`;
      return `<button class="menu-item ${isCur ? "cur" : ""}" ${isCur ? "disabled" : `data-gpt-swap="${idx}" data-gpt-swap-with="${ai}"`}>
        ${gptMenuAvatar(a)}
        <span class="mi-txt">${gptMenuName(a)}<small>${esc(sub)}</small></span>
        ${isCur ? icon("check", "mi-check") : ""}
      </button>`;
    }).join("") +
    `<div class="menu-sep"></div>` +
    `<button class="menu-item" data-gpt-open="${idx}"><span class="mi-av">${icon("link")}</span><span class="mi-txt"><b>Login / ganti akun di slot ini</b><small>buka jendela ChatGPT untuk login akun lain</small></span></button>` +
    (accts.length < 5 ? `<button class="menu-item add" data-gpt-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Tambah akun ChatGPT</b><small>login akun baru di aplikasi</small></span></button>` : "") +
    (idx > 0 ? `<button class="menu-item danger" data-gpt-del="${idx}"><span class="mi-av">${icon("trash")}</span><span class="mi-txt"><b>Hapus akun ini</b><small>copot dari daftar Bridge</small></span></button>` : "");
  card.appendChild(m);
}

$("#gptAddBtn")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  openGptAddMenu();
});

document.addEventListener("click", (ev) => {
  if (!gptMenu) return;
  if (ev.target.closest(".gpt-acct-menu, [data-gpt-menu], #gptAddBtn")) return;
  closeGptMenu();
});

// ChatGPT cards: same click-and-hold vertical drag reorder as the Gemini cards
initAccountDrag({
  wrap: "#gptAccounts",
  card: "section.card.acct-card[data-gpt-acct]",
  idOf: (c) => Number(c.dataset.gptAcct),
  menuOpen: () => !!gptMenu || String(effortMenuAcct || "").startsWith("gpt:"),
  count: () => (state?.gpt?.accounts || []).length,
  hold: (ms) => { gptHoldUntil = Date.now() + ms; },
  onDone: async (newSlots) => {
    if (state?.gpt?.accounts?.length) {
      const byIdx = new Map(state.gpt.accounts.map((a) => [Number(a.index), a]));
      const re = newSlots.map((i) => byIdx.get(i)).filter(Boolean);
      if (re.length === newSlots.length) state.gpt.accounts = re;
    }
    lastGptAcctsKey = "";
    await gptAct("gpt_reorder", { slots: newSlots }, "Urutan akun ChatGPT diperbarui");
  },
});


// ---------- Claude account panel (same controls and behavior as ChatGPT)
let lastClaudeAcctsKey = "";
let claudeHoldUntil = 0;
let openClaudeModelsAcct = null;
let claudeProbing = {};
let claudeTesting = {};
let claudeTestResults = {};
let claudePreset = "balanced";

const CLAUDE_EFFORT_DESC = {
  "": "Model default Claude",
  low: "Instant: cepat & ringan",
  medium: "Auto Claude seimbang",
  high: "Thinking: penalaran mendalam",
};

function claudeShort(a) {
  return (a?.email ? a.email.split("@")[0] : (a?.name || `claude${Number(a?.index || 0) + 1}`)).slice(0, 14);
}

function claudeState(a) {
  if (a.enabled === false) return "disabled";
  if (a.busy || claudeTesting[Number(a.index || 0)]) return "busy";
  if (a.cooldown_s > 0) return "limit";
  if (a.logged_in) return "ready";
  return "offline";
}

// Claude Web tidak memberi angka kuota resmi: ring = estimasi sisa sesi dari pemakaian + jeda limit
const USAGE_WIN_LABEL = { "5h": "5 jam", five_hour: "5 jam", "7d": "7 hari", seven_day: "7 hari", seven_day_opus: "7 hari Opus", seven_day_sonnet: "7 hari Sonnet" };
function fmtResetAt(sec) {
  if (!sec) return "";
  return new Date(sec * 1000).toLocaleString("id-ID", { weekday: "short", hour: "2-digit", minute: "2-digit" });
}
// Real Claude plan usage: `message_limit` windows from the last reply, or the Settings > Usage endpoint (paid plans)
function claudeUsageView(a) {
  const u = a.usage || {};
  const now = Date.now() / 1000;
  const byKey = new Map();
  for (const w of [...(u.plan_windows || []), ...((u.live && u.live.windows) || [])]) {
    if (!w || typeof w.used !== "number") continue;
    const label = USAGE_WIN_LABEL[w.key] || w.key;
    const expired = !!(w.reset && w.reset <= now);
    byKey.set(label, { label, used: expired ? 0 : w.used, reset: w.reset, expired });
  }
  if (!byKey.size) return null;
  let left = Math.max(0, 100 - Math.max(...[...byKey.values()].map((w) => w.used)));
  const exceeded = u.live?.type === "exceeded_limit" && (!u.live.reset || u.live.reset > now);
  if (exceeded || a.cooldown_s > 0) left = 0;
  const lines = [...byKey.values()].map((w) => `${w.label}: terpakai ${w.used}%${w.expired ? " · sudah reset" : w.reset ? ` · reset ${fmtResetAt(w.reset)}` : ""}`);
  return { left, lines, seen: u.live?.at || u.ts };
}
function claudeRing(a) {
  const st = a.stats || {};
  const okN = Number(st.ok || 0);
  const isPaid = ["pro", "max", "team", "enterprise"].includes(String(a.tier || "").toLowerCase());
  const usedPct = Math.min(92, Math.round(okN * (isPaid ? 1.2 : 3)));
  const uv = a.logged_in ? claudeUsageView(a) : null;
  const pct = !a.logged_in ? 0 : uv ? uv.left : a.cooldown_s > 0 ? Math.max(5, 100 - Math.round(a.cooldown_s / 18)) : Math.max(8, 100 - usedPct);
  const cls = !a.logged_in ? "q-none" : pct > 50 ? "q-good" : pct > 20 ? "q-mid" : "q-low";
  const tip = !a.logged_in
    ? "Belum login Claude"
    : uv
      ? [`Kuota Claude (data resmi) · sisa ${pct}%`, ...uv.lines,
        a.cooldown_s > 0 ? `Kena limit, siap lagi ±${fmtDur(a.cooldown_s)}` : "",
        uv.seen ? `diperbarui ${new Date(uv.seen * 1000).toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit" })}` : ""].filter(Boolean).join("\n")
      : a.cooldown_s > 0
        ? `Jeda limit, siap lagi ±${fmtDur(a.cooldown_s)}`
        : `Estimasi sisa sesi ~${pct}% (${okN} job ok · ${fmtK(Number(st.chars_out || 0))} kar)\nAngka resmi muncul setelah Claude membalas 1 pesan`;
  const r = 9, c = 2 * Math.PI * r;
  const off = c * (1 - pct / 100);
  return `<span class="qring ${cls}${claudeProbing[Number(a.index || 0)] ? " q-reloading" : ""}" role="button" data-claude-ring="${Number(a.index || 0)}" data-tip="${esc(tip + "\nKlik untuk cek ulang akun")}">
    <svg viewBox="0 0 24 24"><circle class="qbg" cx="12" cy="12" r="${r}"/><circle class="qfg" cx="12" cy="12" r="${r}" stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${off.toFixed(2)}"/></svg>
    <b>${a.logged_in ? pct : "–"}</b></span>`;
}

function claudeSyncThumbs() {
  syncModeThumb(true, "#claudeModeSeg");
  syncPresetThumb($("#claudePresetSeg"));
  syncAcctLockRing(true, "#claudeAccounts");
}

function renderClaudePanel() {
  const g = state?.claude || {};
  const accts = Array.isArray(g.accounts) && g.accounts.length
    ? g.accounts
    : [{ index: 0, logged_in: g.logged_in, name: g.name, email: g.email, tier: g.tier, models: g.models || [], enabled: true, busy: g.busy, error: g.error }];
  const anyReady = accts.some((a) => a.logged_in);
  const dot = $("#claudeTabDot");
  if (dot) {
    dot.classList.toggle("ok", anyReady && !g.needs_captcha);
    dot.classList.toggle("warn", !!(g.needs_login || g.needs_captcha));
  }
  const settings = state?.settings || {};
  const claudeMode = String(g.mode || settings.claude_mode || "auto");
  claudePreset = String(settings.claude_preset_mode || claudePreset || "balanced");
  const efforts = settings.claude_account_efforts || {};
  const count = accts.length;

  const addBtn = $("#claudeAddBtn");
  if (addBtn) {
    addBtn.disabled = count >= 5;
    const html = count >= 5 ? `${icon("check")}<span>5/5</span>` : `${icon("plus")}<span>Tambah (${count}/5)</span>`;
    if (addBtn.innerHTML !== html) addBtn.innerHTML = html;
  }

  const busyAccts = accts.filter((a) => claudeState(a) === "busy");
  const modeCard = $("#claudeModeCard");
  if (modeCard) modeCard.classList.toggle("has-busy", busyAccts.length > 0);
  const modeHint = $("#claudeModeHint");
  if (modeHint) {
    modeHint.classList.toggle("is-live", busyAccts.length > 0);
    if (busyAccts.length) {
      const labels = busyAccts.map((a) => {
        const stg = String(a.progress?.stage || "").replace(/\.+$/, "");
        return busyAccts.length === 1 && stg ? `${claudeShort(a)} (${stg})` : claudeShort(a);
      });
      const liveSig = labels.join("|");
      if (modeHint.dataset.liveSig !== liveSig) {
        modeHint.dataset.liveSig = liveSig;
        modeHint.innerHTML = `<span class="mode-live-pill"><i aria-hidden="true"></i>Bertugas</span><span class="mode-live-txt">${esc(labels.join(", "))}</span>`;
      }
    } else {
      delete modeHint.dataset.liveSig;
      const pinned = accts.find((a) => `u${Number(a.index || 0)}` === claudeMode);
      modeHint.textContent = claudeMode === "auto"
        ? "Otomatis pilih akun Claude siap + pindah kalau kena limit"
        : `Semua job Claude dikunci ke ${pinned?.email || claudeShort(pinned) || "satu akun"}`;
    }
  }

  document.querySelectorAll("#claudePresetSeg button[data-gpreset]").forEach((b) => {
    b.classList.toggle("on", b.dataset.gpreset === claudePreset);
  });

  const modeSeg = $("#claudeModeSeg");
  if (modeSeg) {
    const segKey = accts.map((a) => `${a.index}:${a.email || ""}:${a.tier || ""}`).join(",");
    if (modeSeg.dataset.key !== segKey) {
      modeSeg.dataset.key = segKey;
      const total = 1 + count;
      modeSeg.innerHTML = `<span class="seg-thumb"></span><button type="button" data-gmode="auto">${icon("sparkles")}<span>Auto</span></button>` +
        accts.map((a) => {
          const idx = Number(a.index || 0);
          const tier = tierOf(a);
          const tipTxt = a.email ? `${a.email}${tier ? ` (${tier.label})` : ""}` : `Claude #${idx + 1}`;
          return `<button type="button" data-gmode="u${idx}" data-tip="${esc(tipTxt)}"><span class="seg-dot" aria-hidden="true"></span><span>${esc(claudeShort(a))}</span></button>`;
        }).join("");
      modeSeg.className = `seg has-thumb${total > 3 ? " grid-multi" : ""} grid-${Math.min(6, Math.max(2, total))}`;
    }
    const busyModes = new Set(busyAccts.map((a) => `u${Number(a.index || 0)}`));
    modeSeg.querySelectorAll("button[data-gmode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.gmode === claudeMode);
      b.classList.toggle("is-busy", busyModes.has(b.dataset.gmode));
      b.classList.toggle("is-auto-busy", b.dataset.gmode === "auto" && busyAccts.length > 0 && claudeMode === "auto");
    });
    modeSeg.classList.toggle("has-busy", busyAccts.length > 0);
  }
  if (activeProvider === "claude") requestAnimationFrame(claudeSyncThumbs);

  if (claudeMenu) return; // keep an open add/switch menu stable (same as Gemini)
  if (Date.now() < claudeHoldUntil) return; // mid-drag: don't rebuild cards
  const wrap = $("#claudeAccounts");
  if (!wrap) return;
  const aKey = JSON.stringify({
    // live fields (seconds, stage text, cooldown) are patched in place below — rebuilding every tick made the card flicker
    accts: accts.map((a) => [a.index, !!a.logged_in, a.name || "", a.email || "", a.photo || "", a.tier || "", (a.models || []).length, a.enabled !== false, claudeState(a), Math.ceil((a.cooldown_s || 0) / 60), a.stats || null, a.error || ""]),
    open: openClaudeModelsAcct, test: claudeTesting, res: claudeTestResults,
    mode: claudeMode, efforts, captcha: !!g.needs_captcha, menu: effortMenuAcct,
  });
  if (aKey === lastClaudeAcctsKey) {
    for (const a of accts) {
      const card = wrap.querySelector(`section[data-claude-acct="${Number(a.index || 0)}"]`);
      if (card) patchProbeBits(card, claudeRing(a), !!claudeProbing[Number(a.index || 0)], "claude");
      const pb = card?.querySelector(".proc-box");
      if (!pb) continue;
      const pr = a.progress || {};
      const sec = `${a.busy_s || 0}d`;
      const sEl = pb.querySelector(".proc-sec");
      if (sEl && sEl.textContent !== sec) sEl.textContent = sec;
      const tEl = pb.querySelector(".proc-title b");
      const stg = pr.stage || "Sedang memproses di Claude…";
      if (tEl && tEl.textContent !== stg) tEl.textContent = stg;
      const dEl = pb.querySelector(".proc-desc");
      const det = pr.detail || "Menunggu respons dari halaman Claude Web…";
      if (dEl && dEl.textContent !== det) dEl.textContent = det;
    }
    return;
  }
  lastClaudeAcctsKey = aKey;

  const prevRing = wrap.querySelector(".acct-lock-ring");
  wrap.innerHTML = accts.map((a, pos) => {
    const idx = Number(a.index || 0);
    const st = claudeState(a);
    const tier = tierOf(a);
    const locked = claudeMode === `u${idx}`;
    const shownName = claudeShort(a);
    const initial = esc((a.email || a.name || "G")[0].toUpperCase());
    const extra = st === "limit" ? ` ${fmtDur(a.cooldown_s)}` : "";
    const stats = a.stats || {};
    const okN = Number(stats.ok || 0), failN = Number(stats.fail || 0);
    const totReq = okN + failN;
    const rateStr = totReq >= 2 ? ` · ${Math.round((okN / totReq) * 100)}%` : "";
    const avgStr = stats.avg_s ? ` · ~${stats.avg_s}d` : "";
    const efVal = efforts[String(idx)] || "";
    const efMeta = effortMeta(efVal);
    const mOpen = openClaudeModelsAcct === idx;
    const tr = claudeTestResults[idx];
    const rawModels = !a.logged_in
      ? []
      : (Array.isArray(a.models) && a.models.length
        ? a.models.filter((m) => !String(m).includes("reserved_gate"))
        : (a.last_seen ? [] : ["auto", "claude-web-opus", "claude-web-sonnet", "claude-web-haiku"]));
    const chipIds = rawModels.length ? ["claude-web-auto", "claude-web-opus", "claude-web-sonnet", "claude-web-haiku"] : [];
    const cls = `card acct-card claude-card st-${st}${tier ? ` tier-${tier.id}` : ""}${locked ? " locked" : ""}${effortMenuAcct === `claude:${idx}` ? " menu-open" : ""}`;

    const procBox = st === "busy" && a.busy ? (() => {
      const pr = a.progress || {};
      return `<div class="proc-box">
        <div class="proc-head">
          <span class="proc-title">${icon("loader", "spin")}<b>${esc(pr.stage || "Sedang memproses di Claude…")}</b></span>
          <div class="proc-right">
            <span class="proc-sec">${esc(a.busy_s || 0)}d</span>
            <button type="button" class="proc-stop" data-claude-stop="${idx}" data-tip="Hentikan proses">${icon("square")}<span>Stop</span></button>
          </div>
        </div>
        <div class="proc-desc">${esc(pr.detail || "Menunggu respons dari halaman Claude Web…")}</div>
        <div class="proc-bar"><span></span></div>
      </div>`;
    })() : "";

    const testBox = tr ? `<div class="test-box ${tr.ok ? "" : "fail"}">
      <div class="test-head">
        <span class="test-title">${tr.ok ? icon("check") + "Tes OK" : icon("alert") + "Tes Gagal"}<em class="test-sec">${esc(tr.dt ?? "–")}d</em></span>
        <button type="button" class="test-x" data-claude-close-test="${idx}" data-tip="Tutup">${icon("x")}</button>
      </div>
      <div class="test-reply">
        <div class="test-who">${icon("sparkles")}<span>Claude</span></div>
        <div class="test-txt">${esc(tr.ok ? (tr.reply || "OK") : (tr.error || "Gagal"))}</div>
      </div>
      <div class="test-bar"></div>
    </div>` : "";

    return `<section class="${cls}" data-claude-acct="${idx}">
      <div class="acct">
        <div class="avatar">${avatarContent(a.photo, initial)}<i></i></div>
        <div class="acct-main">
          <div class="name-row">
            <div class="email"${a.email ? ` data-tip="${esc(a.email)}"` : ""}><span class="mq">${a.email || a.logged_in
              ? `<span class="acct-name-fx ${tier ? `t-${tier.id}` : ""}" data-text="${esc(shownName)}">${esc(shownName)}</span>`
              : "Belum login — klik Tab"}</span></div>
            ${claudeRing(a)}
            ${g.needs_captcha ? `<button type="button" class="swap verify" data-claude-open="${idx}" data-tip="Claude minta verifikasi, klik untuk menyelesaikan">${icon("alert")}</button>` : ""}
            <button type="button" class="swap" data-claude-menu="${idx}" data-tip="Ganti / tukar akun Claude">${icon("swap")}</button>
          </div>
          <div class="meta">
            <span class="badge b-${st}">${STATE_TXT[st]}<span>${esc(extra)}</span></span>
            ${tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : ""}
            ${locked ? '<span class="badge b-locked">dikunci</span>' : ""}
            <span>${okN} ok${failN ? ` · ${failN} gagal` : ""}${rateStr}${avgStr}</span>
            ${totReq ? `<button type="button" class="stats-rst" data-claude-rst="${idx}" data-tip="Reset statistik akun ini">${icon("refresh")}</button>` : ""}
          </div>
          ${stats.last_note && failN ? `<div class="acct-note" title="${esc(stats.last_note)}">${esc(stats.last_note)}</div>` : ""}
          ${a.error && !a.logged_in ? `<div class="acct-note" title="${esc(a.error)}">${esc(a.error)}</div>` : ""}
        </div>
        <label class="switch sm" data-tip="Aktif/nonaktif di mode Auto"><input type="checkbox" ${a.enabled !== false ? "checked" : ""} data-claude-toggle="${idx}"/><span></span></label>
      </div>
      <div class="acct-effort-row">
        <span class="effort-lbl">${icon("sparkles")}<span>Effort &amp; Model</span></span>
        <div class="acct-effort-right">
          <button type="button" class="models-btn${mOpen ? " on" : ""}" data-claude-models="${idx}" data-tip="Lihat model Claude yang tersedia">
            <span>Model</span><span class="ef-chev">▾</span>
          </button>
          <button type="button" class="effort-btn ${efMeta.cls}${effortMenuAcct === `claude:${idx}` ? " effort-open" : ""}" data-act="effort-menu" data-prov="claude" data-i="${idx}" data-tip="Pilih tingkat penalaran default untuk akun ini">
            <i class="ef-dot"></i><span>${esc(efMeta.label)}</span><span class="ef-chev">▾</span>
          </button>
        </div>
      </div>
      ${mOpen ? `<div class="acct-models-drawer">
        <div class="amd-head">
          <span>Model Claude · ${esc(shownName)} (${chipIds.length})</span>
          <button type="button" class="amd-scan" data-claude-scan="${idx}" ${claudeProbing[idx] ? "disabled" : ""} data-tip="Cek ulang login &amp; model akun ini">${claudeProbing[idx] ? icon("loader", "spin") : icon("refresh")}<span>${claudeProbing[idx] ? "Scan…" : "Scan"}</span></button>
        </div>
        <div class="amd-grid">
          ${chipIds.length
            ? chipIds.map((id, i) => `<button type="button" class="amd-chip ok" style="--i:${i}" data-claude-copy="${esc(id)}" data-tip="Klik salin: ${esc(id)}"><i></i><span>${esc(id)}</span></button>`).join("")
            : `<div class="hint">Model tidak tersedia di akun Anda</div>`}
        </div>
        <div class="amd-foot">
          <code class="amd-ep">http://127.0.0.1:38480/v1</code>
          ${idx > 0 ? `<button type="button" class="mini-pill" data-claude-del="${idx}" data-tip="Hapus akun Claude ini dari Bridge">Hapus</button>` : ""}
        </div>
      </div>` : ""}
      <div class="acct-actions">
        <button type="button" data-claude-pin="${idx}" class="${locked ? "on" : ""}">${locked ? icon("sparkles") + "Auto" : icon("pin") + "Pakai"}</button>
        <button type="button" data-claude-open="${idx}">${icon("link")}Tab</button>
        <button type="button" data-claude-chats="${idx}" data-tip="Lihat daftar sesi chat Claude">${icon("chat")}Sesi</button>
        <button type="button" data-claude-scan="${idx}" ${claudeProbing[idx] ? "disabled" : ""} data-tip="Cek ulang sesi login & model Claude">${claudeProbing[idx] ? icon("loader", "spin") + "Cek…" : icon("refresh") + "Cek"}</button>
        <button type="button" data-claude-test="${idx}" ${claudeTesting[idx] ? "disabled" : ""}>${claudeTesting[idx] ? icon("loader", "spin") + "Tes…" : icon("flask") + "Tes"}</button>
        ${st === "limit" ? `<button type="button" data-claude-reset-cd="${idx}">${icon("rotate")}Reset</button>` : ""}
      </div>
      ${procBox}
      ${testBox}
    </section>`;
  }).join("");
  if (prevRing) wrap.prepend(prevRing);
  syncSpinners(wrap);
  syncAcctLockRing(!prevRing, "#claudeAccounts");
}

// one delegated handler for every Claude card / mode control (same actions as Gemini cards)
async function claudeAct(action, body = {}, okMsg = "") {
  try {
    const r = await api("/ext/action", { action, ...body });
    if (r && r.ok === false && r.error) toast(r.error);
    else if (okMsg) toast(okMsg);
    return r;
  } catch (e) {
    toast("Gagal: " + (e?.message || e));
    return null;
  } finally {
    if (typeof refresh === "function") await refresh();
  }
}

$("#claudeModeSeg")?.addEventListener("click", async (ev) => {
  const b = ev.target.closest("button[data-gmode]");
  if (!b) return;
  $("#claudeModeSeg").querySelectorAll("button[data-gmode]").forEach((x) => x.classList.toggle("active", x === b));
  syncModeThumb(false, "#claudeModeSeg");
  if (state?.claude) state.claude.mode = b.dataset.gmode;
  $("#claudeAccounts")?.querySelectorAll("section[data-claude-acct]").forEach((card) => {
    card.classList.toggle("locked", b.dataset.gmode === `u${card.dataset.claudeAcct}`);
  });
  syncAcctLockRing(false, "#claudeAccounts");
  await claudeAct("claude_mode", { mode: b.dataset.gmode }, b.dataset.gmode === "auto" ? "Mode Claude: Auto" : `Mode Claude: ${b.textContent.trim()}`);
});

$("#claudePresetSeg")?.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-gpreset]");
  if (!btn) return;
  const seg = $("#claudePresetSeg");
  seg.querySelectorAll("button[data-gpreset]").forEach((b) => b.classList.toggle("on", b === btn));
  syncPresetThumb(seg);
  claudePreset = btn.dataset.gpreset;
  const lbl = { coding: "Preset Claude: Coding Otonom", balanced: "Preset Claude: Seimbang", research: "Preset Claude: Riset Mendalam" }[claudePreset] || "Preset disimpan";
  setSettings({ claude_preset_mode: claudePreset }, lbl);
});

$("#claudeAccounts")?.addEventListener("change", async (ev) => {
  const cb = ev.target.closest("input[data-claude-toggle]");
  if (!cb) return;
  const idx = Number(cb.dataset.claudeToggle);
  await claudeAct("claude_toggle", { account: idx, enabled: cb.checked }, `Claude #${idx + 1} ${cb.checked ? "aktif" : "nonaktif"}`);
});

$("#claudePanel")?.addEventListener("click", async (ev) => {
  const ringEl = ev.target.closest("[data-claude-ring]");
  const b = ringEl || ev.target.closest("button");
  if (!b || b.disabled) return;
  const d = b.dataset;
  const accts = state?.claude?.accounts || [];
  if (d.claudeMenu !== undefined) return openClaudeAcctMenu(Number(d.claudeMenu), b);
  const fromMenu = !!b.closest(".claude-acct-menu");
  if (fromMenu) closeClaudeMenu(false);
  if (d.claudeAdd !== undefined) {
    const r = await claudeAct("claude_add_account", {}, "");
    if (r?.ok) toast(`Slot Claude #${Number(r.account) + 1} dibuat — login di jendela yang terbuka`);
    return;
  }
  if (d.claudeSwapWith !== undefined) {
    const a1 = Number(d.claudeSwap), a2 = Number(d.claudeSwapWith);
    const cur = accts.map((x) => Number(x.index));
    const p1 = cur.indexOf(a1), p2 = cur.indexOf(a2);
    if (p1 < 0 || p2 < 0) return;
    [cur[p1], cur[p2]] = [cur[p2], cur[p1]];
    return claudeAct("claude_reorder", { slots: cur }, "Posisi akun Claude ditukar");
  }
  if (d.claudeRing !== undefined || d.claudeScan !== undefined) {
    const idx = Number(d.claudeRing ?? d.claudeScan);
    if (claudeProbing[idx]) return;
    claudeProbing[idx] = true;
    renderClaudePanel();
    try {
      const r = await api("/ext/action", { action: "claude_refresh", account: idx });
      toast(r?.ok ? `Claude #${idx + 1}: ${r.email || r.name || "Siap"}${r.tier ? ` (${String(r.tier).toUpperCase()})` : ""}` : (r?.error || "Belum login"));
    } catch (e) { toast("Gagal cek: " + (e?.message || e)); }
    finally { delete claudeProbing[idx]; renderClaudePanel(); if (typeof refresh === "function") await refresh(); }
    return;
  }
  if (d.claudePin !== undefined) {
    const idx = Number(d.claudePin);
    const next = String(state?.claude?.mode || "auto") === `u${idx}` ? "auto" : `u${idx}`;
    if (state?.claude) state.claude.mode = next;
    $("#claudeAccounts")?.querySelectorAll("section[data-claude-acct]").forEach((card) => {
      card.classList.toggle("locked", next === `u${card.dataset.claudeAcct}`);
    });
    $("#claudeModeSeg")?.querySelectorAll("button[data-gmode]").forEach((x) => x.classList.toggle("active", x.dataset.gmode === next));
    syncModeThumb(false, "#claudeModeSeg");
    syncAcctLockRing(false, "#claudeAccounts");
    return claudeAct("claude_mode", { mode: next }, next === "auto" ? "Mode Claude kembali ke Auto" : `Semua job Claude dikunci ke #${idx + 1}`);
  }
  if (d.claudeOpen !== undefined) return claudeAct("claude_open", { account: Number(d.claudeOpen) }, `Tab Claude #${Number(d.claudeOpen) + 1} dibuka`);
  if (d.claudeChats !== undefined) return openChats(Number(d.claudeChats), "claude");
  if (d.claudeStop !== undefined) return claudeAct("claude_stop", { account: Number(d.claudeStop) }, "Proses Claude dihentikan");
  if (d.claudeRst !== undefined) return claudeAct("claude_reset_stats", { account: Number(d.claudeRst) }, "Statistik akun direset");
  if (d.claudeResetCd !== undefined) return claudeAct("claude_reset_cooldown", { account: Number(d.claudeResetCd) }, "Jeda limit direset");
  if (d.claudeDel !== undefined) {
    openClaudeModelsAcct = null;
    return claudeAct("claude_remove_account", { account: Number(d.claudeDel) }, `Akun Claude #${Number(d.claudeDel) + 1} dihapus`);
  }
  if (d.claudeUp !== undefined) {
    const idx = Number(d.claudeUp);
    const cur = accts.map((x) => Number(x.index));
    const pos = cur.indexOf(idx);
    if (pos > 0) {
      [cur[pos - 1], cur[pos]] = [cur[pos], cur[pos - 1]];
      return claudeAct("claude_reorder", { slots: cur }, "Urutan akun Claude diperbarui");
    }
    return;
  }
  if (d.claudeModels !== undefined) {
    const idx = Number(d.claudeModels);
    if (openClaudeModelsAcct === idx) {
      const drw = b.closest(".card")?.querySelector(".acct-models-drawer");
      if (drw) {
        drw.classList.add("closing");
        b.classList.remove("on");
        setTimeout(() => { openClaudeModelsAcct = null; renderClaudePanel(); }, 150);
        return;
      }
      openClaudeModelsAcct = null;
    } else {
      openClaudeModelsAcct = idx;
    }
    return renderClaudePanel();
  }
  if (d.claudeCopy !== undefined) {
    try { await navigator.clipboard.writeText(d.claudeCopy); } catch (_) {}
    b.classList.add("copied");
    toast(`Disalin: ${d.claudeCopy}`);
    setTimeout(() => b.classList.remove("copied"), 1100);
    return;
  }
  if (d.claudeCloseTest !== undefined) {
    delete claudeTestResults[Number(d.claudeCloseTest)];
    return renderClaudePanel();
  }
  if (d.claudeTest !== undefined) {
    const idx = Number(d.claudeTest);
    claudeTesting[idx] = true;
    renderClaudePanel();
    try {
      const r = await api("/ext/action", { action: "claude_test", account: idx });
      claudeTestResults[idx] = { ok: !!r?.ok, dt: r?.dt || 0, reply: r?.reply || "", error: r?.error || "" };
      toast(r?.ok ? `Tes Claude #${idx + 1} OK (${r.dt}d)` : `Tes Claude #${idx + 1} gagal: ${r?.error || "error"}`);
    } catch (e) {
      claudeTestResults[idx] = { ok: false, dt: 0, error: e?.message || String(e) };
    } finally {
      delete claudeTesting[idx];
      renderClaudePanel();
      if (typeof refresh === "function") await refresh();
    }
  }
});

$("#claudeAutoBtn")?.addEventListener("click", async () => {
  await api("/ext/action", { action: "claude_mode", mode: "auto" });
  if (typeof refresh === "function") await refresh();
  toast("Rotasi Claude diatur ke Auto");
});

// ---------- Claude account menus (same look & flow as the Gemini add / switch menus)
let claudeMenu = null; // { kind: "add" } | { kind: "acct", idx }

function closeClaudeMenu(rerender = true) {
  document.querySelectorAll(".acct-menu.claude-acct-menu").forEach((m) => m.remove());
  document.querySelectorAll("#claudePanel .card.menu-open").forEach((c) => c.classList.remove("menu-open"));
  const was = claudeMenu;
  claudeMenu = null;
  if (was && rerender) { lastClaudeAcctsKey = ""; renderClaudePanel(); }
}

function claudeMenuAvatar(a) {
  const tier = tierOf(a);
  return `<span class="mi-av${tier ? ` tier-${tier.id}` : ""}">${avatarContent(a.photo, esc((a.email || a.name || "G")[0].toUpperCase()))}</span>`;
}
function claudeMenuName(a) {
  const tier = tierOf(a);
  const nm = a.email ? displayEmail(a.email) : `Slot Claude #${Number(a.index || 0) + 1}`;
  return `<span class="mi-top"><b>${esc(nm)}</b>${tier ? `<span class="tier-pill tier-${tier.id}">${tier.label}</span>` : ""}</span>`;
}

function openClaudeAddMenu() {
  const accts = state?.claude?.accounts || [];
  const wasOpen = claudeMenu?.kind === "add";
  closeClaudeMenu(false);
  if (wasOpen) return;
  const card = $("#claudeModeCard");
  if (!card) return;
  claudeMenu = { kind: "add" };
  card.classList.add("menu-open");
  const pending = accts.filter((a) => !a.logged_in);
  const canAdd = accts.length < 5;
  const m = document.createElement("div");
  m.className = "acct-menu add-acct-menu claude-acct-menu";
  m.innerHTML = `<div class="menu-title">Tambah akun ke slot (${accts.length}/5 aktif)</div>` +
    pending.map((a) => `<button class="menu-item" data-claude-open="${Number(a.index || 0)}">
        ${claudeMenuAvatar(a)}
        <span class="mi-txt">${claudeMenuName(a)}<small>belum login — klik untuk login</small></span>
        <span class="mi-add-slot">Login</span>
      </button>`).join("") +
    (pending.length ? `<div class="menu-sep"></div>` : "") +
    (canAdd
      ? `<button class="menu-item add" data-claude-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Login akun Claude baru…</b><small>tambah akun hingga maksimal 5 akun</small></span></button>`
      : `<div class="menu-empty">Sudah penuh 5/5 akun aktif. Hapus salah satu dulu jika ingin mengganti.</div>`);
  card.appendChild(m);
}

function openClaudeAcctMenu(idx, anchor) {
  const accts = state?.claude?.accounts || [];
  const wasSame = claudeMenu?.kind === "acct" && claudeMenu.idx === idx;
  closeClaudeMenu(false);
  if (wasSame) { lastClaudeAcctsKey = ""; renderClaudePanel(); return; }
  const card = anchor.closest(".card");
  if (!card) return;
  claudeMenu = { kind: "acct", idx };
  card.classList.add("menu-open");
  const m = document.createElement("div");
  m.className = "acct-menu claude-acct-menu";
  m.innerHTML = `<div class="menu-title">Pilih atau ganti akun…</div>` +
    accts.map((a) => {
      const ai = Number(a.index || 0);
      const isCur = ai === idx;
      const sub = isCur ? "sedang dipakai di slot ini" : `tukar posisi dengan ${claudeShort(a)}${a.logged_in ? "" : " (belum login)"}`;
      return `<button class="menu-item ${isCur ? "cur" : ""}" ${isCur ? "disabled" : `data-claude-swap="${idx}" data-claude-swap-with="${ai}"`}>
        ${claudeMenuAvatar(a)}
        <span class="mi-txt">${claudeMenuName(a)}<small>${esc(sub)}</small></span>
        ${isCur ? icon("check", "mi-check") : ""}
      </button>`;
    }).join("") +
    `<div class="menu-sep"></div>` +
    `<button class="menu-item" data-claude-open="${idx}"><span class="mi-av">${icon("link")}</span><span class="mi-txt"><b>Login / ganti akun di slot ini</b><small>buka jendela Claude untuk login akun lain</small></span></button>` +
    (accts.length < 5 ? `<button class="menu-item add" data-claude-add="1"><span class="mi-av">${icon("plus")}</span><span class="mi-txt"><b>Tambah akun Claude</b><small>login akun baru di aplikasi</small></span></button>` : "") +
    (idx > 0 ? `<button class="menu-item danger" data-claude-del="${idx}"><span class="mi-av">${icon("trash")}</span><span class="mi-txt"><b>Hapus akun ini</b><small>copot dari daftar Bridge</small></span></button>` : "");
  card.appendChild(m);
}

$("#claudeAddBtn")?.addEventListener("click", (ev) => {
  ev.stopPropagation();
  openClaudeAddMenu();
});

document.addEventListener("click", (ev) => {
  if (!claudeMenu) return;
  if (ev.target.closest(".claude-acct-menu, [data-claude-menu], #claudeAddBtn")) return;
  closeClaudeMenu();
});

// Claude cards: same click-and-hold vertical drag reorder as the Gemini cards
initAccountDrag({
  wrap: "#claudeAccounts",
  card: "section.card.acct-card[data-claude-acct]",
  idOf: (c) => Number(c.dataset.claudeAcct),
  menuOpen: () => !!claudeMenu || String(effortMenuAcct || "").startsWith("claude:"),
  count: () => (state?.claude?.accounts || []).length,
  hold: (ms) => { claudeHoldUntil = Date.now() + ms; },
  onDone: async (newSlots) => {
    if (state?.claude?.accounts?.length) {
      const byIdx = new Map(state.claude.accounts.map((a) => [Number(a.index), a]));
      const re = newSlots.map((i) => byIdx.get(i)).filter(Boolean);
      if (re.length === newSlots.length) state.claude.accounts = re;
    }
    lastClaudeAcctsKey = "";
    await claudeAct("claude_reorder", { slots: newSlots }, "Urutan akun Claude diperbarui");
  },
});

applyProviderTab(activeProvider);

// Subtle Web Audio UI click & logo animation sound effects
function playUiSound(kind = "tap") {
  try {
    if (localStorage.getItem("gwb_ui_sound") === "0") return;
    if (state?.settings?.done_sound === false && state?.settings?.boot_sound === false) return;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    const ctx = window.__gwbUiAc || (window.__gwbUiAc = new AC());
    if (ctx.state === "suspended") ctx.resume().catch(() => {});
    const t0 = ctx.currentTime + 0.005;
    const lpf = ctx.createBiquadFilter();
    lpf.type = "lowpass";
    lpf.frequency.setValueAtTime(kind === "logo" ? 3600 : 2400, t0);
    lpf.connect(ctx.destination);
    const softNote = (freq, dur, vol, delay = 0) => {
      const s = t0 + delay;
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.type = "sine";
      o.frequency.setValueAtTime(freq, s);
      g.gain.setValueAtTime(0.0001, s);
      g.gain.linearRampToValueAtTime(vol, s + 0.004);
      g.gain.exponentialRampToValueAtTime(0.0001, s + dur);
      o.connect(g); g.connect(lpf);
      o.start(s); o.stop(s + dur + 0.015);
    };
    if (kind === "logo") {
      softNote(523.25, 0.22, 0.045, 0);
      softNote(659.25, 0.26, 0.04, 0.05);
      softNote(783.99, 0.30, 0.035, 0.10);
      softNote(1046.50, 0.34, 0.025, 0.15);
    } else if (kind === "tab") {
      softNote(659.25, 0.045, 0.022, 0);
      softNote(880.00, 0.055, 0.018, 0.022);
    } else if (kind === "toggle") {
      softNote(587.33, 0.036, 0.022, 0);
      softNote(783.99, 0.045, 0.018, 0.018);
    } else {
      softNote(987.77, 0.026, 0.018, 0);
    }
  } catch (_) {}
}

// Universal click ripple + spring pop feedback + click/logo sound effects
document.addEventListener("pointerdown", (ev) => {
  if (ev.button !== 0) return;
  const sw = ev.target.closest("label.switch");
  if (sw) { playUiSound("toggle"); return; }
  const btn = ev.target.closest("button, .qring");
  if (!btn || btn.disabled) return;
  if (btn.classList.contains("logo-btn")) playUiSound("logo");
  else if (btn.classList.contains("ptab") || btn.classList.contains("models-btn") || btn.classList.contains("effort-btn")) playUiSound("tab");
  else playUiSound("tap");
  const rect = btn.getBoundingClientRect();
  if (rect.width < 4 || rect.height < 4) return;
  if (!btn.classList.contains("qring") && getComputedStyle(btn).position === "static") {
    btn.style.position = "relative";
  }
  const sz = Math.max(rect.width, rect.height);
  const rip = document.createElement("span");
  rip.className = "gwb-ripple";
  rip.style.width = `${sz}px`;
  rip.style.height = `${sz}px`;
  rip.style.left = `${ev.clientX - rect.left}px`;
  rip.style.top = `${ev.clientY - rect.top}px`;
  btn.appendChild(rip);
  rip.addEventListener("animationend", () => rip.remove(), { once: true });
  setTimeout(() => rip.remove(), 550);
  if (!btn.classList.contains("logo-btn") && !btn.classList.contains("qring")) {
    btn.classList.remove("btn-pop");
    void btn.offsetWidth;
    btn.classList.add("btn-pop");
    setTimeout(() => btn.classList.remove("btn-pop"), 340);
  }
});

// ---- "Tes edit file": make this provider's AI edit a sample file through tools, then verify (server edit_test)
const editTesting = {};
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest?.("[data-edittest]");
  if (!btn || btn.disabled) return;
  const model = btn.dataset.edittest;
  if (editTesting[model]) return;
  editTesting[model] = true;
  const resEl = document.querySelector(`[data-edittest-res="${model}"]`);
  const label = btn.textContent;
  btn.disabled = true;
  btn.innerHTML = icon("loader", "spin") + "Menguji…";
  if (resEl) { resEl.className = "edittest-res run"; resEl.textContent = "AI sedang mengedit file contoh…"; }
  try {
    const signal = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(480000) : null;
    const r = await api("/ext/action", { action: "edit_test", model }, signal);
    const who = (r?.providers || []).map((p) => ({ gemini: "Gemini", chatgpt: "ChatGPT", claude: "Claude" }[p] || p)).join(" + ") || "-";
    const tools = (r?.tools || []).join(", ") || "tanpa tool";
    if (r?.ok) {
      if (resEl) { resEl.className = "edittest-res ok"; resEl.textContent = `Berhasil · ${r.secs} dtk · ${who}`; resEl.dataset.tip = `Tool dipakai: ${tools}\n${r.final || ""}`; }
      toast(`Tes edit ${model}: berhasil (${who}, ${r.secs} dtk)`);
    } else {
      const why = r?.error || r?.verify || "file tidak berubah sesuai tugas";
      if (resEl) { resEl.className = "edittest-res fail"; resEl.textContent = `Gagal · ${why}`.slice(0, 90); resEl.dataset.tip = `Tool dipakai: ${tools}\n${why}\n${r?.final || ""}`; }
      toast(`Tes edit ${model}: gagal`);
    }
  } catch (e) {
    if (resEl) { resEl.className = "edittest-res fail"; resEl.textContent = "Gagal · " + String(e?.message || e).slice(0, 70); }
  } finally {
    delete editTesting[model];
    btn.disabled = false;
    btn.textContent = label;
  }
});

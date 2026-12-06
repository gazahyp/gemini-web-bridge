// id of this service-worker instance: server fails in-flight jobs when it changes (reload/crash)
const BOOT = (self.crypto?.randomUUID?.() || String(Math.random()));
// Gemini Web Bridge — background service worker.
// Long-polls the local bridge for jobs and runs each one in the Gemini tab of the requested Google account (/u/N/).
const BRIDGE = "http://127.0.0.1:38480";
let polling = false;
const chains = {}; // account -> promise chain (one job at a time per account)
const busyAccounts = new Set();

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function tabUrl(t) {
  return String(t?.url || t?.pendingUrl || "");
}

function explicitAccountOfUrl(url) {
  const u = String(url || "");
  let m = /gemini\.google\.com\/u\/(\d+)(?:\/|$|\?)/.exec(u);
  if (m) return Number(m[1]);
  if (u.includes("accounts.google.com")) {
    m = /(?:%2Fu%2F|\/u\/)(\d+)(?:%2F|\/|$)/.exec(u);
    if (m) return Number(m[1]);
    m = /[?&]authuser=(\d+)/.exec(u);
    if (m) return Number(m[1]);
  }
  return null;
}

function accountOfUrl(url) {
  const n = explicitAccountOfUrl(url);
  return n !== null ? n : 0;
}

function isGeminiUrl(url) {
  return /^https:\/\/gemini\.google\.com\//i.test(String(url || ""));
}

function appUrl(account) {
  return `https://gemini.google.com/u/${account}/app`;
}

async function geminiTabs() {
  const all = await chrome.tabs.query({});
  return all.filter((t) => isGeminiUrl(tabUrl(t)));
}

async function findTab(account) {
  const all = await chrome.tabs.query({});
  const gemTabs = all.filter((t) => isGeminiUrl(tabUrl(t)));
  const { botTabs = {} } = await chrome.storage.session.get("botTabs");
  const taggedId = botTabs[account];
  if (taggedId) {
    const tagged = all.find((x) => x.id === taggedId);
    if (tagged) {
      const explicit = explicitAccountOfUrl(tabUrl(tagged));
      if (isGeminiUrl(tabUrl(tagged)) && (explicit === null || explicit === account)) {
        return tagged;
      }
      if (explicit === account) return tagged;
    }
  }
  const urlMatch = gemTabs.find((x) => explicitAccountOfUrl(tabUrl(x)) === account);
  if (urlMatch) return urlMatch;
  const loginMatch = all.find((x) => explicitAccountOfUrl(tabUrl(x)) === account);
  if (loginMatch) return loginMatch;

  let expectedEmail = "";
  try {
    const st = await fetch(BRIDGE + "/status").then((r) => r.json());
    const row = (st?.accounts || []).find((a) => Number(a.index) === Number(account));
    expectedEmail = String(row?.email || "").toLowerCase();
  } catch (_) {}

  for (const t of gemTabs) {
    if (t.discarded) continue;
    const explicit = explicitAccountOfUrl(tabUrl(t));
    if (explicit !== null && explicit !== account) continue;
    const info = await ensureContent(t.id).catch(() => null);
    if (!info) continue;
    if (expectedEmail && info.email && info.email.toLowerCase() === expectedEmail) return t;
    if (Number(info.account) === Number(account)) return t;
  }
  return null;
}

async function waitTabComplete(tabId, timeout = 30000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    const t = await chrome.tabs.get(tabId).catch(() => null);
    if (!t) throw new Error("tab tertutup");
    if (t.status === "complete") return t;
    await sleep(300);
  }
  throw new Error("tab Gemini lama loading");
}

async function pingContent(tabId, timeout = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    const r = await ensureContent(tabId);
    if (r?.ready) return r;
    await sleep(400);
  }
  throw new Error("content script Gemini tidak siap (reload tab?)");
}

async function prepareTab(account, chatUrl, newChat, pinTabs = true, activate = false) {
  let tab = await findTab(account);
  const target = chatUrl || appUrl(account);
  if (!tab) {
    tab = await chrome.tabs.create({ url: target, active: activate, pinned: pinTabs });
  } else {
    if (activate && !tab.active) await chrome.tabs.update(tab.id, { active: true }).catch(() => {});
    if (newChat || (chatUrl && tab.url.split("?")[0] !== chatUrl.split("?")[0])) {
      await chrome.tabs.update(tab.id, { url: target });
      await sleep(800);
    }
  }
  const { botTabs = {} } = await chrome.storage.session.get("botTabs");
  botTabs[account] = tab.id;
  await chrome.storage.session.set({ botTabs });
  await waitTabComplete(tab.id);
  const info = await pingContent(tab.id);
  if (info.account !== account) throw new Error(`tab mendarat di akun u${info.account}, bukan u${account} (akun belum login?)`);
  if (info.signedOut) throw new Error(`akun u${account} belum login di Gemini`);
  return tab;
}

function trace(id, step) { postJSON("/ext/trace", { id, step, boot: BOOT.slice(0, 6) }).catch(() => {}); }
async function postJSON(path, body) {
  const sig = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(12000) : undefined;
  return fetch(BRIDGE + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: sig });
}

function abToBase64(buf) {
  const bytes = new Uint8Array(buf);
  const chunk = 0x4000;
  let bin = "";
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

async function resolveOutboundMedia(items) {
  if (!Array.isArray(items) || !items.length) return [];
  const out = [];
  for (const it of items) {
    if (!it) continue;
    if (it.data) { out.push(it); continue; }
    if (it.url) {
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          const sig = typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(25000) : undefined;
          const r = await fetch(it.url, { credentials: "include", signal: sig });
          if (r.ok) {
            const buf = await r.arrayBuffer();
            if (buf.byteLength > 0 && buf.byteLength <= 40 * 1024 * 1024) {
              const ct = (r.headers.get("content-type") || "").split(";")[0].trim();
              const cd = r.headers.get("content-disposition") || "";
              const mFn = /filename\*?=(?:UTF-8''|"?)([^";\n]+)/i.exec(cd);
              out.push({
                ...it,
                mime: ct || it.mime || "",
                name: mFn ? decodeURIComponent(mFn[1].replace(/"/g, "")) : it.name,
                data: abToBase64(buf),
              });
              break;
            }
          }
        } catch (e) {
          if (attempt === 1) console.log("[bridge] fetch media gagal:", it.url.slice(0, 80), e?.message);
        }
        if (attempt === 1) out.push(it);
      }
    }
  }
  return out;
}

async function runJob(job) {
  const res = { id: job.id, ok: false };
  let tab = null;
  busyAccounts.add(job.account);
  try {
    if (job.kind === "reload") {
      // reload extension + every Gemini tab so new content.js is used
      await postJSON("/ext/result", { id: job.id, ok: true, reloading: true }).catch(() => {});
      const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
      setTimeout(() => { for (const t of tabs) chrome.tabs.reload(t.id); chrome.runtime.reload(); }, 300);
      return;
    }
    trace(job.id, "prepareTab mulai");
    tab = await prepareTab(job.account, job.chatUrl, (job.kind === "modes" || job.kind === "chats" || job.kind === "delchats") ? false : job.newChat, job.pinTabs !== false, job.kind === "run");
    trace(job.id, `tab siap ${tab.id} ${tab.url || ""}`);
    const msg = job.kind === "modes"
      ? { type: "GWB_MODES" }
      : job.kind === "chats" ? { type: "GWB_CHATS", limit: job.limit || 200 }
      : job.kind === "delchats" ? { type: "GWB_DELCHATS", cids: job.cids || [] }
      : { type: "GWB_RUN", id: job.id, text: job.text, mode: job.mode || null, images: job.images || [], noThoughtMs: job.noThoughtMs || 0 };
    let out;
    for (let k = 0; ; k++) {
      try {
        trace(job.id, `kirim ke content (coba ${k + 1}, imgs=${msg.images?.length ?? "undef"})`);
        out = await chrome.tabs.sendMessage(tab.id, msg);
        trace(job.id, `content selesai ok=${out?.ok}`);
        break;
      } catch (e) {
        // tab still loading / navigated (fresh Brave start): wait, re-inject, retry
        const m = String(e?.message || e);
        if (k >= 3 || !/message channel closed|Receiving end does not exist|Could not establish connection/i.test(m)) throw e;
        await sleep(3000);
        await waitTabComplete(tab.id).catch(() => {});
        await ensureContent(tab.id);
        await pingContent(tab.id).catch(() => {});
      }
    }
    Object.assign(res, out || { error: "tidak ada respons dari tab" });
    if (Array.isArray(res.media) && res.media.length) {
      res.media = await resolveOutboundMedia(res.media);
    }
  } catch (e) {
    res.error = String(e?.message || e);
  } finally {
    busyAccounts.delete(job.account);
  }
  try {
    await postJSON("/ext/result", res);
  } catch (_) {
    await sleep(400);
    await postJSON("/ext/result", res).catch(() => {});
  }
  if (job.kind === "run" && job.lowRam && tab) {
    // keep only 1 idle Gemini tab open to save RAM
    const all = await geminiTabs();
    for (const t of all) {
      if (t.id !== tab.id && !busyAccounts.has(accountOfUrl(t.url))) {
        await chrome.tabs.remove(t.id).catch(() => {});
      }
    }
  }
}

async function ensureContent(tabId) {
  try {
    return await chrome.tabs.sendMessage(tabId, { type: "GWB_PING" });
  } catch (_) {
    // tab opened before the extension (re)loaded -> inject content script now
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
      await sleep(300);
      return await chrome.tabs.sendMessage(tabId, { type: "GWB_PING" });
    } catch (e) {
      return null;
    }
  }
}

// All Google accounts signed in to this browser profile, in authuser order.
async function googleAccounts() {
  try {
    const r = await fetch("https://accounts.google.com/ListAccounts?gpsia=1&source=ChromiumBrowser&json=standard", { credentials: "include" });
    if (!r.ok) return [];
    const txt = await r.text();
    const arrStart = txt.indexOf("[");
    if (arrStart < 0) return [];
    const data = JSON.parse(txt.slice(arrStart));
    const list = Array.isArray(data?.[1]) ? data[1] : [];
    const out = list
      .filter((e) => Array.isArray(e) && typeof e[3] === "string" && e[3].includes("@"))
      .map((e, pos) => ({ index: pos, email: e[3], name: e[2] || "", photo: e[4] || "", signedOut: e[9] === 0 }));
    // newer formats carry the authuser index at e[7]; use it when it is consistent
    const idx = list.filter((e) => Array.isArray(e) && typeof e[3] === "string").map((e) => e[7]);
    if (idx.length === out.length && idx.every((v) => Number.isInteger(v)) && new Set(idx).size === idx.length) {
      out.forEach((o, k) => (o.index = idx[k]));
    }
    return out;
  } catch (e) {
    console.log("[bridge] ListAccounts gagal:", e.message);
    return [];
  }
}

async function register() {
  const tabs = await geminiTabs();
  const out = [];
  for (const t of tabs) {
    if (t.discarded) continue;
    const r = await ensureContent(t.id);
    if (r?.ready && !r.signedOut) {
      const row = { account: r.account, email: r.email, url: t.url };
      // quota every ~2 min per account
      const key = `q${r.account}`;
      const cached = (await chrome.storage.session.get(key))[key];
      const resetPassed = (cached?.q?.items || []).some((it) => it?.reset && Date.now() >= it.reset * 1000 + 5000);
      if (!cached || resetPassed || Date.now() - cached.ts > 120000) {
        try {
          const q = await chrome.tabs.sendMessage(t.id, { type: "GWB_QUOTA" });
          if (q) await chrome.storage.session.set({ [key]: { ts: Date.now(), q } });
          row.quota = q;
        } catch (_) {}
      } else row.quota = cached.q;
      out.push(row);
    }
  }
  let google_accounts = [];
  const { acctCache } = await chrome.storage.session.get("acctCache");
  if (acctCache && Date.now() - acctCache.ts < 60000 && acctCache.list.length) {
    google_accounts = acctCache.list;
  } else {
    // ask a live Gemini tab (first-party cookies) to enumerate /u/N/ accounts
    for (const t of tabs) {
      if (t.discarded) continue;
      try {
        const list = await chrome.tabs.sendMessage(t.id, { type: "GWB_ACCOUNTS" });
        if (Array.isArray(list) && list.length) { google_accounts = list; break; }
      } catch (_) {}
    }
    if (!google_accounts.length) google_accounts = await googleAccounts();
    if (google_accounts.length) await chrome.storage.session.set({ acctCache: { ts: Date.now(), list: google_accounts } });
  }
  await postJSON("/ext/register?bot=1", { tabs: out, google_accounts, boot: BOOT }).catch(() => {});
}

async function closeAccountTab(a) {
  const { botTabs = {} } = await chrome.storage.session.get("botTabs");
  const id = botTabs[a];
  if (id) {
    await chrome.tabs.remove(id).catch(() => {});
    delete botTabs[a];
    await chrome.storage.session.set({ botTabs });
  }
}

async function runCmd(job) {
  const res = { id: job.id, ok: false };
  try {
    switch (job.cmd) {
      case "GWB_REGISTER":
        if (job.fresh) await chrome.storage.session.remove("acctCache");
        await register();
        res.ok = true;
        break;
      case "GWB_OPEN":
        await openAccount(job.account, job.focus, true, job.url || null);
        res.ok = true;
        break;
      case "GWB_SWAP":
        if (job.from !== undefined && job.from !== null) await closeAccountTab(job.from);
        await openAccount(job.to, false);
        setTimeout(register, 4000);
        res.ok = true;
        break;
      case "GWB_ADD_ACCOUNT":
        await chrome.tabs.create({ url: "https://accounts.google.com/AddSession?continue=https%3A%2F%2Fgemini.google.com%2Fapp", active: true });
        res.ok = true;
        break;
      case "GWB_STOP": {
        const t = await findTab(job.account);
        if (t) {
          await chrome.tabs.sendMessage(t.id, { type: "GWB_STOP" }).catch(() => {});
        }
        res.ok = true;
        break;
      }
      case "GWB_OPEN_ALL": {
        const st = await fetch(BRIDGE + "/status").then((r) => r.json()).catch(() => null);
        for (const a of st?.settings?.slots || [0, 1, 2]) await openAccount(a, false);
        setTimeout(register, 4000);
        res.ok = true;
        break;
      }
      default:
        res.error = "unknown cmd: " + job.cmd;
    }
  } catch (e) {
    res.error = String(e?.message || e);
  }
  await postJSON("/ext/result", res).catch(() => {});
}

async function openInitialTabs() {
  const st = await fetch(BRIDGE + "/status").then((r) => r.json()).catch(() => null);
  const sl = st?.settings?.slots || [0];
  const lowRam = st?.settings?.low_ram !== false;
  const targets = lowRam ? [sl[0] ?? 0] : sl;
  for (const a of targets) await openAccount(a, false).catch(() => {});
}

async function ensureBotProfile() {
  const helloTabs = await chrome.tabs.query({ url: BRIDGE + "/bot-hello*" }).catch(() => []);
  if (helloTabs.length > 0) {
    await chrome.storage.local.set({ isBotProfile: true });
    // ensure at least one Gemini slot tab exists BEFORE closing /bot-hello so headless browser stays open
    const existing = await geminiTabs();
    if (existing.length === 0) await openInitialTabs();
    for (const t of helloTabs) await chrome.tabs.remove(t.id).catch(() => {});
    return true;
  }
  const { isBotProfile = false } = await chrome.storage.local.get("isBotProfile");
  return !!isBotProfile;
}

chrome.tabs.onUpdated.addListener((_id, info) => {
  if (info.url && info.url.startsWith(BRIDGE + "/bot-hello")) {
    ensureBotProfile().then((ok) => { if (ok) pollLoop(); });
  }
});

async function pollLoop() {
  if (polling) return;
  polling = true;
  let lastReg = 0;
  try {
    if (!(await ensureBotProfile())) {
      console.log("[bridge] bukan profil bot khusus, ekstensi idle");
      return;
    }
    if ((await geminiTabs()).length === 0) {
      await openInitialTabs();
      await sleep(3000);
    }
    while (true) {
      chrome.runtime.getPlatformInfo(() => {}); // keep service worker alive
      if (Date.now() - lastReg > 30000) { lastReg = Date.now(); register(); }
      let data = null;
      try {
        const r = await fetch(BRIDGE + "/ext/poll?bot=1&boot=" + BOOT);
        data = await r.json();
      } catch (_) {
        await sleep(5000);
        continue;
      }
      const job = data?.job;
      if (job) {
        postJSON("/ext/ack?bot=1", { id: job.id, boot: BOOT }).catch(() => {});
        if (job.kind === "cmd") {
          runCmd(job).catch(() => {});
        } else {
          const a = job.account;
          chains[a] = (chains[a] || Promise.resolve()).then(() => Promise.race([runJob(job), sleep(600000)])).catch(() => {});
        }
      }
    }
  } finally {
    polling = false;
  }
}

chrome.alarms.create("gwb-keepalive", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => pollLoop());
chrome.runtime.onStartup.addListener(() => pollLoop());
chrome.runtime.onInstalled.addListener(() => pollLoop());
async function openAccount(a, focus, pinned = true, targetUrl = null) {
  const desired = targetUrl && /gemini\.google\.com/i.test(targetUrl) ? targetUrl : appUrl(a);
  const hasChatTarget = /\/app\/[0-9a-f]{8,}/i.test(desired);
  let tab = await findTab(a);
  if (!tab) {
    const all = await chrome.tabs.query({});
    const blank = all.find((t) => /^(about:blank|chrome:\/\/newtab\/?|brave:\/\/newtab\/?)$/i.test(tabUrl(t)));
    if (blank) {
      tab = await chrome.tabs.update(blank.id, { url: desired, active: !!focus, pinned });
    } else {
      tab = await chrome.tabs.create({ url: desired, active: !!focus, pinned });
    }
  } else if (focus) {
    const upd = { active: true };
    if (hasChatTarget && tabUrl(tab).split("?")[0] !== desired.split("?")[0]) upd.url = desired;
    await chrome.tabs.update(tab.id, upd);
    try {
      const win = await chrome.windows.get(tab.windowId);
      await chrome.windows.update(tab.windowId, {
        focused: true,
        ...(win?.state === "minimized" ? { state: "normal" } : {}),
      });
    } catch (_) {
      await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
    }
  }
  const { botTabs = {} } = await chrome.storage.session.get("botTabs");
  botTabs[a] = tab.id;
  await chrome.storage.session.set({ botTabs });
  return tab;
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg?.type === "GWB_HELLO") { pollLoop(); }
  if (msg?.type === "GWB_REGISTER") { if (msg.fresh) chrome.storage.session.remove("acctCache").then(register); else register(); }
  if (msg?.type === "GWB_OPEN") openAccount(msg.account, msg.focus, true, msg.url || null);
  if (msg?.type === "GWB_SWAP") (async () => {
    if (msg.from !== undefined && msg.from !== null) await closeAccountTab(msg.from);
    await openAccount(msg.to, false);
    setTimeout(register, 6000);
  })();
  if (msg?.type === "GWB_ADD_ACCOUNT") chrome.tabs.create({ url: "https://accounts.google.com/AddSession?continue=https%3A%2F%2Fgemini.google.com%2Fapp", active: true });
  if (msg?.type === "GWB_OPEN_ALL") (async () => {
    const st = await fetch(BRIDGE + "/status").then((r) => r.json()).catch(() => null);
    for (const a of st?.settings?.slots || [0, 1, 2]) await openAccount(a, false);
    setTimeout(register, 6000);
  })();
});
pollLoop();

chrome.runtime.onMessage.addListener((m, _s, reply) => {
  if (m?.type === "GWB_TRACE") trace(m.id, m.step);
  if (m?.type === "GWB_SLEEP") { setTimeout(() => reply(true), Math.min(Number(m.ms) || 0, 30000)); return true; }
});

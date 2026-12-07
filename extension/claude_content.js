// Gemini Web Bridge — Claude Web (claude.ai) WebView2 DOM Adapter
// Implements the same window.__gwbWvHandle(msg) contract as chatgpt_content.js.
(() => {
  // only on Claude pages: on other pages this would replace their handler
  if (!/(^|\.)claude\.ai$/i.test(location.hostname)) return;
  if (window.__gwbClaudeInstalled) return;
  window.__gwbClaudeInstalled = true;

  // Claude Free has no usage endpoint data; its only plan-limit signal is the `message_limit` event in the
  // completion stream (and the 429 body once the limit is hit). Tee those responses and keep the latest one.
  (function hookLimitStream() {
    if (window.__gwbLimitHooked || typeof window.fetch !== "function") return;
    window.__gwbLimitHooked = true;
    const orig = window.fetch;
    const keep = (ml) => { if (ml && typeof ml === "object") window.__gwbClaudeLimit = { at: Date.now(), data: ml }; };
    const parseObj = (o) => {
      if (!o || typeof o !== "object") return;
      if (o.message_limit) return keep(o.message_limit);
      if (o.type === "message_limit") return keep(o);
      const em = o.error?.message;
      if (typeof em === "string" && em.includes("limit")) {
        try { const inner = JSON.parse(em); if (inner && typeof inner === "object") keep(inner); } catch (_) {}
      }
    };
    const parseLine = (line) => {
      const i = line.indexOf("{");
      if (i < 0) return;
      try { parseObj(JSON.parse(line.slice(i))); } catch (_) {}
    };
    window.fetch = function (input, init) {
      const p = orig.apply(this, arguments);
      try {
        const url = String(typeof input === "string" ? input : input?.url || "");
        if (/\/(?:retry_)?completion\b/.test(url)) {
          p.then((resp) => {
            try {
              if (resp.status === 429) {
                resp.clone().text().then((t) => { try { parseObj(JSON.parse(t)); } catch (_) {} }).catch(() => {});
                return;
              }
              const rd = resp.clone().body?.getReader();
              if (!rd) return;
              const dec = new TextDecoder();
              let buf = "";
              const pump = () => rd.read().then(({ done, value }) => {
                if (value) {
                  buf += dec.decode(value, { stream: true });
                  let k;
                  while ((k = buf.indexOf("\n")) >= 0) {
                    const ln = buf.slice(0, k);
                    buf = buf.slice(k + 1);
                    if (ln.includes("message_limit")) parseLine(ln);
                  }
                }
                if (!done) return pump();
              }).catch(() => {});
              pump();
            } catch (_) {}
          }).catch(() => {});
        }
      } catch (_) {}
      return p;
    };
  })();

  const toSec = (x) => {
    if (typeof x === "number") return x > 1e12 ? Math.round(x / 1000) : Math.round(x);
    const ms = x ? Date.parse(x) : NaN;
    return Number.isFinite(ms) ? Math.round(ms / 1000) : 0;
  };
  function normLimit(ml) {
    if (!ml || typeof ml !== "object") return null;
    const out = { type: String(ml.type || ""), reset: toSec(ml.resetsAt ?? ml.resets_at), remaining: typeof ml.remaining === "number" ? ml.remaining : null, windows: [] };
    for (const [k, v] of Object.entries(ml.windows || {})) {
      if (!v || typeof v !== "object") continue;
      let u = v.utilization;
      if (typeof u === "number" && u <= 1) u = u * 100;
      out.windows.push({ key: k, used: typeof u === "number" ? Math.max(0, Math.min(100, Math.round(u))) : null, status: String(v.status || ""), reset: toSec(v.resets_at ?? v.resetsAt) });
    }
    return out;
  }

  const sleep = async (ms) => {
    if (document.hidden && window.pywebview?.api?.gwb_sleep) {
      try {
        await window.pywebview.api.gwb_sleep(ms);
        return;
      } catch (_) {}
    }
    await new Promise((r) => setTimeout(r, ms));
  };

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const st = getComputedStyle(el);
    return st.display !== "none" && st.visibility !== "hidden" && st.opacity !== "0";
  }

  function elActive(el) {
    if (!el || !el.isConnected) return false;
    if (!document.hidden) return isVisible(el);
    const st = getComputedStyle(el);
    return st.display !== "none" && st.visibility !== "hidden";
  }

  function realClick(el) {
    if (!el) return false;
    try { el.scrollIntoView({ block: "center", inline: "nearest" }); } catch (_) {}
    const rect = el.getBoundingClientRect();
    const opts = { bubbles: true, cancelable: true, view: window, clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2 };
    try {
      el.dispatchEvent(new PointerEvent("pointerdown", opts));
      el.dispatchEvent(new MouseEvent("mousedown", opts));
      el.dispatchEvent(new PointerEvent("pointerup", opts));
      el.dispatchEvent(new MouseEvent("mouseup", opts));
      el.click();
      return true;
    } catch (_) {
      try { el.click(); return true; } catch (__) { return false; }
    }
  }

  function hasChallenge() {
    const t = (document.body?.innerText || "").slice(0, 1200).toLowerCase();
    if (document.querySelector("#challenge-running, #challenge-stage, .cf-turnstile, iframe[src*='challenges.cloudflare.com']")) return true;
    return t.includes("verify you are human") || t.includes("checking your browser") || t.includes("just a moment...");
  }

  function findInput() {
    const selectors = [
      '[data-testid="chat-input"][contenteditable="true"]',
      'div.ProseMirror[contenteditable="true"]',
      'div[contenteditable="true"][aria-label*="prompt" i]',
      'div[contenteditable="true"][aria-label*="Claude" i]',
      'fieldset div[contenteditable="true"]',
      'textarea[data-testid="chat-input-ssr"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (!el || !el.isConnected) continue;
      if (!document.hidden && !isVisible(el)) continue;
      return el;
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button[aria-label="Send message" i]',
      'button[aria-label="Send Message" i]',
      'button[aria-label*="Send" i]',
      'button[aria-label*="Kirim" i]',
      'fieldset button[type="submit"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (elActive(el)) return el;
    }
    return null;
  }

  function findStopButton() {
    const selectors = [
      'button[aria-label="Stop response" i]',
      'button[aria-label*="Stop" i]',
      'button[aria-label*="Hentikan" i]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (elActive(el)) return el;
    }
    return null;
  }

  function isSignedOut() {
    if (findInput()) return false;
    const p = location.pathname.toLowerCase();
    if (p.startsWith("/login") || p.startsWith("/logout") || p.startsWith("/magic-link")) return true;
    if (document.querySelector('input[type="email"][id*="email" i], button[data-testid="login-with-google"], [data-testid*="login" i]')) return true;
    const btns = Array.from(document.querySelectorAll("button, a"));
    return btns.some((b) => isVisible(b) && /^(log in|sign in|continue with google|continue with email|masuk|lanjutkan dengan google)$/i.test((b.innerText || "").trim()));
  }

  function limitBanner() {
    // Claude shows a usage-limit banner instead of answering
    const t = (document.body?.innerText || "").slice(-4000);
    const m = t.match(/(you(?:'|’)ve reached your (?:usage|message) limit[^\n]*|out of free messages[^\n]*|usage limit reached[^\n]*|message limit reached[^\n]*|too many requests[^\n]*|terlalu banyak permintaan[^\n]*|batas (?:penggunaan|pesan)[^\n]*|try again (?:in|after)[^\n]*)/i);
    return m ? m[1].trim().slice(0, 200) : "";
  }

  function detectErrorBanner() {
    const alertEl = document.querySelector('[role="alert"], [data-testid*="error" i]');
    const alertTxt = (alertEl?.innerText || "").replace(/\s+/g, " ").trim();
    if (alertTxt && /(hit a snag|overloaded|capacity|unable to|something went wrong|rate limit|too many requests|too long|error|gagal|terjadi kesalahan)/i.test(alertTxt)) {
      return alertTxt.slice(0, 200);
    }
    const tail = (document.body?.innerText || "").slice(-1600);
    const m = tail.match(/(claude hit a snag[^\n]*|overloaded[^\n]*please try again[^\n]*|unable to connect[^\n]*|your message is too long[^\n]*|something went wrong[^\n]*|exceeded[^\n]*length[^\n]*)/i);
    return m ? m[1].trim().slice(0, 200) : "";
  }

  function dismissBlockingDialogs(tr = () => {}) {
    const dlgs = document.querySelectorAll('[role="dialog"], [role="alertdialog"]');
    for (const d of dlgs) {
      if (!isVisible(d)) continue;
      const btn = Array.from(d.querySelectorAll("button")).find((b) => {
        if (b.disabled || !isVisible(b)) return false;
        const lbl = ((b.getAttribute("aria-label") || "") + " " + (b.innerText || "")).trim();
        return /^(close|tutup|dismiss|got it|accept|accept all|i understand|understand|agree|ok|oke|skip|lewati|×|✕)$/i.test(lbl)
          || /\b(close|tutup|dismiss|got it|accept all)\b/i.test(lbl);
      });
      if (btn) {
        tr(`tutup dialog Claude: "${(btn.innerText || btn.getAttribute("aria-label") || "").trim().slice(0, 40)}"`);
        realClick(btn);
        return true;
      }
    }
    return false;
  }

  function findModelButton() {
    return document.querySelector(
      'button[data-testid="model-selector-dropdown"], button[aria-label*="model" i][aria-haspopup], button[data-testid*="model-selector" i]'
    );
  }

  function detectTierAndModel() {
    let currentModel = "";
    try {
      const sw = findModelButton();
      if (sw) currentModel = (sw.innerText || "").replace(/\s+/g, " ").trim();
    } catch (_) {}
    return { tier: "", currentModel };
  }

  async function fetchJson(url) {
    try {
      const r = await fetch(url, { credentials: "include" });
      if (!r.ok) return null;
      return await r.json();
    } catch (_) {
      return null;
    }
  }

  async function fetchAccountMeta() {
    const meta = { email: "", name: "", tier: "", loggedIn: false, orgId: "" };
    const acc = (await fetchJson("/api/account")) || (await fetchJson("/api/bootstrap"))?.account || null;
    if (acc) {
      meta.loggedIn = !!(acc.uuid || acc.email_address);
      meta.email = acc.email_address || acc.email || "";
      meta.name = acc.display_name || acc.full_name || acc.name || (meta.email ? meta.email.split("@")[0] : "");
    }
    const orgs = await fetchJson("/api/organizations");
    if (Array.isArray(orgs) && orgs.length) {
      meta.loggedIn = true;
      // prefer the org that has chat capability
      const org = orgs.find((o) => (o.capabilities || []).includes("chat")) || orgs[0];
      meta.orgId = org?.uuid || "";
      const caps = orgs.flatMap((o) => o.capabilities || []).map((c) => String(c).toLowerCase());
      if (caps.some((c) => c.includes("enterprise"))) meta.tier = "enterprise";
      else if (caps.some((c) => c.includes("raven") || c.includes("team"))) meta.tier = "team";
      else if (caps.some((c) => c.includes("claude_max") || c === "max")) meta.tier = "max";
      else if (caps.some((c) => c.includes("claude_pro") || c === "pro")) meta.tier = "pro";
      else meta.tier = "free";
    }
    return meta;
  }

  // Official plan usage as shown on claude.ai Settings > Usage: { five_hour: {utilization, resets_at}, seven_day: {...}, ... }
  async function probeUsage(withRaw) {
    const orgs = await fetchJson("/api/organizations");
    if (!Array.isArray(orgs) || !orgs.length) return { ok: false, signedOut: true, error: "Belum login akun Claude" };
    const org = orgs.find((o) => (o.capabilities || []).includes("chat")) || orgs[0];
    let data = null, status = 0;
    try {
      const r = await fetch(`/api/organizations/${encodeURIComponent(org.uuid)}/usage`, { credentials: "include" });
      status = r.status;
      if (r.ok) data = await r.json();
    } catch (_) {}
    if (!data || typeof data !== "object") return { ok: false, status, error: `usage tidak tersedia (HTTP ${status || "?"})` };
    const windows = [];
    for (const [k, v] of Object.entries(data)) {
      if (!v || typeof v !== "object" || typeof v.utilization !== "number") continue;
      const resetMs = v.resets_at ? Date.parse(v.resets_at) : NaN;
      windows.push({ key: k, used: Math.max(0, Math.min(100, Math.round(v.utilization))), reset: Number.isFinite(resetMs) ? Math.round(resetMs / 1000) : 0 });
    }
    const live = window.__gwbClaudeLimit;
    const out = { ok: true, windows, live: live ? { ...normLimit(live.data), at: Math.round(live.at / 1000) } : null, ts: Math.round(Date.now() / 1000) };
    if (withRaw) {
      out.raw = JSON.stringify(data).slice(0, 2500);
      if (live) out.liveRaw = JSON.stringify(live.data).slice(0, 1500);
    }
    return out;
  }

  function pingInfo() {
    const ch = hasChallenge();
    const inp = findInput();
    const out = isSignedOut();
    const dom = detectTierAndModel();
    return {
      ready: !ch && (!!inp || !out),
      challenge: ch,
      signedOut: out && !inp,
      hasInput: !!inp,
      tier: dom.tier,
      currentModel: dom.currentModel,
      streaming: !!findStopButton(),
      url: location.href,
    };
  }

  function menuItems() {
    return Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [role="option"]')).filter((el) => elActive(el));
  }

  function closeMenu() {
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
  }

  // Radix dropdowns open on pointerdown with button 0 / pointerType mouse; plain click() alone is ignored.
  async function openModelMenu(sw) {
    const tries = [
      () => realClick(sw),
      () => {
        const r = sw.getBoundingClientRect();
        const o = { bubbles: true, cancelable: true, view: window, button: 0, buttons: 1, pointerId: 1, pointerType: "mouse", isPrimary: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
        sw.dispatchEvent(new PointerEvent("pointerdown", o));
        sw.dispatchEvent(new PointerEvent("pointerup", { ...o, buttons: 0 }));
      },
      () => { sw.focus(); sw.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true, cancelable: true })); },
    ];
    for (const t of tries) {
      t();
      for (let i = 0; i < 10; i++) {
        await sleep(150);
        const items = menuItems();
        if (items.length) return items;
      }
      if (sw.getAttribute("aria-expanded") === "true") { closeMenu(); await sleep(150); }
    }
    return [];
  }

  async function probeModes() {
    const meta = await fetchAccountMeta();
    const dom = detectTierAndModel();
    const models = [];
    const dbg = { btn: false, items: 0, sample: [] };
    try {
      const sw = findModelButton();
      dbg.btn = !!sw;
      if (sw) {
        const items = await openModelMenu(sw);
        dbg.items = items.length;
        dbg.sample = items.slice(0, 10).map((it) => `${it.getAttribute("role")}:${(it.innerText || "").replace(/\s+/g, " ").trim().slice(0, 60)}`);
        for (const it of items) {
          const txt = (it.innerText || "").split("\n")[0].trim();
          if (txt && txt.length <= 40 && /claude|opus|sonnet|haiku/i.test(txt) && !models.includes(txt)) models.push(txt);
        }
        closeMenu();
        await sleep(150);
      }
    } catch (e) { dbg.err = String(e && e.message || e).slice(0, 120); }
    return {
      ok: true,
      email: meta.email,
      name: meta.name,
      tier: meta.tier,
      loggedIn: meta.loggedIn || !!findInput(),
      currentModel: dom.currentModel,
      models,
      menuDbg: models.length ? undefined : dbg,
    };
  }

  async function setInputText(el, text) {
    el.focus();
    if (el.tagName === "TEXTAREA") {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set;
      if (setter) setter.call(el, text);
      else el.value = text;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }
    // ProseMirror: a paste event keeps newlines and is fast for long prompts
    try {
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand("delete", false);
      const dt = new DataTransfer();
      dt.setData("text/plain", text);
      el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
      await sleep(120);
      const got = (el.innerText || "").trim().length;
      if (got >= Math.min(20, String(text).trim().length)) return;
      if (document.execCommand("insertText", false, text)) return;
    } catch (_) {}
    el.innerHTML = "";
    for (const ln of String(text || "").split("\n")) {
      const p = document.createElement("p");
      if (ln) p.textContent = ln;
      else p.appendChild(document.createElement("br"));
      el.appendChild(p);
    }
    el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
  }

  async function attachFiles(images) {
    if (!Array.isArray(images) || !images.length) return;
    const inp = document.querySelector('input[type="file"][data-testid*="file" i], input[type="file"]');
    if (!inp) return;
    const dt = new DataTransfer();
    for (let i = 0; i < images.length; i++) {
      const it = images[i] || {};
      const b64 = String(it.data || it.base64 || "").replace(/^data:[^;]+;base64,/, "");
      if (!b64) continue;
      try {
        const bin = atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let j = 0; j < bin.length; j++) bytes[j] = bin.charCodeAt(j);
        dt.items.add(new File([bytes], it.name || `attachment_${i + 1}.png`, { type: it.mime || "image/png" }));
      } catch (_) {}
    }
    if (!dt.files.length) return;
    inp.files = dt.files;
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
    const upT0 = Date.now();
    await sleep(500);
    while (Date.now() - upT0 < 20000) {
      const busy = document.querySelector('[role="progressbar"], [aria-busy="true"], .animate-spin');
      const sb = findSendButton();
      if (!busy && sb && !sb.disabled) break;
      await sleep(300);
    }
    await sleep(300);
  }

  async function ensureExtendedThinking(effort) {
    const eff = String(effort || "").toLowerCase().trim();
    if (!eff) return;
    const wantOn = eff === "high" || eff === "medium";
    const btn = document.querySelector(
      'button[aria-label*="Extended thinking" i], button[data-testid*="thinking" i], button[aria-label*="thinking" i][aria-pressed]'
    );
    if (!btn || !isVisible(btn)) return;
    const pressed = btn.getAttribute("aria-pressed");
    if (pressed === "true" && !wantOn) {
      realClick(btn);
      await sleep(200);
    } else if (pressed === "false" && wantOn) {
      realClick(btn);
      await sleep(200);
    }
  }

  async function selectModel(modeObj) {
    const want = String(modeObj?.model || "").toLowerCase().trim();
    if (want && want !== "auto") {
      const sw = findModelButton();
      if (sw) {
        const cur = (sw.innerText || "").toLowerCase();
        const needles = {
          opus: ["opus"],
          "opus-4": ["opus 4", "opus"],
          sonnet: ["sonnet"],
          "sonnet-4": ["sonnet 4", "sonnet"],
          "3.7-sonnet": ["3.7 sonnet", "sonnet"],
          haiku: ["haiku"],
          "haiku-4": ["haiku 4", "haiku"],
          "3.5-haiku": ["3.5 haiku", "haiku"],
        }[want] || [want.replace(/^claude-/, "")];
        if (!needles.some((n) => cur.includes(n))) {
          const match = (await openModelMenu(sw)).find((it) => needles.some((n) => (it.innerText || "").toLowerCase().includes(n)));
          // \b-bounded: "pro" must not match words like "problems"/"approach" in a model's description
          const isDis = match && (match.disabled || match.getAttribute("aria-disabled") === "true"
            || /\b(?:upgrade|upgrade to|tingkatkan)\b|\bget (?:pro|max)\b|\blocked\b|terkunci/i.test(match.innerText || ""));
          if (match && !isDis) {
            realClick(match);
            await sleep(300);
          } else {
            // Model not offered on this plan (e.g. Haiku/Opus on Free): keep the account's current model and still
            // answer on Claude instead of failing the job over to another provider.
            closeMenu();
            if (modeObj?.effort) await ensureExtendedThinking(modeObj.effort);
            return { ok: true, substituted: true, wanted: want, used: (sw.innerText || "").replace(/\s+/g, " ").trim() };
          }
        }
      }
    }
    if (modeObj?.effort) await ensureExtendedThinking(modeObj.effort);
    return { ok: true };
  }

  function getAssistantEls() {
    let els = Array.from(document.querySelectorAll(".font-claude-response, .font-claude-message"));
    if (els.length) return els.filter((el) => !el.parentElement?.closest(".font-claude-response, .font-claude-message"));
    els = Array.from(document.querySelectorAll("[data-is-streaming]"));
    return els;
  }

  function extractArtifacts(msgEl) {
    try {
      const cards = msgEl ? Array.from(msgEl.querySelectorAll('[data-testid*="artifact" i], [class*="artifact-block"]')) : [];
      if (!cards.length) return "";
      const out = [];
      for (const c of cards) {
        const title = (c.querySelector("h3, h4, [class*='title']")?.innerText || "Artifact").trim();
        const code = c.querySelector("pre, code");
        if (code) {
          const body = (code.innerText || code.textContent || "").trim();
          if (body) out.push(`\n**[Artifact: ${title}]**\n\`\`\`\n${body}\n\`\`\``);
        }
      }
      return out.join("\n");
    } catch (_) {
      return "";
    }
  }

  function extractAssistantText(msgEl) {
    if (!msgEl) return "";
    const blocks = Array.from(msgEl.querySelectorAll(".standard-markdown, .progressive-markdown"));
    const bodyEl = blocks.length > 1 ? (() => {
      const wrap = document.createElement("div");
      blocks.forEach((b) => { if (!b.parentElement?.closest(".standard-markdown, .progressive-markdown")) wrap.appendChild(b.cloneNode(true)); });
      return wrap;
    })() : (blocks[0] || msgEl);
    const clone = bodyEl.cloneNode(true);
    // drop UI chrome: buttons (Copy/Retry), thinking summaries, tool/file cards, citation pills, timestamps/tooltips, sr-only/hidden nodes
    for (const n of clone.querySelectorAll(
      "button, [role='button'], svg, time, details, [aria-hidden='true'], [role='tooltip'], " +
      "[data-testid*='thinking' i], [data-testid*='thought' i], [class*='thinking' i], [class*='thought' i], " +
      "[data-testid*='action' i], [data-testid*='footer' i], [data-testid*='tool' i], [data-testid*='source' i], " +
      "[class*='tool-use'], [class*='file-read'], [class*='citation' i], .sr-only, [class*='visually-hidden']"
    )) n.remove();
    for (const k of clone.querySelectorAll(".katex, .katex-display")) {
      const ann = k.querySelector('annotation[encoding="application/x-tex"]');
      if (ann && ann.textContent) {
        const isDisp = k.classList.contains("katex-display") || !!k.closest(".katex-display");
        k.replaceWith(document.createTextNode(isDisp ? `\n$$\n${ann.textContent.trim()}\n$$\n` : `$${ann.textContent.trim()}$`));
      }
    }
    for (const a of clone.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href") || "";
      const label = (a.innerText || a.textContent || "").trim();
      if (href && /^https?:\/\//i.test(href) && label && !label.includes(href)) {
        a.replaceWith(document.createTextNode(`[${label}](${href})`));
      }
    }
    for (const tbl of clone.querySelectorAll("table")) {
      const rows = Array.from(tbl.querySelectorAll("tr")).map((tr) =>
        Array.from(tr.querySelectorAll("th, td")).map((c) => (c.innerText || c.textContent || "").replace(/\s+/g, " ").trim().replace(/\|/g, "\\|"))
      ).filter((r) => r.length > 0);
      if (rows.length) {
        const cols = Math.max(...rows.map((r) => r.length));
        const pad = (r) => "| " + Array.from({ length: cols }, (_, i) => r[i] || "").join(" | ") + " |";
        const sep = "| " + Array.from({ length: cols }, () => "---").join(" | ") + " |";
        const mdTbl = [pad(rows[0]), sep, ...rows.slice(1).map(pad)].join("\n");
        tbl.replaceWith(document.createTextNode(`\n${mdTbl}\n`));
      }
    }
    for (const pre of clone.querySelectorAll("pre")) {
      const code = pre.querySelector("code");
      const cls = code?.className || "";
      const langM = cls.match(/language-([a-z0-9_+-]+)/i);
      const lang = langM ? langM[1] : "";
      const body = (code ? code.innerText || code.textContent : pre.innerText || pre.textContent) || "";
      pre.replaceWith(document.createTextNode(`\n\`\`\`${lang}\n${body.replace(/\n$/, "")}\n\`\`\`\n`));
    }
    for (const code of clone.querySelectorAll("code")) {
      const body = (code.innerText || code.textContent || "").trim();
      if (body && !body.includes("\n")) code.replaceWith(document.createTextNode("`" + body + "`"));
    }
    const base = (clone.innerText || clone.textContent || "")
      .replace(/^Claude\s*(?:berkata|said)\s*:?\s*/i, "")
      .replace(/^\d{1,2}:\d{2}(?:\s?[AP]M)?\s*$/gm, "")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    const art = extractArtifacts(msgEl);
    return art && !base.includes(art.trim()) ? `${base}\n${art}`.trim() : base;
  }

  function isStreaming(msgEl) {
    if (findStopButton()) return true;
    const box = msgEl?.closest("[data-is-streaming]") || document.querySelector('[data-is-streaming="true"]');
    return !!(box && box.getAttribute("data-is-streaming") === "true");
  }

  function extractMedia(msgEl) {
    const out = [];
    if (!msgEl) return out;
    for (const img of msgEl.querySelectorAll("img[src]")) {
      const src = img.getAttribute("src") || "";
      if (!src || src.startsWith("data:image/svg") || img.width < 48 || img.height < 48) continue;
      if (!out.some((x) => x.url === src)) out.push({ kind: "image", url: src, mime: "image/png" });
    }
    return out;
  }

  async function handleRun(msg, tr) {
    if (hasChallenge()) return { ok: false, challenge: true, error: "Claude meminta verifikasi Cloudflare — buka tab Claude di aplikasi" };
    const prevStop = findStopButton();
    if (prevStop) {
      tr("hentikan respons Claude sebelumnya yang masih berjalan");
      realClick(prevStop);
      for (let i = 0; i < 16 && findStopButton(); i++) await sleep(250);
      await sleep(250);
    }
    let inp = findInput();
    for (let i = 0; !inp && i < 24; i++) {
      if (i % 6 === 2) dismissBlockingDialogs(tr);
      await sleep(250);
      inp = findInput();
    }
    if (!inp) {
      if (isSignedOut()) return { ok: false, signedOut: true, error: "Belum login akun Claude — buka tab Claude untuk login" };
      return { ok: false, error: "Kolom input Claude belum siap" };
    }

    const beforeMsgs = getAssistantEls().length;
    if (msg.mode) {
      tr("memilih model");
      const mRes = await selectModel(msg.mode);
      if (mRes && mRes.ok === false) return { ok: false, error: mRes.error || "Model tidak tersedia di akun Anda" };
      if (mRes?.substituted) tr(`model ${mRes.wanted} tidak ada di akun ini, pakai ${mRes.used || "model bawaan"}`);
    }
    if (Array.isArray(msg.images) && msg.images.length) {
      tr("mengunggah lampiran");
      await attachFiles(msg.images);
    }

    tr("mengirim prompt");
    const wantPrompt = String(msg.text || "");
    await setInputText(inp, wantPrompt);
    await sleep(350);
    if (wantPrompt.trim() && !((inp.innerText || inp.value || "") + "").trim()) {
      await setInputText(inp, wantPrompt);
      await sleep(250);
    }

    let btn = null;
    for (let i = 0; i < 20; i++) {
      btn = findSendButton();
      if (btn && !btn.disabled) break;
      await sleep(200);
    }
    tr(`siap kirim inpLen=${((inp.innerText || inp.value || "") + "").trim().length} btn=${btn ? (btn.getAttribute("aria-label") || "ok") : "none"} disabled=${!!btn?.disabled}`);
    if (btn && !btn.disabled) {
      realClick(btn);
    } else {
      inp.focus();
      for (const t of ["keydown", "keypress", "keyup"]) {
        inp.dispatchEvent(new KeyboardEvent(t, { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
      }
    }
    await sleep(900);
    const postBtn = findSendButton();
    if (postBtn && !postBtn.disabled && ((inp.innerText || inp.value || "") + "").trim().length > 0) {
      tr("kirim ulang ke Claude karena teks masih di composer");
      realClick(postBtn);
      await sleep(500);
    }

    tr("menunggu respons Claude");
    const startTs = Date.now();
    let deadline = startTs + 300000;
    const maxDeadline = startTs + 600000;
    let lastLen = 0;
    let stableTicks = 0;
    let sawStreaming = false;
    let lastTraceAt = 0;
    let lastOutputAt = startTs;
    let sentThought = "";
    let thoughtExpanded = false;
    const noOutputMs = Math.max(20000, Math.min(180000, Number(msg.noThoughtMs || 65000)));
    while (Date.now() < deadline) {
      if (window.__gwbStopFlag) return { ok: false, cancelled: true, error: "Dibatalkan manual oleh pengguna" };
      const msgs = getAssistantEls();
      const lastEl = msgs.length > beforeMsgs ? msgs[msgs.length - 1] : null;
      const streaming = isStreaming(lastEl);
      if (streaming) sawStreaming = true;
      if (lastEl) {
        try {
          if (!thoughtExpanded) {
            const expBtn = lastEl.querySelector('button[aria-expanded="false"], [data-testid*="thinking" i] button, [class*="thinking"] button');
            if (expBtn && isVisible(expBtn)) {
              realClick(expBtn);
              thoughtExpanded = true;
            }
          }
          const thEl = lastEl.querySelector('[data-testid*="thought"], [data-testid*="thinking" i], [class*="thinking"], [class*="thought"]');
          if (thEl) {
            const rawTh = ((thEl.innerText || thEl.textContent || "") + "")
              .replace(/^(?:Thought|Thinking|Berpikir|Thought process)(?:\s+for\s+\d+\s*\w+|\s+selama\s+\d+\s*\w+)?\s*/i, "")
              .replace(/^(?:Show|Hide)\s+thinking\s*/i, "")
              .trim();
            if (rawTh && !/^(?:thinking|berpikir|reasoning)\.{0,3}$/i.test(rawTh)) {
              if (rawTh.length > sentThought.length && rawTh.startsWith(sentThought)) {
                const delta = rawTh.slice(sentThought.length);
                sentThought = rawTh;
                lastOutputAt = Date.now();
                if (deadline - Date.now() < 60000 && deadline < maxDeadline) deadline = Math.min(maxDeadline, Date.now() + 90000);
                if (delta) tr("__GWB_THOUGHT__:" + delta);
              } else if (rawTh !== sentThought && rawTh.length >= 12) {
                const prefix = sentThought ? "\n" : "";
                sentThought = rawTh;
                lastOutputAt = Date.now();
                if (deadline - Date.now() < 60000 && deadline < maxDeadline) deadline = Math.min(maxDeadline, Date.now() + 90000);
                tr("__GWB_THOUGHT__:" + prefix + rawTh);
              }
            }
          }
        } catch (_) {}
      }
      if (!streaming) {
        const contBtn = Array.from(document.querySelectorAll("button")).find((b) => isVisible(b) && !b.disabled && /^(continue|continue generating|lanjutkan)$/i.test((b.innerText || "").trim()));
        if (contBtn) {
          tr("klik lanjutkan respons Claude");
          realClick(contBtn);
          stableTicks = 0;
          lastOutputAt = Date.now();
          await sleep(400);
          continue;
        }
      }
      const curText = lastEl ? extractAssistantText(lastEl) : "";
      if (!lastEl && !streaming) {
        const lim = limitBanner();
        if (lim && Date.now() - startTs > 4000) return { ok: false, limited: true, error: `Claude limit: ${lim}` };
        if (Date.now() - startTs > 4000) {
          const errBan = detectErrorBanner();
          if (errBan) return { ok: false, error: `Claude error: ${errBan}` };
        }
      }
      if (streaming && !curText && !sentThought && (Date.now() - lastOutputAt > noOutputMs)) {
        return { ok: false, error: `Claude stream macet tanpa output (${Math.round(noOutputMs / 1000)}s)` };
      }
      if (curText.length > lastLen) {
        lastLen = curText.length;
        stableTicks = 0;
        lastOutputAt = Date.now();
        if (deadline - Date.now() < 45000 && deadline < maxDeadline) deadline = Math.min(maxDeadline, Date.now() + 60000);
        if (Date.now() - lastTraceAt > 2500) { lastTraceAt = Date.now(); tr(`mengetik (${curText.length} karakter)`); }
      } else if (lastEl && !streaming && (curText.length > 0 || sawStreaming)) {
        const isFileStub = /^reading the (?:uploaded|attached)|^membaca file/i.test(curText.trim()) || (Array.isArray(msg.images) && msg.images.length > 0 && curText.trim().length < 48);
        const needTicks = isFileStub ? 14 : 2;
        stableTicks++;
        if (stableTicks >= needTicks) {
          let finalText = curText;
          if (!finalText && lastEl) {
            for (let r = 0; r < 3 && !finalText; r++) {
              await sleep(200);
              finalText = extractAssistantText(lastEl);
            }
          }
          if (!finalText || (finalText.length < 320 && /(?:message limit|rate limit|usage limit|limit reached|exceeded.*limit)/i.test(finalText))) {
            const lim = limitBanner() || finalText;
            if (lim) return { ok: false, limited: true, error: `Claude limit: ${lim}` };
          }
          return { ok: true, text: finalText, thinking: sentThought, chatUrl: location.href.split("?")[0], media: extractMedia(lastEl) };
        }
      } else if (Date.now() - lastTraceAt > 4000) {
        lastTraceAt = Date.now();
        tr(`poll msgs=${msgs.length} before=${beforeMsgs} streaming=${streaming} url=${location.pathname}`);
      }
      await sleep(160);
    }
    return { ok: false, error: "Timeout menunggu balasan Claude Web" };
  }

  async function listChats(limit = 200) {
    const items = [];
    const seen = new Set();
    try {
      const orgs = await fetchJson("/api/organizations");
      const orgId = Array.isArray(orgs) && orgs[0]?.uuid ? orgs[0].uuid : "";
      if (orgId) {
        window.__gwbClaudeOrgId = orgId;
        const convs = await fetchJson(`/api/organizations/${encodeURIComponent(orgId)}/chat_conversations`);
        if (Array.isArray(convs)) {
          for (const it of convs) {
            const cid = String(it?.uuid || "").trim();
            if (!cid || seen.has(cid)) continue;
            seen.add(cid);
            const rawTs = it?.updated_at || it?.created_at;
            const ts = rawTs ? Date.parse(rawTs) / 1000 : 0;
            items.push({
              cid,
              title: String(it?.name || "Chat").trim() || "Chat",
              url: `${location.origin}/chat/${cid}`,
              ts: Number.isFinite(ts) ? ts : 0,
              pinned: !!it?.is_starred,
            });
            if (items.length >= limit) break;
          }
          items.sort((a, b) => (b.ts || 0) - (a.ts || 0));
        }
      }
    } catch (_) {}
    if (!items.length) {
      for (const a of document.querySelectorAll('a[href*="/chat/"]')) {
        const href = a.getAttribute("href") || "";
        const m = href.match(/\/chat\/([a-z0-9-]+)/i);
        if (!m || seen.has(m[1])) continue;
        seen.add(m[1]);
        items.push({ cid: m[1], title: (a.innerText || "").trim() || "Chat", url: new URL(href, location.origin).href, ts: 0 });
        if (items.length >= limit) break;
      }
    }
    return { ok: true, chats: items };
  }

  async function deleteChats(cids = []) {
    const deleted = [], failed = [];
    let orgId = window.__gwbClaudeOrgId || "";
    if (!orgId) {
      try {
        const orgs = await fetchJson("/api/organizations");
        orgId = Array.isArray(orgs) && orgs[0]?.uuid ? orgs[0].uuid : "";
        if (orgId) window.__gwbClaudeOrgId = orgId;
      } catch (_) {}
    }
    if (!orgId) return { ok: false, deleted, failed: Array.isArray(cids) ? cids : [], error: "orgId Claude tidak ditemukan" };
    for (const cid of (Array.isArray(cids) ? cids : [])) {
      try {
        const r = await fetch(`/api/organizations/${encodeURIComponent(orgId)}/chat_conversations/${encodeURIComponent(cid)}`, {
          method: "DELETE", credentials: "include",
        });
        if (r.ok) deleted.push(cid); else failed.push(cid);
      } catch (_) { failed.push(cid); }
    }
    return { ok: true, deleted, failed };
  }

  window.__gwbWvHandle = (msg) => {
    const id = msg?.id || "";
    const tr = (step) => {
      try { window.pywebview?.api?.gwb_trace?.(id, `claude: ${step}`); } catch (_) {}
    };
    const send = (res) => {
      try { window.pywebview?.api?.gwb_finish?.(id, JSON.stringify(res)); } catch (_) {}
    };
    if (msg?.type === "GWB_PING") return pingInfo();
    (async () => {
      if (msg?.type === "GWB_USAGE") return await probeUsage(!!msg.raw);
      if (msg?.type === "GWB_MODES") return await probeModes();
      if (msg?.type === "GWB_CHATS") return await listChats(msg.limit || 200);
      if (msg?.type === "GWB_DELCHATS") return await deleteChats(msg.cids || []);
      if (msg?.type === "GWB_STOP") {
        window.__gwbStopFlag = true;
        const b = findStopButton();
        if (b) realClick(b);
        return { ok: true, stopped: !!b };
      }
      if (msg?.type === "GWB_RUN") {
        window.__gwbStopFlag = false;
        const res = await handleRun(msg, tr);
        try {
          const live = window.__gwbClaudeLimit;
          if (res && typeof res === "object" && live) res.msgLimit = { ...normLimit(live.data), at: Math.round(live.at / 1000) };
        } catch (_) {}
        return res;
      }
      return { ok: false, error: "unknown msg type" };
    })().then(send).catch((e) => send({ ok: false, error: String(e?.message || e) }));
    return true;
  };
})();

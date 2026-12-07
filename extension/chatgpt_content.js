// Gemini Web Bridge — ChatGPT Web (chatgpt.com) WebView2 DOM Adapter
// Implements the same window.__gwbWvHandle(msg) contract used by wvengine.py.
(() => {
  // only on ChatGPT pages: on a Gemini page this would replace the Gemini handler (quota → "unknown msg type")
  if (!/(^|\.)chatgpt\.com$|^chat\.openai\.com$|(^|\.)openai\.com$/i.test(location.hostname)) return;
  if (window.__gwbChatGptInstalled) return;
  window.__gwbChatGptInstalled = true;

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

  function realClick(el) {
    if (!el) return false;
    try { el.scrollIntoView({ block: "center", inline: "nearest" }); } catch (_) {}
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const opts = { bubbles: true, cancelable: true, view: window, clientX: cx, clientY: cy };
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
    if (document.querySelector("#challenge-running, #challenge-stage, .cf-turnstile, iframe[src*='challenges.cloudflare.com']")) {
      return true;
    }
    return t.includes("verify you are human") || t.includes("checking your browser") || t.includes("just a moment...");
  }

  function dismissBlockingDialogs(tr = () => {}) {
    const dlgs = document.querySelectorAll('[role="dialog"], [role="alertdialog"], .modal');
    for (const d of dlgs) {
      if (!isVisible(d)) continue;
      const btn = Array.from(d.querySelectorAll("button, a")).find((b) => {
        if (b.disabled || !isVisible(b)) return false;
        const lbl = ((b.getAttribute("aria-label") || "") + " " + (b.innerText || "")).trim();
        return /^(close|tutup|dismiss|stay logged out|got it|ok|oke|skip|lewati|nanti|maybe later|no thanks|×|✕)$/i.test(lbl)
          || /\b(stay logged out|close|tutup|dismiss|maybe later)\b/i.test(lbl);
      });
      if (btn) {
        tr(`tutup dialog ChatGPT: "${(btn.innerText || btn.getAttribute("aria-label") || "").trim().slice(0, 40)}"`);
        realClick(btn);
        return true;
      }
    }
    return false;
  }

  async function waitForInput(tr = () => {}, ms = 12000) {
    const t0 = Date.now();
    let loops = 0;
    while (Date.now() - t0 < ms) {
      const el = findInput();
      if (el) return el;
      if (loops % 6 === 2) dismissBlockingDialogs(tr);
      if (Date.now() - t0 > 1800 && isSignedOut()) return null;
      loops++;
      await sleep(150);
    }
    return null;
  }

  function detectErrorBanner() {
    const alertEl = document.querySelector('[role="alert"], .text-token-text-error, [data-testid*="error"]');
    const alertTxt = (alertEl?.innerText || "").replace(/\s+/g, " ").trim();
    if (alertTxt && /(limit|reached|too many|usage limit|batas penggunaan|terlalu banyak|overloaded|capacity|something went wrong|unable to|network\s*error|error|try again|coba lagi|terjadi kesalahan|gagal)/i.test(alertTxt)) {
      return { text: alertTxt.slice(0, 200), limited: /(limit|reached|too many|quota|batas|terlalu banyak|capacity|overloaded)/i.test(alertTxt) };
    }
    const tail = (document.body?.innerText || "").slice(-1600);
    const m = tail.match(/(you(?:'|’)ve reached (?:our|the|your)[^.\n]*limit[^.\n]*|too many (?:concurrent )?requests[^.\n]*|usage limit[^.\n]*|terlalu banyak permintaan[^.\n]*|something went wrong[^.\n]*|networkerror[^.\n]*|a network error occurred[^.\n]*|unable to load conversation[^.\n]*)/i);
    if (m) {
      return { text: m[1].trim().slice(0, 200), limited: /limit|too many|terlalu banyak|usage limit/i.test(m[1]) };
    }
    return null;
  }

  function findInput() {
    const selectors = [
      '#prompt-textarea[contenteditable="true"]',
      'div[contenteditable="true"]#prompt-textarea',
      'textarea#prompt-textarea',
      'textarea[name="prompt-textarea"]',
      'form div[contenteditable="true"][role="textbox"]',
      'main div[contenteditable="true"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (!el || !el.isConnected) continue;
      if (!document.hidden && !isVisible(el)) continue;
      return el;
    }
    return null;
  }

  function elActive(el) {
    if (!el || !el.isConnected) return false;
    if (!document.hidden) return isVisible(el);
    const st = getComputedStyle(el);
    return st.display !== "none" && st.visibility !== "hidden";
  }

  function findSendButton() {
    const selectors = [
      'button[data-testid="send-button"]',
      '#composer-submit-button',
      'button[aria-label*="Send prompt" i]',
      'button[aria-label*="Send message" i]',
      'button[aria-label*="Kirim" i]',
      'button[aria-label="Send"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (elActive(el)) return el;
    }
    return null;
  }

  function findStopButton() {
    const selectors = [
      'button[data-testid="stop-button"]',
      'button[aria-label*="Stop streaming" i]',
      'button[aria-label*="Stop generating" i]',
      'button[aria-label*="Hentikan" i]',
      'button[aria-label="Stop"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (elActive(el)) return el;
    }
    return null;
  }

  function isSignedOut() {
    if (findInput()) return false;
    if (document.querySelector('button[data-testid="profile-button"], button[aria-label*="profil" i], button[aria-label*="profile" i]')) {
      return false;
    }
    const loginBtn = document.querySelector(
      'button[data-testid="login-button"], a[href*="/auth/login"], button[data-testid="welcome-login-button"]'
    );
    if (loginBtn && isVisible(loginBtn)) return true;
    const btns = Array.from(document.querySelectorAll("header button, header a, main button"));
    return btns.some((b) => isVisible(b) && /^(log in|sign in|masuk)$/i.test((b.innerText || "").trim()));
  }

  function detectTierAndModel() {
    let tier = "";
    let currentModel = "";
    try {
      const sw = document.querySelector(
        'button[data-testid="model-switcher-dropdown-button"], button[aria-label*="Model selector"], button[aria-haspopup="menu"][aria-label*="ChatGPT"]'
      );
      if (sw) currentModel = (sw.innerText || "").replace(/\s+/g, " ").trim();
    } catch (_) {}
    try {
      const bodyTxt = (document.body?.innerText || "").slice(0, 6000);
      if (/\bChatGPT\s+Pro\b/i.test(bodyTxt)) tier = "pro";
      else if (/\bChatGPT\s+Plus\b/i.test(bodyTxt)) tier = "plus";
      else if (/\bChatGPT\s+Team\b/i.test(bodyTxt)) tier = "team";
      else if (/\bChatGPT\s+Go\b/i.test(bodyTxt)) tier = "go";
      else if (/\bUpgrade\s+(?:plan|to\s+Plus)\b|\bTingkatkan\b/i.test(bodyTxt)) tier = "free";
    } catch (_) {}
    return { tier, currentModel };
  }

  // ChatGPT exposes per-feature counters (limits_progress) in conversation/init; plain message caps are not public.
  async function probeUsage(withRaw) {
    let token = "";
    try {
      const rs = await fetch("/api/auth/session", { credentials: "include" });
      if (rs.ok) token = (await rs.json())?.accessToken || "";
    } catch (_) {}
    if (!token) return { ok: false, signedOut: true, error: "Belum login akun ChatGPT" };
    const hdrs = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
    let data = null, status = 0;
    try {
      const r = await fetch("/backend-api/conversation/init", {
        method: "POST", credentials: "include", headers: hdrs,
        body: JSON.stringify({ gizmo_id: null, requested_default_model: null, conversation_id: null, timezone_offset_min: new Date().getTimezoneOffset() }),
      });
      status = r.status;
      if (r.ok) data = await r.json();
    } catch (_) {}
    if (!data || typeof data !== "object") return { ok: false, status, error: `usage tidak tersedia (HTTP ${status || "?"})` };
    const features = [];
    for (const it of Array.isArray(data.limits_progress) ? data.limits_progress : []) {
      const resetMs = it?.reset_after ? Date.parse(it.reset_after) : NaN;
      features.push({ key: String(it?.feature_name || ""), remaining: typeof it?.remaining === "number" ? it.remaining : null, reset: Number.isFinite(resetMs) ? Math.round(resetMs / 1000) : 0 });
    }
    const out = { ok: true, features, blocked: Array.isArray(data.blocked_features) ? data.blocked_features : [], defaultModel: data.default_model_slug || "", ts: Math.round(Date.now() / 1000) };
    if (withRaw) out.raw = JSON.stringify(data).slice(0, 2500);
    return out;
  }

  async function fetchAccountMeta() {
    const meta = { email: "", name: "", tier: "", loggedIn: false, accessToken: "", apiModels: [] };
    try {
      const rs = await fetch("/api/auth/session", { credentials: "include" });
      if (rs.ok) {
        const ds = await rs.json();
        meta.accessToken = ds?.accessToken || "";
        if (ds?.user) {
          meta.loggedIn = true;
          meta.email = ds.user.email || "";
          meta.name = ds.user.name || ds.user.email?.split("@")?.[0] || "";
        }
      }
    } catch (_) {}

    const hdrs = meta.accessToken ? { Authorization: `Bearer ${meta.accessToken}` } : {};
    try {
      const r = await fetch("/backend-api/me", { credentials: "include", headers: hdrs });
      if (r.ok) {
        const d = await r.json();
        meta.loggedIn = !!(d?.id || d?.email || meta.loggedIn);
        meta.email = d?.email || meta.email;
        meta.name = d?.name || meta.name || d?.email?.split("@")?.[0] || "";
      }
    } catch (_) {}

    try {
      const r2 = await fetch("/backend-api/accounts/check/v4-2023-04-27", { credentials: "include", headers: hdrs });
      if (r2.ok) {
        const d2 = await r2.json();
        const accts = d2?.accounts || {};
        for (const k of Object.keys(accts)) {
          const ent = accts[k]?.entitlement;
          const plan = String(ent?.subscription_plan || "").toLowerCase();
          if (!plan) continue;
          if (plan.includes("enterprise")) { meta.tier = "enterprise"; break; }
          if (plan.includes("edu")) { meta.tier = "edu"; break; }
          if (plan.includes("pro")) { meta.tier = "pro"; break; }
          if (plan.includes("team")) { meta.tier = "team"; break; }
          if (plan.includes("plus")) { meta.tier = "plus"; break; }
          if (plan.includes("go")) { meta.tier = "go"; break; }
          if (plan.includes("free") && !meta.tier) meta.tier = "free";
        }
      }
    } catch (_) {}

    try {
      const rm = await fetch("/backend-api/models?history_and_training_disabled=false", { credentials: "include", headers: hdrs });
      if (rm.ok) {
        const dm = await rm.json();
        const arr = Array.isArray(dm?.models) ? dm.models : [];
        for (const m of arr) {
          const slug = String(m?.slug || "").trim();
          const title = String(m?.title || slug).trim();
          if (slug && !meta.apiModels.some((x) => x.slug === slug)) {
            meta.apiModels.push({ slug, title });
          }
        }
      }
    } catch (_) {}

    try {
      const prof = document.querySelector('button[data-testid="profile-button"], button[aria-label*="profil" i], button[aria-label*="profile" i]');
      if (prof && !meta.name) {
        const txt = (prof.innerText || "").replace(/\s+/g, " ").replace(/^Memuat profil\s*/i, "").trim();
        if (txt && txt.length <= 24) meta.name = `Akun ${txt}`;
      }
    } catch (_) {}
    return meta;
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

  async function probeModes() {
    const meta = await fetchAccountMeta();
    const dom = detectTierAndModel();
    const models = [];
    if (Array.isArray(meta.apiModels)) {
      for (const m of meta.apiModels) {
        const s = String(m?.slug || "").trim();
        if (s && !models.includes(s)) models.push(s);
      }
    }
    try {
      const sw = document.querySelector(
        'button[data-testid="model-switcher-dropdown-button"], button[aria-label*="Model selector"]'
      );
      if (sw) {
        realClick(sw);
        await sleep(350);
        const items = document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [data-testid*="model-switcher"] button');
        for (const it of items) {
          const txt = (it.innerText || "").split("\n")[0].trim();
          if (txt && txt.length <= 48 && !models.includes(txt)) models.push(txt);
        }
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        await sleep(120);
      }
    } catch (_) {}
    return {
      ok: true,
      email: meta.email,
      name: meta.name,
      tier: meta.tier || dom.tier || "",
      loggedIn: meta.loggedIn || !!findInput(),
      currentModel: dom.currentModel,
      models,
    };
  }

  async function setInputText(el, text) {
    el.focus();
    if (el.tagName === "TEXTAREA") {
      const proto = window.HTMLTextAreaElement?.prototype;
      const setter = proto && Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) setter.call(el, text);
      else el.value = text;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }
    // ProseMirror contenteditable
    try {
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(range);
      if (!document.execCommand("insertText", false, text)) {
        el.innerHTML = "";
        const lines = String(text || "").split("\n");
        for (const ln of lines) {
          const p = document.createElement("p");
          if (ln) p.textContent = ln;
          else p.appendChild(document.createElement("br"));
          el.appendChild(p);
        }
        el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      }
    } catch (_) {
      el.textContent = text;
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  async function attachFiles(images) {
    if (!Array.isArray(images) || !images.length) return;
    const inp = document.querySelector('input[type="file"]');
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
        const mime = it.mime || "image/png";
        const name = it.name || `attachment_${i + 1}.png`;
        dt.items.add(new File([bytes], name, { type: mime }));
      } catch (_) {}
    }
    if (!dt.files.length) return;
    inp.files = dt.files;
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
    const upT0 = Date.now();
    await sleep(400);
    while (Date.now() - upT0 < 20000) {
      const busy = document.querySelector('[data-testid*="upload-progress"], [role="progressbar"], .animate-spin');
      const sb = findSendButton();
      if (!busy && sb && !sb.disabled) break;
      await sleep(300);
    }
    await sleep(250);
  }

  async function selectEffort(effort) {
    const eff = String(effort || "").toLowerCase().trim();
    if (!eff) return;
    const map = {
      low: ["light", "low", "ringan", "cepat", "standard", "standar"],
      medium: ["medium", "balanced", "sedang", "standard", "standar"],
      high: ["heavy", "high", "extended", "deep", "panjang", "mendalam", "pro"],
    };
    const needles = map[eff];
    if (!needles) return;
    const effBtn = document.querySelector(
      'button[aria-label*="Thinking" i], button[aria-label*="Reasoning" i], button[data-testid*="thinking" i], button[data-testid*="effort" i]'
    );
    if (!effBtn || !isVisible(effBtn)) return;
    const cur = (effBtn.innerText || effBtn.getAttribute("aria-label") || "").toLowerCase();
    if (needles.some((n) => cur.includes(n))) return;
    realClick(effBtn);
    await sleep(300);
    const items = Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [role="option"], [role="menu"] button'));
    const match = items.find((it) => isVisible(it) && needles.some((n) => (it.innerText || "").toLowerCase().includes(n)));
    if (match) {
      realClick(match);
      await sleep(220);
    } else {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
    }
  }

  async function selectModel(modeObj) {
    const want = String(modeObj?.model || "").toLowerCase().trim();
    if (want && want !== "auto") {
      const sw = document.querySelector(
        'button[data-testid="model-switcher-dropdown-button"], button[aria-label*="Model selector"]'
      );
      if (sw) {
        const cur = (sw.innerText || "").toLowerCase();
        const aliases = {
          "gpt-5": ["gpt-5", "5"],
          "gpt-5.1": ["gpt-5.1", "5.1", "gpt-5"],
          "gpt-5-mini": ["gpt-5-mini", "5 mini", "mini"],
          "gpt-5-thinking": ["thinking", "gpt-5 thinking", "reasoning"],
          instant: ["instant", "fast", "cepat", "4o-mini"],
          "gpt-4o": ["4o", "gpt-4o"],
          "gpt-4.1": ["4.1", "gpt-4.1"],
          "o3": ["o3"],
          "o3-pro": ["o3-pro", "o3 pro"],
          "o4-mini": ["o4-mini", "o4 mini"],
          "o4-mini-high": ["o4-mini-high", "o4 mini high"],
        };
        const needles = aliases[want] || [want.replace(/^gpt-/, "")];
        if (!needles.some((n) => cur.includes(n))) {
          realClick(sw);
          await sleep(350);
          const items = Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [data-testid*="model-switcher"] button'));
          const match = items.find((it) => {
            const txt = (it.innerText || "").toLowerCase();
            return needles.some((n) => txt.includes(n));
          });
          if (match) {
            const isDis = match.disabled || match.getAttribute("aria-disabled") === "true" || /upgrade|plus|pro|locked|terkunci/i.test(match.innerText || "");
            if (isDis) {
              document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
              return { ok: false, error: `Model ${want} tidak tersedia di akun Anda` };
            }
            realClick(match);
            await sleep(250);
          } else {
            document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
            document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
            return { ok: false, error: `Model ${want} tidak tersedia di akun Anda` };
          }
        }
      }
    }
    if (modeObj?.effort) await selectEffort(modeObj.effort);
    return { ok: true };
  }

  function extractAssistantText(msgEl) {
    if (!msgEl) return "";
    const blocks = Array.from(msgEl.querySelectorAll(".markdown, .prose"));
    const md = blocks.length > 1 ? (() => {
      const wrap = document.createElement("div");
      blocks.forEach((b) => { if (!b.parentElement?.closest(".markdown, .prose")) wrap.appendChild(b.cloneNode(true)); });
      return wrap;
    })() : (blocks[0] || msgEl);
    const clone = md.cloneNode(true);
    for (const n of clone.querySelectorAll(
      "button, [role='button'], svg, time, details, [data-testid*='action' i], [data-testid*='copy' i], " +
      "[data-testid*='thought' i], [data-testid*='reasoning' i], [data-testid*='search' i], [data-testid*='source' i], " +
      "[data-testid*='citation' i], [class*='thought' i], [class*='reasoning' i], [class*='citation' i], .sr-only, [aria-hidden='true']"
    )) n.remove();
    for (const h of clone.querySelectorAll("h5, h6")) {
      if (/^ChatGPT\s*(berkata|said)\s*:?$/i.test((h.innerText || h.textContent || "").trim())) h.remove();
    }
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
      const fence = document.createTextNode(`\n\`\`\`${lang}\n${body.replace(/\n$/, "")}\n\`\`\`\n`);
      pre.replaceWith(fence);
    }
    for (const code of clone.querySelectorAll("code")) {
      const body = (code.innerText || code.textContent || "").trim();
      if (body && !body.includes("\n")) code.replaceWith(document.createTextNode("`" + body + "`"));
    }
    return (clone.innerText || clone.textContent || "")
      .replace(/^ChatGPT\s*(?:berkata|said)\s*:?\s*/i, "")
      .replace(/^\d{1,2}:\d{2}(?:\s?[AP]M)?\s*$/gm, "")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }

  async function extractMedia(msgEl) {
    const out = [];
    if (!msgEl) return out;
    const imgs = msgEl.querySelectorAll("img[src]");
    for (const img of imgs) {
      const src = img.currentSrc || img.getAttribute("src") || "";
      if (!src || src.startsWith("data:image/svg") || img.width < 48 || img.height < 48) continue;
      if (out.some((x) => x.url === src)) continue;
      let item = { kind: "image", url: src, mime: "image/png" };
      if (src.startsWith("blob:") || /oaiusercontent|openai\.com/i.test(src)) {
        try {
          const r = await fetch(src, { credentials: "include" });
          if (r.ok) {
            const blob = await r.blob();
            if (blob.size > 500 && blob.size <= 25 * 1024 * 1024 && !/text\/html/i.test(blob.type)) {
              const b64 = await new Promise((res) => {
                const fr = new FileReader();
                fr.onload = () => res(String(fr.result || "").split(",")[1] || "");
                fr.onerror = () => res("");
                fr.readAsDataURL(blob);
              });
              if (b64) item = { kind: "image", name: "chatgpt_image.png", mime: blob.type || "image/png", data: b64, url: src };
            }
          }
        } catch (_) {}
      }
      out.push(item);
    }
    return out;
  }

  function getAssistantEls() {
    let els = Array.from(document.querySelectorAll('[data-message-author-role="assistant"]'));
    if (els.length) return els;
    els = Array.from(document.querySelectorAll('article[data-turn="assistant"], [data-turn="assistant"]'));
    if (els.length) return els;
    els = Array.from(document.querySelectorAll("main .markdown, main .prose")).filter(
      (el) => !el.classList.contains("hidden") && !el.closest('header, nav, form, [data-message-author-role="user"], [data-turn="user"]')
    );
    return els;
  }

  function extractFromBodyTail() {
    const raw = (document.body?.innerText || "").trim();
    const re = /ChatGPT\s*(?:berkata|said)\s*:?\s*/gi;
    let m, lastIdx = -1;
    while ((m = re.exec(raw)) !== null) lastIdx = m.index + m[0].length;
    if (lastIdx < 0) return "";
    let chunk = raw.slice(lastIdx);
    const stopMarkers = [
      /\n\s*Sejauh ini,\s*apakah/i,
      /\n\s*ChatGPT bisa membuat kesalahan/i,
      /\n\s*ChatGPT can make mistakes/i,
      /\n\s*Respons terbaru/i,
      /\n\s*Berpikir\s*$/i,
    ];
    for (const sm of stopMarkers) {
      const hit = chunk.search(sm);
      if (hit >= 0) chunk = chunk.slice(0, hit);
    }
    return chunk.trim();
  }

  async function handleRun(msg, tr) {
    if (hasChallenge()) {
      return { ok: false, challenge: true, error: "ChatGPT meminta verifikasi Cloudflare — buka tab ChatGPT di aplikasi" };
    }
    const prevStop = findStopButton();
    if (prevStop) {
      tr("hentikan respons ChatGPT sebelumnya yang masih berjalan");
      realClick(prevStop);
      for (let i = 0; i < 16 && findStopButton(); i++) await sleep(250);
      await sleep(250);
    }
    const inp = await waitForInput(tr, 12000);
    if (!inp) {
      if (isSignedOut()) return { ok: false, signedOut: true, error: "Belum login akun ChatGPT — buka tab ChatGPT untuk login" };
      return { ok: false, error: "Kolom input ChatGPT belum siap" };
    }

    const beforeMsgs = getAssistantEls().length;
    tr("memilih model");
    if (msg.mode) {
      const mRes = await selectModel(msg.mode);
      if (mRes && mRes.ok === false) return { ok: false, error: mRes.error || "Model tidak tersedia di akun Anda" };
    }

    if (Array.isArray(msg.images) && msg.images.length) {
      tr("mengunggah lampiran");
      await attachFiles(msg.images);
    }

    tr("mengirim prompt");
    const wantPrompt = String(msg.text || "");
    await setInputText(inp, wantPrompt);
    await sleep(380);
    if (wantPrompt.trim() && !((inp.innerText || inp.value || "") + "").trim()) {
      await setInputText(inp, wantPrompt);
      await sleep(250);
    }

    const btn = findSendButton();
    const inpLen = ((inp.innerText || inp.value || "") + "").trim().length;
    tr(`siap kirim inpLen=${inpLen} btn=${btn ? (btn.getAttribute("data-testid") || btn.id || btn.getAttribute("aria-label") || "ok") : "none"} disabled=${!!btn?.disabled}`);
    if (btn && !btn.disabled) {
      realClick(btn);
    } else {
      inp.focus();
      inp.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
      inp.dispatchEvent(new KeyboardEvent("keypress", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
      inp.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
    }
    await sleep(900);
    const btnAfter = findSendButton();
    if (btnAfter && !btnAfter.disabled && ((inp.innerText || inp.value || "") + "").trim().length > 0) {
      realClick(btnAfter);
      await sleep(500);
    }
    const postInp = ((findInput()?.innerText || findInput()?.value || "") + "").trim().length;
    const postAsst = document.querySelectorAll('[data-message-author-role="assistant"]').length;
    const postUser = document.querySelectorAll('[data-message-author-role="user"]').length;
    tr(`postSend inpLen=${postInp} user=${postUser} asst=${postAsst} stop=${!!findStopButton()} url=${location.pathname}`);

    // Wait for assistant message to appear and finish streaming
    tr("menunggu respons ChatGPT");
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
      if (window.__gwbStopFlag) {
        return { ok: false, cancelled: true, error: "Dibatalkan manual oleh pengguna" };
      }
      const stopBtn = findStopButton();
      if (stopBtn) sawStreaming = true;

      const msgs = getAssistantEls();
      const lastEl = msgs.length > beforeMsgs ? msgs[msgs.length - 1] : null;
      if (lastEl) {
        try {
          if (!thoughtExpanded) {
            const expBtn = lastEl.querySelector('button[aria-expanded="false"], [data-testid*="thought"] button, [data-testid*="reasoning"] button');
            if (expBtn && isVisible(expBtn) && /thought|thinking|reason|berpikir|menalar/i.test((expBtn.innerText || expBtn.getAttribute("aria-label") || ""))) {
              realClick(expBtn);
              thoughtExpanded = true;
            }
          }
          const thEl = lastEl.querySelector('[data-testid*="thought"], [data-testid*="reasoning"], [class*="thought"]');
          if (thEl) {
            const rawTh = ((thEl.innerText || thEl.textContent || "") + "")
              .replace(/^(?:Thought|Thinking|Berpikir|Menalar)(?:\s+for\s+\d+\s*\w+|\s+selama\s+\d+\s*\w+)?\s*/i, "")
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
      if (!stopBtn) {
        const contBtn = Array.from(document.querySelectorAll("button")).find((b) => isVisible(b) && !b.disabled && /^(continue generating|lanjutkan membuat|lanjutkan)$/i.test((b.innerText || "").trim()));
        if (contBtn) {
          tr("klik lanjutkan respons ChatGPT");
          realClick(contBtn);
          stableTicks = 0;
          lastOutputAt = Date.now();
          await sleep(400);
          continue;
        }
      }
      const curText = lastEl ? extractAssistantText(lastEl) : (!stopBtn && sawStreaming ? extractFromBodyTail() : "");
      if (!stopBtn && !curText && Date.now() - startTs > 4000) {
        const errBan = detectErrorBanner();
        if (errBan) {
          return { ok: false, limited: errBan.limited, error: `ChatGPT error: ${errBan.text}` };
        }
      }
      if (stopBtn && !curText && !sentThought && (Date.now() - lastOutputAt > noOutputMs)) {
        return { ok: false, error: `ChatGPT stream macet tanpa output (${Math.round(noOutputMs / 1000)}s)` };
      }

      if (curText.length > lastLen) {
        lastLen = curText.length;
        stableTicks = 0;
        lastOutputAt = Date.now();
        if (deadline - Date.now() < 45000 && deadline < maxDeadline) deadline = Math.min(maxDeadline, Date.now() + 60000);
        if (Date.now() - lastTraceAt > 2500) {
          lastTraceAt = Date.now();
          tr(`mengetik (${curText.length} karakter) src=${lastEl ? (lastEl.tagName + "." + String(lastEl.className || "").slice(0, 40)) : "tail"}`);
        }
      } else if ((lastEl || curText.length > 0) && !stopBtn && (curText.length > 0 || sawStreaming)) {
        const contBtn = Array.from(document.querySelectorAll("button")).find((b) => isVisible(b) && /^(?:Continue generating|Lanjutkan(?: membuat)?)$/i.test((b.innerText || "").trim()));
        if (contBtn) {
          realClick(contBtn);
          stableTicks = 0;
          lastOutputAt = Date.now();
          await sleep(300);
          continue;
        }
        const isWaitStub = /^(?:analyzing|reading|thinking|membaca)/i.test(curText.trim()) && curText.trim().length < 55;
        stableTicks++;
        if (stableTicks >= (isWaitStub ? 14 : 2)) {
          let finalText = curText;
          if (!finalText && lastEl) {
            for (let r = 0; r < 3 && !finalText; r++) {
              await sleep(200);
              finalText = extractAssistantText(lastEl);
            }
          }
          if (finalText && finalText.length < 320 && /(?:too many requests|you've reached (?:our|your) (?:usage )?limit|try again later|terlalu banyak permintaan)/i.test(finalText)) {
            return { ok: false, limited: true, error: finalText.trim() };
          }
          const media = lastEl ? await extractMedia(lastEl) : [];
          return {
            ok: true,
            text: finalText,
            thinking: sentThought,
            chatUrl: location.href.split("?")[0],
            media,
          };
        }
      } else if (Date.now() - lastTraceAt > 4000) {
        lastTraceAt = Date.now();
        const tids = Array.from(document.querySelectorAll("[data-testid]")).map((e) => e.getAttribute("data-testid")).slice(0, 20).join(",");
        const btxt = (document.body?.innerText || "").replace(/\s+/g, " ").trim().slice(-240);
        tr(`poll msgs=${msgs.length} stop=${!!stopBtn} tids=[${tids}] tail="${btxt}"`);
      }
      await sleep(160);
    }
    return { ok: false, error: "Timeout menunggu balasan ChatGPT Web" };
  }

  async function listChats(limit = 200) {
    const items = [];
    const seen = new Set();
    try {
      let tok = window.__gwbAccessToken || "";
      if (!tok) {
        const sr = await fetch("/api/auth/session", { credentials: "include" });
        if (sr.ok) { const sd = await sr.json(); tok = sd?.accessToken || ""; if (tok) window.__gwbAccessToken = tok; }
      }
      const hdrs = tok ? { Authorization: `Bearer ${tok}` } : {};
      const r = await fetch(`/backend-api/conversations?offset=0&limit=${Math.min(100, limit)}&order=updated`, { credentials: "include", headers: hdrs });
      if (r.ok) {
        const d = await r.json();
        for (const it of (Array.isArray(d?.items) ? d.items : [])) {
          const cid = String(it?.id || "").trim();
          if (!cid || seen.has(cid)) continue;
          seen.add(cid);
          const rawTs = it?.update_time || it?.create_time;
          const ts = rawTs ? (typeof rawTs === "number" ? (rawTs > 1e12 ? rawTs / 1000 : rawTs) : Date.parse(rawTs) / 1000) : 0;
          items.push({
            cid,
            title: String(it?.title || "Chat").trim(),
            url: `${location.origin}/c/${cid}`,
            ts: Number.isFinite(ts) ? ts : 0,
            pinned: !!it?.is_archived ? false : !!it?.is_pinned,
          });
          if (items.length >= limit) break;
        }
      }
    } catch (_) {}
    if (!items.length) {
      for (const a of document.querySelectorAll('nav a[href*="/c/"]')) {
        const href = a.getAttribute("href") || "";
        const m = href.match(/\/c\/([a-z0-9-]+)/i);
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
    let tok = window.__gwbAccessToken || "";
    if (!tok) {
      try {
        const sr = await fetch("/api/auth/session", { credentials: "include" });
        if (sr.ok) { const sd = await sr.json(); tok = sd?.accessToken || ""; if (tok) window.__gwbAccessToken = tok; }
      } catch (_) {}
    }
    const hdrs = { "Content-Type": "application/json", ...(tok ? { Authorization: `Bearer ${tok}` } : {}) };
    for (const cid of (Array.isArray(cids) ? cids : [])) {
      try {
        const r = await fetch(`/backend-api/conversation/${encodeURIComponent(cid)}`, {
          method: "PATCH", credentials: "include", headers: hdrs, body: JSON.stringify({ is_visible: false }),
        });
        if (r.ok) deleted.push(cid); else failed.push(cid);
      } catch (_) { failed.push(cid); }
    }
    return { ok: true, deleted, failed };
  }

  window.__gwbWvHandle = (msg) => {
    const id = msg?.id || "";
    const tr = (step) => {
      try {
        window.pywebview?.api?.gwb_trace?.(id, `chatgpt: ${step}`);
      } catch (_) {}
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
        return await handleRun(msg, tr);
      }
      return { ok: false, error: "unknown msg type" };
    })().then(send).catch((e) => send({ ok: false, error: String(e?.message || e) }));
    return true;
  };
})();

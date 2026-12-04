// Gemini Web Bridge — ChatGPT Web (chatgpt.com) WebView2 DOM Adapter
// Implements the same window.__gwbWvHandle(msg) contract used by wvengine.py.
(() => {
  if (window.__gwbChatGptInstalled) return;
  window.__gwbChatGptInstalled = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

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
      if (el && isVisible(el)) return el;
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button[data-testid="send-button"]',
      'button[aria-label*="Send prompt"]',
      'button[aria-label*="Send message"]',
      'button[aria-label="Send"]',
      'form button[type="submit"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && isVisible(el)) return el;
    }
    return null;
  }

  function findStopButton() {
    const selectors = [
      'button[data-testid="stop-button"]',
      'button[aria-label*="Stop streaming"]',
      'button[aria-label*="Stop generating"]',
      'button[aria-label="Stop"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && isVisible(el)) return el;
    }
    return null;
  }

  function isSignedOut() {
    if (findInput()) return false;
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
      else if (/\bUpgrade\s+(?:plan|to\s+Plus)\b/i.test(bodyTxt)) tier = "free";
    } catch (_) {}
    return { tier, currentModel };
  }

  async function fetchAccountMeta() {
    const meta = { email: "", name: "", tier: "", loggedIn: false };
    try {
      const r = await fetch("/backend-api/me", { credentials: "include" });
      if (r.ok) {
        const d = await r.json();
        meta.loggedIn = !!(d?.id || d?.email);
        meta.email = d?.email || "";
        meta.name = d?.name || d?.email?.split("@")?.[0] || "";
      }
    } catch (_) {}
    try {
      const r2 = await fetch("/backend-api/accounts/check/v4-2023-04-27", { credentials: "include" });
      if (r2.ok) {
        const d2 = await r2.json();
        const accts = d2?.accounts || {};
        for (const k of Object.keys(accts)) {
          const ent = accts[k]?.entitlement;
          const plan = String(ent?.subscription_plan || "").toLowerCase();
          if (plan.includes("pro")) { meta.tier = "pro"; break; }
          if (plan.includes("plus")) { meta.tier = "plus"; break; }
          if (plan.includes("team")) { meta.tier = "team"; break; }
          if (plan.includes("go")) { meta.tier = "go"; break; }
          if (plan.includes("free") && !meta.tier) meta.tier = "free";
        }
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
      url: location.href,
    };
  }

  async function probeModes() {
    const meta = await fetchAccountMeta();
    const dom = detectTierAndModel();
    const models = [];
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
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let j = 0; j < bin.length; j++) bytes[j] = bin.charCodeAt(j);
      const mime = it.mime || "image/png";
      const name = it.name || `attachment_${i + 1}.png`;
      dt.items.add(new File([bytes], name, { type: mime }));
    }
    if (!dt.files.length) return;
    inp.files = dt.files;
    inp.dispatchEvent(new Event("change", { bubbles: true }));
    await sleep(900);
  }

  async function selectModel(modeObj) {
    const want = String(modeObj?.model || "").toLowerCase().trim();
    if (!want || want === "auto") return;
    const sw = document.querySelector(
      'button[data-testid="model-switcher-dropdown-button"], button[aria-label*="Model selector"]'
    );
    if (!sw) return;
    const cur = (sw.innerText || "").toLowerCase();
    const aliases = {
      "gpt-5": ["gpt-5", "5"],
      "gpt-5-thinking": ["thinking", "gpt-5 thinking"],
      "gpt-4o": ["4o", "gpt-4o"],
      "o3": ["o3"],
      "o4-mini": ["o4-mini", "o4 mini"],
    };
    const needles = aliases[want] || [want.replace(/^gpt-/, "")];
    if (needles.some((n) => cur.includes(n))) return;
    realClick(sw);
    await sleep(350);
    const items = Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemradio"], [data-testid*="model-switcher"] button'));
    const match = items.find((it) => {
      const txt = (it.innerText || "").toLowerCase();
      return needles.some((n) => txt.includes(n));
    });
    if (match) {
      realClick(match);
      await sleep(250);
    } else {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    }
  }

  function extractAssistantText(msgEl) {
    if (!msgEl) return "";
    const md = msgEl.querySelector(".markdown, .prose") || msgEl;
    const clone = md.cloneNode(true);
    // Format code blocks cleanly as fenced markdown
    for (const pre of clone.querySelectorAll("pre")) {
      const code = pre.querySelector("code");
      const cls = code?.className || "";
      const langM = cls.match(/language-([a-z0-9_+-]+)/i);
      const lang = langM ? langM[1] : "";
      const body = (code ? code.innerText || code.textContent : pre.innerText || pre.textContent) || "";
      const fence = document.createTextNode(`\n\`\`\`${lang}\n${body.replace(/\n$/, "")}\n\`\`\`\n`);
      pre.replaceWith(fence);
    }
    return (clone.innerText || clone.textContent || "").trim();
  }

  function extractMedia(msgEl) {
    const out = [];
    if (!msgEl) return out;
    const imgs = msgEl.querySelectorAll("img[src]");
    for (const img of imgs) {
      const src = img.getAttribute("src") || "";
      if (!src || src.startsWith("data:image/svg") || img.width < 48 || img.height < 48) continue;
      if (!out.some((x) => x.url === src)) {
        out.push({ kind: "image", url: src, mime: "image/png" });
      }
    }
    return out;
  }

  async function handleRun(msg, tr) {
    if (hasChallenge()) {
      return { ok: false, challenge: true, error: "ChatGPT meminta verifikasi Cloudflare — buka tab ChatGPT di aplikasi" };
    }
    const inp = findInput();
    if (!inp) {
      if (isSignedOut()) return { ok: false, signedOut: true, error: "Belum login akun ChatGPT — buka tab ChatGPT untuk login" };
      return { ok: false, error: "Kolom input ChatGPT belum siap" };
    }

    const beforeMsgs = document.querySelectorAll('[data-message-author-role="assistant"]').length;
    tr("memilih model");
    if (msg.mode) await selectModel(msg.mode);

    if (Array.isArray(msg.images) && msg.images.length) {
      tr("mengunggah lampiran");
      await attachFiles(msg.images);
    }

    tr("mengirim prompt");
    await setInputText(inp, String(msg.text || ""));
    await sleep(180);

    const btn = findSendButton();
    if (btn && !btn.disabled) {
      realClick(btn);
    } else {
      inp.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
    }

    // Wait for assistant message to appear and finish streaming
    tr("menunggu respons ChatGPT");
    const deadline = Date.now() + 300000;
    let lastLen = 0;
    let stableTicks = 0;
    let sawStreaming = false;
    let lastTraceAt = 0;

    while (Date.now() < deadline) {
      if (window.__gwbStopFlag) {
        return { ok: false, cancelled: true, error: "Dibatalkan manual oleh pengguna" };
      }
      const stopBtn = findStopButton();
      if (stopBtn) sawStreaming = true;

      const msgs = document.querySelectorAll('[data-message-author-role="assistant"]');
      const lastEl = msgs.length > beforeMsgs ? msgs[msgs.length - 1] : null;
      const curText = lastEl ? extractAssistantText(lastEl) : "";

      if (curText.length > lastLen) {
        lastLen = curText.length;
        stableTicks = 0;
        if (Date.now() - lastTraceAt > 2500) {
          lastTraceAt = Date.now();
          tr(`mengetik (${curText.length} karakter)`);
        }
      } else if (lastEl && !stopBtn && (curText.length > 0 || sawStreaming)) {
        stableTicks++;
        if (stableTicks >= 5) {
          const media = extractMedia(lastEl);
          return {
            ok: true,
            text: curText,
            chatUrl: location.href.split("?")[0],
            media,
          };
        }
      }
      await sleep(220);
    }
    return { ok: false, error: "Timeout menunggu balasan ChatGPT Web" };
  }

  async function listChats(limit = 200) {
    const items = [];
    const links = document.querySelectorAll('nav a[href*="/c/"]');
    for (const a of links) {
      const href = a.getAttribute("href") || "";
      const m = href.match(/\/c\/([a-z0-9-]+)/i);
      if (!m) continue;
      items.push({ cid: m[1], title: (a.innerText || "").trim() || "Chat", url: new URL(href, location.origin).href });
      if (items.length >= limit) break;
    }
    return { ok: true, chats: items };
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
      if (msg?.type === "GWB_MODES") return await probeModes();
      if (msg?.type === "GWB_CHATS") return await listChats(msg.limit || 200);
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

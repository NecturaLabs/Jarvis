const byId = (id) => document.getElementById(id);
// Where Jarvis answers: this page's own server, or the backend named when the page is hosted apart.
const API = document.querySelector('meta[name="jarvis-api"]')?.content || "";
const call = (path, options = {}) => fetch(API + path, { ...options, credentials: "include" });
const input = byId("message");
const mobileQuery = window.matchMedia("(max-width: 48rem)");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const timeFormat = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });
const numberFormat = new Intl.NumberFormat();

let profile;
let activeSubject = null;
let sessionEpoch = 0;
let active;
let request;
let coding = false;
let opening = 0;
let stopRequested = false;
let history = [];
let clip = null;
let speakReplies = false;
let playing = null;
let recording = null;
let drawerOpen = false;
let statusTimer;
let diagnosticsTimer;

class SessionEndedError extends Error {}

const MAX_RECORDING_S = 60;
const MAX_MESSAGE_LEN = 4000;
const MAX_CACHE_CHATS = 20;
const RATE = 16000;
const NBSP = "\u00a0";
const chatCache = new Map();

byId("login").href = API + "/auth/start";
byId("spotify-connect").href = API + "/spotify/start";

const currentId = () => new URLSearchParams(window.location.search).get("chat");
const show = (id, visible) => { byId(id).hidden = !visible; };
const text = (id, value) => { byId(id).textContent = value; };

function svgIcon(paths, size = 14) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 16 16");
  for (const [tag, attrs] of paths) {
    const el = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    svg.append(el);
  }
  return svg;
}

const ICONS = {
  play: () => svgIcon([["polygon", { points: "4.5,3 13,8 4.5,13", fill: "currentColor", stroke: "none" }]]),
  stop: () => svgIcon([["rect", { x: "3.5", y: "3.5", width: "9", height: "9", rx: "1.5", fill: "currentColor", stroke: "none" }]]),
  copy: () => svgIcon([
    ["rect", { x: "5.5", y: "5.5", width: "8", height: "8", rx: "1.5" }],
    ["path", { d: "M3.5 10.5H3a1.5 1.5 0 0 1-1.5-1.5V3A1.5 1.5 0 0 1 3 1.5h6A1.5 1.5 0 0 1 10.5 3v.5" }],
  ]),
  check: () => svgIcon([["path", { d: "M3 8.5 6.5 12 13 4.5" }]]),
  sun: () => svgIcon([
    ["circle", { cx: "8", cy: "8", r: "3" }],
    ["path", { d: "M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1" }],
  ], 16),
  moon: () => svgIcon([["path", { d: "M13.2 10.4A5.5 5.5 0 0 1 5.6 2.8a5.5 5.5 0 1 0 7.6 7.6Z" }]], 16),
  auto: () => svgIcon([
    ["circle", { cx: "8", cy: "8", r: "5.75" }],
    ["path", { d: "M8 2.25v11.5" }],
    ["path", { d: "M8 2.25a5.75 5.75 0 0 1 0 11.5", fill: "currentColor", stroke: "none" }],
  ], 16),
};

function setButtonContent(button, iconFn, label) {
  const span = document.createElement("span");
  span.textContent = label;
  button.replaceChildren(iconFn(), span);
}

/* --- Theme switcher (System -> Dark -> Light) ---------------------------------------- */

const THEME_ORDER = ["system", "dark", "light"];
const THEME_META = {
  system: { label: "Theme: System", icon: ICONS.auto },
  dark: { label: "Theme: Dark", icon: ICONS.moon },
  light: { label: "Theme: Light", icon: ICONS.sun },
};

function currentTheme() {
  const val = document.documentElement.dataset.theme;
  return val === "dark" || val === "light" ? val : "system";
}

function applyTheme(mode) {
  const metaColorScheme = document.querySelector('meta[name="color-scheme"]');
  if (mode === "dark" || mode === "light") {
    document.documentElement.dataset.theme = mode;
    if (metaColorScheme) metaColorScheme.setAttribute("content", mode);
    try { localStorage.setItem("jarvis-theme", mode); } catch { /* ignore */ }
  } else {
    delete document.documentElement.dataset.theme;
    if (metaColorScheme) metaColorScheme.setAttribute("content", "light dark");
    try { localStorage.removeItem("jarvis-theme"); } catch { /* ignore */ }
  }
  const meta = THEME_META[mode];
  const railBtn = byId("theme-toggle");
  if (railBtn) setButtonContent(railBtn, meta.icon, meta.label);
  const gateBtn = byId("gate-theme-toggle");
  if (gateBtn) {
    gateBtn.replaceChildren(meta.icon());
    gateBtn.setAttribute("aria-label", meta.label);
    gateBtn.title = meta.label;
  }
}

function cycleTheme() {
  const next = THEME_ORDER[(THEME_ORDER.indexOf(currentTheme()) + 1) % THEME_ORDER.length];
  applyTheme(next);
}

byId("theme-toggle").addEventListener("click", cycleTheme);
byId("gate-theme-toggle").addEventListener("click", cycleTheme);
applyTheme(currentTheme());

/* --- Mobile navigation drawer -------------------------------------------------------- */

function setDrawer(open, { returnFocus = false } = {}) {
  const sidebar = byId("sidebar");
  const backdrop = byId("drawer-backdrop");
  const toggle = byId("menu-toggle");
  const main = byId("main");
  if (!mobileQuery.matches) open = false;
  drawerOpen = open;
  sidebar.dataset.drawer = open ? "open" : "closed";
  toggle.setAttribute("aria-expanded", String(open));
  backdrop.hidden = !open;
  backdrop.dataset.open = String(open);
  main.inert = open;
  if (open) byId("drawer-close").focus();
  else if (returnFocus) toggle.focus();
}

byId("menu-toggle").addEventListener("click", () => setDrawer(!drawerOpen));
byId("drawer-close").addEventListener("click", () => setDrawer(false, { returnFocus: true }));
byId("drawer-backdrop").addEventListener("click", () => setDrawer(false, { returnFocus: true }));
window.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && drawerOpen) setDrawer(false, { returnFocus: true });
});
mobileQuery.addEventListener("change", () => {
  if (!mobileQuery.matches && drawerOpen) setDrawer(false);
});

/* --- Dialog light-dismiss fallback (for browsers without native closedby="any") ------ */

if (!("closedBy" in HTMLDialogElement.prototype)) {
  const outside = (event, dialog) => {
    const r = dialog.getBoundingClientRect();
    return event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (event) => { pressedOutside = outside(event, dialog); });
    dialog.addEventListener("pointerup", (event) => { if (pressedOutside && outside(event, dialog)) dialog.close(); });
  }
}

/* --- Composer autosize and character counter ----------------------------------------- */

function syncComposer() {
  if (!window.CSS?.supports?.("field-sizing", "content")) {
    input.style.height = "auto";
    input.style.height = `${input.scrollHeight}px`;
  }
  const len = input.value.length;
  byId("send").dataset.empty = String(!input.value.trim());
  const counter = byId("char-count");
  if (len >= 3200) {
    counter.hidden = false;
    counter.textContent = `${numberFormat.format(len)} / ${numberFormat.format(MAX_MESSAGE_LEN)}`;
    counter.dataset.warn = String(len >= 3800);
  } else {
    counter.hidden = true;
  }
}
input.addEventListener("input", syncComposer);
window.addEventListener("resize", syncComposer);

/* --- Scroll-to-latest floating control ----------------------------------------------- */

function updateJumpButton() {
  const scroll = byId("scroll");
  const away = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight > 140;
  const hasMessages = byId("messages").childElementCount > 0;
  show("jump-latest", away && hasMessages);
}

byId("scroll").addEventListener("scroll", updateJumpButton, { passive: true });
byId("jump-latest").addEventListener("click", () => {
  const scroll = byId("scroll");
  scroll.scrollTo({ top: scroll.scrollHeight, behavior: reducedMotion.matches ? "auto" : "smooth" });
});

/* --- API helper ---------------------------------------------------------------------- */

function speakKey() {
  return activeSubject ? `jarvis-speak-replies:${activeSubject}` : "jarvis-speak-replies";
}

function loadSpeakPreference() {
  try {
    speakReplies = localStorage.getItem(speakKey()) === "1";
  } catch {
    speakReplies = false;
  }
  byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
}

function clearSessionState({ resetUrl = false } = {}) {
  sessionEpoch++;
  opening++;
  active = undefined;
  history = [];
  chatCache.clear();
  clip = null;
  coding = false;
  byId("coding").setAttribute("aria-pressed", "false");
  stopPlaying();
  if (recording) {
    clearInterval(recording.timer);
    recording.node.port.onmessage = null;
    for (const track of recording.stream.getTracks()) track.stop();
    void recording.context.close().catch(() => {});
    recording = null;
    setMic(false, "Speak your message");
  }
  byId("messages").replaceChildren();
  byId("chats").replaceChildren();
  byId("diagnostics-list").replaceChildren();
  text("diagnostics-status", "");
  text("settings-status", "");
  text("error", "");
  text("status", "");
  text("profile", "");
  renderAvatar("J", "");
  input.value = "";
  syncComposer();
  updateChatTitle("");
  setEmpty(true);
  for (const id of ["profile-settings", "diagnostics-panel"]) {
    const dialog = byId(id);
    if (dialog?.open) dialog.close();
  }
  if (resetUrl && window.location.search) {
    const url = new URL(window.location.href);
    url.searchParams.delete("chat");
    window.history.replaceState(null, "", url.pathname + url.search);
  }
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await call(path, options);
  if (response.status === 401) {
    await connect();
    throw new SessionEndedError("Sign in to Jarvis first.");
  }
  if (response.status === 403) {
    const error = await response.clone().json().catch(() => ({}));
    if (error.terms) {
      await connect();
      throw new SessionEndedError("Accept the terms of use first.");
    }
  }
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error || "Jarvis couldn’t complete the request. Try again.");
  }
  return response;
}

/* --- Chat list & safe DOM markdown rendering ----------------------------------------- */

function updateChatTitle(title) {
  const clean = title || "New chat";
  const heading = byId("chat-title");
  heading.textContent = clean;
  heading.title = clean;
  document.title = title ? `${title} · Jarvis Chat` : "Jarvis Chat";
}

function setHistoryDisabled(disabled) {
  for (const link of byId("chats").querySelectorAll("a")) {
    if (disabled) link.setAttribute("aria-disabled", "true");
    else link.removeAttribute("aria-disabled");
  }
}

function cacheChat(chat) {
  if (!chat?.id) return;
  chatCache.delete(chat.id);
  chatCache.set(chat.id, {
    id: chat.id,
    title: chat.title || "",
    messages: Array.isArray(chat.messages) ? chat.messages.slice() : [],
  });
  if (chatCache.size > MAX_CACHE_CHATS) {
    const oldest = chatCache.keys().next().value;
    if (oldest) chatCache.delete(oldest);
  }
}

function renderChatList(recent) {
  history = Array.isArray(recent) ? recent : [];
  byId("chats").replaceChildren(...history.map(({ id, title }) => {
    const link = document.createElement("a");
    link.href = "/?chat=" + encodeURIComponent(id);
    link.textContent = title;
    link.title = title;
    if (id === active) link.setAttribute("aria-current", "page");
    if (request) link.setAttribute("aria-disabled", "true");
    link.addEventListener("click", (event) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (!request) {
        setDrawer(false);
        void openChat(id, true);
      }
    });
    return link;
  }));
  show("empty-history", history.length === 0);
}

function bumpChatHistory(id, title) {
  const next = [{ id, title }, ...history.filter((item) => item.id !== id)].slice(0, 100);
  renderChatList(next);
}

async function listChats() {
  const epoch = sessionEpoch;
  const recent = await (await api("/api/chats")).json();
  if (epoch !== sessionEpoch) return;
  renderChatList(recent);
}

function setEmpty(empty) {
  byId("chat").toggleAttribute("data-empty", empty);
  show("welcome", empty);
  show("examples", empty);
  if (empty) show("jump-latest", false);
}

function renderInline(target, line) {
  const parts = line.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`|\*[^*\n]+\*)/g);
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (!part) continue;
    if (i % 2 === 0) {
      target.append(document.createTextNode(part));
    } else if (part.startsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = part.slice(2, -2);
      target.append(strong);
    } else if (part.startsWith("`")) {
      const code = document.createElement("code");
      code.setAttribute("translate", "no");
      code.textContent = part.slice(1, -1);
      target.append(code);
    } else {
      const em = document.createElement("em");
      em.textContent = part.slice(1, -1);
      target.append(em);
    }
  }
}

function makeCodeBlock(lang, codeText) {
  const wrap = document.createElement("div");
  wrap.className = "code-block";

  const head = document.createElement("div");
  head.className = "code-head";
  const label = document.createElement("span");
  label.className = "code-lang";
  label.setAttribute("translate", "no");
  label.textContent = lang || "code";

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "code-copy";
  setButtonContent(copyBtn, ICONS.copy, "Copy");
  copyBtn.addEventListener("click", () => { void copyText(codeText, copyBtn); });

  head.append(label, copyBtn);
  const pre = document.createElement("pre");
  const code = document.createElement("code");
  code.setAttribute("translate", "no");
  code.textContent = codeText;
  pre.append(code);
  wrap.append(head, pre);
  return wrap;
}

function appendMarkdownBlocks(target, segment) {
  const lines = segment.replace(/^\n+|\n+$/g, "").split("\n");
  if (!lines.length || (lines.length === 1 && !lines[0])) return;
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }

    // Heading (# .. ####)
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const h = document.createElement(heading[1].length <= 2 ? "h3" : "h4");
      renderInline(h, heading[2].trim());
      target.append(h);
      i++;
      continue;
    }

    // Blockquote (> ...)
    if (/^>\s?/.test(line)) {
      const quote = document.createElement("blockquote");
      const qLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      const p = document.createElement("p");
      renderInline(p, qLines.join("\n"));
      quote.append(p);
      target.append(quote);
      continue;
    }

    // Unordered list (- or *)
    if (/^\s*[-*]\s+/.test(line)) {
      const ul = document.createElement("ul");
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const li = document.createElement("li");
        renderInline(li, lines[i].replace(/^\s*[-*]\s+/, ""));
        ul.append(li);
        i++;
      }
      target.append(ul);
      continue;
    }

    // Ordered list (1. ...)
    if (/^\s*\d+\.\s+/.test(line)) {
      const ol = document.createElement("ol");
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const li = document.createElement("li");
        renderInline(li, lines[i].replace(/^\s*\d+\.\s+/, ""));
        ol.append(li);
        i++;
      }
      target.append(ol);
      continue;
    }

    // Regular paragraph until blank line or structural block
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s+|>\s?|\s*[-*]\s+|\s*\d+\.\s+)/.test(lines[i])
    ) {
      para.push(lines[i]);
      i++;
    }
    const p = document.createElement("p");
    renderInline(p, para.join("\n"));
    target.append(p);
  }
}

function formatReply(target, content) {
  target.replaceChildren();
  if (!content) {
    const wait = document.createElement("p");
    wait.className = "thinking";
    wait.textContent = "Thinking…";
    target.append(wait);
    return;
  }
  const fence = /```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match;
  while ((match = fence.exec(content)) !== null) {
    appendMarkdownBlocks(target, content.slice(lastIndex, match.index));
    target.append(makeCodeBlock(match[1], match[2].replace(/\n$/, "")));
    lastIndex = fence.lastIndex;
  }
  appendMarkdownBlocks(target, content.slice(lastIndex));
}

async function copyText(value, button) {
  if (!navigator.clipboard?.writeText) return;
  try {
    await navigator.clipboard.writeText(value);
    setButtonContent(button, ICONS.check, "Copied");
    clearTimeout(button._copyTimer);
    button._copyTimer = setTimeout(() => {
      setButtonContent(button, ICONS.copy, "Copy");
    }, 2000);
  } catch {
    text("error", "Couldn’t copy to the clipboard.");
  }
}

function addMessage(role, content, turn) {
  setEmpty(false);
  const item = document.createElement("li");
  item.className = role;
  const body = document.createElement("div");
  body.className = "msg-body";

  if (role === "assistant") {
    const head = document.createElement("div");
    head.className = "msg-head";
    const badge = document.createElement("img");
    badge.className = "msg-badge";
    badge.src = "/mark.svg";
    badge.alt = "";
    badge.width = 22;
    badge.height = 22;
    const who = document.createElement("strong");
    who.className = "msg-author";
    who.setAttribute("translate", "no");
    who.textContent = "Jarvis";
    head.append(badge, who);
    formatReply(body, content);
    item.append(head, body);
    if (turn !== undefined) item.append(replyTools(turn, content));
  } else {
    const sr = document.createElement("span");
    sr.className = "visually-hidden";
    sr.textContent = "You: ";
    const p = document.createElement("p");
    p.textContent = content;
    body.append(sr, p);
    item.append(body);
  }

  byId("messages").append(item);
  return body;
}

function replyTools(turn, content) {
  const tools = document.createElement("div");
  tools.className = "reply-tools";
  const copy = document.createElement("button");
  copy.type = "button";
  setButtonContent(copy, ICONS.copy, "Copy");
  copy.addEventListener("click", () => { void copyText(content, copy); });
  tools.append(copy);

  if (profile?.speech) {
    const play = document.createElement("button");
    play.type = "button";
    play.dataset.turn = String(turn);
    play.dataset.playing = "false";
    play.className = "play-btn";
    setButtonContent(play, ICONS.play, "Play");
    play.addEventListener("click", () => { void togglePlay(play); });
    tools.append(play);
  }
  return tools;
}

function stopPlaying() {
  if (!playing) return;
  playing.audio.pause();
  URL.revokeObjectURL(playing.audio.src);
  playing.button.dataset.playing = "false";
  setButtonContent(playing.button, ICONS.play, "Play");
  playing = null;
}

async function togglePlay(button) {
  const mine = playing?.button === button;
  stopPlaying();
  if (mine || !active) return;
  setButtonContent(button, ICONS.play, "Loading…");
  button.disabled = true;
  try {
    const response = await api("/api/speak", { chat: active, turn: Number(button.dataset.turn) });
    const audio = new Audio(URL.createObjectURL(await response.blob()));
    playing = { audio, button };
    button.dataset.playing = "true";
    setButtonContent(button, ICONS.stop, "Stop");
    audio.addEventListener("ended", stopPlaying);
    await audio.play();
  } catch (error) {
    stopPlaying();
    setButtonContent(button, ICONS.play, "Play");
    if (error.name !== "NotAllowedError") text("error", error.message);
  } finally {
    button.disabled = false;
  }
}

function scrollDown() {
  const scroll = byId("scroll");
  scroll.scrollTop = scroll.scrollHeight;
  updateJumpButton();
}

function renderChat(chat) {
  active = chat?.id;
  updateChatTitle(chat?.title || "");
  byId("messages").replaceChildren();
  setEmpty(!chat?.messages.length);
  let turn = 0;
  for (const message of chat?.messages || []) {
    addMessage(message.role, message.content, message.role === "assistant" ? turn++ : undefined);
  }
  for (const link of byId("chats").querySelectorAll("a")) {
    if (new URL(link.href).searchParams.get("chat") === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  scrollDown();
}

async function openChat(id, navigate) {
  const load = ++opening;
  const epoch = sessionEpoch;
  if (navigate) window.history.pushState(null, "", id ? "/?chat=" + encodeURIComponent(id) : "/");
  text("error", "");
  stopPlaying();
  if (!id) {
    renderChat(null);
    return;
  }
  const cached = chatCache.get(id);
  if (cached) renderChat(cached);
  try {
    const chat = await (await api("/api/chat?chat=" + encodeURIComponent(id))).json();
    if (load !== opening || epoch !== sessionEpoch || request) return;
    cacheChat(chat);
    const same = cached &&
      cached.title === chat.title &&
      cached.messages.length === chat.messages.length &&
      cached.messages.every((m, idx) => m.role === chat.messages[idx]?.role && m.content === chat.messages[idx]?.content);
    if (!same) renderChat(chat);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    if (load === opening && epoch === sessionEpoch && !request) {
      chatCache.delete(id);
      renderChat(null);
      text("error", error.message);
    }
  }
}

function renderAvatar(name, url) {
  const slot = byId("avatar-slot");
  const initial = byId("initial");
  initial.textContent = (Array.from(name || "J")[0] || "J").toUpperCase();
  slot.querySelector("img")?.remove();
  if (!url) {
    initial.hidden = false;
    return;
  }
  const img = document.createElement("img");
  img.alt = "";
  img.width = 34;
  img.height = 34;
  img.src = url;
  img.addEventListener("error", () => {
    img.remove();
    initial.hidden = false;
  });
  initial.hidden = true;
  slot.append(img);
}

function setShellMode(mode) {
  const shell = byId("shell");
  shell.dataset.mode = mode;
  const isGate = mode === "gate";
  show("gate-bar", isGate);
  show("gate", isGate);
  show("sidebar", !isGate);
  show("chat", !isGate);
  if (isGate) setDrawer(false);
}

function revealShell() {
  byId("shell").removeAttribute("data-loading");
}

function syncModeBadges(isLocal) {
  for (const id of ["mode", "gate-mode"]) {
    const el = byId(id);
    el.textContent = isLocal ? "Local preview" : "";
    el.hidden = !isLocal;
  }
}

async function connect() {
  try {
    const requestedChat = currentId();
    const initPath = requestedChat
      ? `/api/me?init=1&chat=${encodeURIComponent(requestedChat)}`
      : "/api/me?init=1";
    const response = await call(initPath);
    if (!response.ok) throw new Error("Couldn’t reach Jarvis.");
    const nextProfile = await response.json();
    if (nextProfile.status) applyStatus(nextProfile.status);
    const nextSubject = nextProfile.subject ?? null;
    const switchedUser = activeSubject !== null && nextSubject !== activeSubject;
    profile = nextProfile;
    const signedIn = Boolean(profile.name);
    show("reload", false);
    show("terms", false);
    show("signin-facts", false);
    syncModeBadges(Boolean(profile.local));
    if (!signedIn) {
      clearSessionState({ resetUrl: true });
      activeSubject = null;
      setShellMode("gate");
      const denied = new URLSearchParams(window.location.search).get("access");
      text("gate-title", "Sign in to Jarvis");
      text("gate-copy", denied === "denied" ? "This Discord account hasn’t been invited."
        : denied === "retry" ? "Sign-in couldn’t finish. Try again."
        : "Private local-assistant pilot. Use your invited Discord account.");
      show("login", true);
      show("signin-facts", true);
      revealShell();
      return;
    }
    if (!profile.consented) {
      clearSessionState({ resetUrl: true });
      activeSubject = nextSubject;
      setShellMode("gate");
      show("login", false);
      text("gate-title", "Before you start");
      text("gate-copy", "Jarvis Chat is a recorded pilot. Read what that means and agree to continue.");
      show("terms", true);
      revealShell();
      return;
    }
    if (switchedUser) clearSessionState({ resetUrl: true });
    activeSubject = nextSubject;
    loadSpeakPreference();
    setShellMode("app");
    text("profile", profile.name);
    text("profile-role", profile.owner ? "Owner" : "Profile");
    renderAvatar(profile.name, profile.avatar);
    show("logout", !profile.local);
    show("settings", profile.sandbox);
    show("coding", profile.sandbox);
    show("diagnostics", true);
    show("mic", profile.speech && Boolean(navigator.mediaDevices?.getUserMedia && window.AudioWorkletNode));
    show("speak-replies", profile.speech);
    show("switches", profile.sandbox || profile.speech);
    const spotifyResult = new URLSearchParams(location.search).get("spotify");
    if (spotifyResult && profile.sandbox) {
      historyWithoutSpotify();
      await showSettings(spotifyResult === "connected" ? "Spotify connected."
        : "Spotify couldn’t connect. Check that the account is approved for this pilot.");
    }
    if (Array.isArray(profile.chats)) {
      renderChatList(profile.chats);
    } else {
      await listChats();
    }
    if (switchedUser) {
      renderChat(null);
    } else if (requestedChat) {
      if (profile.active) {
        cacheChat(profile.active);
        renderChat(profile.active);
      } else if ("active" in profile) {
        renderChat(null);
        text("error", "This chat could not be found.");
      } else {
        await openChat(requestedChat, false);
      }
    } else {
      renderChat(null);
    }
    syncComposer();
    revealShell();
  } catch (error) {
    applyStatus(null);
    clearSessionState();
    setShellMode("gate");
    show("login", false);
    show("terms", false);
    show("signin-facts", false);
    show("reload", true);
    text("gate-title", "Jarvis Chat");
    text("gate-copy", error.message);
    revealShell();
  }
}

async function verifySessionIdentity() {
  if (!activeSubject || request) return;
  try {
    const response = await call("/api/me");
    if (!response.ok) return;
    const latest = await response.json();
    if (!latest.name || !latest.consented || (latest.subject ?? null) !== activeSubject) {
      await connect();
    }
  } catch {
    // Transient network error; leave status polling to surface offline state.
  }
}

function busy(value) {
  show("send", !value);
  show("stop", value);
  byId("stop").disabled = false;
  byId("new").disabled = value;
  byId("mobile-new").disabled = value;
  byId("coding").disabled = value;
  byId("mic").disabled = value;
  setHistoryDisabled(value);
}

async function readReply(response, onEvent) {
  if (!response.body) throw new Error("This browser couldn’t open the reply.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += value;
      const lines = pending.split("\n");
      pending = lines.pop();
      for (const line of lines) if (line) onEvent(JSON.parse(line));
    }
  } finally {
    await reader.cancel();
    reader.releaseLock();
  }
}

byId("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = input.value.trim();
  if (!message || request) return;
  const epoch = sessionEpoch;
  request = crypto.randomUUID().replaceAll("-", "");
  stopRequested = false;
  text("error", "");
  text("status", "Waiting for Jarvis…");
  busy(true);
  const priorActive = active;
  const priorTitle = byId("chat-title").textContent;
  const priorEmpty = byId("chat").hasAttribute("data-empty");
  input.value = "";
  syncComposer();
  const userItem = addMessage("user", message).parentElement;
  const draft = addMessage("assistant", "");
  const assistantItem = draft.parentElement;
  scrollDown();
  let outcome = "";
  let errorText = "";
  let startedChat;
  let startedTitle = "";
  let replying = false;
  let streamPara = null;
  let pendingDelta = "";
  let rafId = 0;
  let timings;

  const flushStream = () => {
    rafId = 0;
    if (!pendingDelta || epoch !== sessionEpoch) return;
    const scroll = byId("scroll");
    const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
    if (!streamPara) {
      streamPara = document.createElement("p");
      streamPara.append(document.createTextNode(pendingDelta));
      draft.replaceChildren(streamPara);
    } else {
      streamPara.firstChild.appendData(pendingDelta);
    }
    pendingDelta = "";
    if (follow) scrollDown();
  };

  try {
    const sentClip = clip;
    clip = null;
    const response = await api("/api/send", { chat: active ?? null, message, request, coding, clip: sentClip });
    await readReply(response, (event) => {
      if (event.type === "queued") {
        const ahead = event.place - 1;
        text("status", ahead ? `In line behind ${ahead} ${ahead === 1 ? "request" : "requests"}…` : "You’re next in line…");
      } else if (event.type === "waiting") {
        text("status", "Waiting for the model to start…");
      } else if (event.type === "started") {
        startedChat = event.id;
        startedTitle = event.title;
        updateChatTitle(event.title);
      } else if (event.type === "draft") {
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        pendingDelta = "";
        if (!replying) { replying = true; text("status", "Jarvis is replying…"); }
        const scroll = byId("scroll");
        const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
        if (!streamPara) {
          streamPara = document.createElement("p");
          streamPara.append(document.createTextNode(event.text));
          draft.replaceChildren(streamPara);
        } else {
          streamPara.firstChild.data = event.text;
        }
        if (follow) scrollDown();
      } else if (event.type === "text") {
        if (!replying) { replying = true; text("status", "Jarvis is replying…"); }
        pendingDelta += event.text;
        if (!rafId) rafId = requestAnimationFrame(flushStream);
      } else if (event.type === "done") {
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        pendingDelta = "";
        active = startedChat;
        window.history.replaceState(null, "", "/?chat=" + encodeURIComponent(active));
        const scroll = byId("scroll");
        const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
        formatReply(draft, event.text);
        const turn = typeof event.turn === "number"
          ? event.turn
          : Math.max(0, byId("messages").querySelectorAll("li.assistant").length - 1);
        assistantItem.querySelector(".reply-tools")?.remove();
        assistantItem.append(replyTools(turn, event.text));
        const prev = chatCache.get(active);
        const nextMsgs = prev ? prev.messages.slice() : [];
        nextMsgs.push({ role: "user", content: message }, { role: "assistant", content: event.text });
        const chatTitle = startedTitle || byId("chat-title").textContent;
        cacheChat({ id: active, title: chatTitle, messages: nextMsgs.slice(-200) });
        bumpChatHistory(active, chatTitle);
        if (follow) scrollDown();
        outcome = "Reply ready.";
        timings = event.timings;
      } else if (event.type === "stopped") {
        outcome = "Reply stopped.";
      } else if (event.type === "error") {
        throw new Error(event.error);
      }
    });
    if (!outcome) throw new Error("The connection ended before Jarvis finished. Try again.");
  } catch (error) {
    if (!(error instanceof SessionEndedError)) errorText = error.message;
  } finally {
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    request = undefined;
    busy(false);
    if (epoch !== sessionEpoch) return;
    text("status", outcome && timings ? `${outcome} ${describeTimings(timings)}` : outcome);
    if (outcome === "Reply ready.") {
      if (byId("messages").querySelectorAll("li.assistant").length > 100) {
        await openChat(active, false);
      }
      if (epoch !== sessionEpoch) return;
      if (speakReplies) {
        const playBtn = assistantItem.querySelector(".reply-tools .play-btn");
        if (playBtn) void togglePlay(playBtn);
      }
    } else {
      userItem.remove();
      assistantItem.remove();
      updateChatTitle(priorActive ? priorTitle : "");
      setEmpty(priorEmpty && byId("messages").childElementCount === 0);
      if (!input.value) {
        input.value = message;
        syncComposer();
      }
    }
    if (errorText) text("error", errorText);
    if (stopRequested || errorText) input.focus();
  }
});

function seconds(value) {
  return value < 10 ? `${value.toFixed(1)}${NBSP}s` : `${Math.round(value)}${NBSP}s`;
}

function describeTimings(t) {
  const parts = [];
  if (t.waited_s >= 0.5) parts.push(`waited ${seconds(t.waited_s)} in line`);
  if (t.model_wait_s >= 0.5) parts.push(`${seconds(t.model_wait_s)} for the model`);
  parts.push(`answered in ${seconds(t.reply_s)}`);
  return parts.join(", ").replace(/^./, (c) => c.toUpperCase()) + ".";
}

function startNewChat() {
  if (request) return;
  setDrawer(false);
  input.value = "";
  syncComposer();
  void openChat(null, true);
  input.focus();
}

input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !request) {
    event.preventDefault();
    byId("form").requestSubmit();
  }
});
byId("new").addEventListener("click", startNewChat);
byId("mobile-new").addEventListener("click", startNewChat);

byId("stop").addEventListener("click", async () => {
  if (!request) return;
  byId("stop").disabled = true;
  stopRequested = true;
  try {
    await api("/api/stop", { request });
  } catch (error) {
    byId("stop").disabled = false;
    text("error", error.message);
  }
});
byId("logout").addEventListener("click", async () => {
  const btn = byId("logout");
  btn.disabled = true;
  try {
    await api("/auth/logout", {});
    clearSessionState({ resetUrl: true });
    activeSubject = null;
    try { localStorage.setItem("jarvis-auth-event", String(Date.now())); } catch { /* ignore */ }
    window.location.assign("/");
  } catch (error) {
    btn.disabled = false;
    if (!(error instanceof SessionEndedError)) text("error", error.message);
  }
});
byId("reload").addEventListener("click", connect);
byId("coding").addEventListener("click", () => {
  coding = !coding;
  byId("coding").setAttribute("aria-pressed", String(coding));
});

function historyWithoutSpotify() {
  const url = new URL(location.href);
  url.searchParams.delete("spotify");
  window.history.replaceState(null, "", url.pathname + url.search);
}

async function showSettings(status = "") {
  const epoch = sessionEpoch;
  setDrawer(false);
  const dialog = byId("profile-settings");
  if (!dialog.open) dialog.showModal();
  text("settings-status", status || "Loading settings…");
  try {
    const data = await (await api("/api/profile")).json();
    if (epoch !== sessionEpoch) return;
    byId("assistant-name").value = data.name;
    byId("personality").value = data.personality;
    const select = byId("voice");
    select.replaceChildren(...data.voices.map(({ id, name }) => new Option(name, id)));
    select.value = data.voice;
    show("spotify-settings", data.spotify);
    show("spotify-connect", !data.spotify_linked);
    show("spotify-disconnect", data.spotify_linked);
    text("spotify-status", data.spotify_linked ? "Connected to this profile." : "Use your own Spotify account.");
    text("settings-status", status);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    text("settings-status", error.message);
  }
}

byId("settings").addEventListener("click", () => { void showSettings(); });
byId("profile-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const saveBtn = byId("save-settings");
  saveBtn.disabled = true;
  saveBtn.textContent = "Saving…";
  try {
    await api("/api/profile", {
      name: byId("assistant-name").value,
      personality: byId("personality").value,
      voice: byId("voice").value,
    });
    text("settings-status", "Settings saved for your next reply.");
  } catch (error) {
    text("settings-status", error.message);
  } finally {
    saveBtn.disabled = false;
    saveBtn.textContent = "Save settings";
  }
});
byId("spotify-disconnect").addEventListener("click", async () => {
  try {
    await api("/spotify/disconnect", {});
    await showSettings("Spotify disconnected.");
  } catch (error) {
    text("settings-status", error.message);
  }
});

for (const button of document.querySelectorAll("[data-prompt]")) {
  button.addEventListener("click", () => {
    input.value = button.dataset.prompt;
    syncComposer();
    input.focus();
  });
}

byId("terms").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submitBtn = byId("terms-submit");
  submitBtn.disabled = true;
  submitBtn.textContent = "Continuing…";
  try {
    await api("/api/consent", { version: profile.terms });
    await connect();
  } catch (error) {
    text("gate-copy", error.message);
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Agree and continue";
  }
});

/* --- Microphone & WAV recording ------------------------------------------------------ */

function writeWav(samples) {
  const view = new DataView(new ArrayBuffer(44 + samples.length * 2));
  const word = (at, value) => { for (let i = 0; i < 4; i++) view.setUint8(at + i, value.charCodeAt(i)); };
  word(0, "RIFF"); view.setUint32(4, 36 + samples.length * 2, true); word(8, "WAVE");
  word(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, RATE, true); view.setUint32(28, RATE * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  word(36, "data"); view.setUint32(40, samples.length * 2, true);
  samples.forEach((value, i) => view.setInt16(44 + i * 2, Math.max(-1, Math.min(1, value)) * 0x7fff, true));
  return new Blob([view], { type: "audio/wav" });
}

async function resample(chunks, rate) {
  const length = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const source = new Float32Array(length);
  let at = 0;
  for (const chunk of chunks) { source.set(chunk, at); at += chunk.length; }
  if (rate === RATE) return source;
  const offline = new OfflineAudioContext(1, Math.ceil(length * RATE / rate), RATE);
  const buffer = offline.createBuffer(1, length, rate);
  buffer.copyToChannel(source, 0);
  const node = offline.createBufferSource();
  node.buffer = buffer;
  node.connect(offline.destination);
  node.start();
  return (await offline.startRendering()).getChannelData(0);
}

function setMic(on, label) {
  const mic = byId("mic");
  mic.dataset.recording = String(on);
  mic.setAttribute("aria-label", label);
  mic.title = label;
}

async function startRecording() {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  const context = new AudioContext();
  await context.audioWorklet.addModule("/recorder.js");
  const node = new AudioWorkletNode(context, "jarvis-recorder");
  const chunks = [];
  node.port.onmessage = (event) => { chunks.push(event.data); };
  context.createMediaStreamSource(stream).connect(node);
  const began = Date.now();
  const timer = setInterval(() => {
    const elapsed = (Date.now() - began) / 1000;
    text("status", `Listening… ${Math.floor(elapsed)}${NBSP}s. Select the microphone again to finish.`);
    if (elapsed >= MAX_RECORDING_S) void finishRecording();
  }, 250);
  recording = { stream, context, node, chunks, timer };
  setMic(true, "Finish speaking");
  text("status", "Listening…");
}

async function finishRecording() {
  const current = recording;
  if (!current) return;
  recording = null;
  clearInterval(current.timer);
  setMic(false, "Speak your message");
  current.node.port.onmessage = null;
  for (const track of current.stream.getTracks()) track.stop();
  const rate = current.context.sampleRate;
  await current.context.close();
  byId("mic").disabled = true;
  text("status", "Turning your speech into text…");
  try {
    const samples = await resample(current.chunks, rate);
    const response = await call("/api/transcribe", { method: "POST", headers: { "Content-Type": "audio/wav" }, body: writeWav(samples) });
    const result = await response.json().catch(() => ({}));
    if (response.status === 401 || (response.status === 403 && result.terms)) { await connect(); return; }
    if (!response.ok) throw new Error(result.error || "Jarvis couldn’t make out that recording.");
    if (!result.text) throw new Error("Jarvis didn’t hear any words. Try again a little closer to the microphone.");
    input.value = input.value.trim() ? `${input.value.trim()} ${result.text}` : result.text;
    syncComposer();
    clip = result.clip;
    text("status", "Check the text, then send it.");
    input.focus();
  } catch (error) {
    text("status", "");
    text("error", error.message);
  } finally {
    byId("mic").disabled = Boolean(request);
  }
}

byId("mic").addEventListener("click", async () => {
  if (recording) { await finishRecording(); return; }
  text("error", "");
  try {
    await startRecording();
  } catch (error) {
    text("error", error.name === "NotAllowedError" ? "Allow microphone access in your browser to speak to Jarvis." : "Jarvis couldn’t open your microphone.");
  }
});

byId("speak-replies").addEventListener("click", () => {
  speakReplies = !speakReplies;
  byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
  if (!speakReplies) stopPlaying();
  try { localStorage.setItem(speakKey(), speakReplies ? "1" : "0"); } catch { /* kept for this page only */ }
});

/* --- Live service status ------------------------------------------------------------- */

function applyStatus(s) {
  let label = "Offline";
  let detail = "Jarvis isn’t answering: the PC or its connection is down.";
  let state = "down";
  if (s?.model && s?.line) {
    const busyCount = s.line.waiting + s.line.running;
    state = "partial";
    if (!s.model.reachable) [label, detail] = ["Model offline", "Jarvis is up, but its model server isn’t answering."];
    else if (s.model.state === "loading") [label, detail] = ["Starting", "Jarvis is loading its model."];
    else if (s.model.state === "failed") [label, detail] = ["Model failed", "Jarvis’s model failed to load."];
    else {
      state = "up";
      [label, detail] = busyCount
        ? [`Online · ${busyCount}${NBSP}busy`, `Jarvis is online, with ${busyCount} ${busyCount === 1 ? "request" : "requests"} in progress.`]
        : ["Online", "Jarvis is online and ready."];
    }
  }
  for (const id of ["status-pill", "gate-pill", "gate-status"]) {
    const node = byId(id);
    const nextText = id === "gate-status" ? detail : label;
    const textEl = node.querySelector(".status-text") || node;
    if (textEl.textContent !== nextText) textEl.textContent = nextText;
    node.title = detail;
    node.dataset.state = state;
  }
}

async function showStatus() {
  try {
    const response = await call("/api/status");
    if (!response.ok) throw new Error();
    applyStatus(await response.json());
  } catch {
    applyStatus(null);
  }
}

function startStatusPolling() {
  clearInterval(statusTimer);
  statusTimer = setInterval(() => {
    if (!document.hidden) void showStatus();
  }, 15000);
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    void showStatus();
    void verifySessionIdentity();
  }
});
window.addEventListener("storage", (event) => {
  if (event.key === "jarvis-auth-event") void connect();
});
startStatusPolling();

/* --- Diagnostics telemetry ----------------------------------------------------------- */

function capitalize(word) {
  return word ? word[0].toUpperCase() + word.slice(1) : "Unknown";
}

function fact(list, label, value, { tone = "", numeric = false, meter = null } = {}) {
  const term = document.createElement("dt");
  term.textContent = label;
  const detail = document.createElement("dd");
  const row = document.createElement("span");
  row.className = "fact-val";
  if (tone) {
    row.classList.add(tone);
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.setAttribute("aria-hidden", "true");
    row.append(dot);
  }
  if (numeric) row.classList.add("num");
  row.append(document.createTextNode(value));
  detail.append(row);
  if (meter) {
    const bar = document.createElement("progress");
    bar.className = "disk-meter";
    bar.max = meter.max;
    bar.value = meter.value;
    bar.setAttribute("aria-label", label);
    detail.append(bar);
  }
  list.append(term, detail);
}

function size(bytes) {
  return bytes >= 1e9
    ? `${(bytes / 1e9).toFixed(1)}${NBSP}GB`
    : `${Math.round(bytes / 1e6)}${NBSP}MB`;
}

async function loadDiagnostics() {
  const epoch = sessionEpoch;
  try {
    const d = await (await api("/api/diagnostics")).json();
    if (epoch !== sessionEpoch) return;
    const list = document.createElement("dl");
    const model = d.model;
    fact(list, "Model", model.reachable ? (model.name || "Unknown") : "Unreachable", {
      tone: model.reachable ? "" : "bad",
    });
    const modelBad = !model.reachable || model.state === "failed";
    const modelGood = model.reachable && model.state === "loaded";
    fact(
      list,
      "Model state",
      model.reachable
        ? `${capitalize(model.state)}, answered in ${model.latency_ms}${NBSP}ms`
        : "The model server isn’t answering.",
      { tone: modelBad ? "bad" : modelGood ? "good" : "", numeric: model.reachable },
    );
    const line = d.line;
    fact(list, "Requests", `${line.running} of ${line.slots} running, ${line.waiting} waiting`, { numeric: true });
    fact(
      list,
      "Your request",
      line.mine_running ? "Running now" : line.place ? `Number ${line.place} in line` : "None",
      { numeric: Boolean(line.place) },
    );
    if (line.last?.reply_s !== undefined) {
      fact(list, "Your last reply", describeTimings(line.last), { numeric: true });
    }
    fact(list, "Speech to text", d.speech.transcribe ? "Available" : "Unavailable", {
      tone: d.speech.transcribe ? "good" : "bad",
    });
    fact(list, "Spoken replies", d.speech.speak ? "Available" : "Unavailable", {
      tone: d.speech.speak ? "good" : "bad",
    });
    if (d.workspace) {
      fact(
        list,
        "Workspace",
        d.workspace.used === null
          ? `${size(d.workspace.size)}, mounted when needed`
          : `${size(d.workspace.used)} of ${size(d.workspace.size)} used`,
        {
          numeric: true,
          meter: d.workspace.used === null ? null : { value: d.workspace.used, max: d.workspace.size },
        },
      );
    }
    fact(
      list,
      "Recorded",
      d.recorded.speech
        ? "Messages, replies, steps, voice recordings and spoken replies"
        : "Messages, replies and steps",
    );
    fact(list, "Terms of use", `Accepted, version ${d.terms}`);
    fact(list, "Jarvis version", d.version);
    list.id = "diagnostics-list";
    list.className = "facts";
    byId("diagnostics-list").replaceWith(list);
    text("diagnostics-status", `Updated ${timeFormat.format(new Date())}.`);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    text("diagnostics-status", error.message);
  }
}

byId("diagnostics").addEventListener("click", () => {
  setDrawer(false);
  byId("diagnostics-panel").showModal();
  void loadDiagnostics();
  clearInterval(diagnosticsTimer);
  diagnosticsTimer = setInterval(loadDiagnostics, 5000);
});
byId("diagnostics-panel").addEventListener("close", () => clearInterval(diagnosticsTimer));

window.addEventListener("popstate", () => { if (!request) void openChat(currentId(), false); });
void connect();

const byId = (id) => document.getElementById(id);
// Where Jarvis answers: this page's own server, or the backend named when the page is hosted apart.
const API = document.querySelector('meta[name="jarvis-api"]')?.content || "";
const PAGE_BUILD = document.querySelector('meta[name="jarvis-build"]')?.content || "";
const call = (path, options = {}) => fetch(API + path, { ...options, credentials: "include" });
const input = byId("message");
const mobileQuery = window.matchMedia("(max-width: 48rem), (max-width: 60rem) and (max-height: 30rem)");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const numberFormat = new Intl.NumberFormat();

let profile;
let activeSubject = null;
let sessionEpoch = 0;
let connecting = 0;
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
let lastStatus = null;
let lastTimings = null;
let contextState = null;
let slashItems = [];
let slashIndex = 0;
let initialServerBuild = null;
let updateDetected = false;
let updateDismissed = false;
let lastVersionCheck = 0;
let activeView = "chat";
let currentFilesPath = "";
let selectedFile = null;
let filesLoad = 0;
let filePreviewLoad = 0;
let renamingFile = null;
let assistantName = "Jarvis";

class SessionEndedError extends Error {}

const MAX_RECORDING_S = 60;
const MAX_MESSAGE_LEN = 10000;
const MAX_PERSONALITY_LEN = 2000;
const MAX_CACHE_CHATS = 20;
const MAX_IMAGES = 4;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"]);
const RATE = 16000;
const NBSP = "\u00a0";
const chatCache = new Map();
const pendingImages = [];
const bubbleUrls = [];

// The turn being answered: its chat (known once the server starts it), the view that shows it and
// its list items. Another chat may be shown meanwhile; the items go back when its chat returns.
let liveTurn = null;
let viewToken = 0;
const showingLive = () => liveTurn !== null && liveTurn.view === viewToken;
let deleting = null; // { ids, title } of the chats the delete dialog asks about
let selectingChats = false; // the chat list shows a checkbox on each row
const selectedChats = new Set();
// The memory view: the search shown, the memories listed so far and the ones ticked.
const memory = { query: "", offset: 0, more: false, items: [], selected: new Map(), load: 0, count: 0 };
let forgetting = null; // the memories the forget dialog asks about: [{ id, stamp }]

byId("login").href = API + "/auth/start";
byId("login-google").href = API + "/auth/google/start";
byId("spotify-connect").href = API + "/spotify/start";

const currentId = () => new URLSearchParams(window.location.search).get("chat");
const show = (id, visible) => { byId(id).hidden = !visible; };
const text = (id, value) => { byId(id).textContent = value; };
const clipLabel = (value, max = 80) => {
  const clean = String(value || "").replace(/\s+/g, " ").trim();
  return clean.length > max ? `${clean.slice(0, max - 1)}…` : clean;
};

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
  trash: () => svgIcon([
    ["path", { d: "M2.75 4.25h10.5M6.25 4.25V2.75h3.5v1.5M4.25 4.25l.6 8.6a1.25 1.25 0 0 0 1.25 1.15h3.8a1.25 1.25 0 0 0 1.25-1.15l.6-8.6" }],
  ]),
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
  folder: () => svgIcon([
    ["path", { d: "M2 4.25A1.25 1.25 0 0 1 3.25 3h3l1.35 1.5h5.15A1.25 1.25 0 0 1 14 5.75v6A1.25 1.25 0 0 1 12.75 13H3.25A1.25 1.25 0 0 1 2 11.75Z" }],
  ], 15),
  file: () => svgIcon([
    ["path", { d: "M4 2.25h5l3 3v8.5H4Z" }],
    ["path", { d: "M9 2.25v3h3" }],
  ], 15),
  up: () => svgIcon([["path", { d: "M8 12.5v-9m-3.5 3.5L8 3.5l3.5 3.5" }]], 14),
  download: () => svgIcon([
    ["path", { d: "M8 2.5v8m-3.25-3.25L8 10.5l3.25-3.25" }],
    ["path", { d: "M2.75 12.5h10.5" }],
  ], 14),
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
  const uploading = pendingImages.some((item) => item.uploading);
  const readyImages = pendingImages.some((item) => item.id);
  byId("send").dataset.empty = String((!input.value.trim() && !readyImages) || uploading);
  byId("send").disabled = uploading;
  const counter = byId("char-count");
  if (len >= 8000) {
    counter.hidden = false;
    counter.textContent = `${numberFormat.format(len)} / ${numberFormat.format(MAX_MESSAGE_LEN)}`;
    counter.dataset.warn = String(len >= 9500);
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

function codingKey() {
  return activeSubject ? `jarvis-coding:${activeSubject}` : "jarvis-coding";
}

function loadSpeakPreference() {
  try {
    speakReplies = localStorage.getItem(speakKey()) === "1";
  } catch {
    speakReplies = false;
  }
  byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
}

function loadCodingPreference() {
  if (!profile?.sandbox) {
    coding = false;
  } else {
    try {
      coding = localStorage.getItem(codingKey()) === "1";
    } catch {
      coding = false;
    }
  }
  byId("coding").setAttribute("aria-pressed", String(coding));
}

// The name the profile gave its assistant, shown on replies and in status lines (text only).
function setAssistantName(name) {
  assistantName = typeof name === "string" && name.trim() ? name.trim() : "Jarvis";
  byId("message").placeholder = `Message ${assistantName}… (type / for commands)`;
  for (const el of document.querySelectorAll(".msg-author[data-assistant]")) el.textContent = assistantName;
}

function clearSessionState({ resetUrl = false } = {}) {
  sessionEpoch++;
  setAssistantName("");
  opening++;
  active = undefined;
  history = [];
  chatCache.clear();
  clip = null;
  clearPendingImages();
  revokeBubbleUrls();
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
  setChatSelecting(false);
  resetMemoryView();
  byId("diagnostics-list").replaceChildren();
  byId("assistant-name").value = "";
  byId("personality").value = "";
  byId("voice").replaceChildren();
  voiceDetails.clear();
  text("voice-about", "");
  savedProfileSnapshot = null;
  filesLoad++;
  filePreviewLoad++;
  renamingFile = null;
  currentFilesPath = "";
  selectedFile = null;
  setActiveView("chat");
  byId("files-list").replaceChildren();
  byId("files-crumbs").replaceChildren();
  text("files-error", "");
  text("files-usage", "");
  show("files-usage", false);
  show("file-head", false);
  show("file-code", false);
  text("file-content", "");
  text("file-placeholder", "Select a file from your workspace to preview its contents.");
  show("file-placeholder", true);
  lastTimings = null;
  updateContextMeter(null);
  closeSlashMenu();
  text("diagnostics-status", "");
  setSettingsStatus("");
  text("error", "");
  text("status", "");
  text("profile", "");
  text("profile-role", "");
  renderAvatar("J", "");
  input.value = "";
  syncComposer();
  updateChatTitle("");
  setEmpty(true);
  for (const id of ["profile-settings", "diagnostics-panel", "rename-file", "delete-chat", "forget-memory"]) {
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

// While a reply runs the list stays open to browse; only deleting waits for the reply.
function setHistoryDisabled(disabled) {
  for (const button of byId("chats").querySelectorAll(".chat-delete")) button.disabled = disabled;
  syncChatSelection();
}

function markLiveChat() {
  for (const row of byId("chats").querySelectorAll(".chat-row")) {
    const live = Boolean(liveTurn?.chat) && row.dataset.chat === liveTurn.chat;
    row.dataset.live = String(live);
    const label = row.querySelector(".chat-live");
    if (label) label.hidden = !live;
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
    const row = document.createElement("div");
    row.className = "chat-row";
    row.dataset.chat = id;
    const link = document.createElement("a");
    link.href = "/?chat=" + encodeURIComponent(id);
    link.title = title;
    link.tabIndex = selectingChats ? -1 : 0;
    const live = document.createElement("span");
    live.className = "visually-hidden chat-live";
    live.textContent = " (replying)";
    live.hidden = true;
    link.append(title, live);
    if (id === active) link.setAttribute("aria-current", "page");
    const shortTitle = clipLabel(title);
    const pick = document.createElement("input");
    pick.type = "checkbox";
    pick.className = "chat-pick";
    pick.checked = selectedChats.has(id);
    pick.hidden = !selectingChats;
    pick.setAttribute("aria-label", `Select “${shortTitle}”`);
    pick.addEventListener("change", () => {
      if (pick.checked) selectedChats.add(id);
      else selectedChats.delete(id);
      syncChatSelection();
    });
    link.addEventListener("click", (event) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (selectingChats) {
        pick.checked = !pick.checked;
        pick.dispatchEvent(new Event("change"));
        return;
      }
      setDrawer(false);
      setActiveView("chat");
      void openChat(id, true);
    });
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "chat-delete";
    remove.title = "Delete chat";
    remove.setAttribute("aria-label", `Delete chat “${shortTitle}”`);
    remove.append(ICONS.trash());
    remove.disabled = Boolean(request);
    remove.hidden = selectingChats;
    remove.addEventListener("click", () => askDeleteChat([id], title));
    row.append(pick, link, remove);
    return row;
  }));
  for (const id of [...selectedChats]) if (!history.some((item) => item.id === id)) selectedChats.delete(id);
  markLiveChat();
  show("empty-history", history.length === 0);
  if (!history.length) setChatSelecting(false);
  show("chats-select", history.length > 0);
  syncChatSelection();
}

function setChatSelecting(on) {
  selectingChats = on;
  if (!on) selectedChats.clear();
  byId("sidebar").toggleAttribute("data-selecting", on);
  const toggle = byId("chats-select");
  toggle.textContent = on ? "Done" : "Select";
  toggle.setAttribute("aria-pressed", String(on));
  for (const row of byId("chats").querySelectorAll(".chat-row")) {
    const pick = row.querySelector(".chat-pick");
    pick.hidden = !on;
    pick.checked = selectedChats.has(row.dataset.chat);
    row.querySelector("a").tabIndex = on ? -1 : 0;
    row.querySelector(".chat-delete").hidden = on;
  }
  show("chats-bulk", on);
  syncChatSelection();
}

function syncChatSelection() {
  const count = selectedChats.size;
  text("chats-bulk-count", count ? `${count} selected` : "None selected");
  byId("chats-bulk-delete").disabled = !count || Boolean(request);
  const all = history.length > 0 && count === history.length;
  byId("chats-bulk-all").textContent = all ? "Clear" : "Select all";
}

function askDeleteChat(ids, title) {
  if (request || !ids.length) return;
  const resolvedTitle = title || (ids.length === 1 ? history.find((item) => item.id === ids[0])?.title || "" : "");
  deleting = { ids, title: resolvedTitle };
  text(
    "delete-chat-title",
    ids.length === 1
      ? (resolvedTitle ? `Delete “${resolvedTitle}”?` : "Delete this chat?")
      : `Delete ${ids.length} chats?`,
  );
  text(
    "delete-chat-body",
    ids.length === 1
      ? "It leaves your list and can't be opened again. Its transcript is still kept, as the terms of use say."
      : "They leave your list and can't be opened again. Their transcripts are still kept, as the terms of use say.",
  );
  text("delete-chat-status", "");
  byId("delete-chat-confirm").disabled = false;
  const cancelBtn = byId("delete-chat").querySelector('button[value="cancel"]');
  if (cancelBtn) cancelBtn.disabled = false;
  byId("delete-chat").showModal();
}

async function deleteChat() {
  if (!deleting || request) return;
  const { ids } = deleting;
  const epoch = sessionEpoch;
  const dialog = byId("delete-chat");
  const button = byId("delete-chat-confirm");
  const cancelBtn = dialog.querySelector('button[value="cancel"]');
  button.disabled = true;
  if (cancelBtn) cancelBtn.disabled = true;
  try {
    if (ids.length === 1) await api("/api/chats/delete", { chat: ids[0] });
    else await api("/api/chats/delete-many", { chats: ids });
    if (epoch !== sessionEpoch) return;
    const removed = new Set(ids); // a chat already gone elsewhere leaves the list too
    for (const id of removed) {
      chatCache.delete(id);
      selectedChats.delete(id);
    }
    renderChatList(history.filter((item) => !removed.has(item.id)));
    dialog.close();
    if (ids.length > 1) setChatSelecting(false);
    if (removed.has(active)) void openChat(null, true);
  } catch (error) {
    if (error instanceof SessionEndedError || epoch !== sessionEpoch) return;
    text("delete-chat-status", error.message);
    button.disabled = false;
    if (cancelBtn) cancelBtn.disabled = false;
  }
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

function clearPendingImages() {
  for (const item of pendingImages) URL.revokeObjectURL(item.url);
  pendingImages.length = 0;
  renderAttachments();
}

function revokeBubbleUrls() {
  for (const url of bubbleUrls) URL.revokeObjectURL(url);
  bubbleUrls.length = 0;
}

// Uploads go one at a time: the server takes one per profile and refuses a second meanwhile.
let uploadChain = Promise.resolve();
function queueImageFiles(files) {
  uploadChain = uploadChain.then(() => attachImageFiles(files));
}

function renderAttachments() {
  const tray = byId("attachments");
  if (!pendingImages.length) {
    tray.replaceChildren();
    tray.hidden = true;
    syncComposer();
    return;
  }
  tray.replaceChildren(...pendingImages.map((item) => {
    const chip = document.createElement("div");
    chip.className = "attach-chip";
    chip.dataset.uploading = String(Boolean(item.uploading));
    const img = document.createElement("img");
    img.className = "attach-thumb";
    img.src = item.url;
    img.alt = "";
    const meta = document.createElement("div");
    meta.className = "attach-meta";
    const name = document.createElement("span");
    name.className = "attach-name";
    name.textContent = item.name;
    const info = document.createElement("span");
    info.className = "attach-info";
    info.textContent = item.uploading
      ? "Uploading…"
      : `${item.width}×${item.height}`;
    meta.append(name, info);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attach-remove";
    remove.setAttribute("aria-label", `Remove ${item.name}`);
    remove.textContent = "×";
    remove.addEventListener("click", () => {
      const idx = pendingImages.indexOf(item);
      if (idx !== -1) {
        URL.revokeObjectURL(item.url);
        pendingImages.splice(idx, 1);
        renderAttachments();
      }
    });
    chip.append(img, meta, remove);
    return chip;
  }));
  tray.hidden = false;
  syncComposer();
}

async function attachImageFiles(files) {
  if (!profile?.vision || request) return;
  text("error", "");
  const list = Array.from(files || []).filter((file) => file && file.size > 0);
  if (!list.length) return;
  const epoch = sessionEpoch;
  for (const file of list) {
    if (epoch !== sessionEpoch) return;
    if (pendingImages.length >= MAX_IMAGES) {
      text("error", `You can attach up to ${MAX_IMAGES} images per message.`);
      break;
    }
    if (!ALLOWED_IMAGE_TYPES.has(file.type)) {
      text("error", "Attach a PNG, JPEG, WebP, GIF or BMP image.");
      continue;
    }
    if (file.size > MAX_IMAGE_BYTES) {
      text("error", "Images must be 10 MB or smaller.");
      continue;
    }
    const item = {
      id: "",
      name: file.name || "image",
      url: URL.createObjectURL(file),
      width: 0,
      height: 0,
      uploading: true,
    };
    pendingImages.push(item);
    renderAttachments();
    try {
      const response = await call("/api/image", {
        method: "POST",
        headers: { "Content-Type": file.type },
        body: file,
      });
      if (epoch !== sessionEpoch) return;
      const result = await response.json().catch(() => ({}));
      if (epoch !== sessionEpoch) return;
      if (response.status === 401 || (response.status === 403 && result.terms)) {
        await connect();
        return;
      }
      if (!response.ok) throw new Error(result.error || "Jarvis couldn’t read that image.");
      item.id = result.image;
      item.width = result.width;
      item.height = result.height;
      item.uploading = false;
      renderAttachments();
    } catch (error) {
      const idx = pendingImages.indexOf(item);
      if (idx !== -1) {
        URL.revokeObjectURL(item.url);
        pendingImages.splice(idx, 1);
        renderAttachments();
      }
      if (epoch === sessionEpoch && !(error instanceof SessionEndedError)) {
        text("error", error.message);
      }
    }
  }
}

function addMessage(role, content, turn, thumbs = []) {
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
    who.textContent = assistantName;
    who.dataset.assistant = "";
    head.append(badge, who);
    formatReply(body, content);
    item.append(head, body);
    if (turn !== undefined) item.append(replyTools(turn, content));
  } else {
    const sr = document.createElement("span");
    sr.className = "visually-hidden";
    sr.textContent = "You: ";
    body.append(sr);
    if (thumbs.length) {
      const strip = document.createElement("div");
      strip.className = "msg-thumbs";
      for (const src of thumbs) {
        const img = document.createElement("img");
        img.src = src;
        img.alt = "Attached image";
        strip.append(img);
      }
      body.append(strip);
    }
    if (content) {
      const p = document.createElement("p");
      p.textContent = content;
      body.append(p);
    }
    item.append(body);
  }

  byId("messages").append(item);
  return body;
}

function formatTokens(n) {
  if (n < 1000) return String(n);
  if (n < 10000) return `${(n / 1000).toFixed(1)}k`;
  return `${Math.round(n / 1000)}k`;
}

function formatRate(tps) {
  return `${tps >= 100 ? Math.round(tps) : tps.toFixed(1)}${NBSP}tok/s`;
}

function updateContextMeter(ctx) {
  contextState = ctx;
  const meter = byId("context-meter");
  if (!ctx || !ctx.window) {
    meter.hidden = true;
    return;
  }
  const pct = Math.min(100, Math.round((ctx.used / ctx.window) * 100));
  const prefix = ctx.estimated && ctx.used > 0 ? "~" : "";
  const pctText = ctx.used > 0 ? ` (${pct}%)` : "";
  byId("context-fill").style.inlineSize = `${pct}%`;
  byId("context-label").textContent = `Ctx ${prefix}${formatTokens(ctx.used)} / ${formatTokens(ctx.window)}${pctText}`;
  meter.dataset.level = pct >= 90 ? "high" : pct >= 75 ? "warn" : "";
  meter.title = `Context window: ${prefix}${numberFormat.format(ctx.used)} / ${numberFormat.format(ctx.window)} tokens (${pct}%) — click or type /context for details`;
  meter.hidden = false;
}

function estimateContext(messages) {
  const win = profile?.context_window;
  if (!win) return null;
  const list = Array.isArray(messages) ? messages : [];
  if (!list.length) return { used: 0, window: win, turns: 0, estimated: false };
  const chars = list.reduce((sum, m) => sum + (m.content?.length || 0), 0);
  const used = Math.min(win, Math.round(chars / 3.8) + 600);
  return { used, window: win, turns: Math.floor(list.length / 2), estimated: true };
}

function replyTools(turn, content, meta = null) {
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
  if (meta && typeof meta.reply_s === "number") {
    const badge = document.createElement("span");
    badge.className = "reply-meta";
    badge.textContent = typeof meta.tps === "number" && meta.tps > 0
      ? `${seconds(meta.reply_s)} · ${formatRate(meta.tps)}`
      : seconds(meta.reply_s);
    tools.append(badge);
  }
  return tools;
}

function stopPlaying() {
  if (!playing) return;
  playing.audio.pause();
  URL.revokeObjectURL(playing.audio.src);
  playing.button.dataset.playing = "false";
  setButtonContent(playing.button, ICONS.play, playing.resetLabel || "Play");
  playing = null;
}

async function togglePlay(button) {
  const mine = playing?.button === button;
  stopPlaying();
  if (mine || !active) return;
  const epoch = sessionEpoch;
  const targetChat = active;
  setButtonContent(button, ICONS.play, "Loading…");
  button.disabled = true;
  try {
    const response = await api("/api/speak", { chat: targetChat, turn: Number(button.dataset.turn) });
    if (epoch !== sessionEpoch || active !== targetChat) return;
    const url = URL.createObjectURL(await response.blob());
    if (epoch !== sessionEpoch || active !== targetChat) {
      URL.revokeObjectURL(url);
      return;
    }
    const audio = new Audio(url);
    playing = { audio, button, resetLabel: "Play" };
    button.dataset.playing = "true";
    setButtonContent(button, ICONS.stop, "Stop");
    audio.addEventListener("ended", stopPlaying);
    await audio.play();
  } catch (error) {
    stopPlaying();
    setButtonContent(button, ICONS.play, "Play");
    if (error.name !== "NotAllowedError" && !(error instanceof SessionEndedError)) text("error", error.message);
  } finally {
    button.disabled = false;
    if (playing?.button !== button) setButtonContent(button, ICONS.play, "Play");
  }
}

async function toggleVoicePreview(button) {
  const mine = playing?.button === button;
  stopPlaying();
  if (mine) return;
  const voice = byId("voice").value;
  if (!voice) return;
  const epoch = sessionEpoch;
  setButtonContent(button, ICONS.play, "Loading…");
  button.disabled = true;
  if (byId("settings-status").dataset.tone === "error") setSettingsStatus("");
  try {
    const response = await api("/api/voice-preview", { voice });
    if (epoch !== sessionEpoch || !byId("profile-settings").open) return;
    const url = URL.createObjectURL(await response.blob());
    if (epoch !== sessionEpoch || !byId("profile-settings").open) {
      URL.revokeObjectURL(url);
      return;
    }
    const audio = new Audio(url);
    playing = { audio, button, resetLabel: "Preview" };
    button.dataset.playing = "true";
    setButtonContent(button, ICONS.stop, "Stop");
    audio.addEventListener("ended", stopPlaying);
    await audio.play();
  } catch (error) {
    stopPlaying();
    if (error.name !== "NotAllowedError" && !(error instanceof SessionEndedError)) {
      setSettingsStatus(error.message, "error");
    }
  } finally {
    button.disabled = false;
    if (playing?.button !== button) setButtonContent(button, ICONS.play, "Preview");
  }
}

function scrollDown() {
  const scroll = byId("scroll");
  scroll.scrollTop = scroll.scrollHeight;
  updateJumpButton();
}

function renderChat(chat) {
  revokeBubbleUrls();
  viewToken++;
  active = chat?.id;
  updateChatTitle(chat?.title || "");
  byId("messages").replaceChildren();
  setEmpty(!chat?.messages.length);
  let turn = 0;
  for (const message of chat?.messages || []) {
    addMessage(message.role, message.content, message.role === "assistant" ? turn++ : undefined);
  }
  if (liveTurn && chat?.id && liveTurn.chat === chat.id) {
    byId("messages").append(liveTurn.userItem, liveTurn.assistantItem);
    liveTurn.view = viewToken;
    setEmpty(false);
  }
  for (const link of byId("chats").querySelectorAll("a")) {
    if (new URL(link.href).searchParams.get("chat") === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  updateContextMeter(estimateContext(chat?.messages));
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
  else if (liveTurn?.chat === id) renderChat({ id, title: liveTurn.title, messages: [] });
  try {
    const chat = await (await api("/api/chat?chat=" + encodeURIComponent(id))).json();
    if (load !== opening || epoch !== sessionEpoch) return;
    cacheChat(chat);
    const same = cached &&
      cached.title === chat.title &&
      cached.messages.length === chat.messages.length &&
      cached.messages.every((m, idx) => m.role === chat.messages[idx]?.role && m.content === chat.messages[idx]?.content);
    if (!same) renderChat(chat);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    if (liveTurn?.chat === id) return; // a new chat is saved when its first reply is done
    if (load === opening && epoch === sessionEpoch) {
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
  const attempt = ++connecting;
  try {
    const requestedChat = currentId();
    const initPath = requestedChat
      ? `/api/me?init=1&chat=${encodeURIComponent(requestedChat)}`
      : "/api/me?init=1";
    const response = await call(initPath);
    if (attempt !== connecting) return;
    if (!response.ok) throw new Error("Couldn’t reach Jarvis.");
    const nextProfile = await response.json();
    if (attempt !== connecting) return;
    if (nextProfile.status) applyStatus(nextProfile.status);
    const nextSubject = nextProfile.subject ?? null;
    const switchedUser = activeSubject !== null && nextSubject !== activeSubject;
    profile = nextProfile;
    if ("assistant" in profile) setAssistantName(profile.assistant);
    const signedIn = Boolean(profile.name);
    show("reload", false);
    show("terms", false);
    show("login", false);
    show("login-google", false);
    show("signin-facts", false);
    syncModeBadges(Boolean(profile.local));
    if (!signedIn) {
      const denied = new URLSearchParams(location.search).get("access");
      clearSessionState({ resetUrl: true });
      activeSubject = null;
      setShellMode("gate");
      text("gate-title", "Sign in to Jarvis");
      text("gate-copy", denied === "denied" ? "Use an approved account."
        : denied === "retry" ? "Sign-in couldn’t finish. Try again."
        : "Use your invited account.");
      show("login", profile.login?.discord ?? true);
      show("login-google", profile.login?.google);
      show("signin-facts", true);
      revealShell();
      return;
    }
    if (!profile.consented) {
      clearSessionState({ resetUrl: true });
      activeSubject = nextSubject;
      setShellMode("gate");
      text("gate-title", "Before you start");
      text("gate-copy", "Jarvis Chat is a recorded pilot. Read what that means and agree to continue.");
      show("terms", true);
      revealShell();
      return;
    }
    if (switchedUser) clearSessionState({ resetUrl: true });
    activeSubject = nextSubject;
    loadSpeakPreference();
    loadCodingPreference();
    setShellMode("app");
    text("profile", profile.name);
    text("profile-role", profile.owner ? "Owner" : profile.local ? "Local preview" : "Tester");
    renderAvatar(profile.name, profile.avatar);
    show("logout", !profile.local);
    show("settings", profile.sandbox);
    show("view-tabs", true);
    show("tab-files", profile.sandbox);
    show("coding", profile.sandbox);
    show("diagnostics", true);
    show("attach-image", Boolean(profile.vision));
    show("mic", profile.speech && Boolean(navigator.mediaDevices?.getUserMedia && window.AudioWorkletNode));
    show("speak-replies", profile.speech);
    show("switches", profile.sandbox || profile.speech);
    const signInResult = new URLSearchParams(location.search).get("link");
    if (signInResult && profile.sandbox) {
      historyWithoutResult("link");
      await showSettings(
        signInResult === "connected" ? "Sign-in methods linked."
          : "Couldn’t link sign-ins. Check that the other account isn’t already linked to a different profile.",
        signInResult === "connected" ? "ok" : "error",
      );
    }
    const spotifyResult = new URLSearchParams(location.search).get("spotify");
    if (spotifyResult && profile.sandbox) {
      historyWithoutResult("spotify");
      await showSettings(
        spotifyResult === "connected" ? "Spotify connected."
          : "Spotify couldn’t connect. Check that the account is approved for this pilot.",
        spotifyResult === "connected" ? "ok" : "error",
      );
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
    if (attempt !== connecting) return;
    applyStatus(null);
    clearSessionState();
    setShellMode("gate");
    show("login", false);
    show("login-google", false);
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
  byId("coding").disabled = value;
  byId("attach-image").disabled = value;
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
  if (request) return;
  if (pendingImages.some((item) => item.uploading)) return;
  const attached = pendingImages.filter((item) => item.id);
  if (!message && !attached.length) return;
  closeSlashMenu();
  if (message && !attached.length && isSlashInput(message)) {
    input.value = "";
    syncComposer();
    await runSlashCommand(message);
    return;
  }
  const epoch = sessionEpoch;
  const imageIds = attached.map((item) => item.id);
  const displayText = message || (attached.length === 1 ? "[Image]" : `[${attached.length} images]`);
  const sentUrls = attached.map((item) => item.url); // the turn's own until it is done
  pendingImages.length = 0;
  renderAttachments();
  request = crypto.randomUUID().replaceAll("-", "");
  stopRequested = false;
  text("error", "");
  text("status", `Waiting for ${assistantName}…`);
  busy(true);
  const priorActive = active;
  const priorTitle = byId("chat-title").textContent;
  const priorEmpty = byId("chat").hasAttribute("data-empty");
  input.value = "";
  syncComposer();
  const userItem = addMessage("user", message, undefined, sentUrls).parentElement;
  const draft = addMessage("assistant", "");
  const assistantItem = draft.parentElement;
  liveTurn = { chat: active, title: priorTitle, view: viewToken, userItem, assistantItem };
  markLiveChat();
  scrollDown();
  let outcome = "";
  let errorText = "";
  let imagesTaken = false; // the server took the pictures for this turn: they can't be sent again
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
    const follow = showingLive() && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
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
    const response = await api("/api/send", {
      chat: active ?? null,
      message,
      request,
      coding,
      clip: sentClip,
      ...(imageIds.length ? { images: imageIds } : {}),
    });
    await readReply(response, (event) => {
      if (epoch !== sessionEpoch) return;
      if (event.type === "queued") {
        const ahead = event.place - 1;
        text("status", ahead ? `In line behind ${ahead} ${ahead === 1 ? "request" : "requests"}…` : "You’re next in line…");
      } else if (event.type === "waiting") {
        text("status", "Waiting for the model to start…");
      } else if (event.type === "started") {
        imagesTaken = true;
        startedChat = event.id;
        startedTitle = event.title;
        liveTurn.chat = event.id;
        liveTurn.title = event.title;
        if (!priorActive) bumpChatHistory(event.id, event.title); // reachable from the list now
        if (showingLive()) {
          active = event.id;
          updateChatTitle(event.title);
        }
        markLiveChat();
      } else if (event.type === "draft") {
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        pendingDelta = "";
        if (!replying) { replying = true; text("status", `${assistantName} is replying…`); }
        const scroll = byId("scroll");
        const follow = showingLive() && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
        if (!streamPara) {
          streamPara = document.createElement("p");
          streamPara.append(document.createTextNode(event.text));
          draft.replaceChildren(streamPara);
        } else {
          streamPara.firstChild.data = event.text;
        }
        if (follow) scrollDown();
      } else if (event.type === "text") {
        if (!replying) { replying = true; text("status", `${assistantName} is replying…`); }
        pendingDelta += event.text;
        if (!rafId) rafId = requestAnimationFrame(flushStream);
      } else if (event.type === "done") {
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        pendingDelta = "";
        const shown = showingLive();
        if (shown) {
          active = startedChat;
          window.history.replaceState(null, "", "/?chat=" + encodeURIComponent(active));
        }
        const scroll = byId("scroll");
        const follow = shown && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
        formatReply(draft, event.text);
        const turn = typeof event.turn === "number"
          ? event.turn
          : Math.max(0, byId("messages").querySelectorAll("li.assistant").length - 1);
        assistantItem.querySelector(".reply-tools")?.remove();
        assistantItem.append(replyTools(turn, event.text, event.timings));
        const prev = chatCache.get(startedChat);
        const nextMsgs = prev ? prev.messages.slice() : [];
        nextMsgs.push({ role: "user", content: displayText }, { role: "assistant", content: event.text });
        const chatTitle = startedTitle || liveTurn.title || "New chat";
        cacheChat({ id: startedChat, title: chatTitle, messages: nextMsgs.slice(-200) });
        bumpChatHistory(startedChat, chatTitle);
        if (shown) {
          updateContextMeter(
            event.context?.window ? { ...event.context, estimated: false } : estimateContext(nextMsgs),
          );
        }
        if (follow) scrollDown();
        outcome = "Reply ready.";
        timings = event.timings;
        lastTimings = event.timings || null;
      } else if (event.type === "stopped") {
        outcome = "Reply stopped.";
      } else if (event.type === "error") {
        if (event.reattach) imagesTaken = true;
        throw new Error(event.error);
      }
    });
    if (!outcome) throw new Error("The connection ended before Jarvis finished. Try again.");
  } catch (error) {
    if (!(error instanceof SessionEndedError)) errorText = error.message;
  } finally {
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    const shown = showingLive();
    liveTurn = null;
    request = undefined;
    busy(false);
    markLiveChat();
    if (epoch !== sessionEpoch) return;
    text("status", outcome && timings ? `${outcome} ${describeTimings(timings)}` : outcome);
    if (outcome === "Reply ready.") {
      bubbleUrls.push(...sentUrls);
      if (shown && byId("messages").querySelectorAll("li.assistant").length > 100) {
        await openChat(active, false);
      }
      if (epoch !== sessionEpoch) return;
      if (shown && speakReplies) {
        const playBtn = assistantItem.querySelector(".reply-tools .play-btn");
        if (playBtn) void togglePlay(playBtn);
      }
    } else {
      userItem.remove();
      assistantItem.remove();
      if (!priorActive && startedChat) {
        // a new chat is saved only with its first reply: it leaves the list again
        chatCache.delete(startedChat);
        renderChatList(history.filter((item) => item.id !== startedChat));
      }
      if (shown) {
        active = priorActive;
        updateChatTitle(priorActive ? priorTitle : "");
        setEmpty(priorEmpty && byId("messages").childElementCount === 0);
        if (!priorActive) window.history.replaceState(null, "", "/");
      }
      if (!input.value) {
        input.value = message;
        syncComposer();
      }
      if (attached.length) {
        if (!imagesTaken) {
          pendingImages.unshift(...attached); // still waiting on the server: send them again
          renderAttachments();
        } else {
          for (const url of sentUrls) URL.revokeObjectURL(url);
          const again = attached.length === 1 ? "Attach the image again." : "Attach the images again.";
          if (errorText && !/attach/i.test(errorText)) errorText = `${errorText} ${again}`;
          else if (!errorText) text("status", `${outcome || ""} ${again}`.trim());
        }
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
  if (typeof t.tps === "number" && t.tps > 0) parts.push(`at ${formatRate(t.tps)}`);
  return parts.join(", ").replace(/^./, (c) => c.toUpperCase()) + ".";
}

/* --- Slash commands & autocomplete palette ------------------------------------------- */

const SLASH_ALIASES = { "/?": "/help", "/clear": "/new", "/reset": "/new", "/config": "/settings" };

function availableCommands() {
  const list = [
    { name: "/help", about: "List available slash commands and shortcuts" },
    { name: "/new", about: "Start a new conversation" },
    { name: "/context", about: "Show current context window usage" },
    { name: "/status", about: "Refresh service status and last reply speed" },
    { name: "/copy", about: "Copy the last assistant reply" },
    { name: "/export", about: "Download this chat as a Markdown file" },
    { name: "/theme", about: "Switch theme", hint: "[system|dark|light]", choices: ["system", "dark", "light"] },
    { name: "/diagnostics", about: "Open service diagnostics" },
  ];
  if (profile?.sandbox) {
    list.splice(4, 0, { name: "/coding", about: "Toggle or set coding mode", hint: "[on|off]", choices: ["on", "off"] });
    list.splice(5, 0, { name: "/files", about: "Open workspace files explorer" });
    list.splice(list.length - 1, 0, { name: "/settings", about: "Open profile and voice settings" });
  }
  if (profile?.speech) {
    list.splice(4, 0, { name: "/speak", about: "Toggle or set spoken replies", hint: "[on|off]", choices: ["on", "off"] });
  }
  if (profile?.vision) {
    list.splice(4, 0, { name: "/image", about: "Attach an image for Jarvis to read" });
  }
  if (profile && !profile.local) {
    list.push({ name: "/logout", about: "Sign out of Jarvis Chat" });
  }
  return list;
}

function isSlashInput(value) {
  return /^\/[a-z?]+(?:\s.*)?$/i.test(value) && !value.includes("\n");
}

function inOrder(letters, target) {
  let at = 0;
  for (const ch of letters) {
    at = target.indexOf(ch, at);
    if (at === -1) return false;
    at += 1;
  }
  return true;
}

function findSlashCommand(name) {
  const lower = name.toLowerCase();
  const canonical = SLASH_ALIASES[lower] || lower;
  return availableCommands().find((cmd) => cmd.name === canonical) || null;
}

function slashSuggestions(value) {
  if (!value.startsWith("/") || value.includes("\n")) return [];
  const space = value.indexOf(" ");
  if (space !== -1) {
    const cmd = findSlashCommand(value.slice(0, space));
    const rest = value.slice(space + 1).trimStart().toLowerCase();
    if (!cmd?.choices || rest.includes(" ")) return [];
    return cmd.choices
      .filter((choice) => !rest || choice.startsWith(rest) || inOrder(rest, choice))
      .map((choice) => ({
        value: `${cmd.name} ${choice}`,
        name: `${cmd.name} ${choice}`,
        hint: "",
        about: cmd.about,
        execute: true,
      }));
  }
  const typed = value.toLowerCase();
  const cmds = availableCommands();
  const prefix = cmds.filter((cmd) => cmd.name.startsWith(typed));
  const fuzzy = cmds.filter((cmd) => !cmd.name.startsWith(typed) && inOrder(typed, cmd.name));
  return [...prefix, ...fuzzy].map((cmd) => ({
    value: cmd.choices ? `${cmd.name} ` : cmd.name,
    name: cmd.name,
    hint: cmd.hint || "",
    about: cmd.about,
    execute: !cmd.choices,
  }));
}

function closeSlashMenu() {
  slashItems = [];
  slashIndex = 0;
  const menu = byId("slash-menu");
  menu.hidden = true;
  menu.replaceChildren();
  input.removeAttribute("aria-activedescendant");
  input.removeAttribute("aria-expanded");
}

function renderSlashMenu() {
  const menu = byId("slash-menu");
  if (!slashItems.length) {
    closeSlashMenu();
    return;
  }
  if (slashIndex >= slashItems.length) slashIndex = 0;
  if (slashIndex < 0) slashIndex = slashItems.length - 1;
  menu.replaceChildren(...slashItems.map((item, idx) => {
    const row = document.createElement("div");
    row.id = `slash-opt-${idx}`;
    row.className = "slash-item";
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(idx === slashIndex));
    const left = document.createElement("span");
    left.className = "slash-name";
    left.textContent = item.name;
    if (item.hint) {
      const hint = document.createElement("span");
      hint.className = "slash-hint";
      hint.textContent = item.hint;
      left.append(hint);
    }
    const right = document.createElement("span");
    right.className = "slash-about";
    right.textContent = item.about;
    row.append(left, right);
    row.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      applySlashSelection(item, { execute: item.execute });
    });
    return row;
  }));
  menu.hidden = false;
  const activeId = `slash-opt-${slashIndex}`;
  input.setAttribute("aria-expanded", "true");
  input.setAttribute("aria-activedescendant", activeId);
  byId(activeId)?.scrollIntoView({ block: "nearest" });
}

function syncSlashMenu() {
  if (request) { closeSlashMenu(); return; }
  const next = slashSuggestions(input.value);
  slashItems = next;
  slashIndex = 0;
  renderSlashMenu();
}

function applySlashSelection(item, { execute }) {
  if (execute) {
    closeSlashMenu();
    input.value = "";
    syncComposer();
    void runSlashCommand(item.value.trim());
    return;
  }
  input.value = item.value;
  syncComposer();
  syncSlashMenu();
  input.focus();
}

function addSystemNote(title, content) {
  setEmpty(false);
  const item = document.createElement("li");
  item.className = "system-note";
  item.setAttribute("role", "status");
  const head = document.createElement("div");
  head.className = "system-note-head";
  const label = document.createElement("strong");
  label.textContent = title;
  const close = document.createElement("button");
  close.type = "button";
  close.className = "system-note-close";
  close.setAttribute("aria-label", `Dismiss ${title}`);
  close.textContent = "×";
  close.addEventListener("click", () => {
    item.remove();
    if (!byId("messages").childElementCount) setEmpty(true);
  });
  head.append(label, close);
  item.append(head);
  if (Array.isArray(content)) {
    const ul = document.createElement("ul");
    ul.className = "system-note-list";
    for (const [cmd, desc] of content) {
      const row = document.createElement("li");
      const code = document.createElement("span");
      code.className = "system-note-cmd";
      code.textContent = cmd;
      const textSpan = document.createElement("span");
      textSpan.className = "system-note-desc";
      textSpan.textContent = desc;
      row.append(code, textSpan);
      ul.append(row);
    }
    item.append(ul);
  } else {
    const body = document.createElement("p");
    body.className = "system-note-body";
    body.textContent = content;
    item.append(body);
  }
  byId("messages").append(item);
  scrollDown();
}

function setCoding(enabled) {
  coding = Boolean(profile?.sandbox && enabled);
  byId("coding").setAttribute("aria-pressed", String(coding));
  if (profile?.sandbox) {
    try { localStorage.setItem(codingKey(), coding ? "1" : "0"); } catch { /* kept for this page only */ }
  }
}

function setSpeakReplies(enabled) {
  speakReplies = Boolean(enabled);
  byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
  if (!speakReplies) stopPlaying();
  try { localStorage.setItem(speakKey(), speakReplies ? "1" : "0"); } catch { /* kept for this page only */ }
}

function exportChat() {
  const cached = active ? chatCache.get(active) : null;
  const msgs = cached?.messages || [];
  if (!msgs.length) {
    text("status", "Nothing to export in this chat yet.");
    return;
  }
  const title = cached.title || "Jarvis Chat";
  const md = [`# ${title}\n`];
  for (const m of msgs) {
    md.push(`## ${m.role === "user" ? "You" : assistantName}\n\n${m.content}\n`);
  }
  const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) || "chat";
  const blob = new Blob([md.join("\n")], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `jarvis-${slug}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  text("status", `Exported ${link.download}.`);
}

async function runSlashCommand(raw) {
  text("error", "");
  const parts = raw.trim().split(/\s+/);
  const head = parts[0].toLowerCase();
  const arg = (parts[1] || "").toLowerCase();
  const cmd = findSlashCommand(head);
  if (!cmd) {
    text("error", `Unknown command ${parts[0]}. Type /help to see available commands.`);
    return;
  }
  if (cmd.name === "/help") {
    const rows = availableCommands().map((c) => [c.hint ? `${c.name} ${c.hint}` : c.name, c.about]);
    addSystemNote("Slash commands", rows);
    return;
  }
  if (cmd.name === "/new") {
    startNewChat();
    return;
  }
  if (cmd.name === "/context") {
    const ctx = contextState || estimateContext(active ? chatCache.get(active)?.messages : []);
    if (!ctx?.window) {
      addSystemNote("Context window", "Context window size is not reported by the model server right now.");
      return;
    }
    const pct = Math.min(100, Math.round((ctx.used / ctx.window) * 100));
    const kind = ctx.estimated && ctx.used > 0 ? "estimated from chat length" : "reported by the model";
    const lines = [
      `Used: ${ctx.estimated && ctx.used > 0 ? "~" : ""}${numberFormat.format(ctx.used)} / ${numberFormat.format(ctx.window)} tokens (${pct}%, ${kind})`,
      `Remaining: ${numberFormat.format(Math.max(0, ctx.window - ctx.used))} tokens`,
      `Turns in this chat: ${numberFormat.format(ctx.turns || 0)}`,
    ];
    addSystemNote("Context window", lines.join("\n"));
    return;
  }
  if (cmd.name === "/status") {
    await showStatus();
    const lines = [
      `Service: ${byId("status-pill").textContent.trim()} (${byId("status-pill").title})`,
    ];
    if (lastStatus?.version) lines.push(`Jarvis version: ${lastStatus.version}`);
    if (lastTimings) lines.push(`Last reply: ${describeTimings(lastTimings)}`);
    if (contextState?.window) {
      const pct = Math.min(100, Math.round((contextState.used / contextState.window) * 100));
      lines.push(`Context: ${numberFormat.format(contextState.used)} / ${numberFormat.format(contextState.window)} tokens (${pct}%)`);
    }
    addSystemNote("Status", lines.join("\n"));
    return;
  }
  if (cmd.name === "/coding") {
    const next = arg === "on" ? true : arg === "off" ? false : !coding;
    setCoding(next);
    text("status", `Coding mode ${next ? "on" : "off"}.`);
    return;
  }
  if (cmd.name === "/files") {
    setActiveView("files");
    return;
  }
  if (cmd.name === "/speak") {
    const next = arg === "on" ? true : arg === "off" ? false : !speakReplies;
    setSpeakReplies(next);
    text("status", `Spoken replies ${next ? "on" : "off"}.`);
    return;
  }
  if (cmd.name === "/image") {
    byId("image-input").click();
    return;
  }
  if (cmd.name === "/copy") {
    const cached = active ? chatCache.get(active) : null;
    const replies = (cached?.messages || []).filter((m) => m.role === "assistant");
    if (!replies.length) {
      text("status", "No reply to copy yet.");
      return;
    }
    try {
      await navigator.clipboard.writeText(replies[replies.length - 1].content);
      text("status", "Copied last reply.");
    } catch {
      text("error", "Couldn’t copy to the clipboard.");
    }
    return;
  }
  if (cmd.name === "/export") {
    exportChat();
    return;
  }
  if (cmd.name === "/theme") {
    if (arg && THEME_ORDER.includes(arg)) applyTheme(arg);
    else cycleTheme();
    text("status", THEME_META[currentTheme()].label + ".");
    return;
  }
  if (cmd.name === "/settings") {
    void showSettings();
    return;
  }
  if (cmd.name === "/diagnostics") {
    byId("diagnostics").click();
    return;
  }
  if (cmd.name === "/logout") {
    byId("logout").click();
  }
}

input.addEventListener("input", syncSlashMenu);
input.addEventListener("blur", () => { setTimeout(closeSlashMenu, 120); });
byId("context-meter").addEventListener("click", () => {
  if (!request) void runSlashCommand("/context");
});

function startNewChat() {
  setDrawer(false);
  setActiveView("chat");
  closeSlashMenu();
  input.value = "";
  syncComposer();
  void openChat(null, true);
  input.focus();
}

/* --- Workspace files explorer -------------------------------------------------------- */

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes}${NBSP}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}${NBSP}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}${NBSP}MB`;
}

const VIEWS = ["chat", "files", "memory"];

function viewAvailable(view) {
  if (view === "files") return Boolean(profile?.sandbox);
  if (view === "memory") return Boolean(profile?.consented);
  return true;
}

function setActiveView(view) {
  const next = VIEWS.includes(view) && viewAvailable(view) ? view : "chat";
  const was = activeView;
  activeView = next;
  byId("chat").dataset.view = next;
  for (const name of VIEWS) {
    const tab = byId(`tab-${name}`);
    tab.setAttribute("aria-selected", String(name === next));
    tab.tabIndex = name === next ? 0 : -1;
    show(`${name}-view`, name === next);
  }
  if (next === "files") void loadWorkspaceDir(currentFilesPath);
  if (next === "memory" && was !== "memory") void loadMemories({ reset: true });
}

// Arrow keys move between the tabs (one tab stop), as the tabs pattern expects.
byId("view-tabs").addEventListener("keydown", (event) => {
  const shown = VIEWS.filter((name) => !byId(`tab-${name}`).hidden);
  const at = shown.indexOf(activeView);
  let to = null;
  if (event.key === "ArrowRight") to = shown[(at + 1) % shown.length];
  else if (event.key === "ArrowLeft") to = shown[(at - 1 + shown.length) % shown.length];
  else if (event.key === "Home") to = shown[0];
  else if (event.key === "End") to = shown[shown.length - 1];
  if (to === null) return;
  event.preventDefault();
  setActiveView(to);
  byId(`tab-${to}`).focus();
});

/* --- Memory view ---------------------------------------------------------------------- */

const MEMORY_DAY = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });

function resetMemoryView() {
  memory.load++;
  memory.query = "";
  memory.offset = 0;
  memory.more = false;
  memory.items = [];
  memory.selected.clear();
  memory.count = 0;
  byId("memory-search").value = "";
  byId("memory-list").replaceChildren();
  text("memory-error", "");
  text("memory-count", "");
  show("memory-empty", false);
  show("memory-more", false);
  show("memory-bar", false);
}

function memoryMeta(item) {
  const parts = [`Saved ${MEMORY_DAY.format(new Date(item.saved))}`];
  if (item.changed !== item.saved) parts.push(`changed ${MEMORY_DAY.format(new Date(item.changed))}`);
  parts.push(item.recalled ? `recalled on ${item.recalled} day${item.recalled === 1 ? "" : "s"}` : "not recalled yet");
  return parts.join(" · ");
}

function renderMemories() {
  const list = byId("memory-list");
  list.replaceChildren(...memory.items.map((item) => {
    const row = document.createElement("li");
    row.className = "memory-row";
    row.dataset.id = item.id;
    row.dataset.selected = String(memory.selected.has(item.id));
    const shortText = clipLabel(item.text);
    const pick = document.createElement("input");
    pick.type = "checkbox";
    pick.className = "memory-pick";
    pick.checked = memory.selected.has(item.id);
    pick.setAttribute("aria-label", `Select “${shortText}”`);
    pick.addEventListener("change", () => {
      if (pick.checked) memory.selected.set(item.id, item.stamp);
      else memory.selected.delete(item.id);
      row.dataset.selected = String(pick.checked);
      syncMemorySelection();
    });
    const main = document.createElement("div");
    main.className = "memory-main";
    const words = document.createElement("p");
    words.className = "memory-text";
    words.dir = "auto";
    words.textContent = item.text;
    const meta = document.createElement("p");
    meta.className = "memory-meta";
    meta.textContent = memoryMeta(item);
    main.append(words, meta);
    if (item.topics.length || item.outside) {
      const tags = document.createElement("ul");
      tags.className = "memory-tags";
      tags.setAttribute("aria-label", "Found by");
      for (const topic of item.topics) {
        const tag = document.createElement("li");
        tag.textContent = topic;
        tags.append(tag);
      }
      if (item.outside) {
        const flag = document.createElement("li");
        flag.className = "memory-outside";
        flag.textContent = "Saved while reading outside text";
        flag.title = "A web page, a file or a command's output was in the request that saved it.";
        tags.append(flag);
      }
      main.append(tags);
    }
    const forget = document.createElement("button");
    forget.type = "button";
    forget.className = "chat-delete memory-forget";
    forget.title = "Forget";
    forget.setAttribute("aria-label", `Forget “${shortText}”`);
    forget.append(ICONS.trash());
    forget.addEventListener("click", () => askForget([item]));
    const hit = document.createElement("label");
    hit.className = "memory-pick-hit";
    hit.append(pick);
    row.append(hit, main, forget);
    return row;
  }));
  const searching = Boolean(memory.query);
  const none = memory.items.length === 0;
  show("memory-empty", none);
  if (none) {
    text(
      "memory-empty",
      searching
        ? `No memory shares a word with “${memory.query}”.`
        : "Nothing kept yet. Ask Jarvis to remember something and it shows here.",
    );
  }
  show("memory-more", memory.more);
  show("memory-bar", !none);
  text(
    "memory-count",
    memory.count ? `${numberFormat.format(memory.count)} kept` : "",
  );
  syncMemorySelection();
}

function syncMemorySelection() {
  const count = memory.selected.size;
  text("memory-selected", count ? `${count} selected` : "");
  byId("memory-forget-selected").disabled = count === 0;
  const all = byId("memory-all");
  const shown = memory.items.length;
  const picked = memory.items.filter((item) => memory.selected.has(item.id)).length;
  all.checked = shown > 0 && picked === shown;
  all.indeterminate = picked > 0 && picked < shown;
}

async function loadMemories({ reset = false, keepError = false } = {}) {
  const load = ++memory.load;
  const epoch = sessionEpoch;
  const offset = reset ? 0 : memory.offset;
  if (!keepError) text("memory-error", "");
  byId("memory-view").setAttribute("aria-busy", "true");
  try {
    const params = new URLSearchParams({ offset: String(offset) });
    if (memory.query) params.set("q", memory.query);
    const data = await (await api(`/api/memories?${params}`)).json();
    if (load !== memory.load || epoch !== sessionEpoch) return;
    if (reset) {
      memory.items = [];
      memory.selected.clear();
    }
    const known = new Set(memory.items.map((item) => item.id));
    memory.items.push(...data.memories.filter((item) => !known.has(item.id)));
    memory.offset = offset + data.memories.length;
    memory.more = data.more;
    memory.count = data.count;
    renderMemories();
  } catch (error) {
    if (error instanceof SessionEndedError || load !== memory.load || epoch !== sessionEpoch) return;
    text("memory-error", error.message);
  } finally {
    if (load === memory.load) byId("memory-view").removeAttribute("aria-busy");
  }
}

function askForget(items) {
  if (!items.length) return;
  forgetting = items.map((item) => ({ id: item.id, stamp: item.stamp }));
  text(
    "forget-memory-title",
    items.length === 1 ? "Forget this memory?" : `Forget ${items.length} memories?`,
  );
  text(
    "forget-memory-body",
    items.length === 1
      ? `Jarvis won't bring up “${items[0].text}” again, and its words are wiped from your profile. This can't be undone.`
      : "Jarvis won't bring them up again, and their words are wiped from your profile. This can't be undone.",
  );
  text("forget-memory-status", "");
  byId("forget-memory-confirm").disabled = false;
  const cancelBtn = byId("forget-memory").querySelector('button[value="cancel"]');
  if (cancelBtn) cancelBtn.disabled = false;
  byId("forget-memory").showModal();
}

async function forgetMemories() {
  if (!forgetting) return;
  const items = forgetting;
  const epoch = sessionEpoch;
  const dialog = byId("forget-memory");
  const button = byId("forget-memory-confirm");
  const cancelBtn = dialog.querySelector('button[value="cancel"]');
  button.disabled = true;
  if (cancelBtn) cancelBtn.disabled = true;
  try {
    const data = await (await api("/api/memories/forget", { memories: items })).json();
    if (epoch !== sessionEpoch) return;
    dialog.close();
    const gone = new Set(items.map((item) => item.id).filter((id) => !data.changed.includes(id)));
    memory.items = memory.items.filter((item) => !gone.has(item.id));
    for (const id of gone) memory.selected.delete(id);
    memory.offset = Math.max(0, memory.offset - gone.size);
    memory.count = data.count;
    renderMemories();
    if (data.changed.length) {
      text(
        "memory-error",
        `${data.changed.length === 1 ? "One memory" : `${data.changed.length} memories`} changed since this list loaded, so ${data.changed.length === 1 ? "it was" : "they were"} kept. Look again before forgetting.`,
      );
      void loadMemories({ reset: true, keepError: true });
    }
  } catch (error) {
    if (error instanceof SessionEndedError || epoch !== sessionEpoch) return;
    text("forget-memory-status", error.message);
    button.disabled = false;
    if (cancelBtn) cancelBtn.disabled = false;
  }
}

let memorySearchTimer = 0;
byId("memory-search").addEventListener("input", () => {
  clearTimeout(memorySearchTimer);
  memorySearchTimer = setTimeout(() => {
    const query = byId("memory-search").value.trim();
    if (query === memory.query) return;
    memory.query = query;
    void loadMemories({ reset: true });
  }, 250);
});
byId("memory-search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(memorySearchTimer);
  memory.query = byId("memory-search").value.trim();
  void loadMemories({ reset: true });
});
byId("memory-refresh").addEventListener("click", () => { void loadMemories({ reset: true }); });
byId("memory-more").addEventListener("click", () => { void loadMemories(); });
byId("memory-all").addEventListener("change", (event) => {
  const checked = event.target.checked;
  for (const item of memory.items) {
    if (checked) memory.selected.set(item.id, item.stamp);
    else memory.selected.delete(item.id);
  }
  for (const row of byId("memory-list").querySelectorAll(".memory-row")) {
    const on = memory.selected.has(row.dataset.id);
    row.dataset.selected = String(on);
    const pick = row.querySelector(".memory-pick");
    if (pick) pick.checked = on;
  }
  syncMemorySelection();
});
byId("memory-forget-selected").addEventListener("click", () => {
  askForget(memory.items.filter((item) => memory.selected.has(item.id)));
});
byId("forget-memory-confirm").addEventListener("click", () => { void forgetMemories(); });
byId("forget-memory").addEventListener("cancel", (event) => {
  if (byId("forget-memory-confirm").disabled) event.preventDefault();
});
byId("forget-memory").addEventListener("close", () => { forgetting = null; });

function renderBreadcrumbs(path) {
  const crumbs = byId("files-crumbs");
  const parts = path ? path.split("/").filter(Boolean) : [];
  const nodes = [];
  const rootBtn = document.createElement("button");
  rootBtn.type = "button";
  rootBtn.className = "files-crumb";
  rootBtn.textContent = "workspace";
  if (!parts.length) rootBtn.setAttribute("aria-current", "location");
  rootBtn.addEventListener("click", () => { void loadWorkspaceDir(""); });
  nodes.push(rootBtn);
  let accum = "";
  parts.forEach((part, idx) => {
    accum = accum ? `${accum}/${part}` : part;
    const target = accum;
    const sep = document.createElement("span");
    sep.className = "files-sep";
    sep.setAttribute("aria-hidden", "true");
    sep.textContent = "/";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "files-crumb";
    btn.textContent = part;
    btn.title = target;
    if (idx === parts.length - 1) btn.setAttribute("aria-current", "location");
    btn.addEventListener("click", () => { void loadWorkspaceDir(target); });
    nodes.push(sep, btn);
  });
  crumbs.replaceChildren(...nodes);
}

async function loadWorkspaceDir(path) {
  const load = ++filesLoad;
  const epoch = sessionEpoch;
  if (path !== currentFilesPath) {
    filePreviewLoad++;
    selectedFile = null;
    show("file-head", false);
    show("file-code", false);
    text("file-content", "");
    text("file-placeholder", "Select a file from your workspace to preview its contents.");
    show("file-placeholder", true);
  }
  text("files-error", "");
  renderBreadcrumbs(path);
  try {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    const data = await (await api("/api/files" + query)).json();
    if (load !== filesLoad || epoch !== sessionEpoch) return;
    currentFilesPath = data.path || "";
    renderBreadcrumbs(currentFilesPath);
    if (typeof data.used === "number" && typeof data.size === "number") {
      text("files-usage", `${size(data.used)} / ${size(data.size)}`);
      show("files-usage", true);
    } else {
      show("files-usage", false);
    }
    const items = [];
    if (currentFilesPath) {
      const parent = currentFilesPath.includes("/")
        ? currentFilesPath.slice(0, currentFilesPath.lastIndexOf("/"))
        : "";
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "files-entry";
      btn.dataset.kind = "dir";
      btn.setAttribute("aria-label", "Parent folder");
      btn.title = "Parent folder";
      const name = document.createElement("span");
      name.className = "files-entry-name";
      name.textContent = "..";
      btn.append(ICONS.up(), name);
      btn.addEventListener("click", () => { void loadWorkspaceDir(parent); });
      li.append(btn);
      items.push(li);
    }
    for (const entry of data.entries || []) {
      const li = document.createElement("li");
      li.className = "files-row";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "files-entry";
      btn.dataset.kind = entry.kind;
      btn.dataset.path = entry.path;
      if (selectedFile?.path === entry.path) btn.setAttribute("aria-current", "true");
      const name = document.createElement("span");
      name.className = "files-entry-name";
      name.textContent = entry.kind === "dir" ? `${entry.name}/` : entry.name;
      name.title = entry.path;
      btn.append(entry.kind === "dir" ? ICONS.folder() : ICONS.file(), name);
      if (entry.kind === "file") {
        const meta = document.createElement("span");
        meta.className = "files-entry-size";
        meta.textContent = formatBytes(entry.size);
        btn.append(meta);
        btn.addEventListener("click", () => { void openWorkspaceFile(entry.path); });
      } else {
        btn.addEventListener("click", () => { void loadWorkspaceDir(entry.path); });
      }
      const dl = document.createElement("button");
      dl.type = "button";
      dl.className = "files-row-dl";
      const dlLabel = entry.kind === "dir" ? `Download ${entry.name}.zip` : `Download ${entry.name}`;
      dl.setAttribute("aria-label", dlLabel);
      dl.title = dlLabel;
      dl.append(ICONS.download());
      dl.addEventListener("click", () => {
        void downloadWorkspaceItem(
          entry.path,
          entry.kind === "dir" ? "zip" : "raw",
          entry.kind === "dir" ? `${entry.name}.zip` : entry.name,
          dl,
        );
      });
      li.append(btn, dl);
      items.push(li);
    }
    byId("files-list").replaceChildren(...items);
    show("files-empty", (data.entries || []).length === 0);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    if (load === filesLoad && epoch === sessionEpoch) {
      text("files-error", error.message);
    }
  }
}

async function openWorkspaceFile(path) {
  const load = ++filePreviewLoad;
  selectedFile = null;
  const epoch = sessionEpoch;
  text("files-error", "");
  for (const btn of byId("files-list").querySelectorAll(".files-entry")) {
    if (btn.dataset.path === path) btn.setAttribute("aria-current", "true");
    else btn.removeAttribute("aria-current");
  }
  show("file-head", false);
  show("file-code", false);
  text("file-placeholder", "Loading file…");
  show("file-placeholder", true);
  try {
    const data = await (await api(`/api/file?path=${encodeURIComponent(path)}`)).json();
    if (load !== filePreviewLoad || epoch !== sessionEpoch) return;
    selectedFile = data;
    text("file-name", data.path);
    byId("file-name").title = data.path;
    text(
      "file-meta",
      data.truncated
        ? `${formatBytes(data.size)} · showing first 128${NBSP}KB`
        : formatBytes(data.size),
    );
    show("file-copy", !data.binary);
    show("file-rename", Boolean(profile?.file_rename));
    show("file-head", true);
    if (data.binary) {
      show("file-code", false);
      text("file-placeholder", "Binary file preview is not shown in the browser.");
      show("file-placeholder", true);
    } else {
      show("file-placeholder", false);
      text("file-content", data.content);
      show("file-code", true);
    }
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    if (load === filePreviewLoad && epoch === sessionEpoch) {
      text("file-placeholder", error.message);
      show("file-placeholder", true);
    }
  }
}

function showRenameFile() {
  if (!profile?.file_rename || !selectedFile?.path) return;
  renamingFile = selectedFile;
  const field = byId("rename-file-name");
  field.value = selectedFile.name;
  text("rename-file-status", "");
  byId("rename-file-submit").disabled = false;
  byId("rename-file-cancel").disabled = false;
  byId("rename-file").showModal();
  field.select();
}

async function renameWorkspaceFile() {
  const file = renamingFile;
  if (!file || byId("rename-file-submit").disabled) return;
  const epoch = sessionEpoch;
  const dialog = byId("rename-file");
  const submit = byId("rename-file-submit");
  const cancel = byId("rename-file-cancel");
  const name = byId("rename-file-name").value;
  const dir = file.path.includes("/") ? file.path.slice(0, file.path.lastIndexOf("/")) : "";
  text("rename-file-status", "");
  submit.disabled = cancel.disabled = true;
  try {
    const data = await (await api("/api/files/rename", { path: file.path, name, revision: file.revision })).json();
    if (epoch !== sessionEpoch || renamingFile !== file) return;
    dialog.close();
    if (currentFilesPath === dir) await loadWorkspaceDir(dir);
    if (epoch === sessionEpoch && selectedFile === file) await openWorkspaceFile(data.path);
  } catch (error) {
    if (error instanceof SessionEndedError || epoch !== sessionEpoch || renamingFile !== file) return;
    text("rename-file-status", error.message);
  } finally {
    if (renamingFile === file) submit.disabled = cancel.disabled = false;
  }
}

byId("file-rename").addEventListener("click", showRenameFile);
byId("rename-file-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void renameWorkspaceFile();
});
byId("rename-file-cancel").addEventListener("click", () => byId("rename-file").close());
byId("rename-file").addEventListener("cancel", (event) => {
  if (byId("rename-file-submit").disabled) event.preventDefault();
});
byId("rename-file").addEventListener("close", () => { renamingFile = null; });

async function downloadWorkspaceItem(path, format, filename, button = null) {
  const epoch = sessionEpoch;
  text("files-error", "");
  if (button) button.disabled = true;
  try {
    const params = new URLSearchParams({ format });
    if (path) params.set("path", path);
    const response = await api(`/api/download?${params.toString()}`);
    if (epoch !== sessionEpoch) return;
    const blob = await response.blob();
    if (epoch !== sessionEpoch) return;
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    if (epoch === sessionEpoch) text("files-error", error.message);
  } finally {
    if (button) button.disabled = false;
  }
}

byId("tab-chat").addEventListener("click", () => setActiveView("chat"));
byId("tab-files").addEventListener("click", () => setActiveView("files"));
byId("tab-memory").addEventListener("click", () => setActiveView("memory"));
byId("files-refresh").addEventListener("click", () => {
  void loadWorkspaceDir(currentFilesPath);
  if (selectedFile?.path) void openWorkspaceFile(selectedFile.path);
});
byId("files-download-zip").addEventListener("click", () => {
  const folder = currentFilesPath ? currentFilesPath.split("/").pop() : "workspace";
  void downloadWorkspaceItem(currentFilesPath, "zip", `${folder}.zip`, byId("files-download-zip"));
});
byId("file-copy").addEventListener("click", () => {
  if (selectedFile && !selectedFile.binary) {
    void copyText(selectedFile.content, byId("file-copy"));
  }
});
byId("file-download").addEventListener("click", () => {
  if (selectedFile?.path) {
    void downloadWorkspaceItem(selectedFile.path, "raw", selectedFile.name || "file", byId("file-download"));
  }
});
byId("file-ask").addEventListener("click", () => {
  if (!selectedFile?.path) return;
  const target = selectedFile.path;
  setActiveView("chat");
  input.value = `Look at ${target} in my workspace: `;
  syncComposer();
  input.focus();
});

input.addEventListener("keydown", (event) => {
  if (slashItems.length && !event.isComposing) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      slashIndex = (slashIndex + 1) % slashItems.length;
      renderSlashMenu();
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      slashIndex = (slashIndex - 1 + slashItems.length) % slashItems.length;
      renderSlashMenu();
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeSlashMenu();
      return;
    }
    if (event.key === "Tab") {
      event.preventDefault();
      applySlashSelection(slashItems[slashIndex], { execute: false });
      return;
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      const chosen = slashItems[slashIndex];
      const exact = isSlashInput(input.value.trim()) && findSlashCommand(input.value.trim().split(/\s+/)[0]);
      if (exact && input.value.trim().includes(" ")) {
        byId("form").requestSubmit();
      } else {
        applySlashSelection(chosen, { execute: chosen.execute });
      }
      return;
    }
  }
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !request) {
    event.preventDefault();
    byId("form").requestSubmit();
  }
});
byId("new").addEventListener("click", startNewChat);
byId("delete-chat-confirm").addEventListener("click", () => { void deleteChat(); });
byId("delete-chat").addEventListener("cancel", (event) => {
  if (byId("delete-chat-confirm").disabled) event.preventDefault();
});
byId("delete-chat").addEventListener("close", () => { deleting = null; });
byId("chats-select").addEventListener("click", () => setChatSelecting(!selectingChats));
byId("chats-bulk-all").addEventListener("click", () => {
  const all = selectedChats.size === history.length;
  selectedChats.clear();
  if (!all) for (const item of history) selectedChats.add(item.id);
  setChatSelecting(true);
});
byId("chats-bulk-delete").addEventListener("click", () => {
  const ids = [...selectedChats];
  const title = ids.length === 1 ? (history.find((item) => item.id === ids[0])?.title || "") : "";
  askDeleteChat(ids, title);
});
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
byId("coding").addEventListener("click", () => setCoding(!coding));

function historyWithoutResult(parameter) {
  const url = new URL(location.href);
  url.searchParams.delete(parameter);
  window.history.replaceState(null, "", url.pathname + url.search);
}

let savedProfileSnapshot = null;
const voiceDetails = new Map();

// Voices grouped by accent and voice ("American female"), each described under the menu.
function renderVoiceChoices(select, list) {
  voiceDetails.clear();
  const groups = new Map();
  for (const voice of list) {
    voiceDetails.set(voice.id, voice);
    const label = voice.group || "Voices";
    if (!groups.has(label)) {
      const group = document.createElement("optgroup");
      group.label = label;
      groups.set(label, group);
    }
    groups.get(label).append(new Option(voice.name, voice.id));
  }
  select.replaceChildren(...groups.values());
}

function describeVoice() {
  const voice = voiceDetails.get(byId("voice").value);
  const parts = voice ? [voice.group, voice.about, voice.grade && voice.grade !== "RVC" ? `Quality ${voice.grade}` : ""] : [];
  text("voice-about", parts.filter(Boolean).join(" · "));
}
let saveFlashTimer = 0;

function setSettingsStatus(message, tone = "") {
  const el = byId("settings-status");
  el.textContent = message;
  el.dataset.tone = tone;
}

function currentProfileDraft() {
  return {
    name: byId("assistant-name").value,
    personality: byId("personality").value,
    voice: byId("voice").value,
  };
}

function syncPersonalityCount() {
  const len = byId("personality").value.length;
  const counter = byId("personality-count");
  counter.textContent = `${numberFormat.format(len)} / ${numberFormat.format(MAX_PERSONALITY_LEN)}`;
  counter.dataset.warn = String(len >= 1800);
}

function syncProfileDirty() {
  syncPersonalityCount();
  if (!savedProfileSnapshot) return;
  const draft = currentProfileDraft();
  const dirty =
    draft.name !== savedProfileSnapshot.name ||
    draft.personality !== savedProfileSnapshot.personality ||
    draft.voice !== savedProfileSnapshot.voice;
  if (dirty) setSettingsStatus("Unsaved changes", "warn");
  else if (byId("settings-status").dataset.tone === "warn") setSettingsStatus("");
}

async function showSettings(status = "", tone = "") {
  const epoch = sessionEpoch;
  setDrawer(false);
  clearTimeout(saveFlashTimer);
  const saveBtn = byId("save-settings");
  saveBtn.textContent = "Save settings";
  saveBtn.disabled = true;
  const dialog = byId("profile-settings");
  if (!dialog.open) dialog.showModal();
  setSettingsStatus(status || "Loading settings…", status ? tone : "");
  try {
    const data = await (await api("/api/profile")).json();
    if (epoch !== sessionEpoch) return;
    byId("assistant-name").value = data.name;
    byId("personality").value = data.personality;
    setAssistantName(data.name);
    const select = byId("voice");
    renderVoiceChoices(select, data.voices);
    select.value = data.voice;
    describeVoice();
    savedProfileSnapshot = { name: data.name, personality: data.personality, voice: data.voice };
    syncPersonalityCount();
    saveBtn.disabled = false;
    show("voice-preview", Boolean(profile?.speech));
    const linked = profile?.linked_signins ?? [];
    const providers = ["discord", "google"].filter((provider) => profile?.login?.[provider]);
    show("connections-settings", providers.length > 0 || data.spotify);
    show("connections-detail", providers.length === 2 && linked.length === 1);
    for (const provider of ["discord", "google"]) {
      const connected = linked.includes(provider);
      show(`${provider}-connection`, providers.includes(provider));
      show(`link-${provider}`, !connected && linked.length === 1);
      text(`${provider}-connection-status`, connected ? "Connected" : "Available to link");
    }
    show("spotify-settings", data.spotify);
    show("spotify-connect", !data.spotify_linked);
    show("spotify-disconnect", data.spotify_linked);
    text("spotify-status", data.spotify_linked ? "Connected to this profile." : "Use your own Spotify account.");
    setSettingsStatus(status, tone);
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    setSettingsStatus(error.message, "error");
  }
}

byId("settings").addEventListener("click", () => { void showSettings(); });
for (const provider of ["discord", "google"]) {
  const button = byId(`link-${provider}`);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const result = await (await api("/auth/link", { provider })).json();
      location.assign(result.url);
    } catch (error) {
      if (!(error instanceof SessionEndedError)) setSettingsStatus(error.message, "error");
    } finally {
      button.disabled = false;
    }
  });
}
byId("voice-preview").addEventListener("click", () => { void toggleVoicePreview(byId("voice-preview")); });
byId("voice").addEventListener("change", () => {
  if (playing?.button === byId("voice-preview")) stopPlaying();
  describeVoice();
  syncProfileDirty();
});
for (const fieldId of ["assistant-name", "personality"]) {
  byId(fieldId).addEventListener("input", syncProfileDirty);
}
byId("profile-settings").addEventListener("close", () => {
  if (playing?.button === byId("voice-preview")) stopPlaying();
  clearTimeout(saveFlashTimer);
  byId("save-settings").textContent = "Save settings";
  if (mobileQuery.matches && document.activeElement === document.body) byId("menu-toggle").focus();
});
byId("profile-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const epoch = sessionEpoch;
  const saveBtn = byId("save-settings");
  const payload = currentProfileDraft();
  clearTimeout(saveFlashTimer);
  saveBtn.disabled = true;
  saveBtn.textContent = "Saving…";
  setSettingsStatus("Saving settings…");
  try {
    await api("/api/profile", payload);
    if (epoch !== sessionEpoch) return;
    savedProfileSnapshot = payload;
    setAssistantName(payload.name);
    setSettingsStatus("Saved for your next reply", "ok");
    setButtonContent(saveBtn, ICONS.check, "Saved");
    saveFlashTimer = setTimeout(() => {
      if (saveBtn) saveBtn.textContent = "Save settings";
    }, 2000);
  } catch (error) {
    if (epoch !== sessionEpoch || error instanceof SessionEndedError) return;
    saveBtn.textContent = "Save settings";
    setSettingsStatus(error.message, "error");
  } finally {
    saveBtn.disabled = false;
  }
});
byId("spotify-disconnect").addEventListener("click", async () => {
  const epoch = sessionEpoch;
  const btn = byId("spotify-disconnect");
  btn.disabled = true;
  try {
    await api("/spotify/disconnect", {});
    if (epoch !== sessionEpoch) return;
    await showSettings("Spotify disconnected.", "ok");
  } catch (error) {
    if (epoch === sessionEpoch && !(error instanceof SessionEndedError)) setSettingsStatus(error.message, "error");
  } finally {
    if (epoch === sessionEpoch) btn.disabled = false;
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
  const epoch = sessionEpoch;
  recording = null;
  clearInterval(current.timer);
  setMic(false, "Speak your message");
  current.node.port.onmessage = null;
  for (const track of current.stream.getTracks()) track.stop();
  const rate = current.context.sampleRate;
  await current.context.close();
  if (epoch !== sessionEpoch) return;
  byId("mic").disabled = true;
  text("status", "Turning your speech into text…");
  try {
    const samples = await resample(current.chunks, rate);
    if (epoch !== sessionEpoch) return;
    const response = await call("/api/transcribe", { method: "POST", headers: { "Content-Type": "audio/wav" }, body: writeWav(samples) });
    if (epoch !== sessionEpoch) return;
    const result = await response.json().catch(() => ({}));
    if (epoch !== sessionEpoch) return;
    if (response.status === 401 || (response.status === 403 && result.terms)) { await connect(); return; }
    if (!response.ok) throw new Error(result.error || "Jarvis couldn’t make out that recording.");
    if (!result.text) throw new Error("Jarvis didn’t hear any words. Try again a little closer to the microphone.");
    input.value = input.value.trim() ? `${input.value.trim()} ${result.text}` : result.text;
    syncComposer();
    clip = result.clip;
    text("status", "Check the text, then send it.");
    input.focus();
  } catch (error) {
    if (epoch !== sessionEpoch) return;
    text("status", "");
    text("error", error.message);
  } finally {
    if (epoch === sessionEpoch) byId("mic").disabled = Boolean(request);
  }
}

byId("attach-image").addEventListener("click", () => {
  if (!request && profile?.vision) byId("image-input").click();
});
byId("image-input").addEventListener("change", () => {
  const picker = byId("image-input");
  const files = picker.files ? Array.from(picker.files) : [];
  picker.value = "";
  if (files.length) queueImageFiles(files);
});
input.addEventListener("paste", (event) => {
  if (!profile?.vision || request) return;
  const items = Array.from(event.clipboardData?.items || []);
  const imgs = items
    .filter((item) => item.kind === "file" && ALLOWED_IMAGE_TYPES.has(item.type))
    .map((item) => item.getAsFile())
    .filter(Boolean);
  if (imgs.length) {
    event.preventDefault();
    queueImageFiles(imgs);
  }
});
const composerField = byId("composer-field");
composerField.addEventListener("dragover", (event) => {
  if (!profile?.vision || request) return;
  if (Array.from(event.dataTransfer?.types || []).includes("Files")) {
    event.preventDefault();
    composerField.dataset.drop = "true";
  }
});
composerField.addEventListener("dragleave", (event) => {
  if (!composerField.contains(event.relatedTarget)) delete composerField.dataset.drop;
});
composerField.addEventListener("drop", (event) => {
  delete composerField.dataset.drop;
  if (!profile?.vision || request) return;
  const files = Array.from(event.dataTransfer?.files || []);
  if (files.length) {
    event.preventDefault();
    queueImageFiles(files);
  }
});

byId("mic").addEventListener("click", async () => {
  if (recording) { await finishRecording(); return; }
  text("error", "");
  try {
    await startRecording();
  } catch (error) {
    text("error", error.name === "NotAllowedError" ? "Allow microphone access in your browser to speak to Jarvis." : "Jarvis couldn’t open your microphone.");
  }
});

byId("speak-replies").addEventListener("click", () => setSpeakReplies(!speakReplies));

/* --- Live service status ------------------------------------------------------------- */

function showUpdateNotice() {
  updateDetected = true;
  if (!updateDismissed) show("update-banner", true);
}

async function checkFrontendUpdate({ force = false } = {}) {
  if (!PAGE_BUILD || updateDetected) return;
  const now = Date.now();
  if (!force && now - lastVersionCheck < 60000) return;
  lastVersionCheck = now;
  try {
    const response = await fetch("/version.json", { cache: "no-store", credentials: "same-origin" });
    if (!response.ok) return;
    const data = await response.json();
    if (typeof data?.build === "string" && data.build && data.build !== PAGE_BUILD) {
      showUpdateNotice();
    }
  } catch {
    // Ignore transient network errors when checking for static site deploys.
  }
}

byId("update-refresh").addEventListener("click", () => { window.location.reload(); });
byId("update-dismiss").addEventListener("click", () => {
  updateDismissed = true;
  show("update-banner", false);
});

function applyStatus(s) {
  lastStatus = s;
  if (typeof s?.ui_build === "string" && s.ui_build) {
    if (initialServerBuild === null) {
      initialServerBuild = s.ui_build;
    } else if (s.ui_build !== initialServerBuild) {
      if (PAGE_BUILD) void checkFrontendUpdate({ force: true });
      else showUpdateNotice();
    }
  }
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
    if (!document.hidden) {
      void showStatus();
      void checkFrontendUpdate();
    }
  }, 15000);
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    void showStatus();
    void checkFrontendUpdate({ force: true });
    void verifySessionIdentity();
  }
});
window.addEventListener("storage", (event) => {
  if (event.key === "jarvis-auth-event") void connect();
  else if (event.key === codingKey()) loadCodingPreference();
  else if (event.key === speakKey()) loadSpeakPreference();
});
startStatusPolling();

/* --- Diagnostics telemetry ----------------------------------------------------------- */

function capitalize(word) {
  return word ? word[0].toUpperCase() + word.slice(1) : "Unknown";
}

function fact(list, label, value, { tone = "", numeric = false, meter = null, sub = "" } = {}) {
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
  if (sub) {
    const note = document.createElement("span");
    note.className = "fact-sub";
    note.textContent = sub;
    detail.append(note);
  }
  if (meter) {
    const bar = document.createElement("progress");
    bar.className = "disk-meter";
    bar.max = meter.max;
    bar.value = meter.value;
    bar.setAttribute("aria-hidden", "true");
    if (tone) bar.classList.add(tone);
    detail.append(bar);
  }
  list.append(term, detail);
}

function gib(bytes) {
  return `${(bytes / (1024 ** 3)).toFixed(1)}${NBSP}GB`;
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
    if (model.context) {
      const ctxPrefix = contextState?.estimated && contextState.used > 0 ? "~" : "";
      const ctxUsed = contextState?.window ? `${ctxPrefix}${numberFormat.format(contextState.used)} / ` : "";
      fact(list, "Context window", `${ctxUsed}${numberFormat.format(model.context)} tokens`, { numeric: true });
    }
    fact(list, "Vision", model.vision ? "Available" : "Unavailable", {
      tone: model.vision ? "good" : "",
    });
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
    if (d.hardware) {
      const hw = d.hardware;
      if (hw.cpu) {
        const pct = typeof hw.cpu.percent === "number" ? hw.cpu.percent : null;
        const temp = typeof hw.cpu.temp_c === "number" ? ` · ${Math.round(hw.cpu.temp_c)}${NBSP}°C` : "";
        const counts = [
          hw.cpu.cores ? `${hw.cpu.cores}${NBSP}cores` : "",
          hw.cpu.threads ? `${hw.cpu.threads}${NBSP}threads` : "",
        ].filter(Boolean).join(", ");
        fact(
          list,
          "CPU",
          pct !== null ? `${pct.toFixed(1)}%${temp}` : (hw.cpu.name || "Available"),
          {
            numeric: pct !== null,
            tone: pct !== null && pct >= 90 ? "bad" : "",
            // The name is the value itself when no load reading came.
            sub: [pct !== null ? hw.cpu.name : "", counts].filter(Boolean).join(" · "),
            meter: pct !== null ? { value: pct, max: 100 } : null,
          },
        );
      }
      if (hw.ram && hw.ram.total) {
        const hasUsed = typeof hw.ram.used === "number";
        const pct = hasUsed ? Math.round((hw.ram.used / hw.ram.total) * 100) : null;
        fact(
          list,
          "RAM",
          hasUsed
            ? `${gib(hw.ram.used)} of ${gib(hw.ram.total)} (${pct}%)`
            : gib(hw.ram.total),
          {
            numeric: true,
            tone: pct !== null && pct >= 90 ? "bad" : "",
            meter: hasUsed ? { value: hw.ram.used, max: hw.ram.total } : null,
          },
        );
      }
      if (hw.gpu) {
        const gpct = typeof hw.gpu.percent === "number" ? hw.gpu.percent : null;
        const gtemp = typeof hw.gpu.temp_c === "number" ? ` · ${Math.round(hw.gpu.temp_c)}${NBSP}°C` : "";
        fact(
          list,
          "GPU",
          gpct !== null ? `${gpct}%${gtemp}` : (hw.gpu.name || "Available"),
          {
            numeric: gpct !== null,
            tone: gpct !== null && gpct >= 90 ? "bad" : "",
            sub: gpct !== null ? hw.gpu.name || "" : "",
            meter: gpct !== null ? { value: gpct, max: 100 } : null,
          },
        );
        if (hw.gpu.vram_total) {
          const hasVram = typeof hw.gpu.vram_used === "number";
          const vpct = hasVram ? Math.round((hw.gpu.vram_used / hw.gpu.vram_total) * 100) : null;
          fact(
            list,
            "VRAM",
            hasVram
              ? `${gib(hw.gpu.vram_used)} of ${gib(hw.gpu.vram_total)} (${vpct}%)`
              : gib(hw.gpu.vram_total),
            {
              numeric: true,
              // The model stays loaded in graphics memory by design, so a full card is normal.
              meter: hasVram ? { value: hw.gpu.vram_used, max: hw.gpu.vram_total } : null,
            },
          );
        }
      }
    }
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
      recordedList([
        "messages",
        d.recorded.images ? "attached images" : "",
        "replies",
        "steps",
        d.recorded.speech ? "voice recordings" : "",
        d.recorded.speech ? "spoken replies" : "",
      ]),
    );
    fact(list, "Terms of use", `Accepted, version ${d.terms}`);
    fact(list, "Jarvis version", d.version);
    list.id = "diagnostics-list";
    list.className = "facts";
    byId("diagnostics-list").replaceWith(list);
    text("diagnostics-status", "");
  } catch (error) {
    if (error instanceof SessionEndedError) return;
    text("diagnostics-status", error.message);
  }
}

// "messages, replies and steps" as one sentence-case phrase, leaving out empty items.
function recordedList(items) {
  const kept = items.filter(Boolean);
  const phrase = kept.length > 1 ? `${kept.slice(0, -1).join(", ")} and ${kept.at(-1)}` : kept.join("");
  return phrase.charAt(0).toUpperCase() + phrase.slice(1);
}

byId("diagnostics").addEventListener("click", () => {
  setDrawer(false);
  if (!byId("diagnostics-list").childElementCount) text("diagnostics-status", "Loading diagnostics…");
  byId("diagnostics-panel").showModal();
  void loadDiagnostics();
  clearInterval(diagnosticsTimer);
  diagnosticsTimer = setInterval(() => {
    if (!document.hidden && byId("diagnostics-panel").open) void loadDiagnostics();
  }, 5000);
});
byId("diagnostics-panel").addEventListener("close", () => {
  clearInterval(diagnosticsTimer);
  if (mobileQuery.matches && document.activeElement === document.body) byId("menu-toggle").focus();
});

window.addEventListener("popstate", () => { void openChat(currentId(), false); });
void connect();

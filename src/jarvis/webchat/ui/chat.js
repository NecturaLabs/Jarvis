const byId = (id) => document.getElementById(id);
// Where Jarvis answers: this page's own server, or the backend named when the page is hosted apart.
const API = document.querySelector('meta[name="jarvis-api"]')?.content || "";
const call = (path, options = {}) => fetch(API + path, { ...options, credentials: "include" });
const input = byId("message");
let profile;
let active;
let request;
let coding = false;
let opening = 0;
let stopRequested = false;
let history = [];
let clip = null;
let speakReplies = false;
byId("login").href = API + "/auth/start";
byId("spotify-connect").href = API + "/spotify/start";
let playing = null;
let recording = null;
const MAX_RECORDING_S = 60;
const RATE = 16000;
const currentId = () => new URLSearchParams(window.location.search).get("chat");
const show = (id, visible) => { byId(id).hidden = !visible; };
const text = (id, value) => { byId(id).textContent = value; };

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await call(path, options);
  if (response.status === 401) await connect();
  if (response.status === 403) {
    const error = await response.clone().json().catch(() => ({}));
    if (error.terms) await connect();
  }
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error || "Jarvis couldn’t complete the request. Try again.");
  }
  return response;
}

async function listChats() {
  history = await (await api("/api/chats")).json();
  byId("chats").replaceChildren(...history.map(({ id, title }) => {
    const link = document.createElement("a");
    link.href = "/?chat=" + encodeURIComponent(id);
    link.textContent = title;
    if (id === active) link.setAttribute("aria-current", "page");
    link.addEventListener("click", (event) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (!request) void openChat(id, true);
    });
    return link;
  }));
  show("empty-history", history.length === 0);
}

function setEmpty(empty) {
  byId("chat").toggleAttribute("data-empty", empty);
  show("welcome", empty);
  show("examples", empty);
}

function formatReply(target, content) {
  target.replaceChildren(...content.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g).map((part, i) => {
    if (i % 2 === 0) return document.createTextNode(part);
    const bold = part.startsWith("**");
    const span = document.createElement(bold ? "b" : "code");
    span.textContent = bold ? part.slice(2, -2) : part.slice(1, -1);
    return span;
  }));
}

function addMessage(role, content, turn) {
  setEmpty(false);
  const item = document.createElement("li");
  item.className = role;
  const who = document.createElement("strong");
  who.textContent = role === "user" ? "You" : "Jarvis";
  const words = document.createElement("p");
  if (role === "assistant") formatReply(words, content);
  else words.textContent = content;
  item.append(who, words);
  if (role === "assistant" && turn !== undefined && profile?.speech) item.append(replyTools(turn));
  byId("messages").append(item);
  return words;
}

function replyTools(turn) {
  const tools = document.createElement("div");
  tools.className = "reply-tools";
  const play = document.createElement("button");
  play.type = "button";
  play.dataset.turn = String(turn);
  play.setAttribute("aria-pressed", "false");
  play.textContent = "Play";
  play.addEventListener("click", () => { void togglePlay(play); });
  tools.append(play);
  return tools;
}

function stopPlaying() {
  if (!playing) return;
  playing.audio.pause();
  URL.revokeObjectURL(playing.audio.src);
  playing.button.setAttribute("aria-pressed", "false");
  playing.button.textContent = "Play";
  playing = null;
}

async function togglePlay(button) {
  const mine = playing?.button === button;
  stopPlaying();
  if (mine || !active) return;
  button.textContent = "Loading…";
  button.disabled = true;
  try {
    const response = await api("/api/speak", { chat: active, turn: Number(button.dataset.turn) });
    const audio = new Audio(URL.createObjectURL(await response.blob()));
    playing = { audio, button };
    button.setAttribute("aria-pressed", "true");
    button.textContent = "Stop";
    audio.addEventListener("ended", stopPlaying);
    await audio.play();
  } catch (error) {
    stopPlaying();
    button.textContent = "Play";
    if (error.name !== "NotAllowedError") text("error", error.message);
  } finally {
    button.disabled = false;
  }
}

function scrollDown() {
  const scroll = byId("scroll");
  scroll.scrollTop = scroll.scrollHeight;
}

async function openChat(id, navigate) {
  const load = ++opening;
  if (navigate) window.history.pushState(null, "", id ? "/?chat=" + encodeURIComponent(id) : "/");
  text("error", "");
  try {
    const chat = id ? await (await api("/api/chat?chat=" + encodeURIComponent(id))).json() : null;
    if (load !== opening) return;
    active = chat?.id;
    text("chat-title", chat?.title || "New chat");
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
    if (navigate && window.matchMedia("(max-width: 45rem)").matches) byId("history").open = false;
    scrollDown();
  } catch (error) {
    if (load === opening) {
      await openChat(null, false);
      text("error", error.message);
    }
  }
}

async function connect() {
  try {
    const response = await call("/api/me");
    if (!response.ok) throw new Error("Couldn’t reach Jarvis.");
    profile = await response.json();
    const signedIn = Boolean(profile.name);
    show("sidebar", signedIn);
    show("chat", signedIn);
    show("gate", !signedIn);
    show("reload", false);
    show("terms", false);
    text("mode", profile.local ? "Local preview" : "");
    if (!signedIn) {
      const denied = new URLSearchParams(window.location.search).get("access");
      text("gate-title", "Sign in to Jarvis");
      text("gate-copy", denied === "denied" ? "This Discord account hasn’t been invited."
        : denied === "retry" ? "Sign-in couldn’t finish. Try again."
        : "Use the Discord account that was invited to this pilot.");
      show("login", true);
      return;
    }
    if (!profile.consented) {
      show("sidebar", false);
      show("chat", false);
      show("gate", true);
      show("login", false);
      text("gate-title", "Before you start");
      text("gate-copy", "Jarvis Chat is a recorded pilot. Read what that means and agree to continue.");
      show("terms", true);
      return;
    }
    text("profile", profile.name);
    text("initial", Array.from(profile.name)[0].toUpperCase());
    text("profile-role", profile.owner ? "Owner" : "Profile");
    const avatar = byId("avatar");
    if (profile.avatar) {
      avatar.src = profile.avatar;
      show("avatar", true);
      show("initial", false);
    }
    show("logout", !profile.local);
    show("settings", profile.sandbox);
    show("coding", profile.sandbox);
    show("diagnostics", true);
    show("mic", profile.speech && Boolean(navigator.mediaDevices?.getUserMedia && window.AudioWorkletNode));
    show("speak-replies", profile.speech);
    const spotifyResult = new URLSearchParams(location.search).get("spotify");
    if (spotifyResult && profile.sandbox) {
      historyWithoutSpotify();
      await showSettings(spotifyResult === "connected" ? "Spotify connected."
        : "Spotify couldn’t connect. Check that the account is approved for this pilot.");
    }
    await listChats();
    await openChat(currentId(), false);
  } catch (error) {
    show("chat", false);
    show("sidebar", false);
    show("login", false);
    show("gate", true);
    show("reload", true);
    text("gate-copy", error.message);
  }
}

function busy(value) {
  show("send", !value);
  show("stop", value);
  byId("stop").disabled = false;
  byId("new").disabled = value;
  byId("coding").disabled = value;
  byId("mic").disabled = value;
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
  request = crypto.randomUUID().replaceAll("-", "");
  stopRequested = false;
  text("error", "");
  text("status", "Waiting for Jarvis…");
  busy(true);
  let outcome = "";
  let errorText = "";
  let startedChat;
  let draft;
  let timings;
  try {
    const sentClip = clip;
    clip = null;
    const response = await api("/api/send", { chat: active ?? null, message, request, coding, clip: sentClip });
    if (input.value.trim() === message) input.value = "";
    await readReply(response, (event) => {
      if (event.type === "queued") {
        const ahead = event.place - 1;
        text("status", ahead ? `In line behind ${ahead} ${ahead === 1 ? "request" : "requests"}…` : "You’re next in line…");
      } else if (event.type === "waiting") {
        text("status", "Waiting for the model to start…");
      } else if (event.type === "started") {
        startedChat = event.id;
        text("chat-title", event.title);
        addMessage("user", message);
        draft = addMessage("assistant", "");
        scrollDown();
      } else if (event.type === "draft") {
        text("status", "Jarvis is replying…");
        draft.textContent = event.text;
        scrollDown();
      } else if (event.type === "text") {
        text("status", "Jarvis is replying…");
        const scroll = byId("scroll");
        const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
        draft.append(document.createTextNode(event.text));
        if (follow) scrollDown();
      } else if (event.type === "done") {
        active = startedChat;
        window.history.replaceState(null, "", "/?chat=" + encodeURIComponent(active));
        formatReply(draft, event.text);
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
    errorText = error.message;
  } finally {
    request = undefined;
    busy(false);
    text("status", outcome && timings ? `${outcome} ${describeTimings(timings)}` : outcome);
    if (profile?.name) {
      await openChat(active, false);
      await listChats().catch((error) => text("error", error.message));
    }
    if (outcome === "Reply ready." && speakReplies) {
      const buttons = byId("messages").querySelectorAll(".reply-tools button");
      if (buttons.length) void togglePlay(buttons[buttons.length - 1]);
    }
    if (outcome !== "Reply ready." && !input.value) input.value = message;
    if (errorText) text("error", errorText);
    if (stopRequested || errorText) input.focus();
  }
});

function seconds(value) {
  return value < 10 ? `${value.toFixed(1)} s` : `${Math.round(value)} s`;
}

function describeTimings(t) {
  const parts = [];
  if (t.waited_s >= 0.5) parts.push(`waited ${seconds(t.waited_s)} in line`);
  if (t.model_wait_s >= 0.5) parts.push(`${seconds(t.model_wait_s)} for the model`);
  parts.push(`answered in ${seconds(t.reply_s)}`);
  return parts.join(", ").replace(/^./, (c) => c.toUpperCase()) + ".";
}

input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !request) {
    event.preventDefault();
    byId("form").requestSubmit();
  }
});
byId("new").addEventListener("click", () => {
  input.value = "";
  void openChat(null, true);
  input.focus();
});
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
  try {
    await api("/auth/logout", {});
    window.location.assign("/");
  } catch (error) {
    text("error", error.message);
  }
});
byId("avatar").addEventListener("error", () => {
  show("avatar", false);
  show("initial", true);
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
  const dialog = byId("profile-settings");
  if (!dialog.open) dialog.showModal();
  text("settings-status", status || "Loading settings…");
  try {
    const data = await (await api("/api/profile")).json();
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
    text("settings-status", error.message);
  }
}
byId("settings").addEventListener("click", () => { void showSettings(); });
byId("profile-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/profile", {
      name: byId("assistant-name").value,
      personality: byId("personality").value,
      voice: byId("voice").value,
    });
    text("settings-status", "Settings saved for your next reply.");
  } catch (error) {
    text("settings-status", error.message);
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
    input.focus();
  });
}
byId("terms").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/consent", { version: profile.terms });
    await connect();
  } catch (error) {
    text("gate-copy", error.message);
  }
});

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
  byId("mic").setAttribute("aria-pressed", String(on));
  text("mic-label", label);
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
    text("status", `Listening… ${Math.floor(elapsed)} s. Select the microphone again to finish.`);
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

try { speakReplies = localStorage.getItem("jarvis-speak-replies") === "1"; } catch { speakReplies = false; }
byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
byId("speak-replies").addEventListener("click", () => {
  speakReplies = !speakReplies;
  byId("speak-replies").setAttribute("aria-pressed", String(speakReplies));
  if (!speakReplies) stopPlaying();
  try { localStorage.setItem("jarvis-speak-replies", speakReplies ? "1" : "0"); } catch { /* kept for this page only */ }
});

async function showStatus() {
  let label = "Offline";
  let detail = "Jarvis isn’t answering: the PC or its connection is down.";
  let state = "down";
  try {
    const response = await call("/api/status");
    if (!response.ok) throw new Error();
    const s = await response.json();
    const busy = s.line.waiting + s.line.running;
    state = "partial";
    if (!s.model.reachable) [label, detail] = ["Model offline", "Jarvis is up, but its model server isn’t answering."];
    else if (s.model.state === "loading") [label, detail] = ["Starting", "Jarvis is loading its model."];
    else if (s.model.state === "failed") [label, detail] = ["Model failed", "Jarvis’s model failed to load."];
    else {
      state = "up";
      [label, detail] = busy ? [`Online · ${busy} busy`, `Jarvis is online, with ${busy} ${busy === 1 ? "request" : "requests"} in progress.`]
        : ["Online", "Jarvis is online and ready."];
    }
  } catch {
    // The backend did not answer: the PC or its tunnel is down.
  }
  for (const id of ["status-pill", "gate-status"]) {
    const node = byId(id);
    node.textContent = id === "gate-status" ? detail : label;
    node.title = detail;
    node.dataset.state = state;
  }
}
void showStatus();
setInterval(showStatus, 15000);

let diagnosticsTimer;
function fact(list, label, value, bad = false) {
  const term = document.createElement("dt");
  term.textContent = label;
  const detail = document.createElement("dd");
  detail.textContent = value;
  if (bad) detail.className = "bad";
  list.append(term, detail);
}

function size(bytes) {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`;
}

async function loadDiagnostics() {
  try {
    const d = await (await api("/api/diagnostics")).json();
    const list = document.createElement("dl");
    const model = d.model;
    fact(list, "Model", model.reachable ? (model.name || "Unknown") : "Unreachable", !model.reachable);
    fact(list, "Model state", model.reachable ? `${model.state || "unknown"}, answered in ${model.latency_ms} ms` : "The model server isn’t answering.", !model.reachable || model.state === "failed");
    const line = d.line;
    fact(list, "Requests", `${line.running} of ${line.slots} running, ${line.waiting} waiting`);
    fact(list, "Your request", line.mine_running ? "Running now" : line.place ? `Number ${line.place} in line` : "None");
    if (line.last?.reply_s !== undefined) fact(list, "Your last reply", describeTimings(line.last));
    fact(list, "Speech to text", d.speech.transcribe ? "Available" : "Unavailable", !d.speech.transcribe);
    fact(list, "Spoken replies", d.speech.speak ? "Available" : "Unavailable", !d.speech.speak);
    if (d.workspace) fact(list, "Workspace", d.workspace.used === null ? `${size(d.workspace.size)}, mounted when needed` : `${size(d.workspace.used)} of ${size(d.workspace.size)} used`);
    fact(list, "Recorded", d.recorded.speech ? "Messages, replies, steps, voice recordings and spoken replies" : "Messages, replies and steps");
    fact(list, "Terms of use", `Accepted, version ${d.terms}`);
    fact(list, "Jarvis version", d.version);
    list.id = "diagnostics-list";
    list.className = "facts";
    byId("diagnostics-list").replaceWith(list);
    text("diagnostics-status", `Updated ${new Date().toLocaleTimeString()}.`);
  } catch (error) {
    text("diagnostics-status", error.message);
  }
}

byId("diagnostics").addEventListener("click", () => {
  byId("diagnostics-panel").showModal();
  void loadDiagnostics();
  clearInterval(diagnosticsTimer);
  diagnosticsTimer = setInterval(loadDiagnostics, 5000);
});
byId("diagnostics-panel").addEventListener("close", () => clearInterval(diagnosticsTimer));

window.addEventListener("popstate", () => { if (!request) void openChat(currentId(), false); });
if (window.matchMedia("(max-width: 45rem)").matches) byId("history").open = false;
void connect();

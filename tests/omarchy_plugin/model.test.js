// The Omarchy plugin's pure logic (omarchy-plugin/nectura.jarvis/*.js), run by
// tests/test_omarchy_plugin.py. The files are QML JavaScript libraries; each
// is loaded here without its `.pragma library` line.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const plugin = path.join(__dirname, "..", "..", "omarchy-plugin", "nectura.jarvis");
function load(name) {
  const source = fs.readFileSync(path.join(plugin, name), "utf8").replace(/^\.pragma library\s*/, "");
  const sandbox = { module: { exports: {} } };
  vm.runInNewContext(source, sandbox, { filename: name });
  return sandbox.module.exports;
}

let failed = 0;
function eq(name, got, want) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  if (g !== w) {
    failed += 1;
    console.log(`FAIL ${name}\n  got  ${g}\n  want ${w}`);
  }
}

const M = load("Model.js");

// ---- the status a line carries ------------------------------------------
eq("a status line is read field by field",
  M.parseLine('{"status": {"ok": true, "state": "listening", "paused": false, "model": "loaded", "mode": "coding", "profile": "sandbox", "extra": 1}}'),
  { kind: "status", status: { state: "listening", paused: false, model: "loaded", mode: "coding", profile: "sandbox", micMuted: false, pcMuted: false, hearsPc: false } });
eq("a failed status request is unavailable",
  M.normalizeStatus({ ok: false, error: "status failed; see the log" }).state, "unavailable");
eq("an unknown state is unreadable, never passed on",
  M.normalizeStatus({ state: "<b>owned</b>" }).state, "unreadable");
eq("unknown values are dropped",
  M.normalizeStatus({ state: "idle", model: "huge", mode: 3, profile: "work" }),
  { state: "idle", paused: false, model: "", mode: "", profile: "", micMuted: false, pcMuted: false, hearsPc: false });
eq("paused only when it is true", M.normalizeStatus({ state: "paused", paused: "yes" }).paused, false);
eq("the mutes and whether PC audio is heard are read",
  M.normalizeStatus({ state: "idle", mic_muted: true, pc_muted: true, hears_pc: true }),
  { state: "idle", paused: false, model: "", mode: "", profile: "", micMuted: true, pcMuted: true, hearsPc: true });
eq("a mute only when it is true",
  M.normalizeStatus({ state: "idle", mic_muted: "yes", pc_muted: 1, hears_pc: "true" }),
  { state: "idle", paused: false, model: "", mode: "", profile: "", micMuted: false, pcMuted: false, hearsPc: false });
const on = M.normalizeStatus({ state: "idle", hears_pc: true });
const old = M.normalizeStatus({ state: "thinking", pc_muted: true });
eq("a Jarvis about to restart ends neither the restart nor PC audio's new setting",
  M.statusUpdate({ starting: true, startingFrom: 3, connection: 3, status: on }, old),
  { link: "up", status: { ...old, hearsPc: true, pcMuted: false }, starting: true });
eq("the Jarvis that comes back ends the restart",
  M.statusUpdate({ starting: true, startingFrom: 3, connection: 4, status: on }, old),
  { link: "up", status: old, starting: false });
eq("a started Jarvis ends the start",
  M.statusUpdate({ starting: true, startingFrom: -1, connection: 1, status: null }, old),
  { link: "up", status: old, starting: false });
eq("a status is taken as it is when nothing restarts",
  M.statusUpdate({ starting: false, startingFrom: 3, connection: 3, status: on }, old),
  { link: "up", status: old, starting: false });
eq("an idle Jarvis with the microphone muted shows muted",
  M.liveState(M.normalizeStatus({ state: "idle", mic_muted: true })), "muted");
eq("a muted microphone does not hide a reminder being said",
  M.liveState(M.normalizeStatus({ state: "speaking", mic_muted: true })), "speaking");
eq("muted PC audio alone leaves the state as it is",
  M.liveState(M.normalizeStatus({ state: "idle", pc_muted: true })), "idle");
eq("muted has its own face", M.face("muted").key, "state.muted");
eq("a status that is not an object is unreadable", M.normalizeStatus([1]).state, "unreadable");
for (const state of M.STATES) eq(`every state of control.STATES has a face: ${state}`, M.face(state) === M.FACES.unreadable, false);
eq("an unknown state gets the unreadable face", M.face("weird"), M.FACES.unreadable);
eq("a refused follow has its own face", M.face("refused").key, "state.refused");
eq("a Jarvis that stopped answering has its own face", M.face("silent").key, "state.silent");
eq("the alive line is read", M.parseLine('{"alive": true}'), { kind: "alive" });
eq("a selected choice is marked with a check, not the checks' stethoscope", M.GLYPH.selected !== M.GLYPH.check, true);

eq("a one-off status answer", M.statusReply('{"ok": true, "state": "speaking", "paused": false, "model": "loaded", "profile": "live"}'),
  { state: "speaking", paused: false, model: "loaded", mode: "", profile: "live", micMuted: false, pcMuted: false, hearsPc: false });
eq("an answer that is not JSON", M.statusReply("nope"), null);

// ---- the rest of the stream ----------------------------------------------
eq("the answer to subscribe", M.parseLine('{"ok": true, "subscribed": true}'), { kind: "subscribed" });
eq("a refusal", M.parseLine('{"ok": false, "error": "at most 8 subscribers at once"}'), { kind: "refused" });
eq("dropped lines", M.parseLine('{"dropped": 3}'), { kind: "dropped", count: 3 });
eq("not JSON", M.parseLine("{oops"), { kind: "unknown" });
eq("a line over the stream's limit is not read", M.parseLine(" ".repeat(M.MAX_LINE + 1)), { kind: "unknown" });
eq("an announcement",
  M.parseLine('{"announcement": {"id": 4, "at": 1700000000.5, "kind": "reminder", "text": "Reminder: tea"}}'),
  { kind: "announcement", item: { id: 4, at: 1700000000.5, kind: "reminder", text: "Reminder: tea" } });
eq("an announcement's text is one plain line",
  M.parseLine('{"announcement": {"id": 1, "at": 1, "kind": "watch", "text": " a\\n\\tb\\u2028c\\u0007 "}}').item.text, "a b c");
eq("markup stays text: nothing is stripped or rendered",
  M.normalizeAnnouncement({ id: 1, at: 1, kind: "watch", text: '<img src="https://example.invalid/x">' }).text,
  '<img src="https://example.invalid/x">');
eq("an unknown kind is shown as the service's", M.normalizeAnnouncement({ id: 1, at: 1, kind: "spam", text: "x" }).kind, "service");
eq("a text over the limit is cut", M.normalizeAnnouncement({ id: 1, at: 1, kind: "watch", text: "x".repeat(5000) }).text.length, 2000);
eq("an id that is not a whole number is refused", M.normalizeAnnouncement({ id: 1.5, at: 1, kind: "watch", text: "x" }), null);
eq("an empty text is refused", M.normalizeAnnouncement({ id: 1, at: 1, kind: "watch", text: "  " }), null);

// ---- the remembered announcements ---------------------------------------
const a = (id) => ({ id: id, at: id, kind: "watch", text: String(id) });
eq("newest first", M.withAnnouncement([a(2), a(1)], a(3)).map((x) => x.id), [3, 2, 1]);
eq("each id once", M.withAnnouncement([a(2), a(1)], a(2)).map((x) => x.id), [2, 1]);
eq("a replay out of order still sorts", M.withAnnouncement([a(5)], a(3)).map((x) => x.id), [5, 3]);
eq("at most keep", M.withAnnouncement([a(3), a(2), a(1)], a(4), 2).map((x) => x.id), [4, 3]);
// A restarted Jarvis numbers its announcements from 1 again: the new ones still come first, and
// an id it reuses is a new announcement, not the old one again.
const said = (id, at) => ({ id: id, at: at, kind: "watch", text: id + "@" + at });
eq("after a restart the new ones come first", M.withAnnouncement([said(40, 500), said(39, 400)], said(1, 900)).map((x) => x.text),
  ["1@900", "40@500", "39@400"]);
eq("a reused id after a restart is kept apart", M.withAnnouncement([said(1, 100)], said(1, 900)).map((x) => x.text), ["1@900", "1@100"]);
eq("the same announcement replayed is kept once", M.withAnnouncement([said(1, 900)], said(1, 900)).map((x) => x.text), ["1@900"]);

// ---- requests and timing ------------------------------------------------
eq("the subscribe line asks for the status and what came after", M.subscribeRequest(7),
  '{"command":"subscribe","status":true,"after":7}\n');
eq("a first subscribe replays what Jarvis remembers", M.subscribeRequest(0), '{"command":"subscribe","status":true,"after":0}\n');
eq("reconnects back off to every 5 s", [0, 1, 2, 9].map(M.reconnectDelay), [2, 4, 5, 5]);
eq("just now", M.ago(100, 130), { key: "ago.now", count: 0 });
eq("minutes", M.ago(0, 150), { key: "ago.minutes", count: 2 });
eq("hours", M.ago(0, 7300), { key: "ago.hours", count: 2 });
eq("days", M.ago(0, 200000), { key: "ago.days", count: 2 });
eq("a time ahead of the clock is now", M.ago(200, 100), { key: "ago.now", count: 0 });

// ---- the steps of a request -----------------------------------------------
eq("idle lights the wake word", M.stepIndex("idle"), 0);
eq("speaking lights the last step", M.stepIndex("speaking"), 3);
eq("a pause lights none", M.stepIndex("paused"), -1);

// ---- voices and speed -----------------------------------------------------
const voices = M.voiceOptions(JSON.stringify({
  voice: "kokoro:af_heart",
  voices: [
    { id: "af_heart", name: "Heart", accent: "American", gender: "female", current: true, default: true },
    { id: "bm_george", name: "George", accent: "British", gender: "male", current: false },
    { id: "rvc:my-voice", name: "my-voice", current: false },
    { id: "x; rm -rf ~", accent: "evil", current: false },
    { id: 7 }
  ]
}));
eq("voices the command takes, the current one marked", voices, {
  current: "af_heart",
  options: [
    { value: "af_heart", label: "Heart", description: "American · female", isDefault: true },
    { value: "bm_george", label: "George", description: "British · male", isDefault: false },
    { value: "rvc:my-voice", label: "my-voice", description: "", isDefault: false }
  ]
});
eq("an answer that is not JSON lists no voices", M.voiceOptions("jarvis: not found"), { current: "", options: [] });
eq("the speed the command reports, and its default", M.speedFrom('{"command": "speed", "speech_speed": 1.25, "default": 1.0, "ok": true}'), { speed: 1.25, standard: 1 });
eq("an older Jarvis reports no default", M.speedFrom('{"speech_speed": 1.25}'), { speed: 1.25, standard: null });
eq("a speed out of range is not shown", M.speedFrom('{"speech_speed": 9}'), { speed: null, standard: null });
eq("an answer that is not JSON", M.speedFrom("oops"), { speed: null, standard: null });
eq("the slider's value as the command takes it", [0.1, 1, 1.2345, 7].map(M.speedArgument), ["0.50", "1.00", "1.25", "3.00"]);


// ---- services and checks --------------------------------------------------
const listed = JSON.stringify([
  { unit: "jarvis-strata.service", load: "loaded", active: "active", sub: "running", description: "anything" },
  { unit: "jarvis.service", load: "loaded", active: "failed", sub: "failed" },
  { unit: "jarvis-update.timer", load: "loaded", active: "inactive", sub: "dead" },
  { unit: "jarvis-webchat.service", load: "not-found", active: "inactive" },
  { unit: "evil.service", load: "loaded", active: "active", description: "<img src=x>" }
]);
eq("only Jarvis's own installed units, in the panel's order", M.unitRows(listed), [
  { unit: "jarvis.service", key: "unit.voice", health: "failed", word: "unit.failed" },
  { unit: "jarvis-strata.service", key: "unit.model", health: "ok", word: "unit.running" },
  { unit: "jarvis-update.timer", key: "unit.updates", health: "off", word: "unit.offTimer" }
]);
eq("a starting unit is busy", M.unitRows(JSON.stringify([{ unit: "jarvis.service", load: "loaded", active: "activating" }]))[0].health, "busy");
eq("an answer that is not a list shows no units", M.unitRows('{"unit": "jarvis.service"}'), []);
eq("the units the panel asks systemctl about", M.unitNames(), ["jarvis.service", "jarvis-strata.service", "jarvis-webchat.service", "jarvis-update.timer"]);
eq("a paused Jarvis lets the microphone go", M.micRow({ state: "paused", paused: true, model: "unloaded" }).word, "mic.free");
eq("unavailable with the model fine is a lost microphone", M.micRow({ state: "unavailable", paused: false, model: "loaded" }).word, "mic.lost");
eq("unavailable with the model down is not the microphone", M.micRow({ state: "unavailable", paused: false, model: "unreachable" }).word, "mic.inUse");
eq("no status, no microphone row", M.micRow(null), null);
eq("a muted microphone is shown muted", M.micRow({ state: "idle", paused: false, model: "loaded", micMuted: true }).word, "mic.muted");
eq("a pause shows over a mute", M.micRow({ state: "paused", paused: true, model: "unloaded", micMuted: true }).word, "mic.free");
const units = M.unitRows(JSON.stringify([
  { unit: "jarvis.service", load: "loaded", active: "active" },
  { unit: "jarvis-strata.service", load: "loaded", active: "active" }
]));
eq("the model server says what the model does, the microphone follows the voice service",
  M.serviceRows(units, { state: "unavailable", paused: false, model: "unreachable" }).map((r) => [r.key, r.health, r.word]),
  [["unit.voice", "ok", "unit.running"], ["unit.mic", "ok", "mic.inUse"], ["unit.model", "failed", "model.unreachable"]]);
eq("without Jarvis running the units speak for themselves", M.serviceRows(units, null).map((r) => r.word), ["unit.running", "unit.running"]);
eq("the theme's green", M.themeGreen('accent = "#B18DED"\ngreen = "#6BD8AC" # leaves\nbright_green = "#8AEBC2"'), "#6BD8AC");
eq("a base16 theme's color2", M.themeGreen("color2 = '#00ff00'"), "#00ff00");
eq("green before color2", M.themeGreen('color2 = "#111111"\ngreen = "#222222"'), "#222222");
eq("no green in the theme", M.themeGreen("red = \"#ff0000\""), "#5fbf86");

// ---- the dim text colour -------------------------------------------------
const rgb = (hex) => ({ r: parseInt(hex.slice(1, 3), 16) / 255, g: parseInt(hex.slice(3, 5), 16) / 255, b: parseInt(hex.slice(5, 7), 16) / 255 });
const themes = {
  "dark, low contrast (everforest)": ["#d3c6aa", "#2d353b"],
  "dark (tokyo night)": ["#a9b1d6", "#1a1b26"],
  "light (rose pine)": ["#575279", "#faf4ed"],
  "light (catppuccin latte)": ["#4c4f69", "#eff1f5"],
  "white": ["#000000", "#ffffff"]
};
for (const name in themes) {
  const fg = rgb(themes[name][0]);
  const bg = rgb(themes[name][1]);
  const dim = M.dimColor(fg, bg);
  eq("dim text is readable: " + name, M.contrast(dim, bg) >= 4.5, true);
  eq("dim text is quieter than body text: " + name, M.contrast(dim, bg) < M.contrast(fg, bg), true);
}
eq("contrast of black on white", Math.round(M.contrast(rgb("#000000"), rgb("#ffffff"))), 21);
const doctor = JSON.stringify({ checks: [
  { status: "ok", what: "config", fix: "" },
  { status: "fail", what: "tool pw-record", fix: "install pipewire" },
  { status: "fail", what: "a\nb", fix: 3 },
  { what: 5 }
] });
eq("doctor's checks: the count and each failure with its fix", M.doctorSummary(doctor), {
  total: 3, passed: 1, failed: 2,
  problems: [{ what: "tool pw-record", fix: "install pipewire" }, { what: "a b", fix: "" }]
});
eq("doctor's answer that is not JSON", M.doctorSummary("Traceback"), null);

// ---- the shared store -----------------------------------------------------
const S = load("Store.js");
const seen = [];
const widget = (name) => ({ lead() { seen.push(`${name} leads`); }, sync(st) { seen.push(`${name} ${st.link}`); } });
const one = widget("one");
const two = widget("two");
S.register(one);
S.register(two);
S.update({ link: "up" });
eq("the first widget leads and every widget hears each change", seen, ["one leads", "one connecting", "two connecting", "one up", "two up"]);
seen.length = 0;
S.unregister(one);
eq("when the leader goes the next one leads", [seen, S.isLeader(two)], [["two leads"], true]);

if (failed) {
  console.log(`${failed} failed`);
  process.exit(1);
}
console.log("ok");

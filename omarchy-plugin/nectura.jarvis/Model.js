.pragma library

// What the Jarvis panel shows, worked out from what the running Jarvis sends
// over its control socket (`src/jarvis/control.py`). Everything that arrives
// is untrusted: each value is checked against what Jarvis can send, and a
// value that does not fit is shown as unknown, never passed on.

var MAX_LINE = 64 * 1024 // control.MAX_STREAM_LINE
var MAX_TEXT = 2000 // announce.MAX_TEXT
var KEEP = 20 // announcements the panel remembers

// control.STATES, plus what the panel says when it cannot tell.
var STATES = ["idle", "listening", "thinking", "speaking", "paused", "model loading", "unavailable"]
var MODELS = ["loaded", "unloaded", "loading", "failed", "unreachable", "missing"]
var KINDS = ["reminder", "schedule", "watch", "process", "service"]
var MODES = ["normal", "coding"]
var PROFILES = ["live", "sandbox"]

// Nerd Font glyphs (Material Design set) the panel draws.
var GLYPH = {
  robot: "\u{F06A9}",
  robotOutline: "\u{F167A}",
  robotOff: "\u{F16A7}",
  robotConfused: "\u{F169F}",
  brain: "\u{F09D1}",
  waveform: "\u{F147D}",
  micOff: "\u{F036D}",
  timerSand: "\u{F051F}",
  alert: "\u{F0028}",
  reminder: "\u{F009E}",
  schedule: "\u{F00F0}",
  watch: "\u{F0208}",
  process: "\u{F0493}",
  service: "\u{F048B}",
  hush: "\u{F0581}",
  chat: "\u{F0B79}",
  log: "\u{F09AA}",
  restart: "\u{F0709}",
  stop: "\u{F04DB}",
  play: "\u{F040A}",
  check: "\u{F04D9}", // md-stethoscope: `jarvisctl doctor`'s checks
  selected: "\u{F012C}", // md-check: the choice in force
  loading: "\u{F0772}"
}

// One face per state: the glyph, the i18n key of its words, and its tone.
// `active` is lit in the accent (Jarvis is hearing, thinking or talking),
// `alert` in the urgent colour, `quiet` dimmed, `rest` plain.
var FACES = {
  "idle": { glyph: GLYPH.robotOutline, key: "state.idle", tone: "rest" },
  "listening": { glyph: GLYPH.robot, key: "state.listening", tone: "active" },
  "thinking": { glyph: GLYPH.brain, key: "state.thinking", tone: "active" },
  "speaking": { glyph: GLYPH.waveform, key: "state.speaking", tone: "active" },
  "paused": { glyph: GLYPH.micOff, key: "state.paused", tone: "quiet" },
  "muted": { glyph: GLYPH.micOff, key: "state.muted", tone: "quiet" },
  "model loading": { glyph: GLYPH.timerSand, key: "state.loading", tone: "active" },
  "unavailable": { glyph: GLYPH.alert, key: "state.unavailable", tone: "alert" },
  "starting": { glyph: GLYPH.timerSand, key: "state.starting", tone: "quiet" },
  "not running": { glyph: GLYPH.robotOff, key: "state.notRunning", tone: "quiet" },
  "refused": { glyph: GLYPH.robotConfused, key: "state.refused", tone: "alert" },
  "silent": { glyph: GLYPH.robotConfused, key: "state.silent", tone: "alert" },
  "unreadable": { glyph: GLYPH.robotConfused, key: "state.unreadable", tone: "alert" }
}

// The steps of a spoken request, in order, and which state lights each.
var STEPS = [
  { state: "idle", key: "step.wake" },
  { state: "listening", key: "step.listening" },
  { state: "thinking", key: "step.thinking" },
  { state: "speaking", key: "step.speaking" }
]

function oneOf(value, allowed) {
  return typeof value === "string" && allowed.indexOf(value) >= 0 ? value : ""
}

function face(state) {
  return FACES[state] || FACES["unreadable"]
}

// The index of the step `state` lights, or -1 when it lights none.
function stepIndex(state) {
  for (var i = 0; i < STEPS.length; i++) if (STEPS[i].state === state) return i
  return -1
}

// The status a stream line carries, as the panel shows it: every field
// checked, `state` one of STATES or "unreadable". The mutes are the owner's
// switches: `micMuted` and `pcMuted`, and `hearsPc` for whether Jarvis
// listens to PC audio at all.
function normalizeStatus(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {
      state: "unreadable", paused: false, model: "", mode: "", profile: "",
      micMuted: false, pcMuted: false, hearsPc: false
    }
  }
  var state = value.ok === false ? "unavailable" : oneOf(value.state, STATES)
  return {
    state: state || "unreadable",
    paused: value.paused === true,
    model: oneOf(value.model, MODELS),
    mode: oneOf(value.mode, MODES),
    profile: oneOf(value.profile, PROFILES),
    micMuted: value.mic_muted === true,
    pcMuted: value.pc_muted === true,
    hearsPc: value.hears_pc === true
  }
}

// What a status line changes in `state` (Store.js). A Jarvis asked to restart still answers on
// the connection it was asked on until it goes: what it says there neither ends the restart nor
// takes back that PC audio was just turned on.
function statusUpdate(state, status) {
  var going = state.starting && state.startingFrom === state.connection
  var shown = going && state.status
    ? Object.assign({}, status, { hearsPc: state.status.hearsPc, pcMuted: state.status.pcMuted }) : status
  return { link: "up", status: shown, starting: going }
}

// What a running Jarvis is shown doing: its state, or "muted" while the
// microphone is muted and nothing else goes on.
function liveState(status) {
  return status.micMuted && status.state === "idle" ? "muted" : status.state
}

function normalizeAnnouncement(value) {
  if (!value || typeof value !== "object") return null
  var id = value.id
  var at = value.at
  if (typeof id !== "number" || !isFinite(id) || id < 1 || Math.floor(id) !== id) return null
  if (typeof at !== "number" || !isFinite(at) || at < 0) return null
  if (typeof value.text !== "string") return null
  var text = plainLine(value.text).slice(0, MAX_TEXT)
  if (text === "") return null
  return { id: id, at: at, kind: oneOf(value.kind, KINDS) || "service", text: text }
}

// One line of text: control characters and runs of white space become one space.
function plainLine(text) {
  return String(text).replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g, " ").replace(/\s+/g, " ").trim()
}

// What one line of the stream says: {kind: "subscribed" | "refused" | "status"
// | "announcement" | "dropped" | "unknown", ...}.
function parseLine(line) {
  if (typeof line !== "string" || line.length > MAX_LINE) return { kind: "unknown" }
  var value
  try {
    value = JSON.parse(line)
  } catch (e) {
    return { kind: "unknown" }
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return { kind: "unknown" }
  if (value.subscribed === true) return { kind: "subscribed" }
  if (value.ok === false) return { kind: "refused" }
  if (Object.prototype.hasOwnProperty.call(value, "status")) {
    return { kind: "status", status: normalizeStatus(value.status) }
  }
  if (Object.prototype.hasOwnProperty.call(value, "announcement")) {
    var item = normalizeAnnouncement(value.announcement)
    return item ? { kind: "announcement", item: item } : { kind: "unknown" }
  }
  if (typeof value.dropped === "number") return { kind: "dropped", count: value.dropped }
  if (value.alive === true) return { kind: "alive" }
  return { kind: "unknown" }
}

// The answer to a one-off `status` request, as the panel shows it; null when
// it is not one.
function statusReply(line) {
  if (typeof line !== "string" || line.length > MAX_LINE) return null
  var value
  try {
    value = JSON.parse(line)
  } catch (e) {
    return null
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return null
  return normalizeStatus(value)
}

// `list` with `item` added: newest first, each announcement once, at most
// `keep`. A restarted Jarvis numbers from 1 again, so an announcement is its
// id and its time, and the order is by time.
function withAnnouncement(list, item, keep) {
  var limit = keep || KEEP
  var out = [item]
  for (var i = 0; i < list.length && out.length < limit; i++) {
    if (list[i].id !== item.id || list[i].at !== item.at) out.push(list[i])
  }
  out.sort(function(a, b) { return b.at - a.at || b.id - a.id })
  return out
}

// The line the panel sends to follow Jarvis: the status, and the
// announcements after the last one it has.
function subscribeRequest(lastId) {
  var request = { command: "subscribe", status: true, after: Math.max(0, Math.floor(lastId || 0)) }
  return JSON.stringify(request) + "\n"
}

// Seconds before reconnect attempt `n` (from 0): 2, 4, then every 5. Trying
// a socket that is not there costs nothing, and Jarvis started some other
// way shows within seconds.
function reconnectDelay(attempt) {
  var n = Math.max(0, Math.floor(attempt || 0))
  return Math.min(5, 2 * Math.pow(2, n))
}

// How long ago `at` (seconds since the epoch) was, as an i18n key and a count.
function ago(at, now) {
  var seconds = Math.max(0, Math.floor(now - at))
  if (seconds < 60) return { key: "ago.now", count: 0 }
  if (seconds < 3600) return { key: "ago.minutes", count: Math.floor(seconds / 60) }
  if (seconds < 86400) return { key: "ago.hours", count: Math.floor(seconds / 3600) }
  return { key: "ago.days", count: Math.floor(seconds / 86400) }
}

// The voices `jarvisctl --agent voice` lists, as dropdown options. Only names
// of the form the command takes are kept, since the one picked is passed back.
var VOICE_NAME = /^[a-z][a-z0-9_:.-]{0,63}$/

function voiceOptions(text) {
  var parsed
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    return { current: "", options: [] }
  }
  if (!parsed || !Array.isArray(parsed.voices)) return { current: "", options: [] }
  var options = []
  var current = ""
  for (var i = 0; i < parsed.voices.length && options.length < 200; i++) {
    var v = parsed.voices[i]
    if (!v || typeof v.id !== "string" || !VOICE_NAME.test(v.id)) continue
    var details = [v.accent, v.gender].filter(function(p) { return typeof p === "string" && p !== "" })
      .map(function(p) { return plainLine(p).slice(0, 24) })
    options.push({
      value: v.id,
      label: voiceTitle(v.id),
      description: details.join(" · "),
      isDefault: v["default"] === true
    })
    if (v.current === true) current = v.id
  }
  return { current: current, options: options }
}

// "af_heart" reads as "Heart": the part after the accent and gender prefix.
function voiceTitle(id) {
  var name = id.indexOf(":") >= 0 ? id.slice(id.lastIndexOf(":") + 1) : id
  var cut = /^[a-z]{2}_/.test(name) ? name.slice(3) : name
  return cut.split(/[_-]+/).filter(function(p) { return p !== "" })
    .map(function(p) { return p.charAt(0).toUpperCase() + p.slice(1) }).join(" ") || id
}

var MIN_SPEED = 0.5 // config.MIN_SPEECH_SPEED
var MAX_SPEED = 3.0 // config.MAX_SPEECH_SPEED

// The speed `jarvisctl --agent speed` reports, and its default: {speed, standard},
// each null when missing or out of range.
function speedFrom(text) {
  var parsed
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    return { speed: null, standard: null }
  }
  return { speed: inRange(parsed ? parsed.speech_speed : null), standard: inRange(parsed ? parsed["default"] : null) }
}

function inRange(v) {
  return typeof v === "number" && isFinite(v) && v >= MIN_SPEED && v <= MAX_SPEED ? v : null
}

// A speed as the command takes it: the slider's value, kept in range, to two places.
function speedArgument(value) {
  var v = Math.max(MIN_SPEED, Math.min(MAX_SPEED, Number(value)))
  return (Math.round(v * 20) / 20).toFixed(2)
}

// Jarvis's own systemd user units, in the order the panel lists them, with
// the i18n key of each one's name. Only these are shown: another unit's
// description could say anything.
var UNITS = [
  { unit: "jarvis.service", key: "unit.voice" },
  { unit: "jarvis-strata.service", key: "unit.model" },
  { unit: "jarvis-webchat.service", key: "unit.webchat" },
  { unit: "jarvis-update.timer", key: "unit.updates" }
]

function unitNames() {
  return UNITS.map(function(u) { return u.unit })
}

// What `systemctl --user list-units --all --output=json <units>` says of
// each known unit: {unit, key, health, word}. `health` is "ok", "busy",
// "off" or "failed"; `word` the i18n key of what to say. A unit that is not
// installed is left out.
function unitRows(text) {
  var listed
  try {
    listed = JSON.parse(text)
  } catch (e) {
    return []
  }
  if (!Array.isArray(listed)) return []
  var rows = []
  for (var i = 0; i < UNITS.length; i++) {
    var found = null
    for (var j = 0; j < listed.length; j++) {
      if (listed[j] && listed[j].unit === UNITS[i].unit) found = listed[j]
    }
    if (!found || found.load !== "loaded") continue
    rows.push({ unit: UNITS[i].unit, key: UNITS[i].key, health: unitHealth(found), word: unitWord(UNITS[i].unit, found) })
  }
  return rows
}

function unitHealth(u) {
  if (u.active === "active") return "ok"
  if (u.active === "failed") return "failed"
  if (u.active === "activating" || u.active === "deactivating" || u.active === "reloading") return "busy"
  return "off"
}

function unitWord(unit, u) {
  var timer = unit.slice(-6) === ".timer"
  switch (u.active) {
  case "active": return timer ? "unit.on" : "unit.running"
  case "failed": return "unit.failed"
  case "activating": return "unit.starting"
  case "deactivating": return "unit.stopping"
  case "reloading": return "unit.starting"
  }
  return timer ? "unit.offTimer" : "unit.stopped"
}

// The microphone, as the status tells it: in use, let go by a pause, muted, or lost.
function micRow(status) {
  if (!status) return null
  if (status.paused) return { key: "unit.mic", health: "off", word: "mic.free" }
  if (status.micMuted) return { key: "unit.mic", health: "off", word: "mic.muted" }
  if (status.state === "unavailable" && (status.model === "loaded" || status.model === "unloaded")) {
    return { key: "unit.mic", health: "failed", word: "mic.lost" }
  }
  return { key: "unit.mic", health: "ok", word: "mic.inUse" }
}

// The services list: the units, the model server's row saying what the model
// is doing while Jarvis runs, and the microphone after the voice service.
var MODEL_ROWS = {
  "loaded": { health: "ok", word: "model.loaded" },
  "unloaded": { health: "off", word: "model.unloaded" },
  "loading": { health: "busy", word: "model.loading" },
  "failed": { health: "failed", word: "model.failed" },
  "missing": { health: "failed", word: "model.missing" },
  "unreachable": { health: "failed", word: "model.unreachable" }
}

function serviceRows(units, status) {
  var rows = []
  for (var i = 0; i < units.length; i++) {
    var row = units[i]
    var model = status ? MODEL_ROWS[status.model] : null
    if (row.unit === "jarvis-strata.service" && model && row.health !== "failed") {
      row = { unit: row.unit, key: row.key, health: model.health, word: model.word }
    }
    rows.push(row)
    if (row.unit === "jarvis.service") {
      var mic = micRow(status)
      if (mic) rows.push(mic)
    }
  }
  return rows
}

var MAX_PROBLEMS = 12
var MAX_CHECK_TEXT = 300

// What `jarvisctl --agent doctor` found: how many checks passed and which failed.
function doctorSummary(text) {
  var parsed
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    return null
  }
  if (!parsed || !Array.isArray(parsed.checks)) return null
  var passed = 0
  var problems = []
  var total = 0
  for (var i = 0; i < parsed.checks.length; i++) {
    var c = parsed.checks[i]
    if (!c || typeof c.what !== "string") continue
    total += 1
    if (c.status === "ok") {
      passed += 1
    } else if (problems.length < MAX_PROBLEMS) {
      problems.push({
        what: plainLine(c.what).slice(0, MAX_CHECK_TEXT),
        fix: typeof c.fix === "string" ? plainLine(c.fix).slice(0, MAX_CHECK_TEXT) : ""
      })
    }
  }
  return { total: total, passed: passed, failed: total - passed, problems: problems }
}

// The theme's green from its colors.toml (`green`, else the terminal's
// `color2`), for what is running and well; the shell itself has no green.
var FALLBACK_GREEN = "#5fbf86"

function themeGreen(text) {
  var found = { green: "", color2: "" }
  var lines = String(text || "").split("\n")
  for (var i = 0; i < lines.length; i++) {
    var m = lines[i].match(/^\s*(green|color2)\s*=\s*["']?(#[0-9A-Fa-f]{6})["']?\s*(?:#.*)?$/)
    if (m) found[m[1]] = m[2]
  }
  return found.green || found.color2 || FALLBACK_GREEN
}

// WCAG contrast of two colours, each {r, g, b} from 0 to 1 (a QML color has these).
function luminance(c) {
  function channel(v) { return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4) }
  return 0.2126 * channel(c.r) + 0.7152 * channel(c.g) + 0.0722 * channel(c.b)
}

function contrast(a, b) {
  var la = luminance(a)
  var lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

// Text quieter than the body: the foreground mixed toward the background, as
// far as it can go and still read (4.6:1), on a dark theme or a light one.
var DIM_CONTRAST = 4.6

function dimColor(fg, bg) {
  for (var mix = 0.4; mix > 0; mix -= 0.05) {
    var c = { r: fg.r + (bg.r - fg.r) * mix, g: fg.g + (bg.g - fg.g) * mix, b: fg.b + (bg.b - fg.b) * mix }
    if (contrast(c, bg) >= DIM_CONTRAST) return c
  }
  return { r: fg.r, g: fg.g, b: fg.b }
}

if (typeof module !== "undefined") {
  module.exports = {
    STATES: STATES, STEPS: STEPS, FACES: FACES, GLYPH: GLYPH, KEEP: KEEP, MAX_LINE: MAX_LINE,
    face: face, stepIndex: stepIndex, normalizeStatus: normalizeStatus, statusUpdate: statusUpdate, liveState: liveState,
    normalizeAnnouncement: normalizeAnnouncement, plainLine: plainLine, parseLine: parseLine, statusReply: statusReply,
    withAnnouncement: withAnnouncement, subscribeRequest: subscribeRequest,
    reconnectDelay: reconnectDelay, ago: ago, voiceOptions: voiceOptions, voiceTitle: voiceTitle,
    speedFrom: speedFrom, speedArgument: speedArgument,
    UNITS: UNITS, unitNames: unitNames, unitRows: unitRows, micRow: micRow, serviceRows: serviceRows, themeGreen: themeGreen, doctorSummary: doctorSummary,
    contrast: contrast, dimColor: dimColor
  }
}

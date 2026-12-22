.pragma library

// One follow of Jarvis for every Jarvis widget on the bar (one per monitor):
// the first widget to load leads and holds the control-socket stream; each
// line it reads lands here and reaches every widget, so the monitors never
// disagree and Jarvis serves one subscriber, not one per screen.

var widgets = []
var leader = null

var state = {
  link: "connecting", // "connecting", "up" or "down": the stream, not Jarvis
  status: null, // Model.normalizeStatus of the last status line, null while down
  announcements: [], // newest first
  voices: [], // dropdown options from `jarvisctl --agent voice`
  voice: "",
  speed: null,
  speedDefault: null, // the speed Jarvis ships with, from `jarvisctl --agent speed`
  starting: false, // a start or restart was asked and Jarvis has not answered yet
  connection: 0, // how many times Jarvis was connected to
  startingFrom: -1, // the connection Jarvis was asked to restart on, -1 when it was not running
  units: [], // Model.unitRows: Jarvis's systemd user units
  doctor: null, // Model.doctorSummary of the last `jarvisctl doctor`
  doctorAt: 0, // when it finished, seconds since the epoch
  checking: false, // `jarvisctl doctor` is running
  pending: "", // the `jarvisctl` command under way: "start", "restart", "stop", "mode", "voice", "speed" or "pcAudio"
  pendingMode: "", // the mode a switch under way goes to
  failure: "", // the i18n key of the last command that failed, shown for a while
  silent: false // Jarvis said it sends a line at least every 30 s, and has sent none for longer
}

function register(widget) {
  widgets.push(widget)
  if (leader === null) {
    leader = widget
    widget.lead()
  }
  widget.sync(state)
}

function unregister(widget) {
  var i = widgets.indexOf(widget)
  if (i >= 0) widgets.splice(i, 1)
  if (leader !== widget) return
  leader = widgets.length > 0 ? widgets[0] : null
  if (leader !== null) leader.lead()
}

function isLeader(widget) {
  return leader === widget
}

// Try the socket now (a widget's panel opened, or a start was asked), not at the next retry.
function kick() {
  if (leader !== null) leader.retryNow()
}

function update(patch) {
  for (var key in patch) state[key] = patch[key]
  for (var i = 0; i < widgets.length; i++) widgets[i].sync(state)
}

if (typeof module !== "undefined") {
  module.exports = { state: state, register: register, unregister: unregister, isLeader: isLeader, kick: kick, update: update }
}

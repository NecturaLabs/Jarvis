import QtQuick
import QtQuick.Controls
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model
import "Store.js" as Store

// Jarvis in the Omarchy bar: one icon that follows what Jarvis is doing as
// it happens, and a panel to pause it, hush it, open the chat, switch its
// mode, voice and speed, read what it announced, and start or restart it.
//
// The leading widget (Store.js) follows Jarvis over its control socket with
// `subscribe` and `"status": true` (src/jarvis/control.py): Jarvis sends its
// status when it changes, so nothing here polls. With Jarvis stopped, the
// widget tries the socket again after 2 s, then less often, up to every 30 s.
Panel {
  id: root
  moduleName: "nectura.jarvis"
  ipcTarget: "nectura.jarvis"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color background: bar ? bar.background : Commons.Color.background
  readonly property color accent: Commons.Color.accent
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  // Quieter text that still reads on every theme, dark or light (Model.dimColor).
  readonly property color dim: {
    var c = Model.dimColor(foreground, background)
    return Qt.rgba(c.r, c.g, c.b, 1)
  }
  readonly property color faint: Util.alpha(foreground, 0.35)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property string socketPath: Quickshell.env("XDG_RUNTIME_DIR") + "/jarvis/control.sock"

  // Green for what runs and is well, from the theme, followed as it changes.
  Commons.WatchedFile { id: themeColors; path: Commons.Color.currentThemePath + "/colors.toml" }
  readonly property color good: Model.themeGreen(themeColors.text)

  // ---- What every widget shares (Store.js) ----------------------------------
  property string link: "connecting"
  property var status: null
  property var announcements: []
  property var voices: []
  property string voice: ""
  property var speed: null
  property var speedDefault: null
  property bool starting: false
  property var units: []
  property var doctor: null
  property real doctorAt: 0
  property bool checking: false
  property string pending: ""
  property string pendingMode: ""
  property string failure: ""
  property bool silent: false
  property bool stopArmed: false

  function sync(st) {
    link = st.link
    status = st.status
    announcements = st.announcements
    voices = st.voices
    voice = st.voice
    speed = st.speed
    speedDefault = st.speedDefault
    starting = st.starting === true
    units = st.units
    doctor = st.doctor
    doctorAt = st.doctorAt
    checking = st.checking === true
    pending = st.pending
    pendingMode = st.pendingMode
    failure = st.failure
    silent = st.silent === true
  }

  readonly property bool running: link === "up" && status !== null
  // Restarting after a voice or speed change: the panel keeps the running layout, dimmed.
  readonly property bool restarting: !running && starting && status !== null
  readonly property bool laidOut: running || restarting
  // Restart is the way out when Jarvis cannot work or a unit failed: then it is the primary button.
  readonly property bool needsRestart: running && (silent || status.state === "unavailable" || status.state === "unreadable"
    || units.some(function(u) { return u.health === "failed" }))
  // The service turned the bar away: another profile's Jarvis, or too many followers.
  readonly property bool refused: link === "refused"
  readonly property string shownState: running ? (silent ? "silent" : Model.liveState(status))
    : starting ? "starting" : refused ? "refused" : "not running"
  readonly property var face: Model.face(shownState)
  readonly property bool paused: running && status.paused
  readonly property bool listeningOn: running && !status.paused
  readonly property bool canToggle: running && status.state !== "unreadable"
  // The owner's mutes: each input on its own, with the model and the rest left as they are.
  // A restart keeps showing them as they were.
  readonly property bool micHeard: laidOut && !status.micMuted
  readonly property bool pcHeard: laidOut && status.hearsPc && !status.pcMuted
  readonly property bool coding: running && status.mode === "coding"
  readonly property bool sandbox: running && status.profile === "sandbox"
  readonly property color faceColor: face.tone === "active" ? accent
    : face.tone === "alert" ? urgent
    : face.tone === "quiet" ? dim
    : foreground

  // ---- Following Jarvis (the leading widget only) ---------------------------
  property int attempts: 0
  property bool turnedAway: false // the last connection was refused, not lost
  // A Jarvis that sends `alive` lines says something at least every 30 s; one that
  // falls silent for longer has stopped answering with its socket still open.
  property bool heartbeats: false

  function lead() {
    retryNow()
    checkQuietly()
  }

  function retryNow() {
    if (!Store.isLeader(root)) return
    retry.stop()
    attempts = 0
    if (!stream.connected) stream.connected = true
  }

  function streamDown() {
    if (!Store.isLeader(root)) return
    // While a start or restart is under way the last status stays, so the panel keeps its layout.
    var keep = Store.state.starting ? Store.state.status : null
    var link = turnedAway ? "refused" : "down"
    turnedAway = false
    heartbeats = false
    aliveWait.stop()
    if (Store.state.link !== link || Store.state.status !== keep || Store.state.silent)
      Store.update({ link: link, status: keep, silent: false })
    if (!retry.running && !stream.connected) {
      // While a start or restart is under way, look every 2 s: it is coming.
      retry.interval = Model.reconnectDelay(Store.state.starting ? 0 : attempts) * 1000
      attempts += 1
      retry.start()
    }
  }

  function streamLine(line) {
    var read = Model.parseLine(line)
    if (read.kind === "alive") heartbeats = true
    if (heartbeats) aliveWait.restart()
    if (Store.state.silent) Store.update({ silent: false })
    switch (read.kind) {
    case "subscribed":
      attempts = 0
      statusWait.restart()
      break
    case "status":
      statusWait.stop()
      polling = false
      Store.update(Model.statusUpdate(Store.state, read.status))
      break
    case "announcement":
      Store.update({ announcements: Model.withAnnouncement(Store.state.announcements, read.item) })
      break
    case "refused":
      turnedAway = true // another profile's Jarvis, or too many followers: say so, and try later
      stream.connected = false
      break
    }
  }

  Socket {
    id: stream
    path: root.socketPath
    parser: SplitParser { onRead: function(line) { root.streamLine(line) } }
    onConnectionStateChanged: {
      if (connected) {
        Store.update({ connection: Store.state.connection + 1 })
        // All Jarvis remembers, every time: a restarted Jarvis numbers from 1 again,
        // and what came before is kept once (Model.withAnnouncement).
        write(Model.subscribeRequest(0))
        flush()
      } else {
        statusWait.stop()
        root.polling = false
        root.streamDown()
      }
    }
    onError: function(error) { if (!connected) root.streamDown() }
  }

  // A Jarvis older than the status stream subscribes but sends no status:
  // then the status is asked for every 5 s, as the bar's command module did.
  property bool polling: false

  Timer {
    id: statusWait
    interval: 1500
    onTriggered: if (Store.isLeader(root) && stream.connected) root.polling = true
  }

  Timer {
    interval: 5000
    repeat: true
    triggeredOnStart: true
    running: root.polling
    onTriggered: {
      pollSocket.connected = false
      pollSocket.connected = true
    }
  }

  Socket {
    id: pollSocket
    path: root.socketPath
    parser: SplitParser {
      onRead: function(line) {
        pollSocket.connected = false
        var status = Model.statusReply(line)
        if (status !== null && root.polling) Store.update(Model.statusUpdate(Store.state, status))
      }
    }
    onConnectionStateChanged: {
      if (connected) {
        write('{"command": "status"}\n')
        flush()
      }
    }
  }

  property int silentAfterMs: 75000 // two and a half of Jarvis's 30 s

  Timer {
    id: aliveWait
    interval: root.silentAfterMs
    onTriggered: if (Store.isLeader(root) && stream.connected) Store.update({ silent: true })
  }

  Timer {
    id: retry
    repeat: false
    onTriggered: if (Store.isLeader(root) && !stream.connected) stream.connected = true
  }

  // A start or restart shows "starting" until Jarvis answers, or for a minute.
  Timer {
    id: startingTimeout
    interval: 60000
    onTriggered: {
      if (!Store.state.starting) return
      Store.update({ starting: false, status: Store.state.link === "up" ? Store.state.status : null, failure: "failed.timeout" })
      failureTimeout.restart()
    }
  }

  // ---- Telling Jarvis -------------------------------------------------------
  // pause, resume and hush go over the socket: one line, one answer.
  Socket {
    id: commandSocket
    property string pending: ""
    property bool answered: true
    path: root.socketPath
    parser: SplitParser {
      onRead: function(line) {
        commandSocket.answered = true
        commandSocket.connected = false
        var reply = null
        try { reply = JSON.parse(line) } catch (e) {}
        if (!reply || reply.ok === false) root.commandFailed()
        else { root.optimistic = null; root.adoptMutes(reply) }
        root.nextCommand()
      }
    }
    onError: function(error) {
      if (answered) return
      answered = true
      pending = ""
      root.commandFailed()
      root.nextCommand()
    }
    onConnectionStateChanged: {
      if (connected && pending !== "") {
        write(pending)
        flush()
        pending = ""
      }
    }
  }

  // One command at a time: one asked while another waits for its answer goes next, so a
  // quick second key press is never lost. An answer that never comes frees the line.
  property var waitingCommands: []

  function control(command) {
    if (!running) return
    if (!commandSocket.answered) {
      waitingCommands = waitingCommands.concat([command])
      return
    }
    commandWait.restart()
    commandSocket.connected = false
    commandSocket.answered = false
    commandSocket.pending = JSON.stringify({ command: command }) + "\n"
    commandSocket.connected = true
  }

  function nextCommand() {
    commandWait.stop()
    if (waitingCommands.length === 0) return
    var next = waitingCommands[0]
    waitingCommands = waitingCommands.slice(1)
    control(next)
  }

  Timer {
    id: commandWait
    interval: 3000
    onTriggered: {
      if (commandSocket.answered) return
      commandSocket.answered = true
      commandSocket.pending = ""
      commandSocket.connected = false
      root.commandFailed()
      root.nextCommand()
    }
  }

  // A pause or resume shows at once; the stream confirms it as soon as Jarvis has done it.
  // `optimistic` is the status shown meanwhile and `beforeOptimistic` the one it replaced.
  property var optimistic: null
  property var beforeOptimistic: null

  function commandFailed() {
    // Back to what Jarvis last said, unless the stream has said something newer since.
    if (optimistic !== null && Store.state.status === optimistic) Store.update({ status: beforeOptimistic })
    optimistic = null
    Store.update({ failure: "failed.command" })
    failureTimeout.restart()
  }

  function toggleListening() {
    if (!canToggle) return
    var resume = status.paused
    beforeOptimistic = status
    optimistic = Object.assign({}, status, { paused: !resume, state: resume ? "idle" : "paused" })
    Store.update({ status: optimistic })
    control(resume ? "resume" : "pause")
  }

  // A mute's answer says both mutes as they now are: shown at once, whatever was guessed.
  function adoptMutes(reply) {
    var now = Store.state.status
    if (!now || typeof reply.mic_muted !== "boolean" || typeof reply.pc_muted !== "boolean") return
    Store.update({ status: Object.assign({}, now, { micMuted: reply.mic_muted, pcMuted: reply.pc_muted }) })
  }

  // Turning PC audio on is a command like a voice's, so it waits for the one under way.
  function canPress(input) {
    return canToggle && pending !== "pcAudio" && (input === "mic" || status.hearsPc || !busy)
  }

  // `input` is "mic" or "pc": its mute shows at once, as a pause does.
  function toggleMute(input) {
    if (!canPress(input)) return
    if (input === "pc" && !status.hearsPc) { listenToPc(); return }
    var key = input === "mic" ? "micMuted" : "pcMuted"
    var muting = !status[key]
    var change = {}
    change[key] = muting
    beforeOptimistic = status
    optimistic = Object.assign({}, status, change)
    Store.update({ status: optimistic })
    control((muting ? "mute_" : "unmute_") + input)
  }

  // PC audio is not listened to: the setting goes on, which lifts its mute and restarts Jarvis.
  function listenToPc() {
    Store.update({ status: Object.assign({}, status, { hearsPc: true, pcMuted: false }) })
    jarvis("pcAudio", ["pc-audio", "on"], true)
  }

  // Hush ends what the request in flight would still say, so it helps while Jarvis thinks too.
  readonly property bool canHush: running && (status.state === "speaking" || status.state === "thinking")

  property bool hushed: false

  function hush() {
    if (!canHush) return
    optimistic = null
    control("hush")
    hushed = true
    hushAck.restart()
  }

  Timer {
    id: hushAck
    interval: 1500
    onTriggered: root.hushed = false
  }

  // Everything else is a `jarvis` command, run one at a time. Only fixed
  // words and values Model.js checked reach its arguments; nothing goes
  // through a shell.
  property var actionQueue: []

  function jarvis(kind, args, restarts) {
    // A second change of the same setting replaces the one still waiting: one restart, not two.
    actionQueue = actionQueue.filter(function(a) { return a.kind !== kind })
      .concat([{ kind: kind, args: args, restarts: restarts === true }])
    if (!actionProc.running) nextAction()
  }

  function nextAction() {
    if (actionQueue.length === 0) {
      Store.update({ pending: "", pendingMode: "" })
      return
    }
    var next = actionQueue[0]
    actionQueue = actionQueue.slice(1)
    var patch = { pending: next.kind, failure: "" }
    if (next.restarts) {
      patch.starting = true
      patch.startingFrom = Store.state.link === "up" ? Store.state.connection : -1
      startingTimeout.restart()
    }
    Store.update(patch)
    actionProc.kind = next.kind
    actionProc.timedOut = false
    actionProc.command = ["jarvis"].concat(next.args)
    actionProc.running = true
    actionWatchdog.restart()
  }

  // A command that hangs is ended, so the buttons come back. A mode switch loads
  // a model, which can take minutes.
  Timer {
    id: actionWatchdog
    interval: 300000
    onTriggered: if (actionProc.running) { actionProc.timedOut = true; actionProc.running = false }
  }

  Process {
    id: actionProc
    property string kind: ""
    property bool timedOut: false
    onExited: function(exitCode, exitStatus) {
      actionWatchdog.stop()
      if (timedOut || exitCode !== 0) {
        Store.update({ failure: timedOut ? "failed.slow" : (root.failureKeys[kind] || "failed.restart"), starting: false })
        failureTimeout.restart()
        if (kind === "pcAudio" && !timedOut && root.status) Store.update({ status: Object.assign({}, root.status, { hearsPc: false }) })
      }
      root.refreshAfter(kind)
      root.nextAction()
    }
  }

  readonly property var failureKeys: ({
    start: "failed.start", restart: "failed.restart", stop: "failed.stop",
    mode: "failed.mode", voice: "failed.voice", speed: "failed.speed", pcAudio: "failed.pcAudio"
  })

  // A failure stays in view long enough to read, then goes.
  Timer {
    id: failureTimeout
    interval: 12000
    onTriggered: Store.update({ failure: "" })
  }

  // Stop asks for a second click within 3 s, so a stray click does not take Jarvis down.
  Timer {
    id: stopDisarm
    interval: 3000
    onTriggered: root.stopArmed = false
  }

  readonly property bool busy: pending !== "" || actionProc.running

  function start() { jarvis("start", ["start"], true); Store.kick() }
  function restartJarvis() { if (!busy) jarvis("restart", ["restart"], true) }
  function stopJarvis() {
    if (busy) return
    if (!stopArmed) {
      stopArmed = true
      stopDisarm.restart()
      return
    }
    stopArmed = false
    stopDisarm.stop()
    jarvis("stop", ["stop"], false)
  }
  function setMode(mode) {
    if (!running || status.mode === mode || busy) return
    Store.update({ pendingMode: mode })
    jarvis("mode", ["model", mode], false)
  }
  function setVoice(id) {
    if (id === "" || id === voice) return
    Store.update({ voice: id })
    jarvis("voice", ["voice", id], running)
  }
  function setSpeed(value) {
    var arg = Model.speedArgument(value)
    if (speed !== null && Model.speedArgument(speed) === arg) return
    Store.update({ speed: Number(arg) })
    jarvis("speed", ["speed", arg], running)
  }

  function openVoices() {
    if (voiceDropdown) voiceDropdown.open()
  }

  function openChat() {
    close()
    if (bar) bar.run("omarchy-launch-or-focus-tui --app-id=jarvis-chat jarvis chat")
  }

  function openLog() {
    close()
    if (bar) bar.run("omarchy-launch-or-focus-tui --app-id=jarvis-log jarvis logs")
  }

  // The voice list and the speed come from `jarvis --agent`: each a Python start,
  // so they are read when the panel opens at most once a minute, and after the
  // panel changed them.
  property real settingsAt: 0

  function refreshSettings() {
    var nowS = Date.now() / 1000
    if (voices.length === 0 || speed === null || nowS - settingsAt > 60) {
      settingsAt = nowS
      readVoices()
      readSpeed()
    }
    refreshUnits()
  }

  function readVoices() { if (!voicesProc.running) voicesProc.running = true }
  function readSpeed() { if (!speedProc.running) speedProc.running = true }

  function refreshAfter(kind) {
    if (kind === "voice") readVoices()
    else if (kind === "speed") readSpeed()
    refreshUnits()
  }

  function refreshUnits() {
    if (!unitsProc.running) unitsProc.running = true
  }

  function runChecks() {
    if (Store.state.checking) return
    Store.update({ checking: true })
    doctorProc.running = true
    doctorWatchdog.restart()
  }

  // Jarvis's own units, read when the panel opens, every 10 s while it is
  // open, and after anything the panel started or stopped.
  Process {
    id: unitsProc
    command: ["systemctl", "--user", "list-units", "--all", "--output=json"].concat(Model.unitNames())
    stdout: StdioCollector {
      onStreamFinished: Store.update({ units: Model.unitRows(text) })
    }
  }

  Timer {
    interval: 10000
    repeat: true
    running: root.opened
    onTriggered: root.refreshUnits()
  }

  onLinkChanged: if (opened) refreshUnits()

  // The same checks every minute in the background, by the leading widget only
  // and at the lowest priority. The last result stays on show meanwhile, and a
  // check the owner asked for goes first.
  function checkQuietly() {
    if (!Store.isLeader(root) || Store.state.checking || quietProc.running) return
    quietProc.running = true
    quietWatchdog.restart()
  }

  Process {
    id: quietProc
    command: ["nice", "-n", "19", "jarvis", "--agent", "doctor", "--quick"]
    stdout: StdioCollector {
      onStreamFinished: {
        var read = Model.doctorSummary(text) // null when ended early: the last result stays
        if (read !== null && !Store.state.checking) Store.update({ doctor: read, doctorAt: Date.now() / 1000 })
      }
    }
    onExited: quietWatchdog.stop()
  }

  Timer {
    interval: 60000
    repeat: true
    running: true
    onTriggered: root.checkQuietly()
  }

  Timer {
    id: quietWatchdog
    interval: 50000
    onTriggered: if (quietProc.running) quietProc.running = false
  }

  // `jarvis doctor` checks every part without loading the model; in full, with
  // the model files hashed, it takes seconds, so that runs only when asked.
  Process {
    id: doctorProc
    command: ["jarvis", "--agent", "doctor"]
    stdout: StdioCollector {
      onStreamFinished: Store.update({ doctor: Model.doctorSummary(text), doctorAt: Date.now() / 1000 })
    }
    onExited: { doctorWatchdog.stop(); Store.update({ checking: false }) }
  }

  Timer {
    id: doctorWatchdog
    interval: 120000
    onTriggered: if (doctorProc.running) doctorProc.running = false
  }

  function healthColor(health) {
    return health === "ok" ? good : health === "failed" ? urgent : health === "busy" ? accent : dim
  }

  function checksText() {
    if (checking) return strings.t("checks.running")
    if (doctor === null || doctor.total === 0) return doctorAt > 0 ? strings.t("checks.unreadable") : strings.t("checks.never")
    var a = Model.ago(doctorAt, now)
    var when = a.key === "ago.now" ? strings.t("checks.justNow") : strings.t("checks.ago").arg(agoText(doctorAt))
    if (doctor.failed === 0) return strings.tn("checks.passed", doctor.total).arg(Commons.I18n.formatNumber(doctor.total)).arg(when)
    return strings.tn("checks.failed", doctor.failed).arg(Commons.I18n.formatNumber(doctor.failed))
      .arg(Commons.I18n.formatNumber(doctor.total)).arg(when)
  }

  Process {
    id: voicesProc
    command: ["jarvis", "--agent", "voice"]
    stdout: StdioCollector {
      onStreamFinished: {
        var read = Model.voiceOptions(text)
        if (read.options.length > 0) Store.update({ voices: read.options, voice: read.current })
      }
    }
  }

  Process {
    id: speedProc
    command: ["jarvis", "--agent", "speed"]
    stdout: StdioCollector {
      onStreamFinished: {
        var read = Model.speedFrom(text)
        if (read.speed !== null) Store.update({ speed: read.speed, speedDefault: read.standard })
      }
    }
  }

  // ---- The clock for "2 min ago", running only while the panel is open ------
  property real now: Date.now() / 1000
  Timer {
    interval: 30000
    repeat: true
    running: root.opened
    triggeredOnStart: true
    onTriggered: root.now = Date.now() / 1000
  }

  function agoText(at) {
    var a = Model.ago(at, now)
    return a.key === "ago.now" ? strings.t(a.key) : strings.tn(a.key, a.count).arg(Commons.I18n.formatNumber(a.count))
  }

  function detailText() {
    var parts = []
    if (sandbox) parts.push(strings.t("detail.sandbox"))
    if (coding) parts.push(strings.t("detail.coding"))
    return parts.join(" · ")
  }

  // What the panel says under the steps: only when there is more to say than the state.
  function explanation() {
    if (!running) return starting ? strings.t("explain.starting")
      : refused ? strings.t("explain.refused") : strings.t("explain.notRunning")
    if (silent) return strings.t("explain.silent")
    if (Model.liveState(status) === "muted") return strings.t("explain.muted")
    switch (status.state) {
    case "paused": return strings.t("explain.paused")
    case "model loading": return strings.t("explain.loading")
    case "unreadable": return strings.t("explain.unreadable")
    case "unavailable":
      if (status.model === "missing") return strings.t("explain.modelMissing")
      if (status.model === "unreachable" || status.model === "failed" || status.model === "") return strings.t("explain.modelDown")
      return strings.t("explain.noMic")
    }
    return ""
  }

  function kindGlyph(kind) {
    return Model.GLYPH[kind] || Model.GLYPH.service
  }

  // ---- Lifecycle -------------------------------------------------------------
  onOpenedChanged: {
    if (opened) {
      cursorActive = false
      cursorRow = running ? "listen" : "start"
      if (!running) Store.kick()
      refreshSettings()
    } else if (voiceDropdown) {
      voiceDropdown.close()
    }
  }

  Component.onCompleted: Store.register(root)
  Component.onDestruction: {
    Store.unregister(root)
    stream.connected = false
  }

  // ---- The bar icon ----------------------------------------------------------
  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.face.glyph
    // Paused or stopped is drawn in the dim colour, which keeps 4.6:1 on every theme;
    // the kit's own dimming (45% opacity) left the icon at 2.8:1.
    active: root.face.tone !== "rest"
    activeColor: root.face.tone === "alert" ? root.urgent : root.face.tone === "quiet" ? root.dim : root.accent
    tooltipText: strings.t("tooltip").arg(strings.t(root.face.key))
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) root.toggleListening()
      else if (mouseButton === Qt.MiddleButton) root.hush()
      else root.toggle()
    }
  }

  // ---- Keyboard cursor -------------------------------------------------------
  // j/k (or the arrows) walk the rows, h/l move along a row of buttons or
  // change the row's setting, Enter or Space acts. Hovering moves the same
  // cursor, so there is one highlight.
  readonly property Item panelFlick: panel.loadedContent ? panel.loadedContent.panelFlick : null
  readonly property Item panelColumn: panel.loadedContent ? panel.loadedContent.panelColumn : null
  readonly property Item voiceDropdown: panel.loadedContent ? panel.loadedContent.voiceDropdown : null

  property bool cursorActive: false
  property string cursorRow: "listen"
  property int cursorCol: 0
  property real pendingSpeed: -1

  // The rows the cursor walks are the rows the panel shows.
  readonly property bool showsStart: !running && !refused
  readonly property var cursorRows: (laidOut ? ["listen"] : showsStart ? ["start"] : [])
    .concat(["actions"], laidOut ? shownAnnouncements.map(function(a, i) { return "said" + i }) : [],
      ["service"], laidOut ? ["mode"] : [], ["voice", "speed"], laidOut ? ["mic", "pc"] : [])
  readonly property var shownAnnouncements: announcements.slice(0, 4)
  onCursorRowsChanged: {
    if (cursorRows.indexOf(cursorRow) < 0) cursorRow = cursorRows[0]
    clampCursor()
  }
  onLaidOutChanged: clampCursor()

  function rowColumns(row) {
    if (row === "actions") return 3
    if (row === "service") return laidOut ? 3 : 1
    return 1
  }

  function clampCursor() {
    cursorCol = Math.max(0, Math.min(cursorCol, rowColumns(cursorRow) - 1))
  }

  // The cursor is drawn only while the keyboard drives it. Under the pointer the kit's
  // own hover shows, so a button the pointer left is not still lit, and two never are;
  // hovering still moves the cursor, so the keys go on from where the pointer was.
  property bool keyboardCursor: false
  readonly property bool showCursor: cursorActive && keyboardCursor

  function setCursor(row, col) {
    if (voiceDropdown && voiceDropdown.popupOpen) return
    cursorActive = true
    keyboardCursor = false
    cursorRow = row
    cursorCol = col || 0
  }

  function moveCursor(dy) {
    var i = cursorRows.indexOf(cursorRow)
    cursorRow = cursorRows[Math.max(0, Math.min(cursorRows.length - 1, (i < 0 ? 0 : i) + dy))]
    cursorCol = Math.min(cursorCol, rowColumns(cursorRow) - 1)
  }

  function adjustCursor(dx) {
    switch (cursorRow) {
    case "listen": if (listeningOn !== (dx > 0)) toggleListening(); break
    case "mic": if (micHeard !== (dx > 0)) toggleMute("mic"); break
    case "pc": if (pcHeard !== (dx > 0)) toggleMute("pc"); break
    case "mode": setMode(dx > 0 ? "coding" : "normal"); break
    case "speed":
      var from = pendingSpeed >= 0 ? pendingSpeed : (speed !== null ? speed : 1.0)
      pendingSpeed = Number(Model.speedArgument(from + dx * 0.05))
      speedCommit.restart()
      break
    default:
      cursorCol = Math.max(0, Math.min(rowColumns(cursorRow) - 1, cursorCol + dx))
    }
  }

  function activateCursor() {
    switch (cursorRow) {
    case "listen": toggleListening(); break
    case "mic": toggleMute("mic"); break
    case "pc": toggleMute("pc"); break
    case "start": start(); break
    case "mode": setMode(coding ? "normal" : "coding"); break
    case "voice": if (voiceDropdown && voices.length > 0) voiceDropdown.toggle(); break
    case "speed": if (speedDefault !== null) setSpeed(speedDefault); break
    case "actions": pickAction(cursorCol); break
    case "service": pickService(cursorCol); break
    }
  }

  // One map from a column to its action, for the pointer and the keyboard alike.
  function pickAction(col) {
    if (col === 0) openChat()
    else if (col === 1) openLog()
    else hush()
  }

  function pickService(col) {
    if (col === 0) runChecks()
    else if (col === 1) restartJarvis()
    else stopJarvis()
  }

  // The keyboard's speed steps land as one change, not a restart per key.
  Timer {
    id: speedCommit
    interval: 700
    onTriggered: {
      if (root.pendingSpeed >= 0) root.setSpeed(root.pendingSpeed)
      root.pendingSpeed = -1
    }
  }

  function ensureCursorVisible(item) {
    if (!item || !panelFlick || !panelColumn) return
    var maxY = Math.max(0, panelFlick.contentHeight - panelFlick.height)
    if (maxY <= 0) return
    var margin = Style.space(6)
    var top = item.mapToItem(panelColumn, 0, 0).y
    var bottom = top + item.height
    if (top < panelFlick.contentY + margin) panelFlick.contentY = Math.max(0, Math.min(maxY, top - margin))
    else if (bottom > panelFlick.contentY + panelFlick.height - margin)
      panelFlick.contentY = Math.max(0, Math.min(maxY, bottom + margin - panelFlick.height))
  }

  // ---- Layout metrics --------------------------------------------------------
  readonly property int rowInset: Style.space(6)
  readonly property int rowHeight: Style.space(30)
  readonly property int panelWidth: panel.fittedContentWidth(Style.space(380))
  readonly property int controlColumn: Math.round((panelWidth - rowInset * 2) * 0.6)

  // ---- Inline components -----------------------------------------------------
  component Txt: Text {
    textFormat: Text.PlainText
    color: root.foreground
    font.family: root.fontFamily
    font.pixelSize: Style.font.body
    elide: Text.ElideRight
  }

  // The keyboard cursor, drawn in the accent so it reads on every theme.
  component CursorRing: Rectangle {
    property bool shown: false
    visible: shown && root.keyboardCursor
    anchors.fill: parent
    anchors.margins: -Math.max(1, Style.space(2))
    radius: Style.cornerRadius + Math.max(1, Style.space(2))
    color: "transparent"
    border.width: Math.max(2, Style.space(2))
    border.color: root.accent
  }

  component SectionTitle: PanelSectionHeader {
    foreground: root.foreground
    fontFamily: root.fontFamily
    bottomPadding: Style.space(4)
  }

  // One setting: label on the leading edge, its control in the trailing column.
  component SettingRow: CursorSurface {
    id: row
    property string rowKey: ""
    property string label: ""
    property string hint: ""
    property int controlWidth: root.controlColumn
    property bool pressable: false // the whole row is the control, as for a switch
    default property alias control: slot.data
    signal pressed()

    width: parent ? parent.width : 0
    implicitHeight: root.rowHeight
    foreground: root.foreground
    accent: root.accent
    // A row that takes the press lights under the pointer, as the kit's own switch rows do.
    hasCursor: keyed || (pressable && rowHover.hovered && !root.keyboardCursor)
    readonly property bool keyed: root.showCursor && root.cursorRow === rowKey
    onKeyedChanged: if (keyed) root.ensureCursorVisible(row)

    Txt {
      anchors.left: parent.left
      anchors.leftMargin: root.rowInset
      anchors.right: slot.left
      anchors.rightMargin: Style.space(8)
      anchors.verticalCenter: parent.verticalCenter
      text: row.label
    }

    Item {
      id: slot
      anchors.right: parent.right
      anchors.rightMargin: root.rowInset
      anchors.top: parent.top
      anchors.bottom: parent.bottom
      width: row.controlWidth
    }

    HoverHandler {
      id: rowHover
      cursorShape: row.pressable ? Qt.PointingHandCursor : Qt.ArrowCursor
      onHoveredChanged: if (hovered) root.setCursor(row.rowKey)
    }

    TapHandler {
      enabled: row.pressable
      onTapped: row.pressed()
    }

    // Inside the row: outside it, the panel's edges cut the ring off.
    CursorRing {
      anchors.margins: 0
      shown: row.keyed && row.rowKey !== "mode"
    }

    PanelToolTip {
      visible: row.hint !== "" && (rowHover.hovered || (row.hasCursor && root.keyboardCursor))
      text: row.hint
      fontFamily: root.fontFamily
    }
  }

  // Every button in the panel: the kit's Button with three changes. Border and fill
  // change together (the kit snaps the border but fades the fill, so a hover read as
  // two changes and a quick swipe left a trail of lit buttons); a disabled button keeps
  // its resting look under the pointer (the kit lights it); and it is named for
  // assistive technology.
  component PanelButton: Button {
    color: !enabled ? (selected ? Style.selectedFillFor(foreground, accent) : background)
      : pressing.active ? Style.pressedFillFor(foreground, accent)
      : hot ? Style.hoverFillFor(foreground, accent)
      : selected || active ? Style.selectedFillFor(foreground, accent)
      : background
    borderSpec: enabled ? _borderSpec : _normalBorderSpec
    Behavior on color { enabled: false; ColorAnimation {} }
    PointHandler { id: pressing; acceptedButtons: Qt.LeftButton }

    Accessible.role: Accessible.Button
    Accessible.name: text
    Accessible.description: tooltipText
    Accessible.onPressAction: if (enabled) clicked()
  }

  // Equal-width buttons in one row, each a cursor stop.
  component ButtonRow: Row {
    id: buttons
    property string rowKey: ""
    property var items: [] // {glyph, label, hint, enabled, busy, primary, danger}
    signal picked(int index)

    readonly property bool hasCursor: root.showCursor && root.cursorRow === rowKey
    onHasCursorChanged: if (hasCursor) root.ensureCursorVisible(buttons)
    x: root.rowInset
    width: parent.width - root.rowInset * 2
    spacing: Style.spacing.sm

    // Counted, not the items themselves: a change of label or state keeps the
    // buttons, with their hover and tooltip, instead of making new ones.
    Repeater {
      model: buttons.items.length
      delegate: PanelButton {
        id: rowButton
        required property int index
        readonly property var modelData: buttons.items[index] || ({})
        width: index === buttons.items.length - 1
          ? buttons.width - (Math.floor((buttons.width - buttons.spacing * (buttons.items.length - 1)) / buttons.items.length) + buttons.spacing) * index
          : Math.floor((buttons.width - buttons.spacing * (buttons.items.length - 1)) / buttons.items.length)
        iconText: modelData.busy ? Model.GLYPH.loading : modelData.glyph
        iconSpinning: modelData.busy === true
        text: modelData.label
        tooltipText: modelData.hint || ""
        enabled: modelData.enabled !== false
        opacity: enabled || modelData.busy ? 1 : 0.4
        bordered: true
        // An armed Stop is red on the plain fill: on the selected fill red reads 4.47:1.
        selected: modelData.primary === true
        hasCursor: buttons.hasCursor && root.cursorCol === index
        foreground: modelData.danger ? root.urgent : root.foreground
        background: root.background
        accent: root.accent
        fontFamily: root.fontFamily
        onClicked: buttons.picked(index)
        onHovered: function(isHovered) {
          if (isHovered) root.setCursor(buttons.rowKey, index)
          else if (modelData.danger) root.stopArmed = false // an armed Stop the pointer leaves disarms
        }

        CursorRing { shown: rowButton.hasCursor }

        PanelToolTip {
          visible: rowButton.hasCursor && root.keyboardCursor && (rowButton.modelData.hint || "") !== ""
          text: rowButton.modelData.hint || ""
          fontFamily: root.fontFamily
        }
      }
    }
  }

  // The steps of a spoken request, the current one lit.
  component StepTrack: Item {
    id: track
    property int lit: -1
    property bool live: false
    readonly property real cell: width / Model.STEPS.length
    readonly property int dot: Style.space(10)
    readonly property int dotY: Style.space(10)

    implicitHeight: dotY + dot + Style.space(6) + labelMetrics.height + Style.space(2)

    FontMetrics {
      id: labelMetrics
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
    }

    // The line through the steps, from the first dot to the last.
    Rectangle {
      x: track.cell / 2
      width: track.width - track.cell
      y: track.dotY + track.dot / 2 - height / 2
      height: Math.max(1, Style.space(2))
      color: root.faint
    }

    Repeater {
      model: Model.STEPS
      delegate: Item {
        id: step
        required property var modelData
        required property int index
        readonly property bool isLit: index === track.lit
        x: (track.LayoutMirroring.enabled ? Model.STEPS.length - 1 - index : index) * track.cell
        width: track.cell
        height: track.height

        // A ring that widens and fades from the lit dot while Jarvis is busy with a request.
        Rectangle {
          id: pulse
          visible: step.isLit && track.live
          width: track.dot
          height: width
          radius: width / 2
          x: (step.width - width) / 2
          y: track.dotY
          color: "transparent"
          border.width: Math.max(1, Style.hairline)
          border.color: root.faceColor
          opacity: 0
          scale: 1

          ParallelAnimation {
            running: pulse.visible && root.opened && Style.duration(1400) > 0
            loops: Animation.Infinite
            onStopped: { pulse.opacity = 0; pulse.scale = 1 }
            NumberAnimation { target: pulse; property: "scale"; from: 1; to: 2.6; duration: Style.duration(1400); easing.type: Easing.OutCubic }
            NumberAnimation { target: pulse; property: "opacity"; from: 0.7; to: 0; duration: Style.duration(1400); easing.type: Easing.OutCubic }
          }
        }

        Rectangle {
          width: track.dot
          height: width
          radius: width / 2
          x: (step.width - width) / 2
          y: track.dotY
          color: step.isLit ? root.faceColor : root.background
          border.width: step.isLit ? 0 : Math.max(1, Style.space(2))
          border.color: root.dim
          Behavior on color { ColorAnimation { duration: Style.duration(120) } }
        }

        Txt {
          anchors.horizontalCenter: parent.horizontalCenter
          y: track.dotY + track.dot + Style.space(6)
          width: step.width - Style.space(4)
          horizontalAlignment: Text.AlignHCenter
          text: strings.t(step.modelData.key)
          color: step.isLit ? root.foreground : root.dim
          font.pixelSize: Style.font.caption
          font.bold: step.isLit
        }
      }
    }
  }

  // ---- The panel -------------------------------------------------------------
  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: root.panelWidth
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(820))

    content: PanelKeyCatcher {
      id: keyCatcher
      property alias panelFlick: panelFlick
      property alias panelColumn: column
      property alias voiceDropdown: voicePicker
      blocked: voicePicker.popupOpen
      implicitHeight: column.implicitHeight
      anchors.fill: parent
      onMoveRequested: function(dx, dy) {
        root.keyboardCursor = true
        if (!root.cursorActive) { root.cursorActive = true; return }
        if (dy !== 0) root.moveCursor(dy)
        else if (dx !== 0) root.adjustCursor(dx)
      }
      onActivateRequested: if (root.cursorActive) { root.keyboardCursor = true; root.activateCursor() }
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onTextKey: function(t) {
        var key = t.toLowerCase()
        if (key === "p") root.toggleListening()
        else if (key === "m") root.toggleMute("mic")
        else if (key === "a") root.toggleMute("pc")
        else if (key === "s") root.hush()
        else if (key === "c") root.openChat()
        else if (key === "o") root.openLog()
      }

      Flickable {
        id: panelFlick
        anchors.fill: parent
        contentWidth: width
        contentHeight: column.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        flickableDirection: Flickable.VerticalFlick
        interactive: contentHeight > height && !voicePicker.popupOpen
        ScrollBar.vertical: ScrollBar { policy: panelFlick.interactive ? ScrollBar.AsNeeded : ScrollBar.AlwaysOff }

        Column {
          id: column
          width: panelFlick.width
          spacing: Style.space(12)

          // ---- Hero: what Jarvis is doing, with the microphone switch ----------
          PanelHero {
            width: parent.width
            title: strings.t("title")
            meta: strings.t(root.face.key)
            detail: root.detailText()
            foreground: root.foreground
            fontFamily: root.fontFamily
            iconComponent: Component {
              Text {
                id: heroGlyph
                Accessible.role: Accessible.StaticText
                Accessible.name: strings.t(root.face.key)
                textFormat: Text.PlainText
                text: root.face.glyph
                color: root.faceColor
                font.family: root.fontFamily
                font.pixelSize: Style.font.display
                Behavior on color { ColorAnimation { duration: Style.duration(120) } }

                // A slow breath while the model loads, which can take a while.
                SequentialAnimation on opacity {
                  running: root.opened && root.shownState === "model loading" && Style.duration(1400) > 0
                  loops: Animation.Infinite
                  onRunningChanged: if (!running) heroGlyph.opacity = 1
                  NumberAnimation { from: 1; to: 0.45; duration: Style.duration(1400); easing.type: Easing.InOutSine }
                  NumberAnimation { from: 0.45; to: 1; duration: Style.duration(1400); easing.type: Easing.InOutSine }
                }
              }
            }
            trailingControl: Component {
              Row {
              visible: root.laidOut
              spacing: Style.space(8)
              Txt {
                anchors.verticalCenter: parent.verticalCenter
                text: strings.t("listen.label")
                color: root.dim
                font.pixelSize: Style.font.caption
              }
              ToggleSwitch {
                id: listenSwitch
                rounded: true // a pill on every desktop, square corners or not
                checked: root.listeningOn
                interactive: root.canToggle
                hasCursor: root.showCursor && root.cursorRow === "listen"
                foreground: root.foreground
                accent: root.accent
                onHovered: function(isHovered) { if (isHovered) root.setCursor("listen") }
                onToggled: root.toggleListening()
                Accessible.role: Accessible.CheckBox
                Accessible.name: strings.t("listen.label")
                Accessible.checked: checked
                Accessible.onToggleAction: root.toggleListening()

                CursorRing { shown: listenSwitch.hasCursor }

                PanelToolTip {
                  visible: listenSwitch.containsMouse
                  text: root.listeningOn ? strings.t("listen.pause") : strings.t("listen.resume")
                  fontFamily: root.fontFamily
                }
              }
              }
            }
          }

          // ---- The steps of a request, and what needs saying -------------------
          Column {
            width: parent.width
            spacing: Style.space(8)

            StepTrack {
              visible: root.running && Model.stepIndex(root.shownState) >= 0
              width: parent.width
              lit: Model.stepIndex(root.shownState)
              live: root.face.tone === "active"
            }

            Txt {
              readonly property string said: root.explanation()
              visible: said !== ""
              x: root.rowInset
              width: parent.width - root.rowInset * 2
              wrapMode: Text.WordWrap
              elide: Text.ElideNone
              text: said
              color: root.dim
              font.pixelSize: Style.font.bodySmall
            }
          }

          // ---- Not running: one way forward -------------------------------------
          PanelButton {
            id: startButton
            visible: root.showsStart
            x: root.rowInset
            width: parent.width - root.rowInset * 2
            iconText: root.starting ? Model.GLYPH.loading : Model.GLYPH.play
            iconSpinning: root.starting
            text: root.starting ? strings.t("service.starting") : strings.t("service.start")
            enabled: !root.starting && !root.busy
            selected: true
            bordered: true
            hasCursor: root.showCursor && root.cursorRow === "start"
            foreground: root.foreground
            background: root.background
            accent: root.accent
            fontFamily: root.fontFamily
            onClicked: root.start()
            onHovered: function(isHovered) { if (isHovered) root.setCursor("start") }

            CursorRing { shown: startButton.hasCursor }
          }

          // ---- Quick actions -----------------------------------------------------
          ButtonRow {
            rowKey: "actions"
            items: [
              { glyph: Model.GLYPH.chat, label: strings.t("action.chat"), hint: strings.t("action.chatHint") },
              { glyph: Model.GLYPH.log, label: strings.t("action.log"), hint: strings.t("action.logHint") },
              {
                glyph: Model.GLYPH.hush, label: root.hushed ? strings.t("action.hushed") : strings.t("action.hush"),
                hint: root.canHush ? strings.t("action.hushHint") : strings.t("action.hushIdle"),
                enabled: root.canHush || root.hushed, primary: root.canHush && !root.hushed
              }
            ]
            onPicked: function(index) { root.pickAction(index) }
          }

          // ---- What Jarvis said on its own -------------------------------------
          Column {
            visible: root.laidOut
            opacity: root.running ? 1 : 0.5
            width: parent.width
            spacing: Style.space(6)

            PanelSeparator { foreground: root.foreground }
            SectionTitle { text: strings.t("section.recent") }

            Txt {
              visible: root.announcements.length === 0
              x: root.rowInset
              width: parent.width - root.rowInset * 2
              wrapMode: Text.WordWrap
              elide: Text.ElideNone
              text: strings.t("recent.empty")
              color: root.dim
              font.pixelSize: Style.font.bodySmall
            }

            Repeater {
              model: root.shownAnnouncements
              delegate: Item {
                id: said
                required property var modelData
                required property int index
                // A cursor stop, so the keyboard reaches a long one's whole text too.
                readonly property bool hasCursor: root.showCursor && root.cursorRow === "said" + index
                onHasCursorChanged: if (hasCursor) root.ensureCursorVisible(said)
                Accessible.role: Accessible.StaticText
                Accessible.name: modelData.text
                x: root.rowInset
                width: column.width - root.rowInset * 2
                implicitHeight: Math.max(kindGlyph.implicitHeight, saidText.implicitHeight)

                Txt {
                  id: kindGlyph
                  anchors.left: parent.left
                  anchors.top: parent.top
                  width: Style.space(20)
                  text: root.kindGlyph(said.modelData.kind)
                  color: root.dim
                }

                Txt {
                  id: saidText
                  anchors.left: kindGlyph.right
                  anchors.right: saidAgo.left
                  anchors.rightMargin: Style.space(8)
                  anchors.top: parent.top
                  wrapMode: Text.WordWrap
                  maximumLineCount: 2
                  text: said.modelData.text

                  HoverHandler { id: saidHover }
                  PanelToolTip {
                    visible: saidText.truncated && (saidHover.hovered || said.hasCursor)
                    text: said.modelData.text
                    fontFamily: root.fontFamily
                  }
                }

                Txt {
                  id: saidAgo
                  anchors.right: parent.right
                  anchors.top: parent.top
                  anchors.topMargin: Math.round((saidText.font.pixelSize - font.pixelSize) / 2)
                  text: root.agoText(said.modelData.at)
                  color: root.dim
                  font.pixelSize: Style.font.caption
                  font.features: { "tnum": 1 }
                }

                CursorRing { shown: said.hasCursor }
              }
            }
          }

          // ---- Services: Jarvis's units, the microphone, and doctor's checks ------
          Column {
            width: parent.width
            spacing: Style.space(2)

            PanelSeparator { foreground: root.foreground }
            SectionTitle { text: strings.t("section.services") }

            Repeater {
              id: serviceList
              readonly property var rows: Model.serviceRows(root.units, root.running ? root.status : null)
              model: rows.length
              delegate: Item {
                id: unitRow
                required property int index
                Accessible.role: Accessible.StaticText
                Accessible.name: strings.t("access.service").arg(strings.t(modelData.key)).arg(strings.t(modelData.word))
                readonly property var modelData: serviceList.rows[index] || ({ health: "off", key: "", word: "" })
                x: root.rowInset
                width: column.width - root.rowInset * 2
                implicitHeight: Style.space(26)

                Rectangle {
                  id: healthDot
                  anchors.left: parent.left
                  anchors.verticalCenter: parent.verticalCenter
                  width: Style.space(8)
                  height: width
                  radius: width / 2
                  color: unitRow.modelData.health === "off" ? "transparent" : root.healthColor(unitRow.modelData.health)
                  border.width: Math.max(1, Style.space(2))
                  border.color: root.healthColor(unitRow.modelData.health)
                }

                Txt {
                  anchors.left: healthDot.right
                  anchors.leftMargin: Style.space(10)
                  anchors.right: unitWord.left
                  anchors.rightMargin: Style.space(8)
                  anchors.verticalCenter: parent.verticalCenter
                  text: strings.t(unitRow.modelData.key)
                }

                Txt {
                  id: unitWord
                  anchors.right: parent.right
                  anchors.verticalCenter: parent.verticalCenter
                  text: strings.t(unitRow.modelData.word)
                  color: unitRow.modelData.health === "failed" ? root.urgent : root.dim
                }
              }
            }

            // What the last `jarvis doctor` found.
            Item {
              x: root.rowInset
              width: column.width - root.rowInset * 2
              implicitHeight: Style.space(26)

              Rectangle {
                id: checksDot
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(8)
                height: width
                radius: width / 2
                readonly property string health: root.checking ? "busy"
                  : root.doctor === null ? "off"
                  : root.doctor.failed > 0 ? "failed" : "ok"
                color: health === "off" ? "transparent" : root.healthColor(health)
                border.width: Math.max(1, Style.space(2))
                border.color: root.healthColor(health)
              }

              Txt {
                anchors.left: checksDot.right
                anchors.leftMargin: Style.space(10)
                anchors.right: checksWord.left
                anchors.rightMargin: Style.space(8)
                anchors.verticalCenter: parent.verticalCenter
                text: strings.t("checks.label")
              }

              Txt {
                id: checksWord
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, parent.width * 0.65)
                horizontalAlignment: Text.AlignRight
                text: root.checksText()
                color: root.doctor !== null && root.doctor.failed > 0 && !root.checking ? root.urgent : root.dim
              }
            }

            Repeater {
              model: root.doctor !== null && !root.checking ? root.doctor.problems : []
              delegate: Column {
                id: problem
                required property var modelData
                x: LayoutMirroring.enabled ? root.rowInset : root.rowInset + Style.space(18)
                width: column.width - root.rowInset * 2 - Style.space(18)
                bottomPadding: Style.space(4)

                Txt {
                  width: parent.width
                  wrapMode: Text.WordWrap
                  elide: Text.ElideNone
                  text: problem.modelData.what
                  font.pixelSize: Style.font.bodySmall
                }

                Txt {
                  visible: problem.modelData.fix !== ""
                  width: parent.width
                  wrapMode: Text.WordWrap
                  elide: Text.ElideNone
                  text: problem.modelData.fix
                  color: root.dim
                  font.pixelSize: Style.font.caption
                }
              }
            }

            Item { width: 1; height: Style.space(4) }

            ButtonRow {
              rowKey: "service"
              readonly property var checkItem: ({
                glyph: Model.GLYPH.check, busy: root.checking,
                label: root.checking ? strings.t("checks.runningShort") : strings.t("checks.run"),
                hint: strings.t("checks.hint"), enabled: !root.checking
              })
              items: root.laidOut
                ? [
                    checkItem,
                    {
                      glyph: Model.GLYPH.restart, busy: root.pending === "restart", primary: root.needsRestart,
                      label: root.pending === "restart" ? strings.t("service.restarting") : strings.t("service.restart"),
                      hint: strings.t("service.restartHint"), enabled: !root.busy
                    },
                    {
                      glyph: Model.GLYPH.stop, busy: root.pending === "stop", danger: root.stopArmed,
                      label: root.pending === "stop" ? strings.t("service.stopping")
                        : root.stopArmed ? strings.t("service.stopConfirm") : strings.t("service.stop"),
                      hint: root.stopArmed ? strings.t("service.stopConfirmHint") : strings.t("service.stopHint"),
                      enabled: !root.busy
                    }
                  ]
                : [checkItem]
              onPicked: function(index) { root.pickService(index) }
            }

            // What the last command that failed says, until the next one or for 12 s.
            Txt {
              visible: root.failure !== ""
              x: root.rowInset
              width: column.width - root.rowInset * 2
              topPadding: Style.space(4)
              wrapMode: Text.WordWrap
              elide: Text.ElideNone
              text: root.failure !== "" ? strings.t(root.failure) : ""
              color: root.urgent
              font.pixelSize: Style.font.bodySmall
            }
          }

          PanelSeparator { foreground: root.foreground }

          // ---- Mode, voice and what Jarvis hears -----------------------------------
          Column {
            width: parent.width
            spacing: Style.space(2)

            SectionTitle { text: strings.t("section.setup") }

            Txt {
              x: root.rowInset
              width: parent.width - root.rowInset * 2
              bottomPadding: Style.space(4)
              wrapMode: Text.WordWrap
              elide: Text.ElideNone
              text: root.restarting ? strings.t("setup.restarting") : strings.t("setup.note")
              color: root.restarting ? root.accent : root.dim
              font.pixelSize: Style.font.caption
            }

            SettingRow {
              visible: root.laidOut
              opacity: root.running ? 1 : 0.5
              rowKey: "mode"
              label: strings.t("mode.label")
              hint: strings.t("mode.hint")

              Row {
                id: modeChips
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.spacing.sm
                readonly property int chipWidth: Math.floor((width - spacing) / 2)

                Repeater {
                  model: [
                    { value: "normal", label: strings.t("mode.normal") },
                    { value: "coding", label: strings.t("mode.coding") }
                  ]
                  delegate: PanelButton {
                    id: modeChip
                    required property var modelData
                    required property int index
                    width: index === 1 ? modeChips.width - modeChips.chipWidth - modeChips.spacing : modeChips.chipWidth
                    height: Style.space(26) // the same with and without its check
                    readonly property bool going: root.pendingMode === modelData.value
                    text: modelData.label
                    // The mode in force carries a check: hovered, the other chip looks much the same.
                    iconText: going ? Model.GLYPH.loading : selected ? Model.GLYPH.selected : ""
                    iconSpinning: going
                    enabled: root.running && !root.busy
                    opacity: enabled || going || selected ? 1 : 0.4
                    selected: root.pendingMode !== "" ? going : (root.running && root.status.mode === modelData.value)
                    hasCursor: root.showCursor && root.cursorRow === "mode" && selected
                    bordered: true
                    horizontalPadding: Style.spacing.sm
                    verticalPadding: Style.space(4)
                    foreground: root.foreground
                    background: root.background
                    accent: root.accent
                    fontFamily: root.fontFamily
                    fontSize: Style.font.bodySmall
                    onClicked: root.setMode(modelData.value)
                    onHovered: function(isHovered) { if (isHovered) root.setCursor("mode") }

                    CursorRing { shown: modeChip.hasCursor }
                  }
                }
              }
            }

            SettingRow {
              id: voiceRow
              rowKey: "voice"
              label: strings.t("voice.label")
              hint: voicePicker.popupOpen ? "" : strings.t("voice.hint")

              SearchableDropdown {
                id: voicePicker
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                showLabel: false
                enabled: root.voices.length > 0
                // The default voice is marked, so it is easy to go back to.
                options: root.voices.map(function(o) {
                  return o.isDefault ? Object.assign({}, o, { label: strings.t("voice.default").arg(o.label) }) : o
                })
                triggerLabel: root.voices.length > 0 ? "" : strings.t("voice.loading")
                rowHeight: Style.space(26)
                popupRowHeight: Style.space(26)
                foreground: root.foreground
                background: root.background
                accent: root.accent
                fontFamily: root.fontFamily
                hasCursor: voiceRow.hasCursor
                Accessible.role: Accessible.ComboBox
                Accessible.name: strings.t("voice.label")
                onHovered: function(h) { if (h) root.setCursor("voice") }
                onChanged: function(v) { root.setVoice(v) }
                onPopupOpenChanged: {
                  if (!popupOpen && root.opened && panel.loadedContent) panel.loadedContent.forceActiveFocus()
                }

                Binding {
                  target: voicePicker
                  property: "value"
                  value: root.voice
                }
              }
            }

            SettingRow {
              id: speedRow
              rowKey: "speed"
              label: strings.t("speed.label")
              hint: root.speedDefault !== null
                ? strings.t("speed.hintDefault").arg(Commons.I18n.formatNumber(root.speedDefault, 2))
                : strings.t("speed.hint")

              // A mark on the track where the default speed is.
              Rectangle {
                visible: root.speedDefault !== null
                x: speedSlider.x + speedSlider.trackX((root.speedDefault - speedSlider.minimum) / (speedSlider.maximum - speedSlider.minimum)) - width / 2
                anchors.verticalCenter: speedSlider.verticalCenter
                width: Math.max(2, Style.space(2))
                height: Style.space(14)
                radius: width / 2
                color: root.dim
              }

              PanelSlider {
                id: speedSlider
                bar: root.bar
                anchors.left: parent.left
                anchors.right: speedValue.left
                anchors.rightMargin: Style.space(6)
                anchors.verticalCenter: parent.verticalCenter
                minimum: 0.5
                maximum: 3.0
                step: 0.05
                value: root.pendingSpeed >= 0 ? root.pendingSpeed : (root.speed !== null ? root.speed : 1.0)
                enabled: root.speed !== null
                onReleased: function(v) { root.setSpeed(v) }
                Accessible.role: Accessible.Slider
                Accessible.name: strings.t("speed.label")
                onRightClicked: if (root.speedDefault !== null) root.setSpeed(root.speedDefault)
              }

              // Back to the default speed, shown only when the speed is another.
              PanelActionButton {
                id: speedReset
                visible: root.speedDefault !== null && root.speed !== null
                  && Model.speedArgument(root.speed) !== Model.speedArgument(root.speedDefault)
                width: visible ? implicitWidth : 0
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                iconText: Model.GLYPH.restart
                tooltipText: strings.t("speed.reset").arg(Commons.I18n.formatNumber(root.speedDefault || 1, 2))
                foreground: root.dim
                fontFamily: root.fontFamily
                onClicked: root.setSpeed(root.speedDefault)
              }

              Txt {
                id: speedValue
                anchors.right: speedReset.left
                anchors.rightMargin: speedReset.visible ? Style.space(4) : 0
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(40)
                horizontalAlignment: Text.AlignRight
                text: root.speed === null && root.pendingSpeed < 0 ? "–"
                  : strings.t("speed.value").arg(Commons.I18n.formatNumber(speedSlider.liveValue, 2))
                color: root.dim
                font.pixelSize: Style.font.caption
                font.bold: true
                font.features: { "tnum": 1 }
              }
            }

            // The owner's mutes: what Jarvis hears, each input on its own.
            Repeater {
              model: [
                { input: "mic", label: strings.t("mute.mic"), on: "mute.micOn", off: "mute.micOff" },
                { input: "pc", label: strings.t("mute.pc"), on: "mute.pcOn", off: "mute.pcOff" }
              ]
              delegate: SettingRow {
                id: muteRow
                required property var modelData
                readonly property bool heard: modelData.input === "mic" ? root.micHeard : root.pcHeard
                readonly property bool neverHeard: modelData.input === "pc" && root.laidOut && !root.status.hearsPc
                visible: root.laidOut
                opacity: root.running ? 1 : 0.5
                rowKey: modelData.input
                label: modelData.label
                hint: strings.t(neverHeard ? "mute.pcNever" : heard ? modelData.on : modelData.off)
                pressable: root.canPress(modelData.input)
                onPressed: root.toggleMute(modelData.input)

                Txt {
                  visible: muteRow.neverHeard
                  anchors.right: muteSwitch.left
                  anchors.rightMargin: Style.space(8)
                  anchors.verticalCenter: parent.verticalCenter
                  text: strings.t("mute.pcRestarts")
                  color: root.dim
                  font.pixelSize: Style.font.caption
                }

                ToggleSwitch {
                  id: muteSwitch
                  rounded: true
                  anchors.right: parent.right
                  anchors.verticalCenter: parent.verticalCenter
                  checked: muteRow.heard
                  interactive: false // the row takes the press and draws the cursor
                  foreground: root.foreground
                  accent: root.accent
                  Accessible.role: Accessible.CheckBox
                  Accessible.name: muteRow.label
                  Accessible.description: muteRow.neverHeard
                    ? muteRow.hint + ". " + strings.t("mute.pcRestarts") : muteRow.hint
                  Accessible.checked: checked
                  Accessible.onToggleAction: root.toggleMute(muteRow.modelData.input)
                }
              }
            }
          }

        }
      }
    }
  }
}

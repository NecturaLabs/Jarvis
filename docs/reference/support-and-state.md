# Support, threads and state

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Support

### `paths.py`

**Owns.** XDG config, state and data folders, and the fixed file names inside them. The profile in use (`live` or `sandbox`, [ADR 0043](../adr/0043-sandbox-environment.md)) is chosen once per process by `select_profile`; `config_dir()` and `state_dir()` then name that profile's folders, so every store, the memory database included, opens only files there. `live_config_dir()` and `live_state_dir()` always name live's, which hold the sandbox's folders (`sandbox/`) inside them and the one-word `profile` file that keeps the choice.

**Must not.** Change profile in a process that has opened a store.

### `profiles.py`

**Owns.** The choice (`chosen`, `switch`, default `live`), `start_process` (each command runs in the profile chosen as it starts), `provision` (the sandbox's folders, 0700, and the model server's key copied into its state folder by a process that runs in live), `stale` (this process runs in another profile than the one chosen), and the status keys `profile` and `switching_to`. A switch audits `profile_switched` in both profiles' logs. `refuse_links` and `linked` (a switch into the sandbox, and a process that starts in it, refuse a symbolic link in its folders: `SandboxLinkError`; `start_process` then returns the reason and chooses live), and `own_files_refused` (what `read_jarvis_file` refuses; in the sandbox it reads only the sandbox's own config folder, on the resolved path).

**Must not.** Read anything of live's from the sandbox but the `profile` file; touch a store.

### `profileops.py`

**Owns.** `switch_profile`: serious in both directions, so the gate refuses PC audio (granted or not), a scheduled job and a request made over PC audio; the tool itself refuses a request that read outside text. It writes the choice and the restart note.

**Must not.** Switch for anyone but the owner's own request.

### `files.py`

**Owns.** `write_atomic`: write through a temp file and a rename.

### `pictures.py`

**Owns.** `Picture` and `prepare`: Pillow's PNG, JPEG, WebP, GIF and BMP decoders only, the pixel count checked before decoding (40 million at most), the first frame turned upright and shrunk to 1,568 pixels on its longest side, then encoded again as PNG (JPEG for a large photo); `read_file` (a regular file of at most 20 MB), `pasted_path` (a dropped file's path or `file://` address) and `newest` (the latest screenshot); `PictureCache`, the pictures the chat shows, 0600 in `chat-pictures` under the state folder, named by their content, the newest 50 kept.

### `redact.py`

**Owns.** `redact` and `redact_value`: mask what looks like a secret in what Jarvis keeps and shows, each as `[redacted]`: private-key blocks, GitHub, `sk-`, Slack and AWS keys, bearer tokens, JWTs, a URL's login, what follows `password=` and the like, and a field with such a name. No part of a key stays: the audit log tells which one it was by the tool that ran and what it read. The patterns are in `contracts/masks.json`; `cli-rs/secrets` holds the same rule for the Rust programs, and `contracts/cases/masks.json` holds both to the same answers. The audit log is shared the same way: `audit.py` and `cli-rs/local/src/auditlog.rs`, by `contracts/audit.json` and its cases.

**Must not.** Mask what the model reads.

### `secretfile.py`

**Owns.** `write_private` and `read_private`: mode 0600 files in 0700 folders (every folder it makes, not only the last), symlinks and foreign owners refused, a file that is not UTF-8 text an `OSError`; `private_folder` (made 0700 or narrowed to it) and `ensure_private_file` (made empty 0600, or narrowed, never through a link) for the config folder and the model log; the Strata API key reader.

### `statefile.py`

**Owns.** `StateFile`: every private JSON state file read and written one way: `read_private` checks, a size cap, a `version` (missing is the first; older ones brought up by the caller's steps), a damaged or newer file set aside as `<name>.bad-<UTC time>` (the newest three kept) and the caller left with its default; written atomically, 0600, with the version; a file that cannot be read is set aside before a write or `remove` takes its name, which fails when it cannot be moved. The move is one rename, so processes at it together lose nothing; `look` moves nothing, for a reader without the file's lock; a change starts with `begin`, under the lock, which sets an unusable file aside at once, so that nothing it did not see is written over; `locked` holds that lock (`<name>.lock`, `flock`), which the Rust programs take too; `set_aside_copies` finds a file's copies, an earlier release's names too. Must not hold what a file means.

### `privacy.py`

**Owns.** What Jarvis keeps about the owner: `open_to_others` and `narrow` find and narrow the config folder, its files, the state folder and the model log when group or others can use them (the voice service narrows at start), and `doctor_check` is the doctor's line for them: read-only, with the `chmod` fix. `expire_kept` applies `privacy.keep_days` to the audit log, the session transcripts and their pictures, the chat archive, T3 Code's sessions, the two conversation files with their set-aside copies, the typed history, the shown pictures, the output recordings and the wake clips, the sandbox's transcripts too when run in live (called by `build`, so by the voice service, the chat, `jarvisctl -p` and `jarvisctl acp`; never the voice library), `forget_voice_library` deletes the voice library for the chat's `/forget all`, and `kept`, `present` and `forget_everything` are `jarvisctl forget --everything`: the list of what Jarvis keeps about the owner, each file with its set-aside copies, with a link removed and never followed, refused while Jarvis, a chat window, a request or the model server runs.

### `logline.py`

**Owns.** What a log line may hold ([ADR 0074](../adr/0074-one-log-format-for-every-program.md)), read from `contracts/logs.json`: `event` logs a named event with a constant message and fields that are numbers, booleans or codes; `kind` and `trace` tell of an exception without its message, unless its class says `wordless = True`; of a library's record only the constant message is kept. **Must not** let in a value with a space.

### `logfiles.py`

**Owns.** The diagnostic log files (#126): `LogFiles`, a `logging.Handler` that writes each record where it is logged, as one JSON line (masked by `redact.py`), to `<state>/logs/<local date>/<HH-MM-SS>-<process>.jsonl`, folders 0700, files 0600, created with `O_EXCL` (a second file begun in the same second is `<HH-MM-SS>.001-...`). A file rolls over at `logging.max_file_mb` and when the local date changes. When a process starts writing and at each rollover, `prune` deletes the date folders `logging.keep_days` or more days before today, and `shrink` the oldest files past `logging.max_total_mb` (never today's, never a link or a folder that is not a date). The requests of one account may fill `1/SHARE` of that limit a day in one process, and as much again with warnings and errors. `request_labels` and `label` hold a request's ID, account, channel (`voice`, `chat`, `web`, `acp`, `ask`), source (`mic`, `pc`, `typed`, `job`, `http`) and session in a context variable; one inside another keeps the ID, and `carrying` takes them to another thread. `logsetup.setup_logging(process)` installs it for `run`, `web`, `speech`, `chat`, `acp` and `ask`; `privacy.forget_logs` deletes the folder and lets go of the open file. **Must not** start a thread, a timer or a queue (nothing may run while idle), raise from a failed write (it says so once on standard error), or keep the audit log's job: the audit log stays the security record. `host-rs/logs` writes the same files from Rust; the numbers and sentences of both are in `contracts/`.

### `logread.py`

**Owns.** Reading them for `jarvisctl logs`: `read` takes a `LogQuery` (time range, least level, the start of a request ID, account, program and result limit), `follow` goes on with new records, and `render` makes a record safe and readable on a terminal.

### `steplog.py`

**Owns.** What a request does, as events: `noted`, which `AuditLog.record` calls, logs a step's names and numbers, and `ModelCall` one line for each model call with its time to the first piece and its tokens.

### `jsonutil.py`

**Owns.** `obj` and `objs`: typed access to JSON from outside.

### `wording.py`

**Owns.** The one shape of a tool result that did not do what was asked: the prefixes `Refused`, `Failed`, `Not run`, `Uncertain` and `Stopped`, `line` (prefix, reason, one next step), the next steps, and `owner_only` for what only the owner's own request can do. An operation raises the reason and step; the agent adds the prefix.

## Threads and processes

Threads in the `jarvisctl speech` process: the main one accepts connections, `jarvis-speech-conn` serves one each, and
`jarvis-speech-beat` says every 5 s that a request is still worked on. All sleep while nobody asks. Its users run
`jarvis-speech-keep`, which holds a connection open and has the voices loaded again after a restart.

Threads in the `jarvisctl run` process:

| Thread | Does |
|---|---|
| Main | `VoiceLoop.run`: mic frames, wake, capture, transcribe, agent, speech. One request at a time. |
| `jarvis-capture-read` | `Microphone._read`: moves `pw-record` output into a bounded queue. The microphone and each PC-audio capture have their own. |
| `jarvis-pc-audio-mix` | Reads one app stream's recorder for `AppAudio`, which mixes them; one per recorder. |
| `jarvis-pw-graph` | `GraphWatch`: follows `pw-dump --monitor`. |
| `jarvis-voxtype-status` | `VoxtypeWatch`: follows `voxtype status`. |
| `jarvis-pc-listen` | `VoiceLoop._watch_pc` captures requests into a first-in, first-out queue for the main thread when `audio.listen_to_pc` is on. Named app streams can submit requests while the loop is busy. The all-output monitor captures when idle to avoid Jarvis's own voice. Frames also go to `PcHearing` for an active listen or recall. |
| `jarvis-speech` | `Speaker._work`: synthesizes queued sentences in order and hands them to one `pw-play` while they keep coming. |
| `jarvis-barge-in` | `VoiceLoop._watch_speech`: reads the mic for the wake word while Jarvis works or speaks, with `audio.barge_in` on. |
| `jarvis-azure-wake` | `AzureWake._read`: reads the Azure helper's `ready` and `wake` lines. Only with `audio.wake_engine = "azure"`. `jarvis-azure-wake-err` drains its error output. |
| `jarvis-stopper` | Waits for SIGTERM or SIGINT, then stops the speaker, mic and PC capture. |
| `jarvis-control` | `ControlServer`: accepts on the control socket; each connection runs on a `jarvis-control-conn`. |
| `jarvis-restart-pending` | Restarts the service, once idle, for settings the chat changed. |
| `jarvis-mode-idle` | Starts the model warm-up, returns an idle coding mode to normal and starts a local model server that stopped by itself. Only with a model switcher. |
| `jarvis-screen-watch` | One round of due `pc_watch` checks, started while the loop is idle. |
| `jarvis-control-work` | `Controls`' slow work, off the request path: the model load at start and on resume (then one read of the prompt, `Agent.prime`), the unload after a pause, the check after a suspend. |
| `jarvis-lookup-N` | The read-only look-ups of one model message, side by side (`ThreadPoolExecutor`, at most `MAX_SIDE_BY_SIDE`); they end with the request's step. |
| `jarvis-speech-warm` | `FileWarmer`: reads the speech model's file into the file cache at start and at each wake word, never within 5 minutes of a whole read; ends once read. Never with `audio.speech_server` set. |
| `jarvis-speech-server-wake` | `SpeechServer.wake`: with `audio.speech_server` set, a moment of silence sent to it at start and at each wake word; ends with the answer, or when none comes. |
| `jarvis-speech-server-ask` | One request to the speech server, so a stopped run need not wait for it: ends with the answer or at its time limit. |
| `jarvis-stt-early` | `EarlyTranscript`: transcribes a request at its pause while the end of speech is waited for (`audio.transcribe_early`); at most one at a time, ends with its transcript, or at once when its speech goes on (its Voxtype run is stopped). |
| `jarvis-speech-pin` | `PinOnThread`: maps and locks the speech model's file in memory once, with `audio.transcribe_pin`; ends once locked. |
| `jarvis-spotify-refresh` | Keeps the Spotify login and library fresh. |
| `jarvis-voice-library` | `VoiceLibrary`'s writer (`ThreadPoolExecutor`, one thread), made at the first request kept with `audio.keep_request_audio`; it writes each recording 2 s after its request and waits for the next one, using nothing while idle. Joined by `close` when the service stops. |
| `jarvis-working-line` | `VoiceLoop._working_timer`: one thread for the length of a request, only while it runs; it says what Jarvis is doing if `audio.working_line_s` pass with nothing said, up to three lines, and plays the quiet thinking sound while the request is quiet if `audio.thinking_sound` is on (it then runs even with `working_line_s` at 0), and says the line for a request taken with spoken acknowledgements (`TAKEN_LINE_S` in, then it runs even with both off); it is ended by an event and joined when the request ends. |
| `jarvis-model-call`, `jarvis-model-stream` | A request to the model server and the reading of its streamed reply, so the caller's deadline and stop hold. |
| `jarvis-dns` | One name lookup of the web tools, given up on after its timeout. |
| `jarvis-shell-output` | Drains the output of a `pc_shell` or `run_command` program. |
| `jarvis-proxy`, `jarvis-preview` | Serve the browser's egress proxy and a project preview on loopback; `jarvis-browser-idle` is the timer that closes an unused browser. |
| Short-lived | A model prewarm on each wake (`jarvis-prewarm`; it also has a loaded model read the prompt again when anything a request starts with changed, `Agent.prime_if_changed`: instructions, style, notes, the date, the mode's tools or the thinking effort; at the microphone's wake word it then has the model read the conversation ahead, `Agent.prime_conversation`), the chime or a spoken acknowledgement (`jarvis-chime`), the spoken acknowledgements made at start and after a voice or name change (`jarvis-acknowledge`, one at a time), the "waking up" lines (`jarvis-waking` and the `jarvis-still-waiting` timer). |

Every thread and timer Jarvis starts with `threading` has a name and is a daemon thread, so
Python ends the process without waiting for any. That is deliberate (#32): Python's docs warn that a
daemon thread may stop in the middle of its work. Most state files are replaced whole through
`files.write_atomic` (the private ones too), so a thread cut off mid-write leaves the old file. Two
files are not: `actions.json` (`ratelimit.py`) is written over in place and then cut to length, so a
cut-off write leaves the old count, or old bytes behind new ones, which the next reader takes as
damaged and starts again; and the audit log (`audit.py`) is appended to with one `os.write`, so a
cut-off append can leave one partial last line. `cmd_run`'s `finally` closes the control socket, the
Voxtype watcher and the Azure helper explicitly. No lost write has been seen; make a thread
non-daemon, stopped by an event, only if one is. `tests/test_guards.py` fails on a thread without a name,
and on one that is neither a daemon nor listed there (`JOINED_THREADS`) as always joined.

The look-up threads are not daemon threads either: the agent's thread waits for them within the step, each bounded by its own deadline, and Python joins any left at exit.

`jarvisctl spotify-login` in Python runs a loopback HTTP server on its
own thread (`jarvis-spotify-login`) until the callback arrives; in Rust it has no thread of its own. `jarvisctl acp` runs its prompts, requests,
announcements and pushes on `acp-*` threads. A command that shows the model loading draws on two
`jarvis-loadbar` threads and reads the journal on `jarvis-strata-lines`. The Azure helper reads its
audio on `azure-wake-input`.

The per-connection threads of the three loopback servers (`web/proxy.py`, `web/preview.py` and the
Spotify login's in `spotify/auth.py`) are started by `socketserver` as daemon threads, under Python's
own names.

Child processes Jarvis starts: `pw-record` (microphone and PC audio), `pw-dump` (find app streams: one long-lived `pw-dump --monitor` while PC audio is listened to),
`pw-play` (speech, songs and chime), `voxtype transcribe` (one per utterance), `audiocpp_cli` (one per
song when SoulX-Singer is installed), the RVC worker (one per active converted voice), `systemctl --user` and
`journalctl --user` (`cli/units.py` and `cli/lifecycle.py`), `xdg-open` (the login link, unless
`--no-browser`), `wl-paste` (the chat's Ctrl+V, `chat/clipboard.py`), `grim` and `wl-copy` (`pc_screenshot`, `pc/screenshot.py`; `grim` also for `pc_watch`) and, only when `[shell]` is on,
`systemd-run --user --scope` and `systemctl --user stop` for `pc_shell` (`pc/shell.py`; with `[tools] commands = "rust"` `jarvis-tools` starts them). A program the owner asks
to open (`open_app`, `pc/apps.py`) is started by Hyprland, not by Jarvis: Jarvis sends the command
through Hyprland's socket.

Strata is a different service, `jarvis-strata.service`. By default it listens on `127.0.0.1` with an API key
that Jarvis reads from the state folder, and it serves only Jarvis. In local mode `jarvis.service`
starts after it and loads the model. The remote client uses `GET /v1/models` for health and
capabilities and leaves model lifecycle control on the backend. Health checks never generate.
The service units and profile come from `services.py`.

### Locks

Every `threading.Lock`, `RLock` and `Condition` Jarvis makes, and what it guards. Those held while
another lock is taken are listed under [lock order](#lock-order). Locks between processes are file locks
(`flock`), not in this table.

| Lock | Guards |
|---|---|
| `Agent._answering` (`agent/`, re-entrant) | A request being answered; `prime_if_changed` and `prime_conversation` read ahead only when they get the lock without waiting. |
| `Agent._priming` (`agent/`) | A read-ahead of the conversation under way (`prime_conversation`), taken under `_answering` without waiting and held only over its model call; a request's model call waits for it (`_after_prime`), never holding it. |
| `Controls._applying` (`control.py`) | Reading a changed setting and putting it to work, one at a time. |
| `Controls._model_turn` | The model's load, warm-up and unload, so an unload and a load never overlap. |
| `Controls._commands` | `pause` and `resume` taken in turn, and the count of pauses. |
| `ControlServer._live_lock` | The count of connections being served. |
| `Feed._lock` | Nothing: it is made and never taken. |
| `VoiceLoop._watch_lock` (`voice/`) | The barge-in watcher thread: starting one, and ending and joining it. |
| `VoiceLoop._hearing` | Held while the watcher hears a request said over Jarvis; the agent's `cancelled` hook waits for it. |
| `VoiceLoop._pc_hearing` | Held while PC audio's watcher hears words said over a request PC audio began; the agent's `cancelled` hook waits for it too, after `_hearing`. |
| `VoiceLoop._holds_lock` | How many watchers hold the speech, so the last one lets it go (`_hold_speech`, `_release_speech`). |
| `VoiceLoop._steer_lock` | The words said over the request in flight, waiting for its agent (`_steers`), and whether it takes them. |
| `VoiceLoop._words_lock` | The working line: what was said or asked in the request, and the lines queued. |
| `EarlyTranscript._lock` | The early transcription: the last pause, the run and the capture its result is for. |
| `_Screens.lock` | The lines the screen checks found, waiting to be said. |
| `Speaker._lock` (`audio/speaker.py`, `Condition`) | The speech queue, what is playing or held, the failure to report, the player and the synthesizer; `wait` and the speech thread wait on it. |
| `GraphWatch._changed` (`Condition`) | PipeWire's objects and their version; `wait_changed` waits on it. |
| `PausableMic._lock` | Pause, resume, stop and reopen of the microphone. |
| `Microphone._stop_lock` | A capture's process, reader thread and end mark, changed together. |
| `AzureWake._lock` | The wake positions the helper's reader queued. |
| `VoxtypeWatch._lock` | The running `voxtype status` process. |
| `FileWarmer._reading` | One read of the speech model at a time: taken without waiting, released by the reading thread. |
| `OutputRecorder._lock` (`recording.py`) | The recording in progress and whether one is being saved. |
| `PushedStream._lock` (`azure_wake_helper.py`) | Writes to the SDK's stream and the positions of the silences written. |
| `RvcSpeech._lock` (`rvc.py`) | The RVC worker: starting, asking and ending it. |
| `SingOps._lock` (`sing/ops.py`) | The singer, made on first use and again when the voice changes. |
| `_hashed_lock` (`sing/soulx.py`) | The kept sha256 of each runner file. |
| `AuditLog._lock` (`audit.py`) | This process's writes to the log and the list of watchers; watchers are called after it is released. |
| `LogFiles.lock` (`logfiles.py`, the handler's own) | A record's write, a rollover and `reopen`; no thread waits on it beyond the logging call. |
| `Transcript._lock` (`transcript.py`) | Appending a record to the session's file, or to memory. |
| `TodoList._lock` (`todos.py`) | The items and the listeners, which are called outside it. |
| `ActionRate._lock` (`ratelimit.py`) | This process's count of recent actions and its turn at the shared file. |
| `Answering._own` (`modes.py`) | This process's mark that a request is being answered: its file, depth and whether it is held. |
| `_Loads._lock` (`model.py`) | The count of load requests waiting. |
| `_Probes._lock` | The last probe of a remote model server. |
| `LoadBar._lock` (`loadbar.py`) | The load step last read from the journal. |
| `_CodingFirst._lock` (`cli/frontends.py`) | `jarvisctl acp --coding`: one check and switch to the coding model at a time. |
| `_Notices._lock` | The voice service's own lines waiting to be said. |
| `Hub._lock` (`announce.py`) | The recent announcements, their numbers and the subscribers. |
| `Subscription._ready` (`Condition`) | One subscriber's queue, its dropped count and whether it closed. |
| `_Session.lock` (`acp.py`) | One ACP session: its request, waiting announcements, agents, model, effort and counts. |
| `AcpServer._write_lock` | Writing a message to standard output, and a session's closing against it. |
| `AcpServer._threads_lock` | The list of request threads `close` joins. |
| `AcpServer._push_ready` (`Condition`) | The queue of announcements to push and the push thread. |
| `AcpServer._feed_lock` | The announcement feed being read. |
| `TokenStore._lock` (`spotify/auth.py`) | This process's refresh and save of the Spotify login. Other processes, `jarvis-tools` too, are kept out by a lock on `<token file>.lock`. |
| `Found.lock` (`web/ops.py`) | What the look-ups remember: addresses, pages, posts and pictures. |
| `WebOps._finding_home` | Looking up the home place once. |
| `OpenMeteo._lock`, `Searxng._lock`, `PageReader._lock` (`web/`) | Making the one HTTP client. |
| `ArcticShift._lock` | The HTTP client and the time until which each address is busy. |
| `_IMPORTING` (`web/page.py`) | The first import of trafilatura. |
| `EngineProgram._lock`, `Line._writing` (`engineprogram.py`) | The running `jarvis-engine` and its crashes; what is written to it. |
| `ToolProgram._lock` (`toolprogram.py`, re-entrant) | The running `jarvis-tools`, its crashes, the calls it answers and what is written to it. |
| `Browser._lock` (`web/browser.py`, re-entrant) | The browser session: one command, expiry or close at a time. |
| `_IN_USE_LOCK` | The session folders in use in this process. |
| `FolderServer._lock` (`web/preview.py`) | The preview server and its folder's descriptor. |
| `EgressProxy._lock` (`web/proxy.py`) | The proxy's open sockets, refusals and whether it stopped. |
| `_Server._lock` | The proxy server's pending and checked connections. |
| `_Budget._lock` | The bytes a connection may still pass. |
| `ScreenWatch._lock` (`pc/watch.py`) | The watches, the next number and whether a check runs. |
| `PcHearing._changed` (`pc/hearing.py`, `Condition`) | The recalled frames, the listen in progress and whether hearing stopped. |
| `ProcessOps._lock` (`pc/processes.py`) | The processes listed for the request. |
| `WindowOps._lock` (`pc/windows.py`) | The windows listed for the request. |
| `CallerSpawns._lock` (`pc/spawned.py`) | What requests heard in PC audio opened. |
| `Ledger._lock` (`pc/workspace.py`) | Reading and writing the record of Jarvis's files. |

`espeak.clauses` also runs under Piper's own phonemizer lock (`espeak.lock()`), which Jarvis does not make.

#### Lock order

Where one lock is held while another is taken; take them in this order.

| Held first | Then taken | Where |
|---|---|---|
| `Agent._answering` | Every lock a request takes, `VoiceLoop._hearing` (the `cancelled` hook) and `Answering._own` among them | `Agent.handle`, `Agent.prime_if_changed` |
| `Controls._model_turn` | `_Loads._lock`, `Answering._own`, `Agent._answering` only without waiting, and `AuditLog._lock` (the `prompt_primed` record of `prime` and `prime_if_changed`) | `Controls.prewarm`, `_warm`, `_unload_when_idle` |
| `Controls._commands` | `PausableMic._lock` | `Controls._pause`, `_resume` |
| `PausableMic._lock` | `Microphone._stop_lock` | `PausableMic.pause`, `resume`, `stop`, `recover` |
| `VoiceLoop._watch_lock` | Whatever the watcher takes (`_hearing`, `Speaker._lock`, `EarlyTranscript._lock`, `AzureWake._lock`, `AuditLog._lock`), since the holder joins it; the watcher never takes `_watch_lock` | `VoiceLoop._end_speaking` |
| `VoiceLoop._hearing` | `Speaker._lock`, `EarlyTranscript._lock`, `AuditLog._lock`, `_holds_lock`, `_steer_lock` | `VoiceLoop._hold_for_request` |
| `VoiceLoop._pc_hearing` | `Speaker._lock`, `EarlyTranscript._lock`, `AuditLog._lock`, `_holds_lock`, `_steer_lock` | `VoiceSteer._held_for_pc` |
| `VoiceLoop._holds_lock` | `Speaker._lock` | `_hold_speech`, `_release_speech` |
| `VoiceLoop._words_lock` | `Speaker._lock` | `VoiceLoop._queue_working` |
| `PcHearing._changed` | `VoiceLoop._hearing`, through the request's `cancelled` check; `PcHearing._changed` is also taken again by its own holder | `PcHearing.listen`, `PcHearing.stop` |
| `RvcSpeech._lock` of a voice being switched to | `VoiceLoop._hearing`, through the request's `cancelled` check | `RvcSpeech.start`, from `_load_voice` (`cli/run.py`) |
| `Hub._lock` | `Subscription._ready` | `Hub.publish`, `subscribe` |
| `_Session.lock` | `AcpServer._write_lock`, `AcpServer._threads_lock`, `AuditLog._lock` | `AcpServer._cancel`, `_evict_idle`, `_prompt`, `_answered_here`, `_show`, `_clear` |
| `_CodingFirst._lock` | `AcpServer._write_lock` (the "waking up" line) and `AuditLog._lock` (the model switch's records, `modes.switch_model`) | `_CodingFirst.ready` |
| `Browser._lock` | `EgressProxy._lock`, `_IN_USE_LOCK` | The browser's commands, `Browser._shut` |
| `WebOps._finding_home` | `OpenMeteo._lock` | `WebOps._home_point` |

An audit watcher (`AuditLog.watching`) runs on the recording thread, under whatever locks that thread
holds; in `jarvisctl acp` it takes `AcpServer._write_lock`. `AuditLog`, `Transcript`, `ActionRate`,
`TokenStore` and `Answering` take a file lock while holding their own lock.

## Voice and chat as two channels

`jarvisctl run` (voice) and a written session (`jarvisctl acp`, Jarvis Web) are separate processes, each
with its own agent, memory, registry and limits (`[agent]` and `[chat]`, `[coding.voice]` and
`[coding.chat]`); the Spotify login, the boundaries
(`boundaries.classes`, the `max_actions` cap counted across processes), `[files]`, `[persona]`
and the model are shared on purpose. They never block each other unless the owner's words call for it.

- **A spoken request is the voice agent's own.** It is done directly and spoken. The voice service tags every
  audit event it writes with `via` `voice` (`activity.VOICE_VIA`).
- **No cutting.** The two share Strata's one slot: a request is never held for its whole run, only each model
  call occupies it, and the order Strata serves waiting calls in has not been measured. A restart of the voice
  service that the chat's `/config` asks for is made while no voice request can begin, or left as a note the voice
  service acts on once idle (`_apply_from_chat` in `cli/frontends.py`, `restart_when_pending` in `cli/run.py`); a
  pause unloads the model only while holding off new requests and once none is answering in any process
  (`Controls._unload_when_idle`). A mode switch that restarts Strata still waits for every request
  (`modes.Answering`).

## Where state lives

Config, state and model files are described in
[configuration.md](../configuration.md#where-things-live). In short: `config.toml` and the generated
Strata profile and Voxtype settings under the config folder; the Strata API key, Spotify tokens,
audit log and Strata log under the state folder (the first two mode 0600); model files in
`data_dir`. `paths.py` is the only module that knows the folder names. With `[channels] shared` on (the
default) the voice service and the chat keep one conversation, 0600, in `conversation.json` under the state
folder (ADR 0035); off, the voice keeps its own in memory only and drops it after `agent.memory_idle_s`, and the
chat saves its own in `chat-conversation.json`. Session transcripts are in `transcripts/` under the state folder
(0700, files 0600, ADR 0036). The model-file list is in
[models.md](../models.md).

Jarvis's own JSON state files go through `statefile.StateFile`: owner-only, never through a link, size-capped,
written atomically with mode 0600 and a `version`. A file without one is read as version 1; a damaged one, or
one a newer Jarvis wrote, is set aside as `<name>.bad-<UTC time>` (the newest three kept) and Jarvis starts
from the default, except where the table says otherwise. One that cannot be read (not private, a link,
not text) stays until Jarvis writes or removes it, and is set aside first; when it cannot be moved, the write
fails. `jarvisctl forget --everything` deletes a file's copies with it, and `/forget all` and `privacy.keep_days`
those of the conversations.

| File (state folder) | Module | Version | Newer or unreadable file |
|---|---|---|---|
| `conversation.json`, `chat-conversation.json`, `acp-sessions/*.memory.json` | `memory.py` | 1 | set aside |
| `chat-archive/*.json` (a conversation's name and times) | `chat/archive.py` | 2 (1 is moved up) | skipped, kept in place |
| `acp-sessions/<session>.json` (a kept session's model and effort) | `acp.py` | 1 | set aside |
| `schedule.json` | `schedule.py`, `host-rs/schedule/` | 1 | kept in place; no reminder can be changed. A damaged one is set aside and a reminder in the new one says so; one with a damaged entry is copied, and the entry left out |
| `notes.json` | `notes.py`, `host-rs/tools-memory/src/notes.rs` | 1 | set aside by the next change, under the lock |
| `persona.json` | `persona.py`, `host-rs/tools-memory/src/persona.rs` | 1 | set aside by the next change, under the lock |
| `mode.json` | `modes.py` | 1 | set aside |
| `model-digests.json` (the SHA-256 of each model file `jarvisctl doctor` read whole, with its size, times and inode; only on Btrfs, ext4, XFS and tmpfs, where a change always shows in the times) | `host-rs/ctl/src/doctor/digests.rs` | 1 | not used; the files are read again and it is written anew |
| `mutes.json` (the microphone and PC audio mutes) | `mutes.py` | 1 | set aside; nothing is muted |
| `pc-audio-authority.json` (the PC audio grant) | `pc/hearing.py` | 1 | the grant is off; kept in place until the next grant or revocation |
| `workspace-files.json` (the files Jarvis made) | `pc/workspace.py` | 1 | set aside |
| `strata-unproven.json` | `strataupdate.py` | 1 | set aside |
| `update-unfinished.json` | `unfinished.py`, `services/src/unfinished.rs` | 1 | brings all to the commit that is checked out |

Not through it: `config.toml` (`config_migrate.py`), the audit log and the chat history (JSON lines),
long-term memory (`memory.sqlite`, a SQLite file with its own `user_version`: `longterm/store.py` refuses one a
newer Jarvis wrote and leaves it in place), the
token and key files (`secretfile.py`), the files Strata writes or reads (`strata-ready.json`, the run
configs), and the plugins' `.seen.json` in the data folder, which reads anything but its exact shape as empty.
Nor two small lists that processes share by locking the file itself and rewriting it in place, which the atomic
replace `StateFile` writes with would break: `actions.json` (when the latest actions ran, `ratelimit.py`) and
`t3-pushed.json` (which announcements went to which T3 Code project folder, `t3push.py`). Neither holds words of
yours or a version. A damaged one counts as empty and is written again, not set aside; each process also keeps
its own action count, so the cap never lifts. `jarvisctl forget --everything` deletes both.

## Security-sensitive code

The code AGENTS.md ("Boundaries") calls security-sensitive:

- the policy engine: `policy.py`, `callgate.py`, `gatewire.py`, `besidegate.py`, `rustgate.py`, `host-rs/gate/`, `operations.py`, `shortcuts.py`, `ratelimit.py` and the call path
  in `agent/`;
- the refusals that stand in for asking (ADR 0041): the PC-audio grant and the serious check in
  `callgate.py`, `pc/serious.py` and each operation's `serious`;
- the audit log: `audit.py`, `redact.py` (secret masking) and the export `archivezip.py`;
- the Spotify OAuth flow and token files: `spotify/`, `secretfile.py`, `host-rs/tools-spotify/src/consent.rs` and
  `tokens.rs`, `host-rs/ctl/src/spotify.rs`;
- the units and the config that become systemd lines: `services.py`, `config.py`;
- the system prompt: `contracts/prompts/core.md`;
- the web tools: `web/`, above all `web/guard.py`, `web/page.py`, `web/proxy.py`, `web/browser.py` and
  `web/browserops.py`, and downloads, `media/`;
- the Rust program `jarvis-tools`, which can make the web tools' requests, run the Spotify operations, download and
  watch videos, read and write files, save artifacts, make and redact documents, run shell commands, list windows
  and programs, and keep reminders: `host-rs/tools-web/`, `host-rs/tools-spotify/`, `host-rs/tools-media/`,
  `host-rs/tools-pc/`, `host-rs/tools-artifacts/`, `cli-rs/documents/`, `host-rs/tools-desktop/`,
  `host-rs/schedule/`, `host-rs/system/` and `host-rs/tools/` with `toolprogram.py`; which build of it may run,
  `hostprogram.py` and `host-rs/program/`; and which download becomes one, `programbuilds.py`;
- the PC-operation tools: `pc/`, above all `pc/files.py`, `pc/processes.py` and `pc/shell.py`;
- pictures: `pictures.py` and `host-rs/pictures/`, decoding picture bytes anyone may have made;
- the remembered conversation and its provenance marks: `memory.py`;
- the owner's answers, never standing as permission: the notice path in `agent/` (`Hooks.notices`);
- the web chat's sign-in and testers' access: `webchat/auth.py`, `webchat/devices.py`,
  `webchat/device_api.py`, `webchat/gateway.py`, `webchat/usage.py` and `webchat/accounts.py`;
- each account's own workspace files and shared artifacts: `artifacts.py`, `rustartifacts.py`, `webchat/workspaces.py`, `webchat/workspace_api.py`, `webchat/gateway_workspace.py`, `webchat/gateway_reports.py`, `webchat/artifact_store.py`, `webchat/artifact_view.py`, `webchat/artifact_api.py`, `webchat/site_store.py` and `webchat/site_api.py`;
- the terminal client, with its credentials, folder trust and approvals: `cli-rs/`.

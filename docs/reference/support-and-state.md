# Support, threads and state

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Support

### `paths.py`

**Owns.** XDG config, state and data folders, and the fixed file names inside them.

### `files.py`

**Owns.** `write_atomic`: write through a temp file and a rename.

### `pictures.py`

**Owns.** `Picture` and `prepare`: Pillow's PNG, JPEG, WebP, GIF and BMP decoders only, the pixel count checked before decoding (40 million at most), the first frame turned upright and shrunk to 1,568 pixels on its longest side, then encoded again as PNG (JPEG for a large photo); `read_file` (a regular file of at most 20 MB), `pasted_path` (a dropped file's path or `file://` address) and `newest` (the latest screenshot); `PictureCache`, the pictures the chat shows, 0600 in `chat-pictures` under the state folder, named by their content, the newest 50 kept.

### `redact.py`

**Owns.** `redact` and `redact_value`: mask token-shaped secrets (private-key blocks, GitHub, `sk-`, Slack and AWS keys, bearer tokens, JWTs, a URL's password) in what the audit log keeps; a long token keeps its first 6 and last 4 characters, each mask says `[redacted]`.

**Must not.** Mask what the model reads.

### `secretfile.py`

**Owns.** `write_private` and `read_private`: mode 0600 files in 0700 folders (every folder it makes, not only the last), symlinks and foreign owners refused, a file that is not UTF-8 text an `OSError`; `private_folder` (made 0700 or narrowed to it) and `ensure_private_file` (made empty 0600, or narrowed, never through a link) for the config folder and the model log; the Strata API key reader.

### `statefile.py`

**Owns.** `StateFile`: every private JSON state file read and written one way: `read_private` checks, a size cap, a `version` (missing is the first; older ones brought up by the caller's steps), a damaged or newer file set aside as `<name>.bad-<UTC time>` (the newest three kept) and the caller left with its default; written atomically, 0600, with the version; a file that cannot be read is set aside before a write or `remove` takes its name, which fails when it cannot be moved. The move is one rename, so processes at it together lose nothing; `set_aside_copies` finds a file's copies, an earlier release's names too. Must not hold what a file means.

### `privacy.py`

**Owns.** What Jarvis keeps about the owner: `open_to_others` and `narrow` find and narrow the config folder, its files, the state folder and the model log when group or others can use them (the voice service narrows at start), and `doctor_check` is the doctor's line for them: read-only, with the `chmod` fix. `expire_kept` applies `privacy.keep_days` to the audit log, the session transcripts and their pictures, the chat archive, T3 Code's sessions, the two conversation files with their set-aside copies, the typed history, the shown pictures and the output recordings (called by `build`, so by the voice service, the chat, `jarvis ask` and `jarvis acp`), and `kept`, `present` and `forget_everything` are `jarvis forget --everything`: the list of what Jarvis keeps about the owner, each file with its set-aside copies, with a link removed and never followed, refused while Jarvis, a chat window, a request or the model server runs.

### `jsonutil.py`

**Owns.** `obj` and `objs`: typed access to JSON from outside.

### `wording.py`

**Owns.** The one shape of a tool result that did not do what was asked: the prefixes `Refused`, `Failed`, `Not run`, `Uncertain` and `Stopped`, `line` (prefix, reason, one next step), the next steps, and `owner_only` for what only the owner's own request can do. An operation raises the reason and step; the agent adds the prefix.

## Threads and processes

Threads in the `jarvis run` process:

| Thread | Does |
|---|---|
| Main | `VoiceLoop.run`: mic frames, wake, capture, transcribe, agent, speech, confirmation. One request at a time. |
| Microphone reader | `Microphone._read`: moves `pw-record` output into a bounded queue. Each PC-audio capture has its own. |
| PC watcher | `VoiceLoop._watch_pc` captures requests into a first-in, first-out queue for the main thread when `audio.listen_to_pc` is on. Named app streams can submit requests while the loop is busy. The all-output monitor captures when idle to avoid Jarvis's own voice. Frames also go to `PcHearing` for an active listen or recall. |
| `jarvis-speech` | `Speaker._work`: synthesizes queued sentences in order and hands them to one `pw-play` while they keep coming. |
| `jarvis-barge-in` | `VoiceLoop._watch_speech`: reads the mic for the wake word while Jarvis works or speaks, with `audio.barge_in` on. |
| `jarvis-azure-wake` | `AzureWake._read`: reads the Azure helper's `ready` and `wake` lines. Only with `audio.wake_engine = "azure"`. |
| `jarvis-stopper` | Waits for SIGTERM or SIGINT, then stops the speaker, mic and PC capture. |
| `jarvis-control-work` | `Controls`' slow work, off the request path: the model load at start and on resume (then one read of the prompt, `Agent.prime`), the unload after a pause, the check after a suspend. |
| `jarvis-lookup-N` | The read-only look-ups of one model message, side by side (`ThreadPoolExecutor`, at most `MAX_SIDE_BY_SIDE`); they end with the request's step. |
| `jarvis-speech-warm` | `FileWarmer`: reads the speech model's file into the file cache at start and at each wake word, never within 5 minutes of a whole read; ends once read. |
| `jarvis-stt-early` | `EarlyTranscript`: transcribes a request at its pause while the end of speech is waited for (`audio.transcribe_early`); at most one at a time, ends with its transcript. |
| `jarvis-speech-pin` | `PinOnThread`: maps and locks the speech model's file in memory once, with `audio.transcribe_pin`; ends once locked. |
| `jarvis-spotify-refresh` | Keeps the Spotify login and library fresh. |
| `jarvis-working-line` | `VoiceLoop._working_timer`: one thread for the length of a request, only while it runs; it says what Jarvis is doing if `audio.working_line_s` pass with nothing said, up to three lines, and is ended by an event and joined when the request ends. |
| Short-lived | A model prewarm on each wake (it also has a loaded model read the prompt again when anything a request starts with changed, `Agent.prime_if_changed`: instructions, style, notes, the date, the mode's tools or the thinking effort), the chime, the "waking up" lines (`jarvis-waking` and a timer). |

Every `threading.Thread` Jarvis starts itself, and the waiting-line timer, is a daemon thread, so
Python ends the process without waiting for any. That is deliberate (#32): Python's docs warn that a
daemon thread may stop in the middle of its work. Most state files are replaced whole through
`files.write_atomic` (the private ones too), so a thread cut off mid-write leaves the old file. Two
files are not: `actions.json` (`ratelimit.py`) is written over in place and then cut to length, so a
cut-off write leaves the old count, or old bytes behind new ones, which the next reader takes as
damaged and starts again; and the audit log (`audit.py`) is appended to with one `os.write`, so a
cut-off append can leave one partial last line. `cmd_run`'s `finally` closes the control socket, the
Voxtype watcher and the Azure helper explicitly. No lost write has been seen; make a thread
non-daemon, stopped by an event, only if one is.

The look-up threads are not daemon threads either: the agent's thread waits for them within the step, each bounded by its own deadline, and Python joins any left at exit.

The other exception is `jarvis chat`: Textual's `run_worker(..., thread=True)` workers (the agent request,
status and stats reads, picture and paste handling) are not daemon threads, so the process waits for
them when the window closes.

`jarvis chat` runs the agent on a Textual worker thread. `jarvis spotify-login` runs a loopback HTTP
server on its own thread until the callback arrives.

Child processes Jarvis starts: `pw-record` (microphone and PC audio), `pw-dump` (find app streams: one long-lived `pw-dump --monitor` while PC audio is listened to),
`pw-play` (speech, songs and chime), `voxtype transcribe` (one per utterance), `audiocpp_cli` (one per
song when SoulX-Singer is installed), the RVC worker (one per active converted voice), `systemctl --user` and
`journalctl --user` (the lifecycle commands in `cli.py`), `xdg-open` (the login link, unless
`--no-browser`), `wl-paste` (the chat's Ctrl+V, `chat/clipboard.py`), `grim` and `wl-copy` (`pc_screenshot`, `pc/screenshot.py`; `grim` also for `pc_watch`) and, only when `[shell]` is on,
`systemd-run --user --scope` and `systemctl --user stop` for `pc_shell` (`pc/shell.py`). A program the owner asks
to open (`open_app`, `pc/apps.py`) is started by Hyprland, not by Jarvis: Jarvis sends the command
through Hyprland's socket.

Strata is a different service, `jarvis-strata.service`. By default it listens on `127.0.0.1` with an API key
that Jarvis reads from the state folder, and it serves only Jarvis. In local mode `jarvis.service`
starts after it and loads the model. The remote client uses `GET /v1/models` for health and
capabilities and leaves model lifecycle control on the backend. Health checks never generate.
The service units and profile come from `services.py`.

## Voice and chat as two channels

`jarvis run` (voice) and `jarvis chat` are two processes, each with its own agent, memory, registry and
limits (`[agent]` and `[chat]`, `[coding.voice]` and `[coding.chat]`); the Spotify login, the boundaries
(`boundaries.classes`, `bypass_consent`, the `max_actions` cap counted across processes), `[files]`, `[persona]`
and the model are shared on purpose. They cooperate in three ways and never block each other unless the owner's words call for it.

- **A spoken request is the voice agent's own.** It is done directly and spoken. The voice service tags every
  audit event it writes with `via` `voice` (`activity.VOICE_VIA`); with `[channels] shared` off the window
  leaves those out, and on (the default, ADR 0030, ADR 0035) it shows them, except a request heard in PC audio. Typed requests, `jarvis ask` and the window's own work show as before.
- **`chat_hand_off`** ([ADR 0028](../adr/0028-voice-and-chat-as-two-channels.md)) is how a spoken instruction for the
  chat's own work gets there. The model decides from the tool's description when the owner means the chat; the
  code sends that request's own transcript, so the model cannot write the chat's input.
- **No cutting.** The two share Strata's one slot: a request is never held for its whole run, only each model
  call occupies it, and the order Strata serves waiting calls in has not been measured. A restart of the voice
  service that the chat's `/config` asks for is made while no voice request can begin, or left as a note the voice
  service acts on once idle (`cli._apply_from_chat`, `_restart_when_pending`); a pause unloads the model only
  while holding off new requests and once none is answering in any process (`Controls._unload_when_idle`). A mode
  switch that restarts Strata still waits for every request (`modes.Answering`).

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
from the default, except where the table says it is kept in place. One that cannot be read (not private, a link,
not text) stays until Jarvis writes or removes it, and is set aside first; when it cannot be moved, the write
fails. `jarvis forget --everything` deletes a file's copies with it, and `/forget all` and `privacy.keep_days`
those of the conversations.

| File (state folder) | Module | Version | Newer or unreadable file |
|---|---|---|---|
| `conversation.json`, `chat-conversation.json`, `acp-sessions/*.memory.json` | `memory.py` | 1 | set aside |
| `chat-archive/*.json` (a conversation's name and times) | `chat/archive.py` | 2 (1 is moved up) | skipped, kept in place |
| `acp-sessions/<session>.json` (a kept session's model and effort) | `acp.py` | 1 | set aside |
| `schedule.json` | `schedule.py` | 1 | kept in place; no reminder can be changed |
| `notes.json` | `notes.py` | 1 | set aside |
| `persona.json` | `persona.py` | 1 | set aside |
| `mode.json` | `modes.py` | 1 | set aside |
| `pc-audio-authority.json` (the PC audio grant) | `pc/hearing.py` | 1 | the grant is off; kept in place until the next grant or revocation |
| `workspace-files.json` (the files Jarvis made) | `pc/workspace.py` | 1 | set aside |
| `strata-unproven.json` | `strataupdate.py` | 1 | set aside |

Not through it: `config.toml` (`config_migrate.py`), the audit log and the chat history (JSON lines), the
token and key files (`secretfile.py`), the files Strata writes or reads (`strata-ready.json`, the run
configs), and the plugins' `.seen.json` in the data folder, which reads anything but its exact shape as empty.
Nor two small lists that processes share by locking the file itself and rewriting it in place, which the atomic
replace `StateFile` writes with would break: `actions.json` (when the latest actions ran, `ratelimit.py`) and
`t3-pushed.json` (which announcements went to which T3 Code project folder, `t3push.py`). Neither holds words of
yours or a version. A damaged one counts as empty and is written again, not set aside; each process also keeps
its own action count, so the cap never lifts. `jarvis forget --everything` deletes both.

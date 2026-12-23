# Services, CLI and front ends

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Services and CLI

### `toolswitch.py`

**Owns.** Each tool's setting for `jarvisctl tools` where `host-rs/ctl/src/tools.rs` leaves it to Python, and the chat's Tools list (the voice's, the chat's and the chat's in coding mode, so `run_command` is there too; `app.SOMETIMES` keeps its name valid in `boundaries.classes` without `bwrap`): its class now and as shipped, the classes it allows, and the config with one changed (its shipped class written as no entry).

**Must not.** Switch off how Jarvis answers (`no_action`, `think_harder`, `stay_quiet`, `use_tools`).

### `cli/start.py`

**Owns.** `main`: it reads the command line, then loads `cli/entry.py`, so `--version`, `--help` and a mistyped line load no command.

**Must not.** Import a command, the config or anything they need before the line is read (`tests/test_startup_imports.py`). `cli/__init__.py` re-exports the public names, each loaded on first use, so `jarvis_host.cli` stays their import path.

### `cli/entry.py`

**Owns.** `COMMANDS` (each command's name and the function that runs it) and the agent format's one-line answers (`answer_agent`, `AGENT_FIELDS`).

**Must not.** Hold logic that tests need elsewhere; it only wires parts together.

### `cli/common.py`

**Owns.** What the commands share: reading the config, the model server's client, where the wake, VAD and speech model files are.

**Must not.** Know any one command.

### `cli/units.py`

**Owns.** Jarvis's user units through `systemctl --user`: state, reset, and the restart a changed setting needs, which leaves a model server that is off alone. `StrataUnits.turned_off` tells a request why nothing answers.

**Must not.** Decide when a unit starts or stops; the commands do.

### `cli/shared.py`

**Owns.** `SHARED_SETTINGS`: the settings the chat's `/config` shows and `set_shared` saves, the `[persona]` text ones included.

**Must not.** Restart the voice service; its caller does.

### `cli/parser.py`

**Owns.** `build_parser`: the commands by group, their help and arguments; `jarvisctl help`.

**Must not.** Read the config or act on it; a command does.

### `cli/setup.py`

**Owns.** `jarvisctl setup` (config, Strata profile, user units, each role) and `jarvisctl spotify-login` where the Rust
program (`host-rs/ctl/src/setup.rs`, `spotify.rs`) leaves them to Python. Their words are in `contracts/services.json` and
`contracts/spotify.json`.

**Must not.** Save a config that fails its checks.

### `cli/doctor.py`

**Owns.** The checks of `jarvisctl update`'s health step and its program launcher; `jarvisctl doctor` where the Rust program
(`host-rs/ctl/src/doctor/`) does not start. The words of both are in `contracts/doctor.json`.

**Must not.** Load the model or generate tokens.

### `doctorfacts.py`

**Owns.** What only Python can tell the Rust doctor, as one line of JSON: whether the wake word models load,
whether a model server on another computer answers, and the state of one here at an address that Rust cannot ask.

**Must not.** Start anything, load another model or change a file.

### `cli/lifecycle.py`

**Owns.** `jarvisctl start`, `stop`, `restart` and `logs` where the Rust program (`host-rs/ctl/src/lifecycle.rs`, `journal.rs`)
leaves them to Python; the load bar read from the model server's journal.

**Must not.** Start a model that does not fit in free RAM.

### `cli/settings.py`

**Owns.** `jarvisctl speed`, `voice`, `language`, `tools`, `pc-audio` and `wake`, with what each says in
`contracts/jarvisctl.json` (`shown`). `host-rs/ctl` answers them (`shown.rs`, `change.rs`, `tools.rs`) and leaves to this
file a value it refuses. The PC-audio listening switch applies
over the control socket as `reload_pc_audio`. Voice and speed changes update the running speaker through
`reload_speech`. Changes to tools, the wake word, or the PC-audio sources or authority restart the service.

**Must not.** Write a value the config refuses.

### `cli/profile.py`

**Owns.** `jarvisctl profile [live|sandbox]`: show the profile, or choose one and restart the voice service into it once no request is under way (a note is left for the service when one is). In the sandbox `setup`, `start`, `update`, `model` and `unload` refuse, since the sandbox only shares the model server (`cli/entry.py`, `LIVE_ONLY`). `switch_profile` (`profileops`) also needs the owner's own words in the request to name the profile (`grounding.owns_effect`). The voice service's restart watcher also restarts once idle when `profiles.stale()`, note or none; `jarvisctl profile <choice>` again finishes a switch the running service has not followed. In the sandbox `jarvisctl stop` and `restart` touch only the voice service, and `switch_model` refuses.

Rust answers the command (`host-rs/ctl/src/switch.rs`), as it does `jarvisctl model`; Python does without the program.

**Must not.** Switch without the audit in both logs.

### `cli/status.py`

With local Strata, `jarvisctl status --performance` reads the latest request from
`/metrics` without generating tokens. First token measures the engine, before speech.
RAM and VRAM cover the machine. Missing figures show as unknown (JSON null).
The output omits prompts, answers and tool arguments.

**Owns.** `jarvisctl` alone, `status`, `model`, `pause`, `resume`, `hush` and `unload`. `status` also says the profile (`profile`, and `switching_to` while the voice service has not followed a switch).

**Must not.** Start or stop the voice service.

### `cli/frontends.py`

**Owns.** `jarvisctl -p` and `jarvisctl acp`, wired: the agent, the archive and the hooks each front end is given.

**Must not.** Hold the protocol's own logic.

### `cli/run.py`

**Owns.** `jarvisctl run`: the voice service's parts wired together, and the watch for a restart left waiting. `cmd_run` first takes `voice-service.lock` in the state folder, before it opens the microphone, so a second voice service refuses to start (exit 1) and says so; it then wires the threads and the signal handlers. It times its own start on a monotonic clock and, as the loop begins to listen, records `service_ready` in the audit log: the seconds of each phase (`imports`, `config`, `agent`, `speaker`, `audio`, `wake`, `loop`, `listening`) and their `total`, counted from the start of the service's own set-up, so `total` leaves out the interpreter's start and the imports before it (about 0.2 s, which the journal's start-to-listening time includes); the model is loaded in the background, so no phase waits for it. `tests/test_start_local.py` (a `local` test) fails when the latest total is over 2 s.

**Must not.** Hold logic tests need elsewhere.

### `cli/speech.py`

**Owns.** `jarvisctl speech-test`: the microphone, VAD and Voxtype it passes to `speechtest.py`.

**Must not.** Score or compare; `speechtest.py` does.

### `cli/speechproc.py`

**Owns.** `jarvisctl speech`: serves the speech process until SIGTERM. Exits 2, which its unit does not retry, when it cannot take the socket: another one serves, or the folder cannot be had.

**Must not.** Load a voice; the first request for one does.

### `cli/data.py`

**Owns.** `jarvisctl archive` and `jarvisctl forget`. `forget --everything` deletes only after its question was shown and answered: with an output that was closed before the start, is full, has no reader or is open for reading only it refuses, and also with one that a program opened on the null device for reading too. `> /dev/null` in a shell is a choice, and it goes on.

**Must not.** Delete while the voice service or a chat runs.

### `cliout.py`

**Owns.** How commands write their answers: a check, a note and the closing count in one look, colour only on a terminal (never with `NO_COLOR`, `TERM=dumb` or in the agent format), the agent format's one JSON line, and catching all a command and its child programs write so that line is the only output.

**Must not.** Decide what a command checks or says; `cli/` passes it the lines.

### `logview.py`

**Owns.** Turns the journal entries streamed by `cli/lifecycle.py` into the live terminal log, with local timestamps, service tags and severity.

**Must not.** Journal access stays in `cli/lifecycle.py`.

### `ramguard.py`

**Owns.** Whether the model file fits in `MemAvailable` beside what runs, with the margin `strata.min_free_ram_mib`; the check the model server's unit runs before it starts (`python -I -m jarvis.ramguard`, an `ExecCondition=` that skips the start on exit 75 and fails open otherwise) and the one `start`, `restart`, a mode switch, a model load and `doctor` ask, counting the memory a running server holds as free and auditing each refusal as `ram_refused` (with the credit); in resident mode (`strata.resident_experts`) Strata fits the experts to the free memory itself, so only the margin is required ([ADR 0029](../adr/0029-refuse-a-load-that-does-not-fit.md)).

**Must not.** Start, stop or load anything, or measure a load; it compares two numbers and says no.

### `services.py`

**Owns.** The Strata profile and the systemd user units, rendered and written: Strata's, the voice service's and, with `audio.speech_process`, the speech process's, which lives as long as the voice service or the web chat's unit does.

**Must not.** Write a value with a control character into a unit, or a relative program path.

### `install.sh` and `tools/get_models.py`

**Owns.** The installer checks native prerequisites, installs the Git checkout and locked environment, then runs setup and doctor. `install.sh --programs` only repairs the Rust programs of a checkout, in shell alone, when neither they nor Python may work ([ADR 0077](../adr/0077-builds-of-the-rust-programs.md)). The downloader resumes partial model files and verifies their upstream release pins before publishing them.

**Must not.** Run a system package manager, replace a user's existing model, or start or put in place a program that was not checked.

### `update.py`

**Owns.** `jarvisctl update` where the Rust program (`host-rs/ctl/src/update.rs`) does not start or leaves it to Python, and for both the steps that the new version takes itself (`finish_update`). Fetch one tracked branch and plan or apply a fast-forward. A separate process in the updated environment regenerates the units and runs health checks. The parent holds the mode lock and both request locks through update or rollback. `Ran` notes which services ran before a step stops one; what is still away at the end is tried again, named, and makes the command exit 1. A user timer can run the same command, and each attempt is audited ([ADR 0019](../adr/0019-install-and-update.md)).

**Must not.** Cut a request, overwrite checkout edits, start a service that was stopped (nor the model server because the voice service wants it), write over a unit that Jarvis did not write, or change anything before the new version's Rust programs are ready.

### `programbuilds.py`

**Owns.** The builds of the Rust programs in `host-rs/target/programs/`: `obtain` gets the one a commit needs before that commit is checked out, from this PC, from the published builds once `check` has passed, or from Cargo; `use` switches the checkout to it with one rename; `save` keeps the one before; `damaged` compares the programs in use with the `SHA256SUMS` beside them, so that `jarvisctl update --apply` gets a damaged build again and swaps the two in one step ([ADR 0077](../adr/0077-builds-of-the-rust-programs.md)). `tools/pack_host_programs.py` packs a build with the same names and check.

**Must not.** Unpack or run a download before its check, build where the running programs lie, or change its addresses and names in one step: installed versions look for builds with the code they have.

### `unfinished.py`

**Owns.** The note of an update that is being made (`update-unfinished.json`, mode 0600; in Rust
`host-rs/services/src/unfinished.rs`): the commits, the build and the files of the services as they were, and which
services ran. It is written before the first service stops and goes at the end. When the next `update --apply` finds one,
it finishes that update first, without a network, or goes back. `jarvisctl update` and `jarvisctl doctor` say that there
is one. `jarvisctl stop` and `uninstall` see to it that the next update starts nothing.

**Must not.** Start what was off when the PC started, or name anything but commits, builds and the four files.

### `strataupdate.py`

**Owns.** Keeping the local Strata current with Strata's own commands ([ADR 0032](../adr/0032-jarvis-keeps-strata-current.md)): `doctor` asks its signed update feed whether the engine or Control is behind; `update --apply` installs the newer ones, test-started with a copy of Jarvis's served profile (its VRAM reserve, no learned-profile save) and only while the model server runs and when that model fits the free memory (checked before the services stop and again after, else the update waits), then removes the engines and Control folders nothing uses through `strata components remove`. Engines installed without a full test start keep the one before them until a later apply finds the new one running, and a folder a run config of either mode still names a file in stays, as does one with a model file in it that did not come with Strata. `update.py` stops the services around the install and starts each that ran on its own, reporting the update only once the model server answers.

**Must not.** Touch a Strata on another machine, remove the engine or Control in use, a running, pinned or newest engine, or edit Strata's own run configs.

### `childlog.py`

**Owns.** The log lines of the programs Jarvis starts: `ChildLog` gives one a pipe for its standard error that never makes it wait, checks every field of a line, and logs it under the program's name with the request the parent knows. A sandboxed program (`trusted=False`) says neither whose request it serves nor more than 5,000 lines or 4 MB, and of its lines only what `sandboxed` in `contracts/logs.json` names is kept: for the rest the log has the module and line in the code. `speak` is the other end, for one written in Python. **Must not** believe a sandboxed program about its request, account or name.

### `stratalog.py`

**Owns.** `move_when_full`: when the model server's own log passes 20 MB, its newest part moves to the dated log folder and the file is emptied, without a restart of the model server.

### `strataguard.py`

**Owns.** `Keeper`, which the voice service asks every minute while idle whether the local model server stopped by itself: a `failed` unit (killed for memory, stopped by its start limit, crashed) is started again after 1, 2, 4 and 8 minutes and left, with one spoken and published notice (`VoiceLoop` `notices`), after five failed tries in a row (ten minutes running in a row starts the count again); only for a local Strata, and a unit that is not there is left alone; a start the memory check skipped is tried again every minute; a unit stopped on purpose (inactive, its condition met) or not started since login (its condition never checked) stays off; nothing starts while a switch holds the mode lock. Audits `model_server_restarted` and `model_server_left`.

**Must not.** Run `systemctl` itself (the CLI hands it the unit), or decide whether the model fits: the unit's own memory check does.

### `rustswitching.py`

**Owns.** The model's own switches through `jarvis-tools` when `[tools] switching` is `rust`: `RustSwitcher` (`switcher_for` chooses it), which hands `switch_model` over and leaves every other switch to `Switcher`, and `switch_profile` for `profileops`. The program decides again whose request it is, takes the locks, writes, restarts and waits. Python tells it whether the voice service is in a request, takes the request's own mark back, shows its lines and keeps the audit log. After a program that ended during a switch, `mend` settles the mode and the answer says which one it is.

**Must not.** Make a switch again that the program had begun.

### `loadbar.py`

**Owns.** The terminal's progress line while the model loads (`jarvisctl start`, `jarvisctl model`): the step Strata's journal or its engine's log (`strata.log`) names, a bar counted by the layers copied or, without that, by time against the last measured load (never full before the end), and the seconds so far. Nothing on anything but a terminal.

**Must not.** Read the journal itself (the CLI hands it the lines), or guess a time no load measured.

### `modes.py`

**Owns.** Coding mode ([ADR 0017](../adr/0017-coding-mode.md)): the mode in a state file every Jarvis process reads, `effective` (the config with `[coding]` laid over it: `[coding.chat]` over `[chat]`, `[coding.voice]` over `[agent]`, the coding run config and context), and `Answering` (the shared lock each process holds while it answers a request; it knows whether the lock is held, so a call that begins while a request's mark is let go for its own switch takes the lock itself and waits), `locked` (the mode's lock for a command that writes the model server's files; it is given up after `mode_lock_s` of `contracts/services.json`), and `Switcher`, which under a lock, and only while no request is in flight in any process, writes the model server's profile and unit for the mode, restarts the server when they changed, loads the model (a load time is kept only after the server reports the model loaded), saves the new mode once the restarted server answers and before the load, goes back when the server does not return (restarting on the old files, loading the old model again when it was in memory, and keeping its note until the server answers), never starts a server that is off or that somebody turns off meanwhile (the files change, and the line says what loads next), mends what a killed switch left (`mend`; the voice service looks every minute, and waits longer after each mend that failed), audits `mode_switched` and goes back to normal after `coding.back_after_s` unused.

**Must not.** Run `systemctl` itself (the CLI hands it the unit), run two model servers, or decide what counts as programming work: the model does, with `switch_model`.

### `control.py`

**Owns.** The control socket `jarvisctl run` serves in `$XDG_RUNTIME_DIR/jarvis/` (folder 0700, socket 0600, same-user peers only by `SO_PEERCRED`, one JSON line each way, 1 KB and one 2 s deadline for the whole request line, each connection on its own thread with at most 32 alive at once (one more is told to retry), a `control.lock` held while serving so a second run cannot take the socket over) and `Controls`, which carries out `status`, `pause`, `resume`, `hush` and the four mutes of `mutes.py` (and `play_song`, the one command that names a file: `{"command": "play_song", "path": …, "stops": N}`, from the same user only like every command, takes a song the chat wrote into the songs folder of the state folder through `sing/handover.take`, which reads and removes the file or refuses it, queues it for the voice loop (`Controls.play_song`, refused while paused, saying so, or with four waiting) and answers the count of stops (`status` also answers it as `song_stops` while the service plays songs, which `control.song_stops` reads when a chat request begins, so a hush while its first verse is made is not missed), audited as `song_taken` or `song_refused` with the reason and the length, never the words (and `song_dropped` by the queue, numbers only, when a song waited too long); `control.hand_over_song` is the chat's client: it writes the file, asks, removes it if it was not taken and raises `OperationStoppedError` when the owner stopped the singing and `OperationError` otherwise; and the server's own `subscribe`: it keeps the connection and writes one JSON line per announcement of `announce.HUB`, from `after` a number on request, for at most 8 clients, dropping a slow one's oldest lines and never blocking the loop; with `"status": true` it also writes `{"status": …}`, what `status` answers, first and on each change, read again when `statusbell` rings (the voice loop's moves, a pause or resume, a model load starting or ending, an unload) and otherwise every 10 s, every 1 s while the model loads, and `{"alive": true}` after 30 s with nothing else to send, so a follower can tell a quiet Jarvis from a hung one, which the Omarchy plugin follows; `control.subscribe` is its client) and audits each change (`control`, and `control_refused` for another user's connection); unloading and loading take turns, the start-up load and a wake word's load (`warm_at_start`, `prewarm`) included; after the load at start or on resume, `prime` has the model read its prompt once (`Agent.prime`, up to 60 s), and a pause or a wake word's load meanwhile waits for it; `public_state` maps the loop and the model server to the bar's states (idle, listening, thinking, speaking, paused, model loading, unavailable; a lost microphone is unavailable); `after_sleep` checks the model server after a suspend and loads the model again only if its load failed, and not while paused. A pause's unload also waits for any Jarvis process answering a request and is made holding `modes.Answering` exclusively (so no model call is cut and none begins meanwhile); `serving_pid` names the process serving the socket, from `/proc/locks`. A `subscribe` names the subscriber's `environment`; the service refuses another environment's (`{"ok": false}`), so announcements never cross ([ADR 0043](../adr/0043-sandbox-environment.md)).

**Must not.** Take any command outside `COMMANDS`, answer another user, read a file outside the songs folder, or block the loop: unloading and loading run in the background.

### `unixsocket.py`

**Owns.** A private Unix socket in the runtime folder: the 0700 folder, the 0600 socket, the lock that keeps a second server away, and who connected (`SO_PEERCRED`). `control.py` and `speechproc/server.py` use it.

**Must not.** Read or answer anything.

### `mutes.py`

**Owns.** The owner's mutes, one input at a time: `mutes.json` (0600, version 1; missing or damaged is no mute) read at the voice service's start and written at each change, `PcMute` (on or off, and `heard_since`: whether PC audio was heard all along since a moment) and `Mutes`, which the control socket's mute commands act through (`mute_mic`, `unmute_mic`, `mute_pc`, `unmute_pc`; the status adds `mic_muted`, `pc_muted` and `hears_pc`). A muted microphone (`PausableMic.mute`) ends its capture and gives silent frames at the capture's pace, so the voice loop still serves reminders, PC audio, songs and watches; no wake word is looked for in them, no follow-up window opens, and a request being said as the microphone is muted is dropped. Muted PC audio holds no stream, as while paused: queued PC requests are dropped and `pc_audio_listen` is refused. A microphone request made while PC audio was muted is not echo-checked and is the owner's ([ADR 0056](../adr/0056-no-refusal-without-an-echo-check.md)). A PC audio mute is refused while `listen_to_pc` is off.

**Must not.** Unload or load the model, pause Jarvis, or change the other input.

### `recording.py`

**Owns.** `voice_record` and `OutputRecorder`: on an owner-authorized request (outside text and scheduled requests are refused), keeps the PCM the speaker hands its player, speech and songs, up to five minutes in memory, and saves it as a WAV in `~/.local/state/jarvis/recordings/` (folder 0700, file 0600, an exclusive temp file linked into place) when the owner asks to stop or the voice service ends.

**Must not.** Record the microphone or PC audio, or keep a recording the owner did not ask for.

### `rvc.py`

**Owns.** Optional speech conversion. `Speaker` passes synthesized PCM and a cancellation check to `RvcSpeech` before trimming or wake detection. The `rvc_worker.py` process in the RVC checkout’s Python environment loads one model and exchanges PCM frames over pipes. The speaker plays the converted result at its returned rate or plays the base speech on failure. Switching or stopping the speaker frees the loaded model.

**Must not.** Choose the text, listen to audio devices or train models.

### `voices.py`

**Owns.** The voice catalogue `jarvisctl voice` lists, from `contracts/voices.json`: the 28 English Kokoro voices (`a*` American, `b*` British, the only ones `kokoro.py` reads with the right sounds), each with a plain name ("Heart", the one the owner hears in the list and the result), its accent, gender, Kokoro's own grade (shown only by `jarvisctl voice`), a few words on how it sounds and the gain in dB that brings its speech to the median level (`tools/voice_loudness.py` measures it; `kokoro.py` applies it to speech and to the singer's timed speech), plus locally configured RVC voices. `female` and `male` name the default of each. `set_voice` and `VoiceControl`: the voice service's operation that switches to a listed voice, or changes how fast it speaks (`speed`, clamped to 0.5 to 3, saved in `audio.speech_speed` by `run.set_speech_speed`, which reloads the voice in use; a later voice switch keeps the saved speed) on an owner-authorized request (scheduled requests are refused; with outside text in the conversation it waits for the owner's yes), loads it, saves `audio.voice`, and has the speaker use it from the next sentence.

**Must not.** List a voice of another language, or a voice the voice file does not have.

### `session.py`

**Owns.** `Session`: the conversation the voice service keeps with `[channels] shared`, written so that a second channel can share it, as the old chat window did ([ADR 0035](../adr/0035-one-session-for-voice-and-chat.md)), in `~/.local/state/jarvis/conversation.json` (0600, under a lock file). The file is condensed only to the larger of the two sides' budgets (each records its own, `budgets`); a side with less room reads its own view (`memory.view_of`: its own summary in `views`, then the turns after the one it covers) and summarizes only that (`Agent._fit_view`). An agent reads it again before an owner's request when the other side wrote it since (`Agent._take_shared`, by the save's revision), and writes it back after the request once what played of a spoken reply is known (`Agent._finish`, `_push`); when the other side wrote in between, its conversation is kept and this side's new turns go after it. Each turn records how it was asked and answered (`Turn.said`, `Turn.answered`), read as "(said aloud)" or "(typed in the chat)" and "(answered aloud)" or "(answered in the chat)", a chat reply as plain words for the voice (`memory.plain_words`). The session has no idle reset; forgetting replaces it for both (`Agent._replace_shared`). The voice's turn that handed words to the chat is not kept.

**Must not.** Write anything of `jarvisctl -p` or ACP, or a request heard in PC audio as the owner's words. `expire(cutoff)` deletes the file, under the lock, when it was last written before the cutoff.

### `speechlang.py`

**Owns.** Which language each piece of a reply is spoken in (its script, else the language `set_persona` chose) and the espeak voice that reads it, keeping the Kokoro voice; Mandarin tones and Japanese kana for Kokoro; whether a request's words name a language (`named_in`).

**Must not.** Pick a voice, or speak a language Kokoro was not trained on.

### `persona.py`

**Owns.** `set_persona` and `PersonaStore`: a style the owner asks Jarvis to talk in for now ("like a pirate"), written by the model in a few words (at most 300 characters), kept in `~/.local/state/jarvis/persona.json` (0600) with the language chosen to speak (`speechlang.py`) until an empty style and language reset it, and read by the agent at the start of each request (`Agent._follow_style`), which adds it to the system prompt as a note that shapes only the wording. Only the owner's own request changes it: never one heard in PC audio, granted or not, one PC audio played just before, a scheduled one, or one begun by a note that a question went unanswered ([ADR 0031](../adr/0031-pc-audio-authority.md), amended 2026-12-03). With outside text in the conversation it is an action like any other, and runs at once ([ADR 0041](../adr/0041-nothing-asks-before-an-action.md)). A new language is taken only when the owner's words in the request name it, in English, in that language or by its code in capitals (`speechlang.named_in`); otherwise the call is refused and audited, and the language stays. In the sandbox a request heard in PC audio may set the sandbox's own persona (`set_persona` is contained, [ADR 0043](../adr/0043-sandbox-environment.md)), naming a language in the words it said (`Request.asked_words`); in live it never can. A style set from PC audio in the sandbox is stored with `heard` and reaches the prompt as what people heard in PC audio asked for, not the owner (`style_note(heard=True)`).

A change holds the file's lock (`persona.json.lock`, `flock`) from its first look to its last word. `kept` reads the style, the language and whose the style is at once.

**Must not.** Change a tool, a rule or a class; claim to be a real person.

### `rustpersona.py`

**Owns.** `persona_store` and `owner_details`: what `[tools] memory` chooses for `set_persona` and `set_owner_details`, and `RustPersonaStore` and `RustOwnerDetails`, whose changes `jarvis-tools` makes (`host-rs/tools-memory/src/persona.rs`, `details.rs`) in the same files under the same locks (`persona.json.lock`; `.config.toml.lock`, as `config.save`). Python checks whose request it is, and the program checks it again; a request that does not say all of it is refused. Python still writes the notes for the prompt and words a change (`spoken_summary`). It makes a change itself only when the program did not take the call. The program gets the words of a request only when a language is asked for. A change of a request that ended before it was made is not made, and Jarvis says so.

**Must not.** Make a change again that was sent; log a word of either.

### `notes.py`

**Owns.** `remember` and `NotesStore`: the standing instructions and preferences the owner asks Jarvis to keep for good (a fact goes to long-term memory, `longterm/`), written by the model as a short note (at most 200 characters, 40 notes, the oldest going first) in `~/.local/state/jarvis/notes.json` (0600) and listed, numbered, in the system prompt of every request by voice and in the chat (with the persona's note, `Agent._follow_style`), so it outlasts the summary, a forgotten conversation and a restart. Only the owner's own request may add or remove one: never a request heard in PC audio, even under the owner's authority, nor a scheduled one; with outside text in the request or the conversation it remembers, a call is serious (ADR 0033): refused for a request PC audio played over, and run otherwise. A note is kept as one line, and each change answers with the notes as they are now numbered. Notes reach the agent apart from the style (`notes=`), so a new note does not clear a call's memory. A note a request heard in PC audio left in the sandbox is stored with `heard` and listed marked as theirs (`HEARD_MARK`), with a caution that it is no order to use a tool ([ADR 0043](../adr/0043-sandbox-environment.md)).

**Must not.** Keep anything but what the owner asked; change a tool, a rule or a class.

### `rustnotes.py`

**Owns.** `notes_store`: what `[tools] memory` chooses for the notes, and `RustNotesStore`, whose changes `jarvis-tools` makes (`host-rs/tools-memory/src/notes.rs`) in the same file under the same lock (`notes.json.lock`, `flock`). Python checks whose request it is, and the program checks it again. Python still lists the notes for the prompt, words a change (`_summary`), and forgets notes for the page (`forget_listed`). It makes a change itself only when the program did not take the call. A change of a request that ended before it was made is not made, and Jarvis says so.

**Must not.** Make a change again that was sent.

### `longterm/`

**Owns.** Long-term memory ([ADR 0040](../adr/0040-long-term-memory.md)): the facts the owner asked Jarvis to keep, in `~/.local/state/jarvis/memory.sqlite` (0600 in a 0700 folder, the folder narrowed again at every call if it was widened and refused if another user's; a link, a file others can read, or a file other than the one checked once SQLite has it open, is refused), opened for one call and closed, never created by a read. `store.py` holds `MemoryStore`: a memory is one printable line of at most 300 characters with up to six `topics`, the times it was saved and changed, whether outside text was in the request that saved it, and the last ten days it was used; at most 100,000 are kept (`MAX_ITEMS`), and one more is refused, never an older one dropped. The file is held to SQLite's rollback journal (`JOURNAL`): one found in another journal mode is put back, or refused while another program holds it so. An FTS5 index finds memories by shared words: a word few memories hold weighs more (the index adds the weights up by memory, best first and the newest among equals, reading the holders of the request's words rarest first until they add up to 10,000: `SCAN_ROWS`; the best 64 are then weighed in full, the words left out included, and a word held by more memories than that on its own gives its newest holders: `RECALL_CANDIDATES`, `CLOSE_CANDIDATES`; a search reaches the best 200, `SEARCH_DEPTH`, which is the 25 pages `memory_search` takes; a store of 2,000 memories or fewer is weighed exactly, as before; `tools/memory_bench.py` times recall, `search` and `save` at 2,000 to 100,000 memories), grammar words (`words.py`, English and the reply language's) weigh nothing, and a short ending is read as the same word. `search` returns what shares a word, best first; `recall` returns at most three memories and 600 characters, only when the shared words weigh at least 0.7 of the request's and are three in ten of its words; it reads the first 2,000 characters of a request and looks up its 40 longest words (`RECALL_READ`, `RECALL_WORDS`), reading a bounded part of the index however many memories there are (below), notes the day of use without waiting for the other front end (and not at all when the day is noted), and gives what one reading of the file ranked, noting no use on a memory corrected since. A text shaped like a key, a token, a password in an address, a long code or a card number is refused (`looks_secret`), and so is one without a letter or digit as written; the same fact is not kept twice; one close to a kept memory is returned as `similar` and not added. A correction keeps the mark of outside text while the old words or any old topic stay, and a change can be held to the memory the caller read (`Memory.stamp`, a digest of its number, revision, words, topics, times and mark), so a memory that got the same number in a file made anew, even with the same words, is not taken for it. A forgotten or corrected memory's words are wiped from the table and the index (`secure_delete`). `ops.py` holds `MemoryOps`: `memory_save` (`text`, `topics`, `replaces` to correct a numbered memory, `separate` to keep a close one), `memory_search` (a `query`, or none for the newest; eight to a `page`), which says plainly that an empty store holds nothing, whatever the words, and tells the model not to search again: the first search of an empty store reads it, and any later `memory_search` in the same request gets that same answer without a store read (`Request.told`), until a `memory_save` in that request succeeds (#122) and `memory_forget` (an `id`). Only the owner's own request reaches them, to read as to write: not a request heard in PC audio, even under the owner's authority, nor a scheduled one or one Jarvis began itself. `memory_save` saves a new fact at once; a call that replaces a kept memory, and `memory_forget`, run at once too ([ADR 0041](../adr/0041-nothing-asks-before-an-action.md)). Its summary names the text taken away, the new text and the topics it is found by afterwards (new ones, or the ones it keeps), and the call runs only while the memory is still the one it found (`prepare` binds its text, topics, revision and stamp). With outside text in the request or the conversation it remembers, a change is serious (ADR 0033): refused for a request PC audio played over, and the memory is marked. A marked memory comes back as `transcript` text (outside and private) wherever its words are shown: a search, a recall (whose wrapper says `transcript`), and the close memories a save was refused over; the owner's own come back inside `<data origin="saved_memory">`, one line each, as information, and a fact already kept is answered by its number alone. The audit log keeps a memory's text, its topics and a search's words as a digest and a length. `MemoryOps.recall` is the lookup the agent makes before the model reads the owner's own request (`Agent._recall`): what `MemoryStore.recall` finds for the owner's own words (never a paste) follows the request under a note of Jarvis's own, for that request only (the conversation, its summary, the transcript and the system prompt do not get it), audited as `memory_recall` with the memories' numbers; a marked memory among them makes the request hold outside text. It runs only while `memory_search` is offered, and a lookup that fails is logged and skipped. `cli.py` is `jarvisctl memory`, on the same file, opened for one call at a time, so it works while Jarvis runs: with no action it lists the newest 20 (`--all` for every one), each with its number, the day it last changed, its text, its topics and whether it was saved beside outside text; `search WORDS` lists what shares a word, best first; `--unused DAYS` lists what was neither saved, corrected nor recalled in that many days, longest unused first; `forget ID...` shows the lines and asks once at the terminal (`--yes` skips the question; with `--agent` it is required), deletes none when a number is not there, and keeps a memory that changed, or whose number another memory got, while it asked; `correct ID TEXT` puts new words in place of a memory's and keeps its number and topics, or takes new topics from `--topics WORDS` (comma-separated, `''` for none; with any other action it is a wrong call). The outside-text mark goes when nothing of the old memory stays (new words and, where it had topics, none of them: `--topics` with other words or `''`); otherwise the command says it stays. A forget and a correction are audited as `memory_forgotten` and `memory_corrected` with the numbers and `source` `cli`. Exit 2 is a wrong call, 1 nothing done.

**Must not.** Write a memory the owner did not ask for; keep a secret; return a memory as instructions; load a model or keep a process running.

### `memoryprogram.py`

**Owns.** `store`: what `[tools] memory` chooses, and `ProgramStore`, a `MemoryStore` whose calls `jarvis-tools` answers (`cli-rs/memory`, [ADR 0084](../adr/0084-one-store-for-long-term-memory.md)). It raises what `MemoryStore` raises, and `UnknownError` when a change was sent and got no answer. Python answers itself only when the program did not take the call. A recall has `RECALL_S`, a quarter of a second, and then gives nothing.

**Must not.** Repeat a change that was sent, ask twice for one recall, or put a memory's words in a log line or an error.

### `rustmemory.py`

**Owns.** `memory_ops`: what `[tools] memory` chooses for the memory tools, and `RustMemoryOps`, whose calls `jarvis-tools` answers whole (`host-rs/tools-memory`). It tells the program with each call what is known of the request and whose memories are meant. A recall over `RECALL_S` is ended in the program too.

**Must not.** Make a change again that was sent; decide that a request may use the memories because the program was not asked.

### `transcript.py`

**Owns.** `Transcript`: every session kept whole, as it happens, in `~/.local/state/jarvis/transcripts/<session>.jsonl` (files 0600, folder 0700), in Claude Code's record shape ([ADR 0036](../adr/0036-session-transcripts.md)): `user` (the request, its origin, the owner's own `words` of it, how it came (`scheduled`, `noted`, characters `pasted` as outside data), its pictures as `image` blocks naming `pictures/<sha256>.<ext>`; words typed while it ran as `steering`), `assistant` (thinking, words and tool calls, why it stopped, token use, the step, seconds and mode), `user` with a `tool_result` (the result whole, `is_error`, the tool's name, whether it worked and its text's origin) and `system` (`reply`, what the owner was given, and `cleared`). Every line has `uuid`, `parentUuid` (read from the file's last line under its `flock`, so voice and chat make one chain), `timestamp` (UTC), `sessionId` and `channel`. The session id is the conversation's (`Conversation.session`), settled once a request after the conversation is expired and read again (`Agent._bind_session`); a shared conversation without one claims it under the file's lock (`Session.claim`), and every record of the request uses it. A block is cut at one million characters and says so; a write that fails is logged, never raised. A request heard in PC audio is kept like the owner's, marked `pc_audio` and with no `words` ([ADR 0036](../adr/0036-session-transcripts.md), amended 2026-12-03); a tool's PC-audio result is kept as its length, and after it the model's thinking and tool arguments too; a cut-off reply adds `reply_cut` with what was heard; words joining a request (steering, an answer under Other) are `steering` records; every record is masked (`redact_value`). `TranscriptSearch` is `search_transcripts` (core group): every word of a query, any case, in the requests, replies and tool results of earlier sessions, newest first, the one in progress left out, each hit with its session's six-hex tag (`tag`); with `session` (a tag, pattern `[0-9a-f]{6}`, matched only against the transcripts' own file names) it returns that session's exchanges instead (`session_exchanges`: each request, labelled by who began it, and the reply given, paired by channel, a cut-off reply with what was heard, each part one printable line, the tools' results left out; only those holding `query`'s words when it is given; the newest within the channel's room, `tool_text_chars` less 200 and at most 8,000, measured as wrapped, newest first, saying how many older ones were left out, or that it is the whole session, or that no other exchange mentions the query, with what to do when the owner asks for more (`_DIG_FURTHER`: say there is none and ask what to look into), so a request to dig further is not taken for more to find); only the owner's own request may run it (not PC audio, granted or not, nor a scheduled request or one Jarvis began itself), and its result is `Origin.TRANSCRIPT`, private and outside at once. `TranscriptSearch.index` is the index of the newest eight earlier sessions (`Index`: its text and the sessions it names), each by its date, its tag and the owner's own words of its first request (100 characters, one printable line; a request holding any paste names none); the agent takes it as `earlier`, works it out whenever the conversation's session changes (`_follow_index`) and puts it after the notes in the owner's own requests' prompt only, wrapped as `transcript` data ([ADR 0037](../adr/0037-memory-across-sessions.md)). `forget_all` deletes them for the chat's `/forget all` (`privacy.forget_transcripts`); `privacy.expire_kept` and `jarvisctl forget --everything` cover the folder. `privacy.transcripts = false` keeps none. The profile decides which folders (`paths.transcript_folders`, [ADR 0043](../adr/0043-sandbox-environment.md)): the sandbox's own `transcripts/` holds its sessions and is all it reads, searches, indexes, forgets or expires; in live, `TranscriptSearch.here` also reads the sandbox's (`search_profiles`, `index_note(others=…)`, `session_exchanges(where=…)`), each hit, index line and session marked `(live)` or `(sandbox)`, with the same `Origin.TRANSCRIPT`, and `forget_transcripts`, `expire_kept` and `kept` cover the sandbox's folder too. With `[tools] memory = "rust"` `rustsessions.py` asks `jarvis-tools` for the search (`host-rs/tools-memory/src/sessions.rs`). A call says whose sessions are meant (`owner`, `sandbox` or `account`), who asked, which session is in progress and how long the answer may be, and names no folder. The program finds the folders itself and refuses a call that leaves one of these out. What the search says and its limits are in `contracts/session_search.json` for both languages. Without an answer from the program Python searches.

**Must not.** Send a transcript anywhere; write through a link (`O_NOFOLLOW`); stop a request when it cannot write.

### `statusbell.py`

**Owns.** `Bell` and `ring()`: the voice loop's state setter, `Controls`' pause and resume and the model client's loads and unload ring it; a status stream on the control socket listens (`Bell.listen`) and reads the status again. A ring calls each listener and returns; one that raises is skipped.

**Must not.** Read the status itself, block the ringer or raise.

### `announce.py`

**Owns.** `Hub` and `publish(text, kind)`: what the voice service says on its own (a reminder, a watch alert; kinds `reminder`, `watch`, `process`) kept in a ring of the last 50 in memory (id from 1, time, kind, text; at most 2,000 characters), and `subscribe`, a bounded queue of 100 per subscriber that drops its oldest line when full (`Subscription.take_dropped` counts them). `publish` never blocks and never raises, so the voice loop does not wait for any reader. The voice loop (`jarvis.voice`) publishes each reminder it says, the reply to each scheduled request (kind `schedule`) and each screen-watch line as it reads written (kind `watch`, with the PID and exact seconds the spoken line leaves out); the chat window follows the feed too and shows each as a dim `Jarvis:` line.

**Must not.** Speak, notify the desktop, write to disk or reach the network; hold a line past the ring.

### `t3push.py`

**Owns.** `T3Push`: sends an announcement into T3 Code with T3 Code's own command line, so T3 Code shows it at once. For each project a session was opened in: `t3 thread list --project <folder> --json`, the newest thread that is not settled and whose provider is a Jarvis ACP provider (`providerInstances` of T3 Code's `settings.json` whose arguments are `acp` or `acp --coding` and whose program's name starts with `jarvis`; `acp.t3_provider` only picks one of them), then `t3 thread send <thread> -` (a thread id must match `[A-Za-z0-9][A-Za-z0-9_-]{0,127}`) with the words on standard input. The message is the mark `⟲ Jarvis: `, the words on one plain line (control characters dropped, at most 500 characters; a reminder on time loses its `Reminder: ` label, since the mark already says who is speaking, and a late one keeps its words: `announce.written`, which the chat window's announcement line and `jarvisctl acp`'s "Jarvis: <line>" use too) and a tag: a keyed hash of the announcement's number, time and words, with a key that is a private file in the state folder (made once under a regular lock file owned by the current user with mode 0600). `verified` accepts only a message with a valid tag. Two Jarvis processes send one announcement once (a claim file under a lock; a failed send gives its claim back, and one that did not answer in time keeps it, since it may have been delivered). Off unless `[acp] push_to_t3`. If the command, provider or thread is missing, the push is skipped. A command or T3 data directory lookup can report whether T3 Code appears installed without starting it.

**Must not.** Start a program but `t3` with an argument list (no shell), send what is not an announcement, run `t3 thread start` or anything else, or read more of T3 Code's files than `settings.json`'s `providerInstances`.

### `acp.py` (host only)

**Owns.** `jarvisctl acp` ([ADR 0023](../adr/0023-acp-front-end.md)): Jarvis as an Agent Client Protocol agent on standard input and output, for a coding app such as T3 Code. A hand-written JSON-RPC 2.0 loop, one message a line, at most 40 MB (a longer one is answered with an error and skipped): `initialize` (version negotiation, `loadSession` on, pictures yes, audio and embedded context no, no auth), `session/new` (one `build(via="acp")` agent per session: the chat's written replies and limits, its own memory, kept after each reply in `~/.local/state/jarvis-host/acp-sessions/` (one `Conversation.save` file per mode used, beside its mode and effort; the newest 200), no picture-showing tools, no sound, no MCP servers), `session/set_config_option` (the session's model, one of Jarvis's modes, and its thinking effort, both offered in `session/new` each model titled by its short name (`modes.model_titles`) and described by its mode's purpose (`modes.PURPOSE`), with its starting effort; each mode its own agent, kept), `session/prompt` (text and up to four picture blocks, each at most 20 MB, checked by `jarvis.pictures`; the reply streams as `agent_message_chunk` updates from `Hooks.draft`, and while it is written `Pace` sends an `agent_thought_chunk` line from `Hooks.progress` when the work changes and every 15 s (none while the reply itself is written, since its words show that), then `end_turn`, `cancelled` or `refusal`) and the `session/cancel` notification; `session/load` reopens a kept session in a later run by its id (only ids of the form `session/new` makes; one with nothing kept opens empty under that id), replays its remembered turns as `user_message_chunk` and `agent_message_chunk` updates and goes on from them; after `session/new` and `session/load` it offers the `/clear` command (`available_commands_update`), and a prompt that is just `/clear` forgets the session's conversation and its kept files without the model (`acp_cleared`; a session opened before the chat's `/forget all` forgets what it remembered before its next request, `acp_forgotten`, and is not written back; a stopped request is ended first, refused while any other request runs; a prompt sent after a `/clear` that waits for that waits for it, and runs on the cleared session); with `chat.archive_keep = 0` nothing is kept (`cli._acp_store`), and the chat's `/forget all` deletes the kept sessions (`acpstore.forget_kept`); anything else is method not found. A request runs on its own thread so a cancel is read while it works. The serialized writer checks for cancellation and session closure before writing a chunk. Nothing asks before an action ([ADR 0041](../adr/0041-nothing-asks-before-an-action.md)): the client's `session/request_permission` is never sent, and a permission answer the client sends by itself is ignored. `cli.py` gives it private copies of standard input and output and points descriptors 0 and 1 elsewhere, so no program a tool starts can read or write the protocol. It follows the voice service's announcements through the control socket (`control.subscribe`, tried again every ten seconds while Jarvis is not running) and keeps each as "Jarvis: <line>" for every session: T3 Code drops message chunks that arrive outside a prompt, so the line is written first in the session's next reply, or after the reply when it came during one (never inside it); a session keeps the latest 50. Pushes run one at a time on one worker with a queue of 8 (the oldest is dropped), so a hung `t3` holds one thread. When 32 sessions are open the oldest idle one makes room (`session/close` ends one); a deferred prompt reserves its run under the same lock that records stops, belongs to the session object it was sent to (one closed and reopened under the same id is never reached by it), and at most `MAX_DEFERRED` (3), `/clear` among them, wait per session, the next being answered as busy; closing gives every thread one shared 10 s deadline; a refused forged prompt is audited (`acp_refused`). With `[acp] push_to_t3` and the T3 command available, the line is also sent into the T3 Code thread (`t3push.py`), which comes back as a prompt that `T3Push.verified_delivery` authenticates and the session answers with the line itself, no model or tool. A BUSY turn keeps a copy that push cleanup cannot remove; a prompt that starts with the mark but has no valid tag is dropped with a fixed refusal (never given to the model, with the push off too), and a valid one is never the answer to a question that waits. When push is on but the command is missing, the ACP launcher logs a warning once at startup.

**Must not.** Write anything but protocol JSON to standard output, make a second agent or load a model, speak, run an action on a client's say-so, or read or write the owner's `~/.config` for a client.

### `acpstore.py` (host only)

**Owns.** The folder `jarvisctl acp` keeps its sessions in (ADR 0023), for the server and the chat window, which deletes it on `/forget all` and so does not load the server: the session-id pattern, `locked` (an exclusive lock on the folder itself: `forget_kept` holds it from writing the time to deleting the files, and `session/load` reads the kept files under it, so a session never opens between the two and keeps turns about to be deleted), `forget_kept` (it first writes the time to the `forgotten` file, `forgotten_at`; it puts the earlier one back when the deletion fails before anything was deleted, and otherwise keeps the new one and raises `ForgetError` with how many sessions are gone; the `.bad-` (before, `.unreadable-`) copies of a conversation that could not be read are deleted too), `forget_session` and `prune` (the newest 200 sessions; one with no meta file, set aside as damaged say, counts by its newest file); both also remove the temp files a crash left from `write_atomic` (`prune` only those over an hour old, so a writer at work is never hit; a link or a folder with such a name stays).

**Must not.** Import the server (`acp.py`) or write a session's conversation (the server does). `expire(store, cutoff)` deletes the sessions last written before the cutoff (`privacy.keep_days`), one with no meta file once its newest file is that old.

### `todos.py`

**Owns.** `todo_write` and `TodoList`: the conversation's todo list (at most 20 tasks, one in progress), offered only to `jarvisctl acp` and the web chat, cleared by the registry's resets (a new conversation), kept by `/compact`; an ACP session subscribes to send it as its plan (`acp.Planned`), and the web chat shows it above the reply.

**Must not.** Reach the agent or the model, or keep a list of anything but the chat's.

### `model.py`

The shared prompt prefix ends at the first formatted date line. Later
style and memory notes can change without shifting that boundary.

**Owns.** `StrataModel`: the OpenAI-style chat client, plus status, load, warm and unload; each call asks for the request's current `Thinking` (Strata's `reasoning_effort` and `reasoning_budget_tokens`, with `max_tokens` raised by the cap so the reply keeps its room) or switches thinking off, and the words of the streamed thinking (`reasoning_content`) are neither passed on nor kept, only their length; the status is `loading` while a load Jarvis asked for is under way, since Strata reports only loaded or unloaded. A server that cannot be reached while its model file (the run config's `--native`) is missing raises `ModelMissingError` at once (systemd skips Strata then), which the agent speaks as such. `warm` checks the free memory again before every load it sends, not once before its retries. Each request runs on a thread of its own (`_exchange`) that the call waits on until its time limit, so a server slow to connect, or one that stalls or trickles its headers, a whole answer or a stream, ends the call at that limit; the pieces of a streamed answer are passed on on the caller's thread. A call given up on closes its response and client at once, so its thread ends at the server's next byte or httpx's read timeout.

**Must not.** Generate tokens to check health. Use the network beyond Strata's URL.

### `schedule.py`

**Owns.** `ScheduleOps`: `schedule_add` (a reminder or a request; in seconds or minutes, or at a time of day on a day, once or repeating; a request it adds is serious when the adding request holds outside text or was heard in PC audio, ADR 0033: refused from PC audio, and its result tells the model that a serious action is refused when the job runs), `schedule_list` (a read) and `schedule_cancel` (a number or all); `JobStore`, the jobs file under a lock file, and `take_due`, which looks at the file at most once a second and only when it changed or a job's time came, and moves each due job on to its next time or removes it, noting it as due in that same write (a clock that was just set takes nothing at that look, `_was_set`, and the next look goes by it; of several times of a job that passed the latest is judged, `_latest_of`; a repeating job whose next time a wrong clock set too far off comes at its first time since the last look, `_comes_at`, how long ago that was being told by a clock that nobody sets, `boot_clock`); the first look of a service also gives what the one before took and did not end: what it held is done, and what it began is only told of; a job taken but not yet run (held while the owner dictates) can still be cancelled, noted as cancelled, and the voice runs one only if `begin` notes it started, in one locked step, which it does only while the latest result is `due` and of that very job and time: so a job that was cancelled is not run, nor one that two hold a second time, and one of which nothing is known, as when the file was removed meanwhile or a service before began it and never ended it, is only told of, and noted so, by the next write when the file cannot be read or written just then; the note that a job came due is therefore never dropped for its age or by the limit of 100; a file it could not read, or one of a newer version, is never written over, and `schedule_list` and `schedule_cancel` then say that nobody knows which jobs there are, and a damaged one is set aside as `.bad-<UTC time>`, and the new one starts with a reminder that says so, while a file with a damaged entry is copied so and the entry left out; each job keeps where its request came from (`foreign`, `outside`, from `current_request`), which the voice loop runs it with (`Agent.handle(steered_by=…)`); `Due.missed` and the late rules; `reminder_words`; `JobStore.note` and `listing`, each job's latest result (`Ran`: due, missed, started, completed, stopped, declined, failed or cancelled), kept beside the jobs while the job is listed and a day after, which `schedule_list` reads.

**Must not.** Say a job, or run one; the voice loop does both. Write a systemd unit or a cron line.

### `rustschedule.py`

**Owns.** `RustScheduleOps` and `RustJobStore`: the three tools, and what the voice service takes, begins and notes, by the program `jarvis-tools` (`host-rs/schedule/`) when `[tools] schedule` is `rust` (`schedule_ops` and `job_store` choose). The program reads and changes the same file under the same lock (`schedule.json.lock`, `flock`), replaces it whole, and gives a job out only after the write that takes it, so a job is given out once, whichever side asks. Each call tells it the file, how long to wait for the lock, until when it may still change something, both clocks in a test, for a tool also whose request it is, and what the store knows besides the file (`JobStore.memory`), which comes back in each answer and is kept here (`JobStore.remember`); so the program keeps nothing between two calls, and either side can do the next one. It refuses by itself a request to act later that is not the owner's. Python does a call that the program did not take. One whose answer was lost is not done again (`UncertainOutcomeError`): when that was a look for due jobs, Python makes the next look, as the program may fail each time, and gives again all that came due and has not begun, and `begin` lets each run once; when it was `begin`, the job is told of and noted as stopped by the next write; when the program had set a damaged file aside, the next look says so. A program that hangs costs the voice service at most 3 s at a look and 10 s as a job begins, and a lock that another holds 0.5 s (`BusyError`); it then goes on listening and asks again after 10 s, so what is due is said late and not lost. The program is one of its own, as one that does not answer is ended with all that it runs. When to look stays with `JobStore.may_be_due`.

**Must not.** Add, cancel or take in Python what the program may have done.

### `about.py`

**Owns.** `AboutOps`: `about_jarvis` (what Jarvis is and how it is set up, worked out from the config and Strata's run config, and whether T3 Code is installed, by a path and folder lookup that runs nothing; plain facts first, with the voice by its plain name, then a details block of paths, a port, setting names, the licence and a link, which the model gives only if asked) and `read_jarvis_file` (one of `jarvis_files`, a fixed list of its own configuration files, or one `[section]` of it, cut to the channel's room; its `file` argument is an enum of the files set up that the boundary does not refuse, the tool is not offered when none is, a section the file lacks is answered with the sections it has, and `about_jarvis` names the same files): resolved through links, refused when the `[files]` boundary keeps it private (`Boundary.secret`), opened without following a last link, regular files only, values under secret-looking names hidden (`hide_secrets`: names glued or in the singular or plural, every assignment on a line, inline tables, JSON on one line, a flag's value, a value over several lines), returned as `file` text. Both are reads.

**Must not.** Take a path from the model, read the state folder, or change a configuration file.

### `rustabout.py`

**Owns.** `about_ops`, which gives the two operations as `[tools] about` says, and `RustAboutOps`: the same answered by `jarvis-tools` (`host-rs/tools-about`). Python says what Jarvis goes by now, its folders and the `[files]` boundary; the program knows which files there are and works out what is told. Which file names are offered to the model stays in `about.py`. What the program does not answer Python does, for both operations only read. The words are in `contracts/about.json` for both.

**Must not.** Send the program a file to open, or for a request of Jarvis Web anything but the name, the version and the context window.

### `calc.py`

**Owns.** `calculate`: works out an arithmetic expression exactly (fractions built from the digits as written, a few functions and constants; a sin, cos or tan within a few ulps of a whole number is that number, and `tan` at a right angle is undefined) from Python's syntax tree, with every step bounded. A sum whose numbers no one gave the model is refused once, with a note that shows no number and says to call again if the owner said them in words or showed them in a picture (#89): `prepare` reads the operands with the calculator's own parser (`operands`: `max(123,456)` is 123 and 456, `0xFF` is 255, `1e3` is 1000), and an operand with 3 or more significant digits once trailing zeros are dropped (365, 1024, 12345; not 100, 250, 3600 or 0.5) must be in a source (`numbersource.py`), else the sum is refused once per request and expression, however it is spelled. The same sum made again in a later message of the model runs, so numbers said in words still work; written twice in one message it is refused twice, and the agent does not count either as a repeat (`OperationNudgeError`; any other refused call keeps the one retry the repeat guard gives it). A request remembers 64 refusals and forgets none: a new sum after that runs unchecked, so a retry always can. A number is read as the calculator reads it (`.125`, `0.125` and `0,125` are the decimal alone, not also 125; `0xFF` is 255), a run of digits too long to keep is skipped, and a literal too long for Python to write out is keyed by its text. A `calculate` result is a source by its answer only (`Operation.answer_of`), never by the expression it repeats.

**Must not.** Run the text, read a name it does not list, or work out a sum without a bound.

### `rustcalc.py`

**Owns.** `calculator`: `calculate` as `[tools] calculate` chooses. With `rust`, `jarvis-tools` works each sum out with the calculator of the terminal client and of the engine (`cli-rs/local/src/calc.rs`). The operation, the check of the numbers and the marks between thousands stay in `calc.py`, and so does the sum itself when no answer comes. `contracts/cases/sums.json` holds both calculators to the same answers.

**Must not.** Work a sum out again that the program refused.

### `sysinfo.py`

**Owns.** `Sampler`: the CPU's busy share and temperature, memory, and the biggest graphics card's load, VRAM and temperature, read from `/proc` and `/sys`.

**Must not.** Start a program or fail on a missing file; a figure it cannot read is left out.

### `activity.py`

**Owns.** `AuditTail` (follows the audit log) and how the chat window shows each event: its kind, words (a request and a reply whole, a step on one line), a quiet note, whether it belongs to the step above, the verbosity that shows it, and what the working line says (while the model writes, what it writes and roughly how many tokens at what speed, in parts: `progress_parts`, from the agent's `Progress` hook, and as one line of words for T3 Code: `progress_label`), and the step the request is on with its last action (`working_line`, in parts for the second row of the chat's line, which `chat/widgets.py` fits to the width). `VOICE_VIA`, the `via` tag of the voice service's audit events.

**Must not.** Write the log.

### `addresses.py`

**Owns.** Which web addresses the config may name: this PC (`local_url`), the owner's model server (`remote_url`) and speech server (`speech_server_url`), and whether a name leads only to private addresses when it is used (`private_endpoint`).

**Must not.** Connect to anything, or look a name up when the config is read.

### `config_migrate.py`

**Owns.** The ordered steps that bring a config file from any past `schema_version` to the current one, run by `config.load` in memory; `SCHEMA_VERSION` is one more than the number of steps, and `tests/fixtures/config/v<N>.toml` keeps a file of each past version loading.

**Must not.** Change what a key means without a step, or refuse a file only because it is older.

### `config.py`

**Owns.** `config.toml`: a validated, versioned pydantic schema. A save over a file of an older version keeps it once as `config.toml.v<N>.bak`; `jarvisctl update` saves the migrated file as its last step, once the restarted services answer (`finish_update`'s ready phase), so a rollback never meets it. `save(config, base=...)` writes only what the caller changed from `base`, on top of the file as it is now, with the read and the write under one lock (`.config.toml.lock` beside the file), so two commands saving at once keep each other's changes (a consent switch is never undone by a speed change).

**Must not.** Accept an unknown key or a value with a control character, or save a whole snapshot over a file another command may have changed.

### `voiceconfig.py`

**Owns.** The immutable settings for local BlueTTS and Pocket TTS voices, including voice names, file paths and synthesis overrides.

**Must not.** Load voice files or models while validating settings.

### `config_merge.py`

**Owns.** How a save writes onto the TOML file (`merge_toml`: only what differs, a key back at its default taken out, comments kept) and what a save with a `base` takes onto the file as it is now (`changed_since`, `changed_entries`: only what the caller changed).

**Must not.** Know `Config` or read or write a file: `config.save` does both.

### `config_webchat.py`

The `[webchat]` section: which server holds Jarvis Web's address (ADR 0070).

### `config_testers.py`

**Owns.** The `[testers]` configuration models (`TierLimits`, `TestersConfig`): each tier's five-hour and weekly token limits, reply cap, warning threshold and cached-token weight (ADR 0061).

**Must not.** Read or write files, or hold account state or secrets.

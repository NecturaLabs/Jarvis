# Architecture

The decisions behind Jarvis are in [plan.md](plan.md) and the [ADRs](adr/). The voice service
owns the microphone. Strata serves the local model, and typed operations pass through policy.

```text
 jarvis.service (jarvis run)                          jarvis-strata.service
 ┌──────────────────────────────────────────┐        ┌──────────────────────┐
 │ audio/    pw-record ─▶ wake ─▶ VAD       │        │ strata serve         │
 │ voice/    VoiceLoop (main thread)        │  HTTP  │ 127.0.0.1, API key,  │
 │    │  voxtype transcribe (child process) │ ─────▶ │ lazy load, idle      │
 │    ▼                                     │ 127.0.0.1  unload            │
 │ agent/    Agent ─▶ policy.py ─▶ Registry │        └──────────────────────┘
 │    │          shortcuts.py (no model)    │
 │    ▼                                     │        Spotify Web API (HTTPS)
 │ spotify/ops.py ─▶ spotify/api.py ────────┼──────▶ and the Spotify app
 │ web/ops.py ─▶ web/searxng.py ────────────┼──────▶ SearXNG container, 127.0.0.1:8888
 │    ├─▶ web/openmeteo.py, web/arctic.py ──┼──────▶ Open-Meteo, Arctic Shift (HTTPS)
 │    ├─▶ web/page.py ─▶ web/guard.py ──────┼──────▶ public web pages only
 │    └─▶ web/browserops.py, web/browser.py│
 │         agent-browser, headless Chrome    │
 │           └─▶ web/proxy.py on loopback ───┼──────▶ public web pages only
 │    audit.py ─▶ audit.jsonl               │
 │ audio/    Speaker ─▶ pw-play             │
 └──────────────────────────────────────────┘
```

In remote mode the HTTP arrow leads to the owner's Strata backend, often over an SSH
tunnel. The client still owns wake, speech-to-text, the agent loop, policy, tools, audit and
speech. It sends a bearer key and the model's whole input, tool results and pictures included. Backend-only setup installs the Strata unit under the user's `default.target`.
The remote voice unit does not depend on Strata. See
[ADR 0020](adr/0020-model-on-another-machine.md) and [privacy.md](privacy.md).

## Modules

Paths are under `src/jarvis/`. Each row: what a module owns and must not do; sections link detail.

### Voice pipeline

Detail: [Voice and audio](reference/voice-and-audio.md).

| Module | Owns | Must not |
|---|---|---|
| `voice/loop.py`, `voice/speakable.py`, `voice/constants.py`, `voice/parts.py`, `voice/capture.py`, `voice/base.py`, `voice/hearing.py`, `voice/watch.py`, `voice/speech.py`, `voice/acknowledge.py`, `voice/acklines.py`, `voice/request.py`, `voice/steer.py`, `voice/serve.py`, `voice/pc.py`, `voice/due.py`, `voice/screens.py` | `VoiceLoop`, layers `base` to `loop`: the voice states and steering; acknowledgements; PC audio; due jobs; screen watches; `speakable`. | Decide what an operation may do; touch a device directly. |
| `audio/speaker.py`, `audio/base.py`, `audio/graph.py`, `audio/mic.py`, `audio/apps.py`, `audio/wake.py`, `audio/vad.py`, `audio/warm.py`, `audio/stt.py`, `audio/textlang.py` | Mic, app capture, wake words, VAD, Voxtype runs, status, the speaker, its queue. | Edit Voxtype's config or drive its daemon. |
| `azure_wake_helper.py` | The separate Azure keyword program: audio in, `wake` out (ADR 0010). | Import Jarvis or be imported; use the network. |
| `echo.py` | `echo_of`: whether a microphone request is PC audio the speakers played; `PcEcho`, the last 10 s of PC audio in RAM (#86). | Keep audio beyond the ring, or write or transcribe it. |
| `wakeclips.py`, `voicelibrary.py` | Off by default: microphone wake clips (ADR 0038); every request, for training (ADR 0044). | Hold up the voice loop; clip PC audio. |
| `espeak.py` | espeak-ng from the Piper wheel: phonemes for Kokoro and how a name sounds. | Call espeak without Piper's lock. |
| `kokoro.py`, `wordtimes.py`, `bluetts.py`, `vendor/renikud_onnx.py` | Kokoro (timed) and BlueTTS v3 ONNX speech (RenikudPlus G2P). | Play audio; download. |
| `phonemes.py` | The table from espeak's phonemes to Kokoro's. | Import beyond the standard library. |
| `speechtest.py` | `jarvis speech-test`: record, score and compare a private speech set. | Open the mic or run Voxtype itself; send anything. |
| `levels.py` | The sound levels of one capture, logged before transcribing. | Keep or log the sound. |
| `sentences.py` | Where a reply's sentences and first clause end, so speech starts early. | Decide what may be spoken. |
| `replyguard.py` | `trimmed`: drops stock openers and closing offers from a reply. | Decide what a request means; change a reply's middle. |
| `models.py` | The pinned sha256 of each model file, for `jarvis doctor`. | Download, or fail a request over a digest. |

### Singing

Detail: [Voice and audio](reference/voice-and-audio.md).

| Module | Owns | Must not |
|---|---|---|
| `sing/score.py` | The score the model writes for `sing`, checked. | Hold a song of its own. |
| `sing/psola.py` | `PsolaSinger`: Kokoro speech stretched to the notes. | Play sound; run more than Praat. |
| `sing/arpabet.py` | A word's ARPAbet phones for SoulX-Singer. | Guess from spelling. |
| `sing/soulx.py` | `SoulxSinger`: the pinned runner bundle, checked before each song. | Download; keep a process; run on CPU. |
| `sing/budget.py` | `Budget`: what one song may spend. | Hold state. |
| `sing/engines.py` | Which singer `[sing] engine` makes, and doctor's checks. | Load before the first song. |
| `sing/ops.py` | `SingOps`: the `sing` operation. | Play sound itself. |
| `sing/handover.py` | A chat's song as a private WAV. | Play sound. |

### Agent and policy

Detail: [Agent, policy and Spotify](reference/agent-and-policy.md).

| Module | Owns | Must not |
|---|---|---|
| `agent/loop.py`, `agent/constants.py`, `agent/claims.py`, `agent/hooks.py`, `agent/content.py`, `agent/limits.py`, `agent/stream.py`, `agent/turn.py`, `agent/endings.py`, `agent/base.py`, `agent/memory.py`, `agent/usage.py`, `agent/words.py`, `agent/gate.py`, `agent/calls.py`, `agent/steps.py`, `agent/narration.py` | `Agent`: one request into bounded model and tool calls, each call run or refused, never asked about (ADR 0041). | Run a refused operation or more side effects than allowed. |
| `clock.py` | `boot_clock`: time that keeps running while the PC sleeps. | Let a wait outlast its time by a suspend. |
| `policy.py`, `grounding.py` | `Origin`, `OpClass`, `decide`; whether a target came from outside text (ADR 0042). | Do I/O; let outside text lower a class. |
| `operations.py` | `Operation`, `Registry`, argument validation and the call path's checks. | Accept an unknown argument or operation. |
| `numbersource.py` | `Sources`: the numbers someone gave the model, so a sum on invented ones is nudged (#89). | Open the gate at a cap; count a call's own arguments. |
| `ratelimit.py` | `ActionRate`: the cap on side effects in a window, kept in `actions.json`. | Lift the cap; block forever on its lock. |
| `shortcuts.py` | Plain spoken commands matched to one call without the model. | Guess; take a new phrasing (ADR 0013). |
| `audit.py` | `AuditLog`: append-only JSONL, 0600, rotated, locked across processes. | Fail or stall the caller on a write. |
| `app.py`, `personaprompt.py` | `build`: the model client, operations, prompt (persona lines: `personaprompt`), audit log, agent. | Hold state beyond what it returns. |
| `noaction.py` | `no_action`: an answer without a tool. | Act on anything. |
| `prompts/core.md`, `prompts/voice.md`, `prompts/chat.md` | The shipped system prompt, core then per channel. | Be the only guard. |
| `prompts/skills/*.md`, `skills.py` | Shipped and owner skills: listed, read on request. | Read other files; widen an operation. |
| `plugins.py` | Plugin marketplace skills as `plugin:skill` (ADR 0027). | Read a plugin's code, hooks or servers; start anything. |
| `pluginsync.py` | Git for plugins and `jarvis plugins`: clone, hold, review, update. | Run downloaded code; fetch with no plugin enabled. |
| `pluginheads.py` | The record of when each plugin commit was first seen and accepted. | Trust a commit's own date or a foreign record. |
| `toolgroups.py`, `router.py` | The tool router: every operation in one group, groups opened on request (ADR 0022). | Match the owner's words; run a tool. |
| `osskills.py` | Omarchy's agent guides: listed and read safely. | Follow a link; run a guide's commands. |
| `memory.py` | `Conversation`: turns and summary in a token budget, saved and loaded. | Decide what is trusted. |

### Operations and Spotify

Detail: [Agent, policy and Spotify](reference/agent-and-policy.md).

| Module | Owns | Must not |
|---|---|---|
| `spotify/ops.py` | `SpotifyOps`: the `spotify_*` operations. | Call Spotify but through `spotify/api.py`. |
| `spotify/api.py` | The Web API client: retries and rate limits. | Replay a request of unknown outcome. |
| `spotify/auth.py` | The PKCE login on loopback and `TokenStore`. | Use a client secret; listen beyond `127.0.0.1`. |
| `spotify/errors.py` | `SpotifyError` and friends, with their words' origin. | Mark Spotify's text trusted. |

### The time, weather, web and Reddit

Detail: [The time, weather, web and Reddit](reference/web-tools.md).

| Module | Owns | Must not |
|---|---|---|
| `web/zones.py` | A country's clocks from the PC's zone files. | Send anything off the PC. |
| `web/regions.py` | States and provinces, their main city and zone. | Send anything off the PC. |
| `web/ops.py`, `web/found.py`, `web/forecast.py` | `WebOps`: time, weather, web and Reddit look-ups. | Open what no search returned; trust outside text. |
| `web/guard.py` | `public_client`: only public addresses on ports 80 and 443. | Follow redirects itself; use an environment proxy. |
| `web/page.py`, `web/structured.py` | `PageReader`: checked hops, capped and timed. | Read past cap or deadline. |
| `web/proxy.py` | `EgressProxy`: the browser's only way out, public hosts only. | Reach this PC or the home network. |
| `web/browser.py` | `Browser`: one headless agent-browser session. | Run page scripts, download, or type a password. |
| `web/browserops.py` | The `browser_*` tools: open, act, screenshot, preview. | Open an address `web_read` would not. |
| `web/preview.py` | `FolderServer`: one project folder served on loopback. | Serve outside the folder. |
| `web/searxng.py`, `web/outgoing.py`, `web/passages.py` | SearXNG; what a query carries; best parts of a page. | Reach beyond `research.searxng_url`. |
| `web/openmeteo.py` | Open-Meteo lookups, numbers and fixed fields only. | Return free text. |
| `web/arctic.py` | The Arctic Shift archive: posts and top comments. | Ask for odd ids. |
| `media/download.py` | `media_download`: yt-dlp through its own `EgressProxy`. | Take an address the owner did not give. |

### Services and CLI

Detail: [Services, CLI and front ends](reference/services-and-cli.md).

| Module | Owns | Must not |
|---|---|---|
| `toolswitch.py` | Each tool's on/off setting for `jarvis tools` and the chat. | Switch off how Jarvis answers. |
| `cli/entry.py`, `cli/common.py`, `cli/units.py`, `cli/shared.py`, `cli/parser.py`, `cli/setup.py`, `cli/doctor.py`, `cli/lifecycle.py`, `cli/settings.py`, `cli/status.py`, `cli/frontends.py`, `cli/run.py`, `cli/speech.py`, `cli/say.py`, `cli/data.py`, `cli/uninstall.py` | The `jarvis` command and the voice service's wiring, one module per group of commands. | Hold logic tests need elsewhere. |
| `cliout.py` | How commands print: checks, notes, colour, the agent format. | Decide what a command checks. |
| `logview.py`, `logfiles.py` | The live journal view; the JSON log files, 3 days. | Read the journal; run a timer. |
| `ramguard.py` | Whether the model fits in free RAM; the unit's start check. | Start, stop or load anything. |
| `services.py` | The Strata profile and the two user units, written. | Write a control character or relative path into a unit. |
| `install.sh` and `tools/get_models.py` | The installer and the verified model downloader. | Run a package manager; replace a user's model. |
| `update.py`, `installed.py` | `jarvis update`: fast-forward, check, roll back; the record. | Cut a request; overwrite edits; start stopped services. |
| `strataupdate.py` | Keeping local Strata current with its own commands (ADR 0032). | Touch a remote Strata or remove the engine in use. |
| `strataguard.py` | `Keeper`: restarts a failed local model server, backing off. | Run `systemctl` itself; decide whether the model fits. |
| `loadbar.py` | The progress line while the model loads. | Read the journal; guess an unmeasured time. |
| `modes.py` | Coding mode: the saved mode and the switch (ADR 0017). | Run `systemctl` itself or two model servers. |
| `efforts.py` | Jarvis's efforts sent as the model's own (#158). | Name a model. |
| `control.py` | The control socket of `jarvis run`, same-user peers only. | Take a command outside its list. |
| `recording.py` | `voice_record`: keeps Jarvis's own speech on request. | Record the mic or PC audio. |
| `rvc.py` | Optional speech conversion of synthesized PCM. | Choose text; listen; train. |
| `rvc_worker.py` | The RVC program `rvc.py` runs in the RVC WebUI's own Python. | Import Jarvis or be imported by it. |
| `voices.py`, `voicefallback.py` | Voice catalogue (`jarvis voice`) and language fallback. | List missing voices; play audio. |
| `session.py` | `Session`: one conversation shared by voice and chat (ADR 0035). | Write PC-audio requests, `ask` or ACP turns. |
| `speechlang.py`, `languages.py` | The language of each piece of a reply; the languages heard and spoken. | Speak a language Kokoro lacks. |
| `persona.py` | `set_persona` and `PersonaStore`: the style and language kept. | Change a tool, rule or class. |
| `notes.py` | `remember` and `NotesStore`: the standing instructions the owner asked to keep. | Keep anything else; change a rule. |
| `longterm/cli.py` | `jarvis memory`: list, search, correct and forget memories. | Forget without the owner's yes or `--yes`; print a memory into the audit log. |
| `longterm/ops.py` | `memory_save`, `memory_search`, `memory_forget`, and each request's recall. | Serve a request that is not the owner's own; return a memory as instructions. |
| `longterm/store.py` | `MemoryStore`: long-term memory in a private SQLite file (ADR 0040). | Keep a secret; drop a memory the owner did not ask to drop; load a model. |
| `longterm/words.py` | Grammar words left out when memories are ranked. | Read or route a request. |
| `owner.py` | `set_owner_details` and `OwnerDetails`: the owner's details in `[owner]`, read into each request. | Change any other setting. |
| `transcript.py` | `Transcript`: each session whole in JSON Lines; `search_transcripts` (ADR 0036). | Send it anywhere; read the session in progress back. |
| `handoff.py` | `chat_hand_off`: the owner's words to the open chat (ADR 0028). | Send words the model wrote. |
| `announce.py` | `Hub` and `publish`: what Jarvis says on its own, to every front end. | Notify the desktop; write to disk. |
| `t3push.py` | `T3Push`: announcements into T3 Code through `t3`. | Run more than `t3` with fixed arguments. |
| `acp.py` | `jarvis acp`: Jarvis as an ACP agent on stdio (ADR 0023). | Write non-protocol output; make a second agent. |
| `acpstore.py` | The folder of kept ACP sessions: lock, forget, prune, expire. | Import the server; write a conversation. |
| `todos.py` | `todo_write`: the chat conversation's todo list. | Reach the agent or model. |
| `askowner.py` | `ask_owner` and `Questions`: one open question (ADR 0026). | Stand as permission for an action. |
| `model.py` | `StrataModel`: the chat client, status, load, warm, unload. | Generate tokens for health; reach beyond Strata. |
| `schedule.py` | `ScheduleOps`: reminders and scheduled requests. | Say or run a job; write a unit or cron line. |
| `about.py` | `about_jarvis`: how Jarvis is set up. | Take a path from the model; change config. |
| `calc.py` | `calculate`: exact arithmetic. | Run the text; compute without a bound. |
| `sysinfo.py` | `Sampler`: CPU, memory and GPU readings. | Start a program. |
| `activity.py` | `AuditTail` and how the chat shows each event. | Write the log. |
| `config_migrate.py` | The steps that bring a config to the current schema. | Change a key's meaning without a step. |
| `config.py` | `config.toml`: the validated, versioned schema and saves. | Accept an unknown key; save a stale snapshot. |
| `filedefaults.py` | The file-access defaults: desktop settings read by default, system folders, the deny-entry form. | Read or write a file. |

### The chat window

Detail: [The chat window](reference/chat.md).

| Module | Owns | Must not |
|---|---|---|
| `chat/app.py`, `chat/services.py`, `chat/configrows.py`, `chat/base.py`, `chat/feed.py`, `chat/status.py`, `chat/configure.py`, `chat/asking.py`, `chat/requests.py`, `chat/prompt.py`, `chat/slash.py`, `chat/reveal.py` | The Textual window for `jarvis chat`: layers from `base` up to `ChatApp`, what it is given (`services`), its `/config` rows (`configrows`), a reply typed out (`reveal`). | Trust log text. |
| `chat/commands.py` | The slash commands and their suggestions. | Run anything. |
| `chat/archive.py` | `ChatArchive`: kept conversations. | Load into the model; keep more than `archive_keep`. |
| `chat/clipboard.py` | `read`: what Ctrl+V pastes, through `wl-paste`. | Pass an offered type on unchecked. |
| `chat/project.py` | `ProjectLine`: coding mode's footer line, its branch's CI state and test count. | Run anything but `git` and `gh` with fixed arguments. |
| `chat/settings.py` | The `/config` screen. | Save anything itself. |
| `chat/history.py` | `InputHistory`: lines ↑ brings back. | Keep more than `chat.history_size`. |
| `chat/widgets.py` | The window's pieces: requests, replies, steps. | Draw outside the terminal's colours. |

### PC operations

Detail: [PC operations](reference/pc-tools.md).

| Module | Owns | Must not |
|---|---|---|
| `pc/workspace.py` | Jarvis's own folder and the record of files it made (ADR 0025). | Take a file it did not make. |
| `pc/files.py` | `Boundary` and the file operations. | Go outside the roots or follow a link. |
| `pc/hyprland.py` | Hyprland's socket: clients, monitors, dispatch. | Start a program; wait without a timeout. |
| `pc/apps.py` | `open_app`: one program from `[apps]` or installed. `open_url`: one web address in the owner's default browser. | Start an unlisted program; pick a workspace; open an address `WebOps.admit` refuses. |
| `pc/desktopapps.py` | The installed programs from desktop entries. | Run an entry's `Exec` line. |
| `pc/spawned.py` | `CallerSpawns`: what PC-audio requests opened. | Hold what the owner opened. |
| `pc/windows.py` | `pc_windows` and the window actions. | Act on an unlisted window or a fullscreen game. |
| `pc/screenshot.py` | `pc_screenshot` through `grim`. | Move, focus or resize anything. |
| `pc/watch.py` | `pc_watch`: a screen condition watched. | Act, run a tool or keep a picture. |
| `pc/processes.py` | `find_processes` and `stop_process`. | Stop by name or pattern. |
| `pc/shell.py` | `pc_shell`, in a limited user scope. | Run a command the owner did not say, or a serious one for anyone else. |
| `pc/serious.py` | `serious_command`: why a shell command is serious. | Be the boundary. |
| `pc/coding_shell.py` | `run_command` in a `bwrap` sandbox. | Write outside the project; leave a process. |
| `pc/background.py` | Commands `run_command` keeps running (servers): each recorded with its scope and PID, ended by that scope, or at once if it listens off this PC. | Stop anything but its own scope; leave a server reachable from the network. |
| `pc/ownerrequest.py` | `refuse_unless_owner`: the one owner-only refusal. | Run for a request not the owner's. |
| `pc/power.py` | `pc_power`: suspend, restart, shut down, cancel. | Act from PC audio or a scheduled request. |
| `pc/stats.py` | `pc_stats`: what is near its limit, then specs. | Start a program. |
| `pc/volume.py` | `pc_volume`: the default output's volume. | Change one program's volume. |
| `pc/hearing.py` | `pc_audio_listen` and the PC-audio grant. | Open its own capture; write audio. |
| `pc/media.py` | `pc_media`: other MPRIS players. | Open a player; seek. |
| `pc/regexwork.py` | Regular expressions for `search_files`, matched in a child process with a deadline. | Read a file or take other input. |

### Support

Detail: [Support, threads and state](reference/support-and-state.md).

| Module | Owns | Must not |
|---|---|---|
| `paths.py` | XDG paths. | |
| `webchat/`: `__main__.py`, `server.py`, `transport.py`, `auth.py`, `chat.py`, `titles.py`, `store.py`, `web_state.py`, `memories.py` | Chat and sign-in | [Web chat](web-chat.md) |
| `webchat/`: `sandbox.py`, `worker.py`, `steering.py`, `steps.py`, `workspaces.py`, `shell.py`, `seccomp.py`, `usrview.py`, `profile.py` | Isolated workers | |
| `webchat/`: `speech.py`, `images.py`, `reply_images.py`, `terms.py`, `hardware.py`, `coldstore.py` | Speech, images, terms, cold chats. | |
| `profiles.py`, `profileops.py`, `cli/profile.py` | Live or sandbox: the choice, `switch_profile`, `jarvis profile`. | Switch for PC audio. |
| `files.py`, `textfiles.py` | Atomic writes and text decoding. | |
| `pictures.py` | `Picture` and `prepare`: decoded safely, shrunk. | |
| `redact.py` | `redact`: token-shaped secrets masked in the audit log. | Mask what the model reads. |
| `secretfile.py` | `write_private` and `read_private`: 0600 files, no links. | |
| `statefile.py` | `StateFile`: JSON state files with a version; bad ones set aside. | |
| `privacy.py` | What Jarvis keeps: narrowing modes and expiry. | |
| `jsonutil.py` | `obj` and `objs`: typed JSON from outside. | |
| `wording.py` | The one shape of a refused or failed tool result. | |

## The voice loop

One thread owns the mic (`IDLE`, `CAPTURE`, `TRANSCRIBE`, `THINK`, `SPEAK`, `FOLLOW_UP`); see [the voice loop](reference/voice-and-audio.md#the-voice-loop).

## One request, from wake word to spoken reply

Wake word, capture, transcription, model and policy-checked tools, then speech per sentence: [one request](reference/voice-and-audio.md#one-request-from-wake-word-to-spoken-reply).

## Threads and processes

Short-lived threads speak, watch barge-in, warm models, transcribe early and run look-ups; Voxtype, PipeWire and Strata are separate processes: [threads and processes](reference/support-and-state.md#threads-and-processes).

## Voice and chat as two channels

Voice and chat share one agent design; with `[channels] shared` they share a conversation (ADR 0028, ADR 0035): [two channels](reference/support-and-state.md#voice-and-chat-as-two-channels).

## Where state lives

`paths.py` alone knows the folders: config in `~/.config/jarvis/`, state in `~/.local/state/jarvis/`, models in `data_dir` (the sandbox's in them). JSON state goes through `statefile.py`; each file and its version: [where state lives](reference/support-and-state.md#where-state-lives).

## Security-sensitive code

AGENTS.md ("Boundaries") names the security-sensitive areas, and
[`.github/CODEOWNERS`](../.github/CODEOWNERS) lists most of their files by path (a catch-all
covers the rest). The code:

- the policy engine: `policy.py`, `operations.py`, `shortcuts.py`, `ratelimit.py` and the call path
  in `agent/`;
- the refusals that stand in for asking (ADR 0041): the PC-audio grant and the serious check in
  `agent/`, `pc/serious.py` and each operation's `serious`;
- the audit log: `audit.py`, `redact.py` (secret masking) and the export `archivezip.py`;
- the Spotify OAuth flow and token files: `spotify/`, `secretfile.py`;
- the units and the config that become systemd lines: `services.py`, `config.py`;
- the system prompt: `prompts/core.md`;
- the web tools: `web/`, above all `web/guard.py`, `web/page.py`, `web/proxy.py`, `web/browser.py` and
  `web/browserops.py`, and downloads, `media/`;
- the PC-operation tools: `pc/`, above all `pc/files.py`, `pc/processes.py` and `pc/shell.py`;
- pictures: `pictures.py`, decoding picture bytes anyone may have made, and `chat/clipboard.py`,
  which starts `wl-paste`.
- the remembered conversation and its provenance marks: `memory.py`, and the chat's archive of it with
  your private data, `chat/archive.py`;
- the chat window, able to turn PC audio's requests on: `chat/app.py` and `chat/settings.py`.
- the owner's answers, never standing as permission: `askowner.py` and the notice path in `agent/` (`Hooks.notices`).

Report a vulnerability as [SECURITY.md](../SECURITY.md) says.

# Architecture

[Plan](plan.md) and [ADRs](adr/). Policy gates typed operations.

```text
 jarvis.service (jarvisctl run)                          jarvis-strata.service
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
 │           └─▶ web/proxy.py on loopback ───┼──────▶ public web pages only
 │    audit.py ─▶ audit.jsonl               │
 │ audio/    Speaker ─▶ pw-play             │
 └──────────────────────────────────────────┘
```

Remote clients run wake, agent, policy, tools, audit and speech. They send a key,
inputs, tool results and images to Strata. Setup uses
`default.target`.
See [0020](adr/0020-model-on-another-machine.md) and [privacy.md](privacy.md).

## Modules

Paths are relative to either Python package.

- `contracts/` holds once what client, host and page share (ADR 0068).
- [`cli-rs/`](../cli-rs/README.md) is the Rust terminal client ([0065](adr/0065-native-client.md)). Its agent is
  [`engine/`](../cli-rs/engine/README.md). [`process/`](../cli-rs/process/README.md) runs that for
  Jarvis Web and the voice if set ([0073](adr/0073-jarvis-web-on-the-rust-engine.md)).
- [`host-rs/`](../host-rs/README.md) has `jarvis-web` for Jarvis Web's address
  (ADR 0070), `jarvis-tools` for tools (ADR 0072).
- `client/` has the document tools: `document_tools.py`, `documents.py`, `document_create.py`,
  `forms.py`, `pdf.py` and `office.py`. `client/research.py` lists a gateway's web lookups.
- `cli/webchat_cmd.py` manages the host. `webchat/gateway_spotify.py`, `gateway_research.py` and
  `gateway_voice.py` serve devices. `wake_listen.py` detects wake words (ADR 0062). With `jarvis-web`
  running, `front_speech.py` gives it the models for the devices' voice (ADR 0070).

### Voice pipeline

See [Voice and audio](reference/voice-and-audio.md).

| Module | Owns | Must not |
|---|---|---|
| `voice/`: `loop.py`, `constants.py`, `parts.py`, `capture.py`, `base.py`, `hearing.py`, `watch.py`, `speech.py`, `acknowledge.py`, `acklines.py`, `request.py`, `steer.py`, `serve.py`, `pc.py`, `due.py`, `screens.py` | `VoiceLoop` in layers: states, steering, acks, PC audio, due jobs, screen watch | Decide what an operation may do; touch a device directly. |
| `audio/`: `speaker.py`, `base.py`, `graph.py`, `mic.py`, `apps.py`, `wake.py`, `vad.py`, `warm.py`, `cardroom.py`, `stt.py`, `speechserver.py`, `textlang.py`, `clean.py`, `fbank.py`; `audioerror.py` | Mic, app capture, wake words, VAD, denoising, speech-to-text, speaker. | Edit Voxtype's config or drive its daemon. |
| `azure_wake_helper.py` | The Azure keyword program: audio in, `wake` out (ADR 0010). | Import Jarvis or be imported; use the network. |
| `echo.py` | Whether a microphone request is PC audio the speakers played; its last 10 s in RAM (#86). | Write or transcribe audio. |
| `wakeclips.py`, `voicelibrary.py` | If set: wake clips (ADR 0038), requests (ADR 0044). | Hold up the voice loop; clip PC audio. |
| `espeak.py` | espeak-ng: phonemes for Kokoro, how a name sounds. | Call espeak without Piper's lock. |
| `kokoro.py`, `wordtimes.py`, `bluetts.py`, `pockettts.py`, `pocket_tone.py`, `speakable.py`, `vendor/renikud_onnx.py`, `pcm.py` | Synthesis, voice EQ, sayable words. | Play audio; download. |
| `speechproc/`: `server.py`, `client.py`, `wire.py`, `engine.py`, `bank.py`, `turns.py`, `dictation.py`, `base.py`, `backend.py`, `remote.py` | The speech models, in place or in `jarvisctl speech` ([0069](adr/0069-one-speech-process.md)). | Log words; answer another user. |
| `cloning/`: `recordings.py`, `voice.py`, `pocket.py`, `judges.py`, `fit.py`, `say.py` | Makes voices (`tools/voice_clone.py`). | Be imported elsewhere. |
| `phonemes.py` | The table from espeak phonemes to Kokoro's. | Import beyond the standard library. |
| `speechtest.py` | `jarvisctl speech-test`: record, score and compare a private speech set. | Open the mic or run Voxtype itself; send anything. |
| `levels.py` | One capture's sound levels, logged before transcribing. | Keep or log the sound. |
| `sentences.py` | Where a reply's sentences and first clause end, so speech starts early. | Decide what may be spoken. |
| `replyguard.py` | `trimmed`: drops stock openers and closing offers from a reply. | Decide what a request means; change a reply's middle. |
| `models.py` | The pinned sha256 of each model file, for `jarvisctl doctor`. | Download, or fail a request over a digest. |

### Singing

See [Voice and audio](reference/voice-and-audio.md).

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

See [Agent, policy and Spotify](reference/agent-and-policy.md).

| Module | Owns | Must not |
|---|---|---|
| `agent/`: `loop.py`, `constants.py`, `claims.py`, `hooks.py`, `content.py`, `limits.py`, `stream.py`, `turn.py`, `endings.py`, `base.py`, `digest.py`, `memory.py`, `usage.py`, `words.py`, `longrun.py`, `gate.py`, `calls.py`, `steps.py`, `narration.py` | `Agent`: a request as model and tool calls, run or refused, never asked (ADR 0041) | Run a refused operation or exceed the side-effect cap. |
| `clock.py` | `boot_clock`: time that keeps running while the PC sleeps. | Let a wait outlast its time by a suspend. |
| `callgate.py`, `failures.py` | `CallGate`: what a call may do | Ask, or run a refused call. |
| `policy.py`, `grounding.py` | `Origin`, `OpClass`, `decide`; whether a target came from outside text (ADR 0042). | Do I/O; let outside text lower a class. |
| `operations.py` | `Operation`, `Registry`, argument validation and the call path's checks. | Accept an unknown argument or operation. |
| `numbersource.py` | `Sources`: numbers given to the model, so a sum on invented ones is nudged (#89). | Open the gate at a cap; count a call's own arguments. |
| `ratelimit.py` | `ActionRate`: the cap on side effects in a window, kept in `actions.json`. | Lift the cap; block forever on its lock. |
| `shortcuts.py` | Plain spoken commands matched to one call without the model. | Guess; take a new phrasing (ADR 0013). |
| `audit.py` | `AuditLog`: append-only JSONL, 0600, rotated, locked across processes. | Fail or stall the caller on a write. |
| `app.py`, `personaprompt.py` | `build`: the model client, operations, prompt (persona lines: `personaprompt`), audit log, agent. | Hold state beyond what it returns. |
| `noaction.py` | `no_action` carries plain replies. The client and Web can also reply directly on the first step. | Act on anything. |
| `prompts/core.md`, `prompts/voice.md`, `prompts/chat.md` | The shipped system prompt, core then per channel. | Be the only guard. |
| `prompts/skills/*.md`, `skills.py` | Shipped and owner skills: listed, read on request. | Read other files; widen an operation. |
| `plugins.py` | Plugin marketplace skills as `plugin:skill` (ADR 0027). | Read a plugin's code, hooks or servers; start anything. |
| `pluginsync.py`, `pluginchange.py` | Git for plugins and `jarvisctl plugins`: clone, hold, review, update. | Run downloaded code; fetch with no plugin enabled. |
| `pluginheads.py` | The record of when each plugin commit was first seen and accepted. | Trust a commit's own date or a foreign record. |
| `toolgroups.py`, `router.py` | The tool router: every operation in one group, groups opened on request (ADR 0022). | Match the owner's words; run a tool. |
| `osskills.py` | Omarchy's agent guides: listed and read safely. | Follow a link; run a guide's commands. |
| `memory.py` | `Conversation`: turns and summary in a token budget, saved and loaded. | Decide what is trusted. |

### Operations and Spotify

See [Agent, policy and Spotify](reference/agent-and-policy.md).

| Module | Owns | Must not |
|---|---|---|
| `spotify/ops.py`, `rustspotify.py` | `SpotifyOps`, the `spotify_*` operations. | Call Spotify but by `api.py` or Rust. |
| `spotify/api.py` | The Web API client: retries, limits. | Replay a request of unknown outcome. |
| `spotify/auth.py` | The PKCE login on loopback and `TokenStore`. | Use a client secret; listen beyond `127.0.0.1`. |
| `spotify/errors.py` | `SpotifyError` and friends, their words' origin. | Mark Spotify's text trusted. |

### The time, weather, web and Reddit

See [The time, weather, web and Reddit](reference/web-tools.md).

| Module | Owns | Must not |
|---|---|---|
| `web/zones.py`, `web/zonetimes.py` | Clocks, and web times on yours. | Send anything off the PC. |
| `web/regions.py` | States and provinces, their main city and zone. | Send anything off the PC. |
| `web/ops.py`, `web/found.py`, `web/forecast.py`, `web/seeing.py` | `WebOps`: time, weather, web, Reddit, pics | Open unlisted addresses; obey outside data |
| `web/guard.py` | `public_client`: only public addresses on ports 80 and 443. | Follow redirects itself; use an environment proxy. |
| `web/page.py`, `web/structured.py` | `PageReader`: checked hops, capped and timed. | Read past cap or deadline. |
| `web/proxy.py` | `EgressProxy`: the browser's only way out, public hosts only. | Reach this PC or the home network. |
| `web/browser.py` | `Browser`: one headless agent-browser session. | Run page scripts, download, or type a password. |
| `web/browserops.py` | The `browser_*` tools: open, act, screenshot, preview. | Open an address `web_read` would not. |
| `web/preview.py`, `web/inspection.py` | `FolderServer`: one project folder served on loopback. | Serve outside the folder. |
| `web/searxng.py`, `web/outgoing.py`, `web/passages.py` | SearXNG; what a query carries; best parts of a page. | Reach beyond `research.searxng_url`. |
| `web/openmeteo.py` | Open-Meteo lookups, numbers and fixed fields only. | Return free text. |
| `web/reddit.py`, `web/arctic.py` | Thread URLs, archived posts and top comments. | Request invalid post IDs. |
| `media/`: `download.py`, `watch.py`, `rustmedia.py` | Videos: yt-dlp proxied, FFmpeg offline | Reach what it may not |

### Services and CLI

See [Services, CLI and front ends](reference/services-and-cli.md).

| Module | Owns | Must not |
|---|---|---|
| `hostprogram.py`, `settingscheck.py`, `toolprogram.py`, `engineprogram.py`, `enginelink.py`, `web/rustclients.py` | Run them. | Pass the environment; retry a refusal. |
| `enginechoice.py`, `engineagent.py`, `enginegiven.py`, `enginecalls.py`, `enginetold.py`, `enginerequest.py` | The voice on the engine if set. | Act on its word alone. |
| `toolswitch.py` | Each tool's on/off setting for `jarvisctl tools` and the chat. | Switch off how Jarvis answers. |
| `cli/`: `start.py`, `entry.py`, `common.py`, `units.py`, `webchat_cmd.py`, `parser.py`, `setup.py`, `speechproc.py`, `doctor.py`, `lifecycle.py`, `settings.py`, `status.py`, `performance.py`, `frontends.py`, `run.py`, `speech.py`, `say.py`, `data.py`, `uninstall.py` | `jarvisctl` and the wiring. | Logic tests need elsewhere. |
| `cliout.py` | How commands print: checks, notes, colour, the agent format. | Decide what a command checks. |
| `logsetup.py`, `logview.py`, `logfiles.py`, `logline.py`, `logread.py`, `childlog.py`, `stratalog.py`, `steplog.py` | Logs. | Hold words. |
| `ramguard.py` | Whether the model fits in free RAM; start check. | Start, stop or load anything. |
| `services.py` | The Strata profile and the user units, written. | Write a control character or relative path into a unit. |
| `install.sh` and `tools/get_models.py` | The installer and verified model downloader. | Run a package manager; replace a user's model. |
| `update.py`, `installed.py` | `jarvisctl update`: fast-forward, check, roll back; record. | Cut a request; overwrite edits; start stopped services. |
| `programbuilds.py` | `host-rs/` builds (0077). | Skip the check. |
| `strataupdate.py` | Keeping local Strata current (0032). | Touch a remote Strata or remove the engine in use. |
| `strataguard.py` | `Keeper`: restarts a failed local model server, backing off. | Run `systemctl` itself; decide whether the model fits. |
| `loadbar.py` | The progress line while the model loads. | Read the journal; guess a time. |
| `modes.py`, `agentmodes.py`, `choices.py` | Desktop coding mode (ADR 0017). | Run `systemctl`; run two models. |
| `efforts.py` | Jarvis's efforts sent as the model's own (#158). | Name a model. |
| `control.py`, `mutes.py`, `unixsocket.py` | The control socket, same-user only; input mutes. | Take a command outside its list. |
| `recording.py` | `voice_record`: keeps Jarvis's own speech on request. | Record the mic or PC audio. |
| `rvc.py` | Optional speech conversion of synthesized PCM. | Choose text; listen; train. |
| `rvc_worker.py` | The RVC program `rvc.py` runs in the RVC WebUI's own Python. | Import Jarvis or be imported by it. |
| `voices.py`, `voicefallback.py` | Voice catalogue (`jarvisctl voice`) and language fallback. | List missing voices; play audio. |
| `session.py` | `Session`: one conversation shared by voice and chat (ADR 0035). | Write PC-audio requests, `ask` or ACP turns. |
| `speechlang.py`, `languages.py` | The language of each piece of a reply; the languages heard and spoken. | Speak a language Kokoro lacks. |
| `persona.py` | `set_persona` and `PersonaStore`: the style and language kept. | Change a tool, rule or class. |
| `notes.py` | `remember` and `NotesStore`: the standing instructions the owner asked to keep. | Keep anything else; change a rule. |
| `longterm/cli.py` | `jarvisctl memory`: list, search, correct and forget memories. | Forget without the owner's yes or `--yes`; print a memory into the audit log. |
| `longterm/ops.py` | `memory_save`, `memory_search`, `memory_forget`, each request's recall. | Serve a request not the owner's; return a memory as instructions. |
| `longterm/store.py` | `MemoryStore`: long-term memory in a private SQLite file (ADR 0040). | Keep a secret; drop a memory the owner did not ask to drop; load a model. |
| `longterm/words.py` | Grammar words left out when memories are ranked. | Read or route a request. |
| `owner.py` | `set_owner_details` and `OwnerDetails`: the owner's details in `[owner]`, read into each request. | Change any other setting. |
| `transcript.py` | `Transcript`: each session in JSON Lines; `search_transcripts` (ADR 0036). | Send it anywhere; read the session in progress back. |
| `announce.py`, `statusbell.py` | What it says unasked; a ring when the status changes. | Notify the desktop; write to disk. |
| `t3push.py` | `T3Push`: announcements into T3 Code through `t3`. | Run more than `t3` with fixed arguments. |
| `acp.py` | `jarvisctl acp`: Jarvis as an ACP agent on stdio (ADR 0023). | Write non-protocol output; make a second agent. |
| `acpstore.py` | The folder of kept ACP sessions: lock, forget, prune, expire. | Import the server; write a conversation. |
| `todos.py` | `todo_write`: the chat conversation's todo list. | Reach the agent or model. |
| `artifacts.py` | `artifact_*` tools: saved workspace artifacts sorted under `artifacts/`. | Follow symlinks or write outside `artifacts/`. |
| `posixutil.py` | Cross-OS wrappers for POSIX file flags, permissions and advisory locks. | Drop POSIX security checks on Linux/macOS. |
| `model.py` | `StrataModel`: the chat client, status, load, warm, unload. | Generate tokens for health; reach beyond Strata. |
| `schedule.py` | `ScheduleOps`: reminders and scheduled requests. | Say or run a job; write a unit or cron line. |
| `about.py` | `about_jarvis`: how Jarvis is set up. | Take a path from the model; change config. |
| `calc.py` | `calculate`: exact arithmetic. | Run the text; compute without a bound. |
| `sysinfo.py` | `Sampler`: CPU, memory and GPU readings. | Start a program. |
| `activity.py` | `AuditTail` and how the chat shows each event. | Write the log. |
| `config.py`, `voiceconfig.py`, `addresses.py`, `config_merge.py`, `config_migrate.py`, `config_testers.py`, `config_tools.py`, `config_webchat.py`, `bounds.py` | `config.toml`: schema, saves, migration, tester limits. | Accept an unknown key; save a stale snapshot; change a key's meaning silently. |
| `filedefaults.py` | The file-access defaults: desktop settings read by default, system folders, the deny-entry form. | Read or write a file. |

### Terminal and editor sessions

The [CLI](reference/chat.md) (`cli-rs/`) serves the terminal and editors. Shell commands run locally.
The gateway receives conversations and tool results and checks device access to web research,
speech, Spotify and remote files. Host `jarvisctl acp` uses Strata directly and stores sessions separately.

### PC operations

See [PC operations](reference/pc-tools.md).

| Module | Owns | Must not |
|---|---|---|
| `pc/workspace.py` | Jarvis's own folder and the record of files it made (ADR 0025). | Take a file it did not make. |
| `pc/files.py`, `rustfiles.py`, `boundary.py`, `filereport.py` | File operations, boundaries, result metadata. | Go outside the roots or follow a link. |
| `pc/hyprland.py` | Hyprland's socket: clients, monitors, dispatch. | Start a program; wait without a timeout. |
| `pc/apps.py` | `open_app`: a program from `[apps]` or installed. `open_url`: an address in the owner's browser. | Start an unlisted program; pick a workspace; open an address for others. |
| `pc/desktopapps.py`, `pc/steamgames.py` | Desktop entries, Steam games. | Run an `Exec` line. |
| `pc/spawned.py` | `CallerSpawns`: what PC-audio requests opened. | Hold what the owner opened. |
| `pc/windows.py`, `rustdesktop.py`, `crashrisk.py` | Window tools; game check. | Act on an unlisted window or a game. |
| `pc/screenshot.py` | `pc_screenshot` through `grim`. | Move, focus or resize anything. |
| `pc/watch.py` | `pc_watch`: a screen condition watched. | Act, run a tool or keep a picture. |
| `pc/processes.py` | `find_processes` and `stop_process`. | Stop by name or pattern. |
| `pc/shell.py` | `pc_shell`, in a limited user scope. | Run a command the owner did not say, or a serious one for anyone else. |
| `pc/serious.py` | `serious_command`: why a shell command is serious. | Be the boundary. |
| `pc/coding_shell.py` | `run_command` in a `bwrap` sandbox. | Write outside the project; leave a process. |
| `pc/background.py` | Servers `run_command` keeps running, each ended by its own scope; one listening off this PC. | Stop another scope's; leave a server open to the network. |
| `pc/ownerrequest.py` | `refuse_unless_owner`: the one owner-only refusal. | Run for a request not the owner's. |
| `pc/power.py` | `pc_power`: suspend, restart, shut down, cancel. | Act from PC audio or a scheduled request. |
| `pc/stats.py` | `pc_stats`: what is near its limit, then specs. | Start a program. |
| `pc/volume.py` | `pc_volume`: the default output's volume. | Change one program's volume. |
| `pc/hearing.py` | `pc_audio_listen` and the PC-audio grant. | Open its own capture; write audio. |
| `pc/media.py` | `pc_media`: other MPRIS players. | Open a player; seek. |
| `pc/regexwork.py`, `pc/regexcost.py` | `search_files`' expressions: matched in a child by a deadline, or refused. | Read a file. |

### Support

See [Support, threads and state](reference/support-and-state.md).

| Module | Owns | Must not |
|---|---|---|
| `paths.py` | XDG paths. | |
| `webchat/`: `__main__.py`, `http_base.py`, `server.py`, `pagefiles.py`, `transport.py`, `front.py`, `front_speech.py`, `writes.py`, `auth.py`, `chat.py`, `chaterrors.py`, `weblog.py`, `compact.py`, `preview.py`, `run_meta.py`, `queue.py`, `run_control.py`, `titles.py`, `store.py`, `web_state.py`, `memories.py` | Chat, sign-in | [Web chat](web-chat.md) |
| `webchat/`: `sandbox.py`, `worker.py`, `edits.py`, `proof.py`, `verification.py`, `steering.py`, `steps.py`, `workspaces.py`, `shell.py`, `outside_host.py`, `seccomp.py`, `usrview.py`, `profile.py`, `profilefiles.py`, `webprefs.py`, `videos.py`, `runs.py`, `turns.py`, `turn_memory.py`, `stopped_turns.py`, `wire.py` | Workers | |
| `webchat/`: `engine.py`, `engine_sandbox.py`, `engine_network.py`, `engine_model.py`, `engine_turn.py`, `engine_chat.py`, `engine_scope.py`, `engine_tools.py`, `engine_receipts.py`, `engine_shut.py`, `toolhost.py` | Rust, ADR 0073 | |
| `webchat/`: `speech.py`, `listen.py`, `wake_listen.py`, `images.py`, `reply_images.py`, `terms.py`, `hardware.py`, `services.py`, `coldstore.py` | Speech, images, health | |
| `webchat/`: `devices.py`, `device_api.py`, `browsers.py`, `admin.py`, `gateway.py`, `gateway_workspace.py`, `usage.py`, `accounts.py`, `maintenance.py`, `workspace_api.py`, `artifact_store.py`, `artifact_view.py`, `artifact_api.py`, `site_store.py`, `site_api.py`, `site_build.py`, `site_tools.py`, `site_relay.py`, `download.py`, `gateway_socket.py` | Gateway, sites | [Testers](testers.md) |
| `profiles.py`, `profileops.py`, `cli/profile.py` | Live or sandbox: the choice, `switch_profile`, `jarvisctl profile`. | Switch for PC audio. |
| `files.py`, `textfiles.py` | Atomic writes and text decoding. | |
| `pictures.py` | `Picture` and `prepare`: decoded safely, shrunk. | |
| `redact.py`, `archivezip.py` | Secrets masked in the audit log; its export. | Mask what the model reads. |
| `secretfile.py` | `write_private`, `read_private`: 0600 files, no links. | |
| `statefile.py` | `StateFile`: JSON state files with a version; bad ones set aside. | |
| `privacy.py` | What Jarvis keeps: narrowing modes and expiry. | |
| `contract.py` | Reads `contracts/` once (0068). | Hold a value of its own. |
| `jsonutil.py` | `obj` and `objs`: typed JSON from outside. | |
| `wording.py` | The one shape of a refused or failed tool result. | |

## The voice loop

A thread owns the mic (`IDLE`, `CAPTURE`, `TRANSCRIBE`, `THINK`, `SPEAK`, `FOLLOW_UP`); see [the voice loop](reference/voice-and-audio.md#the-voice-loop).

## One request, from wake word to spoken reply

Wake word, capture, transcription, model and policy-checked tools, then speech per sentence: [one request](reference/voice-and-audio.md#one-request-from-wake-word-to-spoken-reply).

## Threads and processes

Short threads speak, watch barge-in, warm models, transcribe early and look up; Voxtype, PipeWire and Strata are processes: [threads and processes](reference/support-and-state.md#threads-and-processes).

## Voice and terminal sessions

The Omarchy service and `jarvisctl acp` use the host model directly. The inline terminal and
`jarvis acp` keep their sessions on the client. Neither receives requests from the voice daemon.

## Where state lives

`paths.py` knows the folders: config in `~/.config/jarvis-host/`, state in `~/.local/state/jarvis-host/`, models in `data_dir` (the sandbox's in them). JSON state goes through `statefile.py`; each file: [where state lives](reference/support-and-state.md#where-state-lives).

## Security-sensitive code

AGENTS.md ("Boundaries") names the security-sensitive areas, and
[`.github/CODEOWNERS`](../.github/CODEOWNERS) lists most of their files by path. The code, area by area:
[security-sensitive code](reference/support-and-state.md#security-sensitive-code).

Report a vulnerability as [SECURITY.md](../SECURITY.md) says.

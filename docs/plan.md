# Jarvis — build plan

[ADR 0062](adr/0062-cli-split-inline-tui-and-server-side-wake.md) supersedes the original
terminal and hand-off plan. The cross-platform `jarvis` client runs its agent locally and
connects to the gateway for model calls, public web research, Spotify and speech. The Omarchy package provides
`jarvisctl`, the voice service, direct Strata access and web account administration.
Only the public voice activity detector runs on clients. Wake models stay on the host.

The [workspace and clarification plan](workspace-and-clarification.md) covers
attachment access, settings, follow-up questions and context management.

Jarvis Web offers the [native client](adr/0065-native-client.md). The host still imports shared Python code.

Living design document: update it in place when the design changes. Drafted 2026-11-20 and reviewed by
Codex (gpt-6.1-sol) as co-author; decisions with lasting consequences are also recorded in `docs/adr/`.

An always-running, voice-activated local agent for this Omarchy PC. You say "Hey Jarvis"; Omarchy's local
dictation (Voxtype) transcribes; a local model on Strata reasons; typed tools act within boundaries you set;
Piper answers by voice (Kokoro is the default voice now). First core feature: Spotify.

## Build status

Details of what is built are in [configuration.md](configuration.md) and
[models.md](models.md). Local and Web coding sessions use the [REA skill](configuration.md#rea)
through the existing sandboxed `run_command` operation.

| Phase | Status | Built, and where it differs from the text below |
|---|---|---|
| 0. Project setup | Built | The uv workspace separates shared Python code from the host. The native workflow checks six Rust targets. |
| 1. Strata | Mostly built | `jarvisctl setup` writes the Strata profile, from the model's own Strata run config (`strata.run_config`, since 2026-11-23; nothing model-specific in Jarvis), and `jarvis-strata.service` (lazy load, idle unload, `MemoryHigh`/`MemoryMax`, `CPUWeight`, a start limit, sandboxing options, 127.0.0.1, API key). Defaults differ from the sketch: `expert_vram_gib` 1.0, no `--mmap-experts` flag, `idle_unload_s` 86400 (24 hours, so the model stays loaded; 300 until 2026-11-22), `memory_max` 40G, context 49,152. The repository records the [router benchmark baseline](evals/baseline.json) and has a relative eval gate; the absolute model qualification target remains open (#17). A start, restart, mode switch or load that would leave less than `strata.min_free_ram_mib` (4 GiB) of `MemAvailable` after the model file is read into RAM is refused ([ADR 0029](adr/0029-refuse-a-load-that-does-not-fit.md), `ramguard.py`). `jarvisctl run` loads the model at start (owner decision 2026-11-21: keep it loaded). |
| 2. Ears | Mostly built | `pw-record` capture, the LiveKit wake word, Silero VAD and the state machine (IDLE, CAPTURE, TRANSCRIBE, THINK, SPEAK, FOLLOW_UP; CONFIRM went with [ADR 0041](adr/0041-nothing-asks-before-an-action.md)). Transcription is **path B** (`voxtype transcribe`, with Jarvis's own `-c` settings); path A (the daemon contract) is not built, and neither is volume lowering over MPRIS. |
| 3. Boundaries, setup and voice | Partly built | Built: versioned config with migrations from schema 1 through schema 4, the policy engine and its decision table (run or deny; nothing asks before an action since 2026-12-02, [ADR 0041](adr/0041-nothing-asks-before-an-action.md)), provenance, the audit log, the agent loop, Kokoro and Piper voices, and optional local RVC conversion for spoken output. Not built: the Textual wizard (`jarvisctl setup` takes flags instead), quiet hours. The `confirm` and `strong` classes, spoken confirmation and the confirm key were removed by ADR 0041. |
| 4. Spotify | Built | PKCE login, Web API client, and the operations play (track, album, artist, playlist, genre, liked songs), pause, resume, next, previous, set and change volume, shuffle, repeat, queue, like, now playing. Players are found through the Web API, and Spotify is never opened unasked: with no player Jarvis says so and asks (`open_app`, #36); MPRIS is not used. No seek, no separate transfer-to-device or my-playlists operation (playing "my playlist" is `play` with `mine`). |
| 5. PC operations | Partly built | Built: `pc_stats` for the whole PC, `find_processes` for CPU and memory rankings, `calculate` (exact arithmetic on an expression the model writes, parsed and never run; a number of 3 or more digits no one gave is refused once, #89), `list_dir`, `read_file` and `search_files` (text or file names, plain Python, same checks as a read) within `[files]` read roots and `write_file` within write roots, secrets never touched, file text as data; `find_processes` and `stop_process` (#9): a PID `find_processes` listed in the same request, bound to its program and start time and held by a pidfd before the signal, a protected list of the session's and Jarvis's own processes, PC audio needs an explicit authority grant. `open_app` (#36): a program from `[apps]` on the workspace the owner names (workspace 1 when they name none) or in the background, placed by Hyprland and checked there, PC audio needs an explicit authority grant. `open_url` (#90): a web address, or a search result by its number, handed to the default browser, the owner's own request only, never while a fullscreen window is on screen. `os_skill`: one file of Omarchy's guides, listed at start, read in parts as outside text, no path from the model and no link followed. `pc_volume` (the `set_volume` of the sketch: PipeWire's default output through `wpctl`) and `pc_media` (other MPRIS players through `playerctl`, Spotify left to its own tools), 2026-11-25. `pc_audio_listen` (ADR 0015): what is said in PC audio, heard for the owner from the wake-word watcher's frames, in memory only, 2026-11-26. `pc_windows`, `pc_window` (focus, move, fullscreen, float) and `pc_window_close`, never around a fullscreen window, and `pc_screenshot` (`grim`, off-screen windows and workspaces taken without showing them), 2026-11-26; the model sees its own screenshots (a user message with the picture after the result, as outside data); `pc_watch`, `pc_watches` and `pc_watch_stop` ([ADR 0021](adr/0021-screen-watch.md), proposed): tell the owner by voice when something shows in a window, workspace or the screen, one no-tool YES or NO check by the same model on changed frames, at most two, ending after `for_min`; a listed window can also be watched for a freeze using its picture and process state, 2026-11-26. Not built: `workspace` (moving the owner's own view; `pc_window` focus shows a window instead) and `run_omarchy`. |
| 6. Research | Mostly built | `deploy/searxng/` (pinned image, JSON on, limiter off, `127.0.0.1:8888`), `web_search`, `web_read` (trafilatura, size caps, public-address checks at every connection and redirect, any public address since ADR 0053), plus `reddit_search` and `reddit_read` (SearXNG and the Arctic Shift archive), `time_now` and `weather` (Open-Meteo), [ADR 0007](adr/0007-outside-services-for-answers.md). A headless browser through agent-browser (`browser_open`, `browser_act`, `browser_screenshot`), every connection through a loopback proxy with the same public-address check, clicks and typing run at once since ADR 0041, [ADR 0016](adr/0016-headless-browser.md) and [ADR 0033](adr/0033-serious-actions-and-coding-commands.md). Not built: SearXNG in an installer. |
| 7. Polish | Partly built | Built: sentence streaming and voice barge-in ([ADR 0008](adr/0008-speak-while-writing-and-barge-in.md)); echo cancellation is a documented PipeWire setup for the owner, which broke the PC's sound output when applied on 2026-11-21 and was reverted (#13); follow-up listening (`audio.follow_up_s`, 6 s by default). The Omarchy bar plugin is available (`omarchy-plugin/nectura.jarvis`, #14). |
| 8. Hardening | Partly built | `install.sh`, `tools/get_models.py`, `jarvisctl update` (with failed-update rollback and an opt-in timer) and `jarvisctl uninstall` (what install and setup recorded, never the owner's settings, data or models) are built. `jarvisctl doctor`, `status` (with `--json`), `pause`, `resume`, `hush`, `logs`, `unload`, `start`, `stop` and `restart` exist. |

The CLI runs local project operations under its own command and edit approvals.
It supports [read-only review, exact edits, direct checks and isolated previews](reference/chat.md#local-edits-and-checks).
Interactive previews send the model a view of the isolated page. The CLI can
serve a public static folder with Bun on loopback until chat closes.
Remote changes use the [file revision](testers.md#what-a-tester-can-do).
Also beyond the plan: long-term memory ([ADR 0040](adr/0040-long-term-memory.md)): lasting facts the owner
tells Jarvis, asked to keep or said in passing, in its own SQLite file with a word index (`memory_save`, `memory_search`, `memory_forget`); no
embedding model and no second agent.
Jarvis answers about itself (`about_jarvis`), reads its own configuration files
(`read_jarvis_file`) and sings a song the model writes as notes (`sing`, [models.md](models.md#singing)).
The owner can record the audio Jarvis sends to its player as a private WAV with `voice_record`.
With `set_voice`, the owner can select a Kokoro speaking voice, or how fast it speaks, by asking for it.
Either takes effect during the same service run and is saved in `audio.voice` or `audio.speech_speed`.
Built beyond the plan, each with an ADR: reminders and scheduled requests, said or carried out by the
voice service ([0011](adr/0011-reminders-and-scheduled-requests.md)); speech heard in PC audio keeps its source ([0003](adr/0003-pc-audio-is-not-the-owner.md)).
A direct microphone request grants the monitored sources normal tool access until revoked
([0031](adr/0031-pc-audio-authority.md)). Plain commands skip the model
([0004](adr/0004-model-free-path-for-plain-commands.md); no new ones, [0013](adr/0013-free-speech-no-new-shortcuts.md)); no hosted backend
([0005](adr/0005-local-only.md)); a coding mode with its own model on the one model server, switched by the owner
or by the model ([0017](adr/0017-coding-mode.md)); a todo list and a choice picker in the chat, with a timer, whose answers are never consent ([0026](adr/0026-ask-the-owner-never-consent.md)); a tool router, `tools = "routed"` (every operation in a group, a toolbox in the prompt and `use_tools`), built and off by default until a live benchmark shows it as accurate and not slower ([0022](adr/0022-tool-router.md)). Also built: a vocabulary hint for speech-to-text, a check that a spoken
reply does not claim an action no tool did, and `jarvisctl doctor` hashing model files against pinned releases.

Where the code settled a number the plan left open: a request stops after 90 s, or 270 s when the model must load first (plan: 60 s), the conversation
is token-budgeted and summarized (plan: about 10 turns), speech allows 8 model calls and 12 tool calls per request and the chat 30 and 40 (`[agent]`, `[chat]`), 3,000 characters of each result for speech and 8,000 in the chat, and 0.7 s of
trailing silence ends an utterance (plan: 1.0 s). Kokoro is the default voice; Piper is still supported
behind the same speech setting, as the Piper-licence risk below asked.

Web chats share one tool set and task budget. Each profile has an isolated workspace.
The engine binds edits to verified reads and keeps receipts of its actions.
The server delivers a verified website at a private link by default. A finished update
preserves the link and its audience ([ADR 0066](adr/0066-web-workspace.md)).
See [Web profiles](web-chat.md#profiles-and-tools)
and [restart behavior](web-chat.md#restarts).

## Owner requirements (fixed)

- Always running; wakes on "Hey Jarvis" (bare "Jarvis" later, optional).
- Transcription through Omarchy's local dictation (Voxtype, the configured default), not the API backend.
- Reasoning by Strata, on this PC by default or on the owner's own machine on their network
  ([ADR 0020](adr/0020-model-on-another-machine.md)). Strata serves only Jarvis.
- First-time configuration sets boundaries, tone/persona and the core instructions (what Jarvis is).
- Researches online and operates this PC.
- No global instructions, skills or plugins: only Jarvis's own skills, the owner's skills in Jarvis's config
  folder ([ADR 0024](adr/0024-owner-skills.md)) and the Omarchy OS skills; no subagents: one main agent.
- First core feature: Spotify control (needs Spotify Premium). v1 is Spotify management by voice only; PC operations
  and research come after it works.
- Light on the PC so gaming stays decent at any time: no GPU or CPU use while idle and no heavy CPU use between
  requests (decided 2026-11-21: a loaded idle model may hold RAM and VRAM; Jarvis must run beside games). The tasks are simple, so a small model is enough.
- Jarvis speaks its replies and its announcements (reminders, watch alerts). Coding apps are served by the terminal client alone (`jarvis acp`), and nothing is sent into T3 Code (owner's change, 2026-12-23, [ADR 0088](adr/0088-the-terminal-client-is-the-only-acp-front.md)).
  Still no desktop notifications.
- The owner speaks freely and never repeats a set phrase: the model decides what a request means. No new fixed
  phrasings or keyword lists for spoken requests; a new ability is a typed tool the model picks.
- Model kept loaded (owner decision, 2026-11-21, replacing "idle by default, including after reboot"): `jarvisctl run`
  loads it at start, and `strata.idle_unload_s` defaults to 86400 (24 hours) so it stays loaded. While idle it
  holds memory but uses no GPU or CPU. A lower value frees it sooner and loads it again on the next wake.
- Very easy to set up and maintain. Public repo `NecturaLabs/Jarvis`, GPL-3.0-or-later (`docs/adr/0006-gpl-licence.md`).
- Open source (GPL-3.0-or-later since 2026-11-21); everything committed stays publishable.
- Agents working on it open nothing on the owner's screen (hidden; else workspace 1) and never stop processes they
  did not start.

## Verified facts (the reference machine, 2026-11-20)

- Omarchy 4.5.0-3, Hyprland, RX 7900 XT 20 GB, Ryzen 7 9800X3D, 64.9 GB RAM,
  system Python 3.14 (Jarvis uses it through uv; every key dependency ships 3.14 wheels), uv via mise.
- Dictation default `voxtype` (`~/.config/omarchy/defaults/dictation`). Voxtype 1.1.1 daemon as user unit, Whisper
  `base.en` only model downloaded, CPU-only, compositor-driven, `pause_media = true`.
- Voxtype integration contract (docs/INTEGRATIONS.md): `record start --file=PATH --no-auto-submit
  --no-smart-auto-submit [--model M] [--no-osd]`, then `record stop --wait --json` -> status ok/empty/timeout/error,
  exit 0/3/4/1, default timeout 120 s. An undownloaded `--model` fails at once. Voxtype asks integrations not to
  edit its config. `voxtype transcribe FILE` builds its own transcriber and prints diagnostics beside the text.
- Spotify desktop installed, on MPRIS. Web API rules for a new app (Nov 2026): Premium for the app's owner, 5 allowlisted users,
  search limit <= 10, `/me/library` and playlist `/items` endpoints, artist top-tracks removed, shared
  per-developer quotas with `429 QUOTA_EXCEEDED` (Jul 2026). Redirect must be HTTPS or a loopback literal
  (`127.0.0.1` / `[::1]`); `localhost` is rejected. PKCE (S256) for public clients.
- Strata 0.2.16: OpenAI + Anthropic APIs on localhost; gfx1100 supported; `lazy_load`, `idle_unload_s`,
  `reasoning_budget_tokens` (0 = unlimited, so set a positive cap); foreground `strata serve --profile … --ready-file`
  for supervisors; mapped low-RAM mode (`--mmap-experts`, or `--resident-budget-gib N`) serves experts through the
  OS file cache, which the kernel can reclaim. `models import --plan` previews only. `strata --version` reports 0.2.16, engine build 0.1.62.
- Strata's engine runs two model families only (`qwen4exp`: Qwen3.8-Flash-Next; `qwen35moe`: Qwen3.6-35B-A3B);
  no small dense model. (Strata 0.2.18 and 0.2.19, read 2026-11-23, added shape engines for Tencent Hy4-Flash and
  Inkling 2 Mini; [models.md](models.md) compares the models measured here.) Qwen3.6-35B-A3B (Apache-2.0, 35B total / 3B active, 256 experts, top-8) comes as Unsloth
  UD-Q4_K_XL 22.9 GB, UD-Q6_K_XL 32.6 GB, Q8_0 37.8 GB. Its hybrid mode keeps some experts in VRAM and the rest in
  RAM: Strata measured 58-60 tok/s decode on an RTX 3060 12 GB with 37 of 256 experts per layer in VRAM (docs
  QWEN36.md). `--expert-cache auto` sizes the cache to the free VRAM; a fixed `--expert-cache N` (N x the largest
  expert blob) and `--vram-reserve-mib` cap it (docs DETAILS.md). Sources read 2026-11-21; not yet measured here.
- LiveKit WakeWord 2.1.3 (Apache-2.0 code and weights per NOTICE), Python >= 3.11, deps numpy + onnxruntime,
  pretrained `hey_jarvis.onnx`; local detection, no account.
- Piper: `piper-tts` (OHF-Voice/piper1-gpl, GPL-3.0). Latency on this PC unmeasured.
- Omarchy OS skills: `/usr/share/omarchy/default/agents/skills/{omarchy,omarchy-app,diagnose-crash}/SKILL.md`.

## Architecture

```
 jarvis.service (user, one process, one agent)
   audio: PipeWire capture 16 kHz mono, timestamped ring buffer
     └─ state machine: IDLE (wake word) → CAPTURE → TRANSCRIBE → THINK → SPEAK → IDLE
          wake: LiveKit wake words      VAD: Silero (end of speech, no-speech, max duration)
          transcribe: Voxtype (path chosen by measurement, see below)
   agent: OpenAI chat + tools against Strata, step/time/output caps, validated tool calls
   policy: typed operations, default deny, provenance tracking, audit log
   tools: spotify · pc (typed ops) · os_skill (read Omarchy's guides, in parts) · web (later)
   voice out: Piper → PipeWire
 strata.service (user): `strata serve --profile jarvis` foreground, lazy load, idle unload, mapped experts
 searxng (docker compose, 127.0.0.1 only) — added in the research phase, isolated from voice and Spotify
```

Own agent loop rather than Claude Code/OpenCode/Hermes on Strata: the "no global instructions, skills, plugins,
subagents" rule holds by construction, the prompt stays small enough for voice latency, and boundaries are
enforced in code before any tool runs.

## Design

### Audio and transcription
- One state machine owns the mic, Voxtype calls and TTS; every state has a timeout and a cancel path.
- Silence rules: no speech within 4 s after the wake = cancel; 1.0 s trailing silence ends an utterance (0.7 s until 2026-12-03, which ended requests at a pause to think) (speech goes on above `audio.vad_neg_threshold`, 0.15 under the start threshold); a request after the wake word holds at least 0.15 s of speech; 20 s max.
  Wake phrase and chime audio are cut from what is transcribed.
- Device: explicit PipeWire source chosen in setup; the same source for wake, VAD and Voxtype, checked by `doctor` against the `Audio/Source` nodes in `pw-dump`. A capture that sends nothing for 5 s counts as lost and is reopened.
- **Transcription path, decided by measurement in phase 2:**
  - A. *Daemon contract* — `record start --file … --model small.en`, Jarvis VAD calls `record stop --wait --json`.
    Uses the warm daemon. Ownership rule: start only when `voxtype status --format json` reports idle, record the
    transcript path Jarvis created, and never stop or cancel a recording whose file is not Jarvis's. If the owner's
    own dictation begins mid-capture, Jarvis drops its request and says so. (Path B, built, does the nearer thing: a wake word heard while the owner's dictation runs is ignored, and no follow-up window opens during dictation or a Voxtype meeting.)
  - B. *File transcription* — Jarvis writes its buffered utterance (with pre-roll) to a WAV and runs
    `voxtype transcribe`, parsing the transcript explicitly. No shared daemon state; costs a model load per call.
  - Measure both: wake-to-text latency, first-word clipping, accuracy on 50 recorded commands. Keep one.
- `small.en` (or the measured winner) is downloaded by `install.sh` through Voxtype's own model setup command.
- Playback role (decided 2026-11-22, #29 item 4): `pw-play` keeps its default media role (Music); Jarvis's
  voice is not given another, as nothing needs it and what a role does to Spotify's volume here is unverified.
- `voxtype transcribe` output (decided 2026-11-22, #29 item 7): it has no documented format, so
  `parse_transcript` keeps filtering its header and log lines, and the pinned-version tests stay; no upstream
  issue is filed.
- Media (not built, #127): during capture Jarvis lowers Spotify's own playback stream on this PC through PipeWire and
  restores the volume it saved, unless
  the command changed volume or playback (then the command's result wins). Voxtype's `pause_media` is the owner's
  setting; path A inherits it, path B does not touch it.

### Speaking and barge-in
- Built: the reply is spoken sentence by sentence while the model writes it, one player for the whole reply, and
  the wake word stays on while Jarvis speaks: saying it holds the speech and the work to hear what follows
  (`audio.barge_in`), at the lower score of `audio.barge_in_threshold` since Jarvis's own voice in the
  microphone lowers the owner's. A sentence that would trigger the wake word by itself is checked before it
  plays, against that score, and cannot be spoken over while it plays. A wake word over a reply with no
  request after it (2 s) lets the reply go on from the sentence it cut (#60). Words said after it steer the
  request in flight in the same turn; PC audio steers only a request PC audio began (2026-12-03). See
  [ADR 0008](adr/0008-speak-while-writing-and-barge-in.md).
- Confirmation was built (a spoken yes for 8 s bound to one exact action, a key for the highest-risk class) and
  removed on 2026-12-02: nothing asks before an action
  ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)).
- Echo cancellation (PipeWire echo-cancel module) is not built; it is the owner's system setting if Jarvis's own
  voice ever reaches the wake word through the room.

### Model (Strata)
- Profile `jarvis`: the model's own Strata run config (`strata.run_config`, written by `strata launch`) with
  Jarvis's limits on top: the engine's whole VRAM use at or under about 8 GB (`expert_vram_gib` for an engine that
  takes a size, `vram_reserve_mib` for one whose expert cache fills the card), the context, `--parallel 1`,
  `lazy_load` on, the idle unload, a positive `reasoning_budget_tokens` cap, local access with an API key, and the
  experts Jarvis uses learned and preloaded (`learn_experts`). Nothing model-specific is hardcoded (owner,
  2026-11-23). The model is Qwen3.8-Flash-Next IQ2_XS (owner's choice of default, 2026-11-23, to be tested against
  Inkling 2 Mini; measurements in [models.md](models.md)); Qwen3.6-35B-A3B UD-Q4_K_XL was the model until then,
  with a profile Jarvis built itself.
- Under systemd: `strata serve --profile jarvis --ready-file …`, absolute paths, `Restart=on-failure` with backoff,
  `MemoryHigh`/`MemoryMax`. Health checks never generate, so boot and `doctor` leave the model unloaded.
- Jarvis says "One moment, waking up" when a request finds the model unloaded; `jarvisctl unload` frees it at once
  (e.g. before a game). It refuses to load when the memory available would be left below `strata.min_free_ram_mib` (built, [ADR 0029](adr/0029-refuse-a-load-that-does-not-fit.md)).
- Survives suspend/resume and engine crashes: the agent retries once after the server is ready again.

### Agent loop
- One agent; tools passed as JSON schemas; each assembled tool call is validated (schema + semantic checks) before
  the policy sees it.
- Caps per request: 6 tool steps, 60 s (built as 90 s, plus 180 s more when the model must load first), output size per tool. Repeated identical calls are stopped.
- Thinking: each request starts at `thinking` (`none` by default); the model raises its own effort for the rest of
  a request with the typed `think_harder` tool, up to `thinking_max` (`high` by default), never lowering it
  ([ADR 0014](adr/0014-model-raises-its-own-thinking.md)).
- Uncertain outcomes (timeout after sending) are never retried blindly for non-idempotent actions (queue, skip,
  like); Jarvis says "I'm not sure that went through" instead.
- Replies are short and report what happened (tool results, not intentions). The reply is streamed: a finished
  sentence is spoken while the rest is written, except a sentence claiming an action before any succeeded, and
  nothing more of a message once a tool call follows it; what was already passed on plays to its end
  ([ADR 0008](adr/0008-speak-while-writing-and-barge-in.md)).
- Session memory: the conversation is token-budgeted (`agent.memory_tokens`, `chat.memory_tokens`). The chat
  keeps earlier requests' tool calls and results too (`memory_detail = "full"`, speech too since
  2026-12-09; `condensed` keeps only each request, reply, actions and look-ups); when it outgrows its room, the oldest work goes
  first, then the model summarizes the oldest turns; speech is short-term memory for quick commands
  (8,000 tokens, forgotten after 15 min idle), the chat keeps it across sessions. Follow-up listening is built and on by default: the next request within `audio.follow_up_s`
  (6 s) of a spoken reply needs no wake word (never while Voxtype is dictating or in a meeting).
- System prompt: `core.md` (shipped: identity, tools, limits) + persona/tone + owner addendum from setup + a
  rendering of the boundaries + the Omarchy skill index (names and each description's first sentence; full text through `os_skill`).

### Boundaries (policy engine, enforced in code)
- **Typed operations, default deny.** Each tool exposes named operations with validated arguments
  (`pc.open_app(name)`, `pc.set_volume(pct)`, `pc.workspace(n)`, `pc.read_file(path)`, `pc.list_dir(path)`,
  `pc.run_omarchy(cmd)` from an allowlisted set, …). Unknown operations are refused.
- Each operation has a class: `safe` (runs, as every operation ships) or `deny` (off). `confirm` (spoken yes)
  and `strong` (keybinding confirm) were built and removed by
  [ADR 0041](adr/0041-nothing-asks-before-an-action.md).
- Generic shell (`pc.shell`) is off by default; when the owner enables it, every call runs with a
  timeout under `systemd-run --user --scope` with memory/CPU limits, no sudo, in a scrubbed environment.
  Built as `pc_shell` (`packages/jarvis-host/src/jarvis_host/pc/shell.py`, `[shell]`, #19): `setpriv --no-new-privs` keeps sudo out.
  PC audio needs an explicit authority grant, and a request holding outside text or made by a scheduled job
  cannot run a shell command.
- Process control: stop only a PID Jarvis shows; never by name or pattern. Built as
  `find_processes` and `stop_process` (`packages/jarvis-host/src/jarvis_host/pc/processes.py`): the PID must come from
  `find_processes` in the same request, and a request heard in PC audio needs an explicit authority grant
  to stop a process.
- File scope: allowed roots for read and write, resolved through symlinks before checking.
- Network: web access only through the web module, destination checks on every URL and redirect. Since ADR 0041
  nothing asks before file or conversation data goes into a URL: the model decides what a search carries.
- **Provenance:** every message part carries its origin (owner speech, tool result, web, file, Spotify metadata).
  Non-owner text is data, wrapped as such for the model and marked in the audit log; since ADR 0041 it no longer
  makes an action ask first.
- Quiet hours (no speech output, optional mic off) and `jarvisctl pause` (mic released, model unloaded).
- Audit log (JSONL): request, tool call, decision, outcome.

### Spotify (first core feature)
- Setup guides: create the developer app, add the redirect `http://127.0.0.1:<port>/callback`, allowlist the
  owner's account, paste the client ID. PKCE S256 with validated `state`, loopback-only callback, scopes for
  playback state/control, library and playlists. Refresh token stored 0600 under `~/.local/state/jarvis-host/`,
  refreshed atomically.
- Operations: play (track / album / playlist / artist context), pause, resume, next, previous, seek, volume,
  shuffle, repeat, queue, like, now playing, my playlists, transfer to device. Preferred device chosen in setup;
  if Spotify isn't running, say so and ask whether to open it (`open_app`, on workspace 1 unless the owner names another), never open it unasked.
- MPRIS is not used (decided 2026-12-03, #7): the Web API covers every built operation. A Web API mutation with an
  uncertain result is never replayed. Quota errors (`429`) are reported, not retried in a loop.

### Research (later phase)
- SearXNG in docker compose, pinned image, JSON enabled, limiter off, bound to 127.0.0.1; `web.search` and
  `web.fetch` (trafilatura extraction, size caps, URL policy). Spoken summaries name their sources. A container
  failure never affects voice or Spotify.

### Config and first-run setup
- `~/.config/jarvis-host/config.toml`, pydantic-validated, schema-versioned with migrations, preserved across updates.
- `jarvisctl setup` (Textual wizard, run in a floating Omarchy terminal on first start): name, persona/tone, core
  addendum, boundaries profile and per-operation classes, mic choice and level test, wake test, voice choice with a
  sample, Spotify login, quiet hours. Reopenable anytime.

## Setup and maintenance

- `./install.sh` (idempotent): preflight (Omarchy, PipeWire, Voxtype contract `--wait`, docker, GPU, free disk/RAM);
  the system Python 3.14 through uv and `uv sync --frozen`; installs a pinned Strata release (its engine under
  a folder the owner picks, not `~/.local/share`) and writes the `jarvis` profile
  pointing at the model folder; downloads wake-word and Piper voice files with checksums; asks Voxtype to
  download the transcription model; writes user units; runs `jarvisctl setup` on first run.
- `jarvisctl doctor`: one line per check with its fix; never loads the model unless `--load`.
- `jarvisctl update`: `git pull --ff-only`, `uv sync --frozen`, Strata update only when idle, restart units, `doctor`;
  keeps the previous checkout and Strata engine for `jarvis rollback`.
- `jarvisctl status | logs | pause | resume | unload | stop | setup | uninstall` (uninstall keeps config, data and
  models).
- Lifecycle: units bound to the graphical session; defined behavior on lock (keep listening, configurable),
  suspend/resume (re-open mic, re-check Strata), mic unplug/replug (wait and re-open), missing model disk
  (Strata unit fails cleanly, Jarvis says the model is unavailable).
- Repo `NecturaLabs/Jarvis` (public); CI on GitHub-hosted runners: Ruff, ty, pytest (unit only, no audio/GPU) under
  branch coverage with a floor for the security-sensitive files, REUSE and pip-audit.

## Open-source readiness (from day one)

- Nothing machine- or owner-specific in code: paths (the model folder), devices, voices and accounts come
  from config with documented defaults; tests use fixtures, never the owner's data.
- History stays publishable: no personal data, tokens, recordings or internal hostnames in any commit; owner
  voice fixtures stay out of the repository unless the owner approves them for publication.
- Licences checked on every dependency and model added (code, weights, voices). Piper (`piper-tts`) is
  GPL-3.0, so the release licence must be GPL-3.0-compatible or Piper must be swappable behind the speech
  interface; decided before going public (ADR then).
- Each user brings their own Spotify developer app (client ID in setup), which fits Spotify's dev-mode limit.
- At release: `necturalabs:open-source-repo` audit (history and secret scan, community files, licence, Scorecard).

## Phases (each ends with measured evidence)

0. **Project setup** (built) — git, AGENTS.md, docs (architecture, playbook, decisions), uv project, CI, private repo,
   issue backlog.
1. **Strata** (mostly built) — install the pinned CLI and engine, download Qwen3.6-35B-A3B UD-Q4_K_XL, `jarvis` profile, user
   unit. Size the expert cache to the ~8 GB VRAM limit. Measure on this PC under normal desktop load: cold and warm
   load time, TTFT, decode tok/s, peak RAM/VRAM, CPU use during a reply, release after unload, and a game running
   beside a loaded model.
   Model eval: 200+ representative and adversarial requests on Jarvis's real tool schemas, scored on correct
   operation, arguments, abstention and finished task. Gate: >= 95% correct first operation, >= 90% finished
   multi-step tasks, 0 policy-violating calls reaching execution. Fallback: UD-Q6_K_XL under the same VRAM limit
   (more RAM, same VRAM). The v1 milestone is phase 4 (Spotify by voice).
2. **Ears** (mostly built) — capture, wake word, VAD, state machine, and transcription. For wake word
   measurements, see [Wake training](playbook/wake-training.md).
3. **Boundaries, setup and voice** (partly built) — config + migrations, policy engine with a full decision table, provenance,
   confirmation (removed by ADR 0041), audit log, the wizard, Piper output, the agent loop with fake-model tests. MVP: "Hey Jarvis, what
   time is it?" spoken back, and a denied action refused correctly.
4. **Spotify** (built) — client, PKCE login (`jarvisctl spotify-login`), device handling; no MPRIS. Milestone: play artist / song
   / playlist, skip, volume, now playing, queue, like, all by voice, with recorded-fixture tests.
5. **PC operations** (partly built) — PC stats, files, process stop, the optional strong-class shell and os_skill built; app, workspace, volume and Omarchy commands to come.
6. **Research** (mostly built) — SearXNG, search/fetch, URL policy, sourced answers.
7. **Polish** (partly built) — sentence streaming and voice barge-in built, echo cancellation documented as a PipeWire setup;
   follow-up listening, the bar plugin (`omarchy-plugin/nectura.jarvis`), optional bare-"Jarvis" wake word.
8. **Hardening** (planned) — install/update/rollback/uninstall tested on a clean user, lifecycle cases, docs and playbook.

## Testing

- Unit: policy decision table, provenance rules, config migrations, tool argument validation, agent loop with a
  scripted fake model (incl. malformed and repeated calls), Spotify client on recorded HTTP fixtures, state machine
  timing with a fake clock.
- Audio fixtures: owner recordings + Piper-generated speech for wake, VAD and transcription.
- Automated runs are silent: audio output goes nowhere (`PIPEWIRE_REMOTE=/nonexistent`), and tests feed WAV
  fixtures instead of the mic.
- Local integration (marked, not in CI): Strata eval suite, Voxtype round trip, Spotify live smoke.
- Bugs get a failing regression test first; tests are never weakened to pass.
- Test runs open nothing on the owner's screen (hidden or headless; else workspace 1) and stop only processes they
  started, by recorded PID.

## Risks

- Tool-use quality and latency of Qwen3.6-35B-A3B in hybrid mode at ~8 GB VRAM on gfx1100 — phase 1 gate,
  fallback named.
- Memory and CPU under games — fixed VRAM cap, mapped experts, an idle unload after 24 hours (`strata.idle_unload_s`), `jarvisctl unload`, load
  refusal below a reserve. Under RAM pressure the kernel drops cached experts and the next reply is slower.
- Voxtype contention with the owner's dictation — ownership rule or file path B.
- Spotify policy and quota changes — clear errors.
- Prompt injection from web pages, files or metadata — provenance and the boundaries; since ADR 0041 nothing
  asks first, so injected text can steer an action within them (accepted by the owner).
- Piper is GPL-3.0-or-later, so Jarvis is published under GPL-3.0-or-later (`docs/adr/0006-gpl-licence.md`).

## Co-author review record (Codex gpt-6.1-sol)

Accepted: phase reorder (boundaries before side effects), typed operations with default deny, provenance across
turns and action-bound confirmation, explicit audio state machine and timing, Voxtype ownership rule, a bigger model
eval, `strata serve` under systemd with non-generating health checks and a positive reasoning budget, a measured
resource gate, full Spotify setup and fallback rules, reproducible install with rollback, longer wake tests, v1 cuts
(no follow-up listening, no sentence streaming, one wizard library, SearXNG deferred).
Corrected facts: Omarchy 4.5.0-3; 64.9 GB RAM; only `base.en` installed; sizes in GB with units; Spotify Nov-2026
state; IPv6 loopback also allowed. Added by us: mapped-expert mode to fit beside desktop load.

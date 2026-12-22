# ADR: Split the user CLI (`jarvis`) from the owner host (`jarvisctl`), replace Textual chat with an inline TUI, and keep wake models on the server

**Status:** accepted; amended 2026-12-14 (below). Amended 2026-12-15 for CLI access across local drives. Amended by [ADR 0078](0078-callers-talk-to-the-terminal-client.md) (2026-12-22): the client may listen to a named app.
**Date:** 2026-12-13
**Supersedes:** [ADR 0028](0028-voice-and-chat-as-two-channels.md) (the Textual chat window and `chat_hand_off`), [ADR 0030](0030-one-conversation-across-voice-and-chat.md), [ADR 0035](0035-one-session-for-voice-and-chat.md)
**Amends:** [ADR 0058](0058-webchat-live-speech.md) (private wake models never leave the server; clients gate audio with public Silero VAD), [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md) (workspace packaging, default server, gateway Spotify and voice, inline TUI and ACP)

## Context and problem statement

Jarvis accumulated three overlapping CLI surfaces in one monolithic package: 36 mixed user and host commands in `jarvis`, a shadow tester CLI claiming the same `jarvis` name via a manual 45-file wheel slicer, and an ad-hoc `python -m jarvis.webchat` entry point. Running `jarvis` without arguments showed host service status instead of opening an interactive session; interactive chat used either a 19-file full-screen alt-screen Textual app tied to the owner's voice daemon (breaking native scrollback, mouse selection, and inline shell approvals) or a bare `input()` loop.

At the same time, [ADR 0058](0058-webchat-live-speech.md) served the owner's private wake-word `.onnx` weights to signed-in browsers via `/api/wake/model`. Keeping private wake weights exclusively on the owner's server while retaining low-bandwidth hands-free activation required evaluating local voice-activity gating. An offline silent A/B simulation on 2026-12-13 across 224 synthetic wake utterances (4 Kokoro voices, 2 speeds, 7 acoustic conditions including `-28 dB`, `0 dB` pink noise, and mid-speech) plus 60-second negative clips measured public MIT Silero VAD (`thresh=0.25`, negative `0.125`, `pre_roll=0.8 s`, `hangover=1.0 s`, persistent server-side wake state across bursts) at 224/224 (100%) recall parity against continuous wake detection, 0.0% audio streamed on silence, `-25 dB` fan noise, and keyboard clicks, and 0.18% of one CPU core.

## Considered options

1. Split the repository into two `uv` workspace packages (`packages/jarvis` installing `jarvis` for every user, and `packages/jarvis-host` installing `jarvisctl` for the owner's Linux/Omarchy host), replace the Textual chat with a from-scratch `prompt_toolkit` + `rich` inline TUI, expose gateway Spotify and voice endpoints, and keep wake `.onnx` weights strictly server-side behind local Silero VAD gating plus configurable push-to-talk dictation.
2. Keep one monolithic package and continue slicing a separate tester wheel with a manual file allow-list while patching the Textual chat.
3. Distribute wake-word `.onnx` weights to both browsers and CLI users so wake detection runs locally everywhere.

## Decision outcome

Chosen option: 1. It enforces package isolation structurally, gives the owner and every user the exact same `jarvis` CLI experience while keeping `jarvisctl` directly wired to local Strata without gateway auth, restores native terminal scrollback and copy/paste, and keeps private wake weights and PC audio strictly on the owner's host.

- **Two workspace packages and two CLIs.**
  - `packages/jarvis` builds the self-contained cross-platform `jarvis` distribution (Linux, macOS, Windows) installing `jarvis`. It contains zero host, systemd, Voxtype, TTS engine, Hyprland, desktop, PC-audio, or wake-model code or dependencies. Its paths are OS-native: Linux `$XDG_{CONFIG,STATE,CACHE}_HOME/jarvis`, macOS `~/Library/Application Support/jarvis` and `~/Library/Caches/jarvis` (honoring explicit `$XDG_*`), Windows `%APPDATA%\jarvis` and `%LOCALAPPDATA%\jarvis`.
  - `packages/jarvis-host` depends on `jarvis`, targets Linux/Omarchy only, and installs `jarvisctl`. It owns the voice daemon, direct local Strata (`jarvisctl run`, `jarvisctl -p`, `jarvisctl acp`, `jarvisctl doctor`, `jarvisctl model`), Voxtype, local TTS, owner-only `pc-audio`, desktop tools, debug tools (`speech-test`, `say`), and `jarvisctl webchat {serve,allow,revoke,tier,usage,reset-usage}`. Host config/state/cache live under `jarvis-host/` with an idempotent `jarvisctl migrate-paths` migration helper.
- **Invocation and legacy chat removal.** Bare `jarvis` opens the inline TUI; `jarvis -p "..."` (and piped stdin) runs one-shot; `jarvisctl -p "..."` runs direct local-Strata one-shot; bare `jarvisctl` shows host status and live logs. Both `ask` and `chat` subcommands are removed everywhere (typing `jarvis chat` prints a short tip to run `jarvis`). The Textual chat (`chat/`), `handoff.py`, `textual`, and `textual-image` are deleted.
- **Default server without private hostnames in source.** Release wheels bake `DEFAULT_SERVER_URL` at build time (`JARVIS_DEFAULT_SERVER_URL` / `TESTER_SERVER_URL` in `build_info.py`); source remains generic. `jarvis login` uses the configured or default server without prompting; `jarvis server [URL | --reset]` inspects, updates, or resets the backend URL in user config.
- **Gateway Spotify for users.** `/gateway/v1/spotify/{status,connect,disconnect,action}` uses each account's existing webchat profile Spotify grant (`profile.py`), so neither Spotify Client IDs nor tokens leave the owner's backend. `jarvis spotify [status|login|logout]`, `/spotify`, and typed Spotify tools operate through the gateway.
- **Private wake models, VAD-gated wake-listen, and push-to-talk (CLI and Jarvis Web).** `/api/wake/model` and `wake_models.py` are deleted; raw wake `.onnx` weights never leave the host. `GET /api/wake` returns availability and phrase metadata only. Both `jarvis` CLI (with `wsproto` and on-demand `sounddevice`, `onnxruntime` and `numpy`) and Jarvis Web (via ONNX Runtime Web) run public MIT `silero_vad.onnx` locally (`thresh=0.25`, negative `0.125`, `pre_roll=0.8 s`, `hangover=1.0 s`) and stream only speech bursts when listening is explicitly enabled (with clear disclosure and visible mic indicator) over shared server-side `wake_listen.py` (`WS /gateway/v1/wake-listen` with bearer auth; `WS /api/wake-listen` with cookie auth). The server keeps per-connection wake state across bursts, drops non-matches in memory without logging or transcribing, and transitions matches straight into STT on the same socket. Push-to-talk clip dictation (`Ctrl+G` by default, configurable in `[client]`) sends clips on demand to `WS /gateway/v1/listen` (and `/api/listen`), and `POST /gateway/v1/speech` synthesizes replies using the user's profile voice.
- **PC audio stays strictly owner-only.** `pc-audio`, `AppAudio`, `pc_audio_listen`, and `pc-audio-authority.json` stay exclusively in `packages/jarvis-host`.
- **Inline TUI and dual ACP.** `jarvis.tui` uses `prompt_toolkit` + `rich` with DEC 2026 synchronized output (inline native scrollback, no alt-screen, ANSI theme inheritance): bordered multiline composer, `/` and `@` autocomplete, `!cmd` shell escape, streaming Markdown, colored unified diffs, collapsible tool blocks (`Ctrl+O`), `Esc` cancellation, type-ahead queueing, inline arrow-key pickers, `Shift+Tab` permission mode cycling (`Ask` -> `Auto-accept edits` -> `YOLO`), `/effort`, read-only `/model` and `/usage`, `/spotify`, `/wake`, and push-to-talk. Both `jarvis acp` (gateway-backed) and `jarvisctl acp` (direct local Strata + Omarchy/T3 Code announcements) are supported.

## Consequences

- **Good:** Physical package separation makes leaking owner-only modules, PC audio, or host dependencies into user wheels impossible, verified by CI across Linux, macOS, and Windows.
- **Good:** Private wake weights never leave the owner's PC, while local Silero VAD avoids streaming idle room audio.
- **Good:** Inline TUI restores native terminal scrollback, selection, and clean diffs with zero Textual bloat.
- **Bad:** First use of CLI voice needs a package download. Linux audio needs PortAudio. Systems without an ONNX Runtime wheel can use dictation and playback, but cannot listen for the wake word.
- **Bad:** Live-room wake accuracy over WAN latency is measured only in offline simulation so far; configurable push-to-talk provides an immediate fallback if wake activation is ever restricted to the owner.

## Related

- [ADR 0028](0028-voice-and-chat-as-two-channels.md), [ADR 0030](0030-one-conversation-across-voice-and-chat.md), [ADR 0035](0035-one-session-for-voice-and-chat.md): legacy Textual chat channel superseded by the inline `jarvis` TUI.
- [ADR 0058](0058-webchat-live-speech.md): amended so wake models stay server-side behind browser/CLI Silero VAD gating.
- [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md): amended by the workspace split, gateway Spotify/voice routes, and inline TUI.
- [Architecture](../architecture.md), [Models and voices](../models.md), [Testers](../testers.md), [Web chat](../web-chat.md).

## Amendment (2026-12-14): CLI coding and web access

The client uses the host’s authenticated public search and page reader so a device needs
no local search service. Project tools and arithmetic remain local. Coding has the larger
reply and reasoning allowances by default. Optional services load on demand to keep their
schemas out of ordinary coding turns.

The owner wants Jarvis to work alongside other assistants without inheriting their rules.
The CLI reads only its config directory’s `AGENTS.md` and the exact trusted project’s
`.jarvis/AGENTS.md`. It never searches parent folders for instructions. Both files enter
the model context. Permission checks stay in code.

## Amendment (2026-12-15): CLI access across local drives

A user can work across folders without starting a new conversation. Local file
tools accept absolute paths. Ask, Auto-accept edits and Read-only offer a single
access or a folder grant for the session. Grants expire when the user changes
mode or conversation. The original project still determines which instructions
and saved sessions apply.

YOLO skips local approvals. YOLOFR also allows repeated local reads, writes and
commands without charging them against the tool-call count. It can repeat a
side effect or follow a command suggested by outside content. Neither mode
changes the identity used to run commands or the gateway’s account limits.
The editor protocol keeps its separate workspace and permission model.

## Amendment (2026-12-22): the CLI keeps notes the user asks for

The CLI had two kinds of lasting guidance, both written by hand. A request to remember
something ended with the chat. The owner wants global memory beside the instructions for
every folder and for one project, with session matters kept apart.

`remember` saves one short note, for every folder or for one project, in the client's
state folder. Notes enter the prompt after the two `AGENTS.md` files. They stay out of the
project, so a clone cannot bring any along and they cannot reach a commit.

A note steers every later chat, so a page that plants one would outlive its request. Code
enforces these limits before a save:

- Only the interactive chat can save, never a one-shot request, whose input can be a pipe.
- A request that has read a website, a remote file or a remote service cannot save.
- A note that repeats four words in a row from any tool result in the chat is refused, unless the
  user typed them in this request.
- A note that looks like a password or key is refused.

A model can still paraphrase a project file into a note. The transcript shows every note
it saves, and the user can edit or delete the files. The host's long-term memory
([ADR 0040](0040-long-term-memory.md)) stays separate because a tester's computer has no host.

## Amendment (2026-12-22): the CLI answers the time and the weather itself

The host answers both from its clock and Open-Meteo ([ADR 0007](0007-outside-services-for-answers.md)). The
CLI had neither, so it searched the web: one question took five requests and 41 seconds, and the weather came
from a general news page.

`time_now` reads the computer's clock and the time zone database. `weather` asks Open-Meteo from the user's
computer. It could go through the gateway like the web tools, but it needs no key or shared cache, and an
older host would lack the route. The cost is that Open-Meteo sees the user's IP address.

As on the host, the answers are built from numbers, codes and checked identifiers, so they do not count as
outside text. The place's name is the one Jarvis asked for, never the service's.

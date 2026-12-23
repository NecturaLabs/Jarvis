# Jarvis

[![CI](https://github.com/NecturaLabs/Jarvis/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/NecturaLabs/Jarvis/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/NecturaLabs/Jarvis/badge)](https://scorecard.dev/viewer/?uri=github.com/NecturaLabs/Jarvis)
[![Licence: GPL-3.0-or-later](https://img.shields.io/badge/licence-GPL--3.0--or--later-blue)](#licence)

A local, always-on AI assistant for Omarchy. Say "Hey Jarvis" and it runs your PC, music, files and reminders,
looks things up, and works with you in your terminal or as a coding agent. It hears you through Omarchy's local
dictation (Voxtype), reasons with a local model served by [Strata](https://github.com/niko1221/strata), acts
within the boundaries you set and answers by voice. It runs on your PC and is free to use: no hosted model, no
paid API.

Jarvis is pre-1.0 software; see [Status](#status).

## What it does today

- **Wake word:** local LiveKit wake word models listen on your microphone: "Hey Jarvis", plus any phrase you
  trained yourself, each turned on or off with `jarvisctl wake --words`. Your own Azure
  custom keyword model can listen instead, still on the PC with no network (`jarvisctl wake azure`; setup in
  [Azure wake word](docs/configuration.md#azure-wake-word)). Silero VAD finds the end of your request.
- **Sandbox:** a second environment with its own config, memory and persona, for letting other people try
  Jarvis; switch with `jarvisctl profile` or by asking ([configuration](docs/configuration.md#the-sandbox-profile)).
- **Speech to text:** Voxtype, run with Jarvis's own settings file. Your own Voxtype configuration is never
  edited. A Whisper server on another machine of yours can do it instead, which leaves this PC's graphics card
  to the model ([speech server](docs/speech-server.md)).
- **Reasoning:** one agent on a local model served by Strata, whichever Strata's run config names
  (Qwen3.8-Flash-Next on the reference PC; [docs/models.md](docs/models.md) compares the models measured).
  Plain commands such as "pause", "next song" or "volume 40", when spoken to Jarvis, skip the model and answer in about 0.3 s; typed words always reach the model.
  The model answers without thinking first, and thinks harder, up to a ceiling you set, only for a request
  that needs it ([thinking](docs/configuration.md)).
- **Persona:** an AI assistant named Jarvis by default, composed and to the point. Its name, a line on what it
  is, its traits and how it addresses you now and then are yours to set (`[persona]` in
  [configuration](docs/configuration.md)); the wake word stays its own setting. Replies stay short unless you
  ask for more, without stock openers or closing offers.
- **Your details:** your name, pronouns, birthday and a line about you are settings (`[owner]` in your own
  config file, never in the repository). Tell Jarvis in any words and it saves them there; it reads them with
  every request. Only your own request can change them.
- **Notes:** tell Jarvis how to act from now on, in any words: a preference, or a standing
  instruction such as never taking song requests from a call. It keeps a short note in a private file and
  reads its notes with every request, by voice and in the chat, so they outlast the conversation, its
  summary and a restart. Ask it to forget one and it goes. Only your own request can change them.
- **Long-term memory:** tell Jarvis a fact to keep, in any words (your dentist's name, where the spare key
  is, what you decided about the hallway), or mention a lasting one in passing, and it saves one line in a private file on this PC, up to 100,000 of
  them. With each request of yours it looks your words up and has the few facts that bear on them in front
  of it, without the facts taking room in every prompt. Ask what it remembers and it searches them; correct
  or forget one and it changes exactly the line it found. Nothing is saved unless you ask, a key, token or card number is refused, the same fact is not
  kept twice, and a request heard in PC audio can neither read nor change it
  ([ADR 0040](docs/adr/0040-long-term-memory.md)). `jarvisctl memory` lists, searches, corrects and forgets
  them at your terminal.
- **Voice:** Kokoro by default (`kokoro:af_heart`); a Piper voice can be set instead. Ask Jarvis for a voice
  by name or describe how it should sound. The voice service uses the selected voice for its next sentence.
  You can also apply an [RVC voice model](docs/models.md#rvc-voice-conversion) to speech from either engine.
  Voice requests get spoken replies, with no desktop notifications.
  Tell Jarvis to be quiet, in any words, and it stops without a word. Say the wake word while it speaks
  or works and it pauses to listen: correct or add to what you asked and the reply in progress takes it
  in, ask something else and that is answered next, or say nothing and it goes on. A wake word heard in
  PC audio steers only a request PC audio began, never yours; your own words take over a request PC
  audio began ([ADR 0042](docs/adr/0042-outside-text-steers-no-side-effect.md)). Say the wake word
  and wait, and it answers aloud before you ask.
- **Singing:** ask Jarvis to sing, in any words, and the model writes the song as notes, up to 30 seconds
  per part. Jarvis can play parts in order for a longer song, or repeat one part when asked
  (up to five minutes). It sings in its own voice: with Kokoro's voice moved to each note, or with SoulX-Singer, a local
  singing-voice model on the GPU, once you install it ([Singing](docs/models.md#singing)).
- **Recording:** ask Jarvis by voice to record its own output, then ask it to stop. It saves the
  speech and singing sent to playback to a private WAV under `~/.local/state/jarvis-host/recordings/`.
- **Spotify:** play a track, album, artist, playlist, a genre or mood (as a playlist) or your liked songs; pause, resume, next, previous (each says which track plays now); jump
  within a song or restart it; move playback to another device; set or change the volume; shuffle; repeat; queue
  songs; like or unlike the current song, or add it to one of your playlists (only with
  `spotify.playlist_changes` on, off by default, and for your own requests only unless
  `spotify.playlist_changes_by_others` is on too); list your playlists;
  say what is playing,
  what is queued next and which devices there are. When Spotify is
  closed, Jarvis says so and asks whether to open it, and where; it never opens a program unasked.
- **Your PC:** ask how the PC is doing, in any words, for its CPU, graphics card, VRAM, memory,
  temperatures and disks. Ask which programs use the most CPU or memory for a ranked list.
  Jarvis can list, search and read your files (the whole PC by default, hidden ones under home
  only for the desktop's own settings) and create or change text files there, never in a hidden file or folder (`files.read_roots`, `files.write_roots`). It has a workspace folder of its own
  (`~/Documents/Jarvis`, `files.workspace`), where what it makes goes by default. Keys, tokens, shell history and browser profiles are never read ([`[files]`](docs/configuration.md)).
  Ask it in any words to close, end or kill a program: Jarvis lists the programs of yours that
  match, asks which one when there are several, and stops only that one. It
  protects the desktop, the sound server, dictation and itself from being stopped. A request from PC
  audio needs an explicit authority grant to stop a program, and may stop, close
  or change (focus, move, float, fullscreen) only what a request from PC audio opened; it never changes the volume
  ([Stopping a program](docs/configuration.md#stopping-a-program)). Jarvis opens any installed
  program you name, on the workspace you say.
  A shell command you say can run too, only if you turn it on (`[shell]`, off by default), at once,
  with time and memory limits and no sudo ([`[shell]`](docs/configuration.md)).
  In coding mode it runs commands in a project folder (`git`, `bun`, tests) in a sandbox that can
  write only that folder ([`[coding.shell]`](docs/configuration.md)). With [REA](docs/configuration.md#rea), it can
  inspect builds and compare versions locally or in a Web coding workspace. It can suspend, restart or shut
  down the PC when you ask, ten seconds later, and call it off in that time ([Power](docs/configuration.md)).
  It can read, set, turn up or down and mute the PC's own volume, and play, pause or skip a video or
  another media player (`playerctl` needed), leaving Spotify to its own tools unless you mean everything.
  It can list your open windows, show one, move it to another workspace, make it fullscreen or float,
  and close it the way its close button does. The window tools never move, resize, close or open
  anything beside a fullscreen game, and leave the game itself alone apart from focusing it or taking
  it out of fullscreen, since a game can crash when that happens. Stopping a frozen fullscreen game
  is still yours to ask for, but a program with a window beside a fullscreen game is not stopped. A
  screenshot of the screen, a workspace or one window is saved where Omarchy keeps screenshots and
  copied to the clipboard, and Jarvis looks at it too when its model can see pictures. A workspace or window that is
  not on screen is captured without switching to it (`grim` needed). Ask it to tell you when
  something shows up in a window or on the screen, and while `jarvisctl run` is up it checks now and
  then (every 20 seconds by default, for two hours by default, two watches at most) and says so;
  only a changed picture goes to the model. Ask it to watch a window for a freeze and it can
  say when the picture seems frozen and when it moves again. A freeze-only watch uses no model
  calls ([ADR 0021](docs/adr/0021-screen-watch.md)). It can also watch a program
  you name and say when it exits (closed, crashed or killed), is stopped, or is stuck waiting on a disk
  or device at three checks in a row over at least 30 seconds, and when it runs again; that reads only `/proc`, with no picture and no model.
- **Your own skills:** put instructions for a task of yours in `~/.config/jarvis-host/skills/<name>.md`, opening
  with a `---` block holding a `description:` line, and Jarvis reads them when a request needs them. They
  guide what it does and never let it do more than it otherwise could.
- **Skill plugins:** skills from marketplaces in the Claude Code format, enabled by name and kept at their
  newest commit once it has waited a week (`jarvisctl plugins`, [configuration](docs/configuration.md#plugins-skills-from-plugin-marketplaces)).
  Only a plugin's skills are used: its hooks, commands, agents and MCP servers never run. Nothing is
  downloaded until you enable a plugin. The configuration page shows how to put
  [ponytail](https://github.com/DietrichGebert/ponytail) (MIT, by Dietrich Gebert) in every chat request.
- **Omarchy questions:** Jarvis answers questions about Omarchy (settings, themes, key bindings, crashes,
  building an app) from the guides Omarchy ships in `/usr/share/omarchy/default/agents/skills/`. It reads
  them as reference text and never runs a command they contain.
- **Sums:** arithmetic, however you ask it (products, percentages, square roots, powers and the like), is
  worked out exactly by a calculator in code, never guessed by the model.
- **Boundaries:** every action is a typed operation checked by a policy engine in code before it runs, and
  every request, decision and result goes to an audit log. See [SECURITY.md](SECURITY.md).
- **Reminders and scheduled requests:** "remind me in 20 minutes", every weekday at a time, or every so
  many minutes; or a request Jarvis carries out later, such as pausing the music at midnight. Set them by
  voice or in the chat; the voice service says them when due. See
  [the ADR](docs/adr/0011-reminders-and-scheduled-requests.md).
- **About itself:** ask which model it runs, its version, its voice or how it is set up; it answers from its
  config and Strata's run config, and reads out its own config files, secrets hidden. It never changes them.
- **Time and weather:** the time, or the weather now, at an hour, later or in a named place, asked in any words.
  The time comes from this PC, for a city, a state or province, or a whole country. A country with several
  time zones (the United States, Russia, Australia) gets the time on each of its clocks. The weather comes
  from Open-Meteo, free and without an account. Set your home in [`[weather]`](docs/configuration.md).
- **Research:** questions it can't answer on its own go to a web search through a local SearXNG; it reads
  the best pages and says where the answer came from. Asked what Reddit thinks, it finds Reddit threads and
  reads their top comments from the Arctic Shift archive. By voice it tells you, in its own words, what it is
  checking and finding as it goes, and digs longer when you ask for a deep look. Start the search container
  once as [`[research]`](docs/configuration.md) says. What these send, and to whom, is in
  [docs/privacy.md](docs/privacy.md).
- **Downloads:** give it a video's address (YouTube and most video sites) and it downloads the video, or only
  its sound, into `~/Downloads` in the background, through the system's `yt-dlp`, and says when it is done.
  Only an address you typed or said yourself is taken, never one from a page or PC audio
  ([privacy](docs/privacy.md)).
- **Videos and web pictures:** ask what a video says or shows, from a link (YouTube and most video sites)
  or a video file on the PC, and Jarvis watches it: a transcript made on the PC, several frames it looks
  at, and its facts, up to an hour at a time or a part of a longer one. It can also look at a picture on
  the web, or at all the pictures of a page, itself.
- **CLI website checks.** In a trusted interactive chat, Jarvis can inspect
  [screenshots of an isolated page](docs/reference/chat.md#local-edits-and-checks)
  at desktop and phone widths. With Bun installed it can serve a public static
  folder on loopback, check the address and leave the site up until chat closes.
- **Clarifying questions.** When a choice changes the result, Web and the interactive
  CLI offer a recommended option, alternatives and room for a custom answer.
- **Web workspace and Sites.** Ask for a website in chat. Jarvis can edit, build and
  check the page in an isolated workspace and return a [private link](docs/web-chat.md#hosted-sites).
  Completed updates keep the address and audience. Ask for a draft to keep changes in Files.
- **Browser:** through [agent-browser](https://github.com/vercel-labs/agent-browser), which the installer requires, the chat opens
  pages that need a real browser (built by scripts, or used through a search box), reads them and shows you a
  picture of one. It runs headless with its own throwaway profile, reaches only public addresses, and asks
  before it clicks or types anything ([`[browser]`](docs/configuration.md#browser-the-headless-browser)).
  A page Jarvis built opens in a preview of its own that reaches only that page's folder, so it can check
  its work.
- **Listening to PC audio (off by default):** Jarvis can also take requests heard in what the PC plays, such as
  a Discord call. Jarvis keeps its source, and such a request changes nothing without your grant. Ask it what is being said there and it
  listens for up to a minute and tells you; with `audio.pc_audio_recall_s` set (10 seconds by default) it can also tell you what was
  just said. The audio is kept in memory and on disk only for the moment it is transcribed
  ([ADR 0015](docs/adr/0015-listen-to-pc-audio.md)).
  Ask by microphone to grant tool access to the monitored audio sources until you revoke it.
  Your tool settings still apply to their requests, and a serious action (a power change, a scheduled
  request, a change to memory) is never theirs to make.
- **Talking:** Jarvis starts speaking as soon as the first clause of its reply is written, making the
  speech while a cue still plays. Say "Hey Jarvis" while it talks and it pauses and listens. See
  [the ADR](docs/adr/0008-speak-while-writing-and-barge-in.md).

Not built yet: switching workspaces and running Omarchy's commands. The plan marks each
as planned.

## Browser chat

Run Jarvis in a browser on loopback or serve an invite-only site with Discord and Google sign-in.
Approve Discord testers by user ID and Google testers by email. Testers can link both sign-in methods to one profile.
See [browser chat setup](docs/web-chat.md).

## Install

Use an Omarchy desktop session on Arch Linux with PipeWire, WirePlumber, Voxtype, Git, uv,
system Python 3.14 and [agent-browser](https://github.com/vercel-labs/agent-browser) (`yay -S agent-browser`). Prepare the two models the installer leaves to their own tools:

1. Run `voxtype setup model` and download Whisper `large-v3-turbo`, the default speech model.
2. Install [Strata](https://github.com/niko1221/strata), run `strata launch`, and choose a model your
   GPU, RAM and disk can handle. When Strata writes `strata-<model>.json`, stop the server it started
   with `strata launch --stop`. Jarvis starts its own. See [model sizes and memory](docs/models.md).

There is no tagged release yet. Install from the development branch with:

```sh
curl -fsSL https://raw.githubusercontent.com/NecturaLabs/Jarvis/dev/install.sh | bash -s -- --branch dev --enable
```

The installer checks the required commands and prints how to install any that are missing. It clones
the `dev` branch by default, syncs the locked Python environment, and runs `jarvisctl setup`,
`uv run tools/get_models.py`, has agent-browser download its Chrome when it has none (`agent-browser
install`, into your home folder), and checks the installation with `jarvisctl doctor`. The tool downloads and
checks the SHA-256 of the default wake word, Silero VAD and Kokoro files (about 347 MiB combined). It puts the
`jarvisctl` command in `~/.local/bin`, on Omarchy's search path, unless a file of that name is already there;
then use the checkout's `.venv/bin/jarvisctl` for the host commands.

The default checkout is `${XDG_STATE_HOME:-$HOME/.local/state}/jarvis-host/checkout`. Set
`JARVIS_INSTALL_DIR` or pass `--install-dir PATH` to choose another disk or use a clean existing checkout
of the same repository and branch. New installs put Jarvis's model assets beside it in
`${XDG_STATE_HOME:-$HOME/.local/state}/jarvis-host/models`. Use `--data-dir PATH` to change that location.
A re-run keeps saved settings unless you pass new ones, checks for updates on the checkout's branch, and keeps model
files already present.

Jarvis keeps the model configured on a previous run. On first install, it uses the sole
`strata-*.json` it finds in Strata's usual `install/` folder. If there are several, or Strata is installed
elsewhere, use `--run-config PATH` or `JARVIS_RUN_CONFIG`. A prompt uses the terminal when one is
available. Pass options through `bash -s --` when piping. The same options work with `bash install.sh --branch dev` from a checkout.

```sh
curl -fsSL https://raw.githubusercontent.com/NecturaLabs/Jarvis/dev/install.sh |
  bash -s -- --branch dev --non-interactive --run-config /path/to/strata-model.json --enable
```

When `jarvisctl` says that its program is damaged, run the line it shows: `install.sh --programs` in the checkout gets
the right Rust programs again and changes nothing else.

Use `--dry-run` to print the commands or `--help` for the full list of options and environment
variables. If Strata's model is set to use all available VRAM (`--expert-cache auto`), pass
`--strata-vram-reserve-mib MIB` to leave room for the desktop and other programs.
[Configuration](docs/configuration.md#strata-where-and-how-strata-runs) explains how to choose it.

`--enable` starts both services now and with future desktop sessions. Without it, start them later with:

```sh
jarvisctl setup --enable
jarvisctl doctor --wait
```

Say “Hey Jarvis” and ask a question. Use `jarvisctl status` to see whether it is listening
and `jarvisctl logs` if it does not respond. The first model load may take a while.
[Configuration](docs/configuration.md#keeping-the-model-in-ram) covers the optional memory lock and
[session transitions](docs/playbook/session-transitions.md) covers sleep and microphone changes.

Spotify is optional. To connect it, use a Spotify Premium account and your own developer app.
Run `jarvisctl setup --spotify-client-id ID`, then `jarvisctl spotify-login` and follow
the printed redirect URI instructions. Run `jarvisctl restart` to pick it up in the running
voice service. Other media players use `playerctl` (`sudo pacman -S playerctl` if wanted).

### Update

Run `jarvisctl update` for a preview and `jarvisctl update --apply` to
install the update. The updater refuses local edits and divergent branches, defers while Jarvis is
handling a request, and restores the previous checkout if its checks or service restart fail.
Automatic daily updates are off by default. Turn them on or off with
`jarvisctl update --auto on|off`. See [update settings](docs/configuration.md#update).

### Uninstall

```sh
jarvisctl uninstall
```

It lists what it stops and removes and what it keeps, then asks you to type `yes`. It stops and disables
Jarvis's user units and removes them, the Python environment the installer made and the `jarvisctl` command
link. Your config, your data (memory, transcripts, the audit log, keys) and the model and voice files always
stay: `uninstall` never deletes them, and says at the end where they are (`jarvisctl forget` deletes
what Jarvis keeps about you, when you ask for it). The source checkout, the workspace,
Strata and its model and Voxtype's settings are never touched; delete the checkout yourself afterwards.
Running it again changes nothing. See [uninstall](docs/configuration.md#uninstall).

### Model on another machine

Jarvis runs everything on one PC by default. To move model inference to a machine you own, install
Strata and prepare its model there. With `jarvisctl` on both machines and SSH access to the backend,
run this on the backend, substituting your run-config path and SSH destination:

```sh
jarvisctl setup --backend --run-config /path/to/strata-model.json --ssh-target model-box --enable
```

Run the printed command on the client. It opens an encrypted tunnel, copies the key over SSH and
starts the voice service. The client still needs its audio files and Spotify setup. See
[configuration](docs/configuration.md#model-on-another-machine) for direct HTTPS and troubleshooting.

## Everyday commands

For coding, open `jarvis` in the project folder. Give it project checks and conventions in
[`.jarvis/AGENTS.md`](docs/reference/chat.md#jarvis-instructions). Web lookups use the gateway.

Use `jarvis` on Linux, macOS or Windows to open a terminal conversation. Sign in with
`jarvis login` and approve the device code in your browser. With a source build, set the
address first using `jarvis server https://chat.example.com`. See [client setup](docs/testers.md).

| Client command | What it does |
|---|---|
| `jarvis` | Start an inline conversation. Type `/help` for commands and Shift+Tab to change permissions. |
| `jarvis -r [ID]` / `jarvis -c` | Pick a [saved chat](docs/reference/chat.md#conversations) in this folder or continue the latest. Change its automatic name with `/rename`. |
| `jarvis --effort high -p "question"` | Send one request through the gateway. Use `producer \| jarvis` to read stdin. |
| `jarvis login` / `logout` | Sign this computer in to a Jarvis web chat gateway using the device grant (`--server URL`), or sign out and revoke the computer's token ([testers](docs/testers.md)). |
| `jarvis trust` | List folders trusted for tester mode, or forget one with `--remove FOLDER`. |
| `jarvis usage` | Show the signed-in account's tier, five-hour and weekly token usage, and hourly transfer limits with local reset times. |
| `jarvis --version` | Print the version. |
| `jarvis server [URL]` | Show or save the address for login. Use `--reset` for the release default. |
| `jarvis status` / `doctor` | Show the current connection or check login, gateway and voice detector cache. |
| `jarvis wake test` | Download and verify the public speech detector without opening the microphone. |
| `jarvis acp` | [Connect an editor](#using-jarvis-in-t3-code) to the gateway over standard input and output. |
| `jarvis --read-only` | Review a project without file changes, shell commands or service actions. See [local edits and checks](docs/reference/chat.md#local-edits-and-checks). |
| `jarvis spotify login` | Connect the Spotify account shared with your Jarvis Web profile. |
| `jarvis listen` | Dictate through the gateway. Hands-free listening is opt-in and sends speech bursts to the host. |

### Host commands

On an existing Omarchy installation, preview `jarvisctl migrate-paths --dry-run` before running
`jarvisctl migrate-paths`. It copies missing entries into `jarvis-host/` and keeps the originals.

These are the subcommands `jarvisctl --help` lists. `jarvisctl` on its own shows what is running and follows the log.

| Command | What it does |
|---|---|
| `jarvisctl webchat` | [Serve Jarvis Web and manage accounts](docs/web-chat.md). |
| `jarvisctl migrate-paths` | Copy missing host settings, state and cache. Preview with `--dry-run`. |
| `jarvisctl setup` | Write the config, the Strata profile and the user units (`--enable` also starts them). |
| `jarvisctl uninstall` | Stop and remove Jarvis's units, environment and command after a typed yes (`--yes` skips it); your config, data and models stay ([uninstall](docs/configuration.md#uninstall)). |
| `jarvisctl update` | Preview an update (its commits, changes and the old and new version), install it with `--apply` (a local Strata too, removing its old versions), or manage the daily timer with `--auto on\|off`. |
| `jarvisctl spotify-login` | Connect Jarvis to your Spotify account with PKCE (`--no-browser` prints the link to open yourself instead of opening a browser, then waits for the login). |
| `jarvisctl start` / `stop` / `restart` | Start Jarvis and its model server, stop both (which frees the model), or restart Jarvis after a config change: the voice service restarts, a stopped model server starts, and a running one restarts only when its settings changed. |
| `jarvisctl status` | Show what Jarvis is doing (idle, listening, thinking, speaking, paused, model loading or unavailable) and the model's state; `--json` prints one JSON object for a status bar. With local Strata, `--performance` adds first-token time, prompt reuse, decode speed, draft acceptance, context and memory use. |
| `jarvisctl pause` / `resume` | Let go of the microphone and free the model, until `resume` opens the microphone and loads the model again (or the voice service restarts). |
| `jarvisctl hush` | Stop Jarvis speaking now. |
| `jarvisctl unload` | Free the model's memory now, for example before a game. |
| `jarvisctl model` | Show the mode (normal or coding), each mode's model and whether it is loaded; `jarvisctl model coding` and `jarvisctl model normal` switch ([configuration](docs/configuration.md#coding-coding-mode)). |
| `jarvisctl doctor` | Check every part without loading the model: one line per check (`ok`, `FAIL` with its fix, or `note`), then how many checks ran and which failed. A model file is read whole the first time and when it changed. It warns when a local Strata is out of date. |
| `jarvisctl logs` | Follow service logs with local timestamps and colour-coded service and severity tags (Ctrl+C to leave). `--files` reads the JSON log files of the last 7 days instead. `--request ID` shows what every program did for one request; `--since`, `--level`, `--program` and `--account` narrow it, and `--follow` goes on with new records. |
| `jarvisctl help` | List the commands by group, each with what it does (the same as `jarvisctl --help`); `jarvisctl <command> --help` explains one command and its options, and a mistyped command gets a suggestion when one is close. |
| `jarvisctl -p <text>` | Send one typed request as if spoken. On a terminal, the lines of a long answer in progress (what the model is writing, how many tokens) go to standard error; the reply on standard output is unchanged. |
| `jarvisctl acp` | [Host configuration](docs/configuration.md#acp-jarvis-in-t3-code) for local Strata and announcements. |
| `jarvisctl wake [livekit\|azure]` | Show or switch the wake word model; `--model FILE` names the Azure `.table` file; `--words hey_jarvis,yo_jarvis` picks the LiveKit models that listen. |
| `jarvisctl plugins [list\|install\|uninstall\|update\|review]` | List the skill plugin marketplaces and what each plugin holds; `install PLUGIN@MARKETPLACE` enables a plugin (downloading its marketplace), `uninstall` disables it, `update` moves what is enabled to the newest commit that has waited `plugins.cooldown_days` (7) since Jarvis first saw it. `review [NAME]` shows the skill text a waiting commit changes and the marketplace file's changes, and `review NAME --accept COMMIT` (the commit id it shows, at least its first 32 characters) takes that commit at the next update. Nothing downloads while none is enabled. |
| `jarvisctl pc-audio [on\|off]` | Show or set listening to PC audio; `--apps discord,firefox` names the apps, `--all-output` listens to everything the PC plays. |
| `jarvisctl language [list\|add\|remove CODE]` | List the languages Jarvis hears, each checked against the speech model, and the ones it speaks; `add` and `remove` change the ones it hears, refusing one the model cannot hear ([languages](docs/configuration.md#languages-heard-and-spoken)). |
| `jarvisctl tools [NAME on\|off]` | List tools and their settings, or switch one on or off. |
| `jarvisctl speed [RATE]` | Show or set speaking speed (0.5 to 3.0; 1.0 is normal). |
| `jarvisctl voice [name]` | List Kokoro and configured RVC voices, or select one. Use `rvc:<name>` for an RVC entry, or a blend such as `'bf_emma*0.6+af_nicole*0.4'`. |
| `jarvisctl profile [live\|sandbox]` | Show the profile Jarvis runs in, or switch between your own (`live`) and the `sandbox`, which has its own memory, settings and persona and lets PC audio use the web, memory and talking tools without a grant ([configuration](docs/configuration.md#the-sandbox-profile)). |
| `jarvisctl run` | Run the voice loop in the foreground. This is what `jarvis.service` runs. |
| `jarvisctl say TEXT --wav FILE [--timings FILE]` | Speak text into a WAV file in a Kokoro voice or blend, with each word's and sentence's time in a JSON file, for narration and captions made elsewhere. Plays nothing. |
| `jarvisctl speech` | Serve the speech models to the voice service and Jarvis Web, with `audio.speech_process` on. This is what `jarvis-speech.service` runs. |
| `jarvisctl speech-test record\|score\|compare` | Record a private set of your own requests, score how well speech-to-text hears them (word errors, names, time), and compare two scores for a difference beyond chance. |
| `jarvisctl archive PATH.zip` | Export retained session transcripts and existing recordings to a private ZIP without starting Jarvis. Add `--input-recordings DIR` for microphone WAVs saved for debugging. |
| `jarvisctl memory [list\|search WORDS\|forget ID...\|correct ID TEXT]` | List the newest facts in long-term memory (`--all` for every one), search them, forget some after a question (`--yes` skips it) or put new words in place of one. `--unused DAYS` lists what was not used for that long. |
| `jarvisctl forget --everything` | Delete everything Jarvis kept about you (logs, conversations, notes, long-term memory, recordings, your Spotify login) after you type `forget everything`; refused while Jarvis or a chat window runs. It leaves your config and the model files. |

### Using Jarvis in T3 Code

If you haven’t signed in, run `jarvis login` in a terminal. In [T3 Code](https://github.com/pingdotgg/t3code),
open Settings → Providers → Add provider → Show more → Local ACP command.
Use the path to the installed `jarvis` executable and one argument, `acp`.
Existing providers that pass `acp --coding` use the same client and permissions.

Each thread uses the CLI’s gateway model. Choose the same thinking effort as in the
terminal, from `none` through `low` and `medium` to `high` (the default).
Open `jarvis` in the project folder first to trust it. You can chat without trusting
a folder. Use `acp --read-only` to review a trusted project without making changes.

Jarvis shows tool activity while it works and sends the answer once it is final.
Editors can answer permission requests automatically. Check the editor’s permission
settings before allowing commands. See [editor approvals and recovery](docs/testers.md#editor-sessions).

For scripts, add `--agent` to a noninteractive command, or set `JARVIS_AGENT_FORMAT=1`:
the answer is then one line of JSON with `command`, `ok` and `exit`, plus the command's own keys or its output
lines. Colour appears only on a terminal, and never with `NO_COLOR` set. The `jarvis-cli` skill lists the keys.

For `jarvis --agent -p`, inspect `outcome`, `tool_outcomes` and `checks` separately.
A completed request can still contain a refused edit or a failed check.
[Reading CLI results](docs/testers.md#reading-cli-results) explains the fields.

## Docs

- [docs/README.md](docs/README.md): the map of every document, and how far to trust each kind
- [docs/configuration.md](docs/configuration.md): every config key, its range and what needs a restart
- [docs/models.md](docs/models.md): the model, speech to text, voices, the wake word, latency and licences
- [docs/architecture.md](docs/architecture.md): the modules, the voice loop and one request end to end
- [docs/plan.md](docs/plan.md): architecture, design and phases, with what is built
- [docs/roadmap.md](docs/roadmap.md): what is planned, and what Jarvis will not do
- [docs/privacy.md](docs/privacy.md): what Jarvis keeps on disk and what leaves the PC
- [docs/adr/](docs/adr/README.md): decisions
- [docs/playbook/](docs/playbook/): how to work on the project, and its traps
- [SECURITY.md](SECURITY.md): scope and how to report a vulnerability
- [ACCESSIBILITY.md](ACCESSIBILITY.md): voice, terminal chat and keyboard-only use

## Status

Jarvis is pre-1.0 and has no tagged releases yet. It was built and measured on one machine (Omarchy, an RX
7900 XT and 64 GB of RAM); other hardware is untested. Jarvis migrates supported older configuration files as it reads them; see
[configuration](docs/configuration.md#where-things-live). Some PC operations (workspaces, Omarchy's commands)
are not built; [docs/roadmap.md](docs/roadmap.md) lists what is planned and
[docs/plan.md](docs/plan.md) says what is built. Changes are in [CHANGELOG.md](CHANGELOG.md).

## Licence

Jarvis is licensed under the GNU General Public License, version 3 or (at your option) any later version
(GPL-3.0-or-later); see [LICENSE](LICENSE). It imports `piper-tts`, which is GPL-3.0-or-later, in the same
process for both of its voices, so Jarvis as a whole has to be GPL-compatible, and GPL-3.0-or-later is the
licence the project uses for its own code too. Contributions are accepted under the same licence (inbound =
outbound). Every dependency, model and voice is listed in [docs/models.md](docs/models.md) and
[docs/configuration.md](docs/configuration.md), with its licence where it has been checked.

## Contributing

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) for what fits, the checks and the sign-off
(`git commit -s`). To work on the code:

```sh
uv sync                      # install the locked environment
uv run .lint/check.sh        # lint, format and type checks (tracked files only)
uv run pytest -q -m "not local"   # unit tests
```

Tests marked `local` need real hardware and services and never run in CI (`uv run pytest -m local`).
`tools/check.sh` runs everything CI runs in one command. `tools/install-hooks.sh` adds opt-in git hooks
for lint, affected non-local tests, the commit subject and private details. Rerun the installer to
refresh an existing copy of the hooks.

## Project layout

```text
packages/jarvis/src/jarvis             client, terminal, agent and shared policy
packages/jarvis-host/src/jarvis_host   voice service, PC tools, gateway and host CLI
  spotify/           the Spotify login, Web API client and operations
  prompts/           the system prompt
tests/               pytest; tests/conftest.py keeps every test off the network, audio and your home folder
fuzz/                Atheris fuzz harnesses for the code that reads hostile text (the Fuzz workflow runs them)
tools/               the checks CI runs (tools/README.md lists them)
docs/                configuration, models, architecture, plan, decisions (map: docs/README.md)
.github/             CI, issue forms, the pull request template, labels
.claude/ .codex/    agents and recipes for coding agents (see below)
.agents/            the recipes again, for Codex and other harnesses
```

## Working with AI agents

The repository is set up for coding agents. [AGENTS.md](AGENTS.md) (loaded by Claude Code through `CLAUDE.md`)
holds the product rules, commands, workflow and boundaries.

- **Agents** (`.claude/agents/`, mirrored for Codex in `.codex/agents/`): `jarvis-reviewer` (read-only review of a
  finished change) and `jarvis-slop-check` (the words of a pull request, docs and spoken replies).
- **Skills** (`.claude/skills/`, mirrored in `.agents/skills/`): `add-operation` (a new thing Jarvis can do),
  `add-dependency-or-voice` (licence and pin checks), `run-silent` (running Jarvis without sound or windows) and
  `jarvis-cli` (reading a command's answer with `--agent`, and changing what a command prints).
- **Tools** (`tools/`): `tools/check.sh` is the one command an agent runs before calling work done.

## Community

- [CONTRIBUTING.md](CONTRIBUTING.md): how to contribute
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md): how we treat each other (Contributor Covenant 3.0)
- [SUPPORT.md](SUPPORT.md): where to get help; questions go to
  [Discussions](https://github.com/NecturaLabs/Jarvis/discussions)
- [SECURITY.md](SECURITY.md): report a vulnerability privately
- [GOVERNANCE.md](GOVERNANCE.md): who decides what
- [ACCESSIBILITY.md](ACCESSIBILITY.md): what Jarvis offers today, and its gaps
- [CHANGELOG.md](CHANGELOG.md) and [docs/roadmap.md](docs/roadmap.md): what changed and what is planned
- [Issues](https://github.com/NecturaLabs/Jarvis/issues): the backlog

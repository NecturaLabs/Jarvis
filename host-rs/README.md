# Rust programs of the host

Programs that run on the computer that hosts Jarvis, never in the client testers install (`cli-rs/`).
This workspace is Linux only.

Each program says with `--version` which protocol it speaks and the digest of the sources it was built from.
Python uses a program of its checkout only while the checkout has the same sources
([ADR 0070](../docs/adr/0070-the-web-server-moves-to-rust.md#amendment-2026-12-22-an-old-build-is-not-used)), so
build again after every change. A new crate or program goes on the list in `contracts/programs.json`, and a new
crate also under `paths` in `.github/workflows/publish-host-programs.yml` when it lies outside `host-rs/`. That workflow
publishes the programs for installs without Cargo ([ADR 0077](../docs/adr/0077-builds-of-the-rust-programs.md)). The programs share `program/`: their build scripts use `host-rs/program/src/build.rs`,
`host-rs/program/src/address.rs` knows the owner's own networks, and `host-rs/program/src/lib.rs` has the version line and a panic message that says only where.

## `web`: `jarvis-web`

Serves Jarvis Web, with Python behind it
([ADR 0070](../docs/adr/0070-the-web-server-moves-to-rust.md)). `jarvisctl webchat serve` starts it
([web chat](../docs/web-chat.md#the-rust-server)).

| File | Holds |
|---|---|
| `main.rs` | Start and end |
| `link.rs` | The private socket to the Python server and its messages |
| `door.rs` | Which requests are answered here, and those answers |
| `files.rs` | The page's files, one copy for everyone reading |
| `plain.rs` | HTTP/1.1, and passing a connection on byte for byte |
| `tls.rs` | TLS, HTTP/2 and HTTP/3 |
| `quic.rs` | `quinn` as the `h3` crate wants it |
| `streams.rs` | One HTTP/2 or HTTP/3 request, read as the same request over HTTP/1.1 |
| `head.rs` | Request and reply heads |
| `api/mod.rs` | Who may ask what about accounts, and the shape of an answer |
| `api/sign_in.rs`, `oauth.rs` | Signing in and out, and what Google or Discord says of a person |
| `api/own.rs`, `owner.rs` | What an account sees and changes of itself, and the owner's pages |
| `api/chats.rs` | The list of chats, one chat as the page opens it, and changes to them |
| `api/artifacts.rs` | The saved artifacts in a workspace: their owner lists, reads, makes, edits, deletes and shares them |
| `api/files.rs` | The workspace's files as the page lists, reads, changes and downloads them, and how much an hour allows |
| `api/profile.rs` | An account's personality and voices, in its own `config.toml` |
| `api/memories.rs` | An account's memories and instructions: listed, searched and forgotten |
| `api/image.rs` | A picture for a message: who may send one now |
| `api/upload.rs` | A file of any kind, for a message, for Files or from a computer |
| `api/diagnostics.rs`, `hardware.rs` | Which services work now, and what this PC is |
| `api/room.rs` | How many bytes of large bodies are held at once, and how long to wait for one |
| `api/known.rs` | JSON of which only known fields are read |
| `api/gateway/` | What a signed-in computer may ask with its access token, and why it is refused |
| `socket.rs` | WebSocket frames: messages in, texts out |
| `api/gateway/chat.rs` | The terminal client's chat socket: many model calls on one connection, and how one is cancelled |
| `api/sites.rs`, `store/sites.rs` | Hosted sites: what their owner sees and changes, and the pages everyone else gets |
| `api/releases.rs`, `release/` | Making a site and its releases: reading a page as Python's `html.parser` does, taking its files from the workspace, and putting what it needs into it |
| `api/gateway/voice.rs` | Dictation, listening for the wake word, and speech, for the terminal client and the page. The models are asked over a talk with `speech/` |
| `speech/mod.rs`, `places.rs`, `sound.rs`, `kept.rs` | What an account has the speech models do, one thing of a kind at once; its recordings and spoken replies; WAV and Opus |
| `api/voice.rs` | What only the page asks of the voice: a recording turned into words, a saved reply read aloud, and samples of voices |
| `api/gateway/research.rs`, `recent.rs` | What a computer looks up: what it may ask, what may leave, and the filters with the user's last words. `jarvis-reader` does the look-up over `link::Talk` |
| `api/spotify.rs` | An account's Spotify: its sign-in from the page or a computer, and what a computer asks |
| `api/gateway/calls.rs`, `messages.rs` | A computer's model calls: the wait for a turn, what goes to the model server and what that cost |
| `workspace/` | What is done to those files: lists and previews, changes, downloads as they are or as a zip, a file fetched from the web for a request (`fetch.rs`), what an uploaded file is (`looked.rs`), and files that wait for their message (`waiting.rs`) |
| `api/shared.rs`, `pages/` | Artifacts as visitors see them, their sign-in for that alone, and Markdown as safe HTML |
| `accounts/src/access.rs`, `usage.rs`, `words.rs` | Who may enter, their sign-ins and sessions, and what each account used of its tier, for `jarvisctl webchat` too |
| `web/src/start.rs` | `jarvis-web serve`: reads what a site is served with, and starts Python behind it for what only Python does |
| `web/src/toolhost/` | `jarvis-web tools`: runs a request's tools in a sandbox for this server, and says what the model is told and which tools it has. `host.rs` takes the calls, `record.rs` holds what the request did and checked, `edits.rs` the files it changes, `sites.rs` its sites, `settings.rs` the profile's settings within the server's limits. Pages are read by `jarvis_host.reader`, in Python |
| `web/src/sweep.rs` | What `jarvis-web serve` tidies up every six hours: recordings that nobody sent, old logs, and chats that were quiet for a week, which it compresses |
| `serving/src/options.rs`, `told.rs` | What a site is served with: the options, the settings, the credentials and the rules of the page |
| `serving/src/certificate.rs` | The certificate the server makes for itself, kept while it is good for the site's name |
| `accounts/src/lib.rs`, `site.rs` | How those files are opened, made and changed, and what the owner switches with a file: maintenance and the web filters |
| `store/` | The other files of accounts: computers, consent, settings, chats, artifacts and sites |
| `shown.rs` | What is shown of a saved reply: its steps and todos, masked again |
| `told.rs` | What the log says of each request and sign-in |
| `words.rs`, `query.rs` | Text and queries read exactly as Python does |

`link.rs` and `packages/jarvis-host/src/jarvis_host/webchat/behind.py` are the two ends of one protocol.
Raise `PROTOCOL` and the number in `contracts/doctor.json`, which Python reads, when a message changes. The Python side refuses a program with another number,
and nothing is served.

## `tools`: `jarvis-tools`

Runs tools for the Python side ([ADR 0072](../docs/adr/0072-the-web-tools-move-to-rust.md)): the time and the
weather whole, every request of web search, page reading and Reddit (with their whole answers),
everything on Spotify
([ADR 0075](../docs/adr/0075-spotify-moves-to-rust.md)), and downloading and watching videos
([ADR 0076](../docs/adr/0076-videos-move-to-rust.md)). Python starts it with its first call
([configuration](../docs/configuration.md#tools-tools-run-by-the-rust-program)).

| File | Holds |
|---|---|
| `host-rs/tools/src/lib.rs` | The private socket to Python and its messages, and the calls under way by Python's number |
| `host-rs/tools/src/ended.rs` | A call's one line in the log |
| `toolbox/src/lib.rs` | `Toolbox`: begins calls, holds what outlives one, and waits for the end of everything when it is dropped |
| `toolbox/src/answer.rs` | Which library does a call, and the answers of the smallest ones |
| `toolbox/src/memory.rs` | Long-term memory as Python asks for it |
| `host-rs/tools/examples/relayed.rs` | A build for tests whose network ends at a local server, which may also be its clock and stand in for the programs it starts. Never installed. |
| `tools-web/src/lib.rs` | `Web::call`, one tool call and its answer |
| `tools-web/src/guard.rs` | Which addresses may be reached; which are public is in `cli-rs/outgoing` |
| `tools-web/src/address.rs` | Reading, checking and joining web addresses |
| `tools-web/src/client.rs`, `wire.rs` | HTTP/1.1 and HTTP/2, TLS, names and sockets |
| `tools-web/src/proxy.rs` | The only way out of a download's sandbox: public addresses, a credential and one count of bytes |
| `tools-web/src/body.rs` | A body up to its limit, decompressed |
| `tools-web/src/page.rs` | One page, picture or file, a checked redirect at a time, and cookies |
| `tools-web/src/search.rs`, `archive.rs` | SearXNG, and Reddit's archive with its pauses |
| `tools-web/src/answers/` | Whole look-ups: a search, a page, a Reddit thread and pictures in the words the model gets, and `World`, what they ask of their caller |
| `tools-web/src/reading.rs`, `passages.rs` | A page read once for a conversation, now or ahead, and the parts of a long one that best match what is looked for |
| `tools-web/src/found.rs`, `zonetimes.rs` | The links of a conversation and their numbers, and the times of a page on the user's clock |
| `toolbox/src/lookups.rs` | Those look-ups for one conversation, whose caller is asked through `lookups::Caller` |
| `tools-web/src/weather.rs`, `forecast.rs`, `places.rs`, `tools.rs` | Weather, clocks and regions, and their sentences |
| `tools-spotify/src/lib.rs` | `Spotify::call`, one step of one operation, and what an account's calls share |
| `tools-spotify/src/ops.rs`, `play.rs`, `queue.rs`, `player.rs`, `library.rs` | The operations |
| `tools-spotify/src/find.rs`, `names.rs`, `heard.rs` | What a request names, and how alike two names are by spelling and by sound |
| `tools-spotify/src/api.rs`, `net.rs` | Requests to Spotify: what is sent again and what never is, limits, the library |
| `tools-spotify/src/consent.rs` | The page at Spotify that asks the user, with `state` and PKCE, for every sign-in |
| `tools-spotify/src/tokens.rs` | The saved login, made and renewed under the lock Python takes too |
| `tools-spotify/src/world.rs`, `facts.rs`, `failed.rs`, `log.rs` | Time and chance, the shared facts, failures, the log |
| `toolbox/src/switching.rs` | `switch_model` and `switch_profile`: for whom it is, whose request it is, and what Python is asked meanwhile |
| `toolbox/src/documents.rs` | One PDF, Word or Excel file made, changed or redacted for Jarvis Web, by `cli-rs/documents` |
| `tools-artifacts/src/lib.rs` | `call`, one call about what Jarvis saves under `artifacts/` and its answer |
| `tools-artifacts/src/changes.rs`, `shown.rs`, `files.rs` | What a page is made from or changed to, what the model is shown of it in parts, and the files |
| `tools-desktop/src/lib.rs` | `call`, one call about the desktop and its answer |
| `tools-desktop/src/hyprland.rs`, `windows.rs` | Hyprland's socket, and the list of open windows |
| `tools-desktop/src/screenshot.rs`, `picture.rs` | What is taken, saved and copied, and pixels scaled as Pillow does |
| `tools-desktop/src/run.rs` | A program that is run to its end: its environment, time and output |
| `tools-desktop/src/open.rs`, `page.rs`, `names.rs` | A program started where the user wants it, a web page given to their browser, and which program a name means |
| `tools-desktop/src/change.rs` | A window shown, moved, made fullscreen or not, floated or closed, and read back |
| `tools-desktop/src/volume.rs`, `players.rs`, `control.rs`, `power.rs` | The PC's volume and media players through `wpctl` and `playerctl`, and a power change set on a timer |
| `tools-desktop/src/caller.rs`, `failed.rs` | Whose request may act, and why a call did not do it |
| `tools-desktop/src/going.rs` | Whether a call may still begin something |
| `tools-desktop/src/entries.rs`, `steam.rs`, `game.rs` | Installed programs, Steam's games, and which window may be a game's |
| `gate/src/lib.rs` | `decide`: whether a tool call may run, and what is said and logged of it |
| `gate/src/decide.rs`, `owner.rs` | The rules about who asked, about outside text, and about what only the user may do |
| `gate/src/request.rs`, `listing.rs` | What a request read, and the paths Jarvis printed in it |
| `gate/src/workspace.rs`, `path.rs` | Whose words name a file of a web chat |
| `gate/src/web/check.rs`, `words.rs` | The check of what the user's words allow in a web chat: what the model is asked, and its answer bound to those words |
| `gate/src/web/allow.rs`, `instruction.rs` | An edit, a command or a standing instruction held to them |
| `tools-about/src/lib.rs`, `about.rs` | `call`, one call about Jarvis itself, and what it says of how it is set up. `Web` is all that Jarvis Web is told |
| `tools-about/src/files.rs`, `hide.rs` | Jarvis's own settings files, a fixed list by name, and what is left out of them |
| `tools-guides/src/lib.rs` | `call`, one call about the guides the model reads: all of them, their list in the prompt, or a part of one |
| `tools-guides/src/shipped.rs`, `own.rs`, `plugins.rs`, `market.rs`, `omarchy.rs` | The four kinds: Jarvis's own, the user's, the enabled plugins' with the marketplaces that list them, and Omarchy's |
| `tools-guides/src/shelf.rs` | Which guides may be asked for by name, for the list of tools |
| `tools-guides/src/opened.rs`, `front.rs`, `json.rs` | Folders and files opened without following a link, a guide's head, and JSON as Python takes it |
| `tools-guides/src/prompt.rs`, `read.rs`, `parts.rs` | The list in the prompt, a guide as the model reads it, and long texts in parts |
| `tools-processes/src/lib.rs` | `call`, one call about running programs, the PC or a watch, and its answer |
| `tools-processes/src/table.rs`, `names.rs`, `windows.rs` | The processes as Linux lists them, what each is called, and its window |
| `tools-processes/src/protected.rs` | Which processes are never stopped, and why |
| `tools-processes/src/stop.rs` | One process checked, told to end and waited for |
| `tools-processes/src/find.rs`, `programs.rs` | The processes a name means, and every program with its memory and share of the processor |
| `tools-processes/src/stats.rs`, `report.rs` | What this PC is and how busy it is, and that in words |
| `tools-processes/src/sensors.rs`, `disks.rs` | The figures of the processor, memory, graphics card and sensors, and how full the disks are; how healthy they are is in [`cli-rs/disks`](../cli-rs/disks/README.md) |
| `tools-processes/src/watch.rs` | One look of a watch at a process, a window or a picture, compared with the look before |
| `tools-processes/src/bounded.rs` | Work that may hang in Linux itself: waited for once, for a limited time |
| `tools-memory/src/lib.rs`, `facts.rs` | `memory_save`, `memory_search`, `memory_forget` and a request's recall, and their words |
| `tools-memory/src/notes.rs` | `remember`: changes the notes, in the file and under the lock that Python uses too |
| `tools-memory/src/persona.rs`, `languages.rs` | `set_persona`: changes the style and the language, which the request's words must name |
| `tools-memory/src/details.rs` | `set_owner_details`: changes `[owner]` in the settings file |
| `tools-memory/src/request.rs` | Whose request may use them, and whose files it may see |
| `tools-memory/src/sessions.rs`, `sessions/words.rs` | `search_transcripts`: whose sessions, the places with the words, one session's exchanges; its words and limits |
| `tools-memory/src/sessions/kept.rs`, `matching.rs` | The transcripts' files, also compressed ones; a word as Python finds it |
| `tools-media/src/lib.rs` | `Media::download` and `Media::watch`, and what they ask of Python |
| `tools-media/src/ytdlp.rs`, `sandbox.rs` | yt-dlp's command, its sandbox and why it failed |
| `tools-media/src/bridge.rs` | `jarvis-tools bridge`: what runs in that sandbox and leads to the proxy |
| `tools-media/src/download.rs` | One download into the user's folder |
| `tools-media/src/watch.rs`, `video.rs` | One video watched: its sound, frames and facts, and what FFprobe and FFmpeg are asked |
| `tools-pc/src/lib.rs` | `call`, one tool call and its answer |
| `tools-pc/src/apart.rs` | `jarvis-tools match`: the process that a search with a regular expression starts, and ends in time |
| `tools-pc/src/boundary.rs`, `names.rs`, `path.rs` | Which paths are open, shell-style patterns, and where a path leads |
| `tools-pc/src/serious.rs`, `words.rs` | Why a shell command is serious, and how a shell splits it |
| `tools-pc/src/files.rs`, `search.rs`, `write.rs` | Listing, reading, searching and writing files |
| `tools-pc/src/commands.rs`, `shell.rs` | Running commands and ending them, and the user's own shell command |
| `tools-pc/src/coding.rs`, `sandbox.rs`, `limits.rs` | A command in a project folder, what its sandbox shows, and what every command may use |
| `tools-pc/src/background.rs` | Commands that go on in the background, and how each ends |
| `tools-pc/src/pattern.rs`, `plaintext.rs` | Python's regular expressions, and which files are text |
| `tools-pc/src/workspace.rs`, `found.rs` | Why the workspace cannot be written in, and what a result holds |
| `schedule/src/tools.rs` | Setting, listing and cancelling reminders and scheduled requests, and what the voice service asks of them |
| `schedule/src/store.rs` | The file of jobs, which several processes change: what is due is given out once, and begins once (ADR 0011) |
| `schedule/src/memory.rs` | What the voice service knows of the jobs besides the file. Python keeps it and sends it with each call, so a program can end at any time, and one that is started again beside the voice service takes no job for one that was left |
| `schedule/src/times.rs`, `job.rs`, `words.rs` | When a job is due, whether it came too late, and how that is said |
| `filter/src/lib.rs`, `question.md`, `first.md`, `clear.md`, `again.md`, `hurt.md` | The question to the model whether a request may go to the web, what each look adds to it, and what its answer means ([ADR 0079](../docs/adr/0079-two-uses-the-web-is-refused-for.md)) |
| `reports/src/lib.rs` | A report or plan as fields: its limits, its page, and what a page was made from ([ADR 0085](../docs/adr/0085-artifacts-are-filled-templates.md)). |
| `reports/src/page.rs`, `style.css`, `script.js`, `icons.rs` | The page around the sections. The servers allow the script by its hash. |
| `reports/src/markdown.rs`, `code.rs`, `chart.rs`, `html.rs` | A section's Markdown, code in colour, charts, and text that cannot become markup |
| `reports/examples/page.rs` | Writes the page of a JSON file, for looking at a change of the design |
| `cli-rs/local/src/calc.rs`, `fraction.rs` | The calculator, one for the terminal client, the engine and `calculate` here |
| `system/src/scope.rs` | A program in a systemd scope: when it may start, its time, its output and its end |
| `system/src/listen.rs` | Where the programs of a scope listen, and whether a connection is the user's own |
| `system/src/until.rs` | Until when a call may still change something |
| `system/src/state.rs` | A private JSON file with a version, its lock, and what happens to one that cannot be used |
| `system/src/alone.rs` | One change in a folder at a time, by a lock that the programs in Python take too |
| `system/src/file.rs`, `folder.rs` | Files opened without following a link, and private folders |
| `system/src/inside.rs` | The folders of a profile or workspace opened without following a link |
| `system/src/workspace.rs` | Whether Jarvis's folder among the user's files is safe to write in |

`lib.rs` in `tools` and `packages/jarvis-host/src/jarvis_host/toolprogram.py` are the two ends of one protocol:
raise `PROTOCOL` and the number in `contracts/doctor.json`, which Python reads, when a message changes. A line that the program cannot read is answered under its call's number
and ends nothing; Python sends no number that JSON does not have, nothing nested deeper than `DEEPEST` and no line longer
than `LONGEST_LINE`. Words, limits and tables come from `contracts/`:
`web.json`, `spotify.json`, `media.json`, `files.json`, `serious.json`, `shell.json`, `coding.json`,
`desktop.json`, `processes.json`, `schedule.json`, `about.json` and `skills.json`. The `tools-` libraries and
`system` know nothing of the socket. A Rust program that needs the calls in its own process uses a `Toolbox`; the
documentation of `toolbox/src/lib.rs` says what it must do.

Two groups of tests start real scopes and sandboxes, so they need a user service manager and do not run in CI:
`cargo test -p jarvis-system -- --ignored`, and `tests/test_media_program.py` with `-m local` and `JARVIS_TOOLS_RELAYED` set as below.

## `ctl`: `jarvisctl`

The program `jarvis-ctl`, behind the command `jarvisctl`. The script
[`packages/jarvis-host/scripts/jarvisctl`](../packages/jarvis-host/scripts/jarvisctl), which the package installs under
that name, starts it, and starts nothing in its place.
It starts the program only in the `.venv` of a checkout: the checkout, the program and every folder between them belong to
the user, and no one else, a group included, may write there.

The program must also be the one that was put there, by the `SHA256SUMS` beside it. A program that was found whole is
noted in `.whole` beside it, with its size, inode and times and the start of the PC, and read again once one of them
changed. A build without sums, such as one that Cargo made in the checkout, has to say its version within two seconds
instead. So does one on a PC whose `sha256sum` cannot run.

Where the program cannot be started, the script says why and what to run (`install.sh --programs`, or `chmod go-w` on
what others may write to), and ends with 127, for which systemd does not start a service again.

- `jarvis-ctl command <Python environment> <words…>` is `jarvisctl <words…>`. It answers every line itself, also for an
  agent (as one line of JSON) and in the `sandbox`. The words of the command line are in
  [`contracts/jarvisctl.json`](../contracts/jarvisctl.json), and a line is read as Python's `argparse` reads one. What it
  cannot do it says, with an exit code that is not 0; a fault of its own ends with 1.
  Its process becomes Python's (`python -P -m jarvis_host.cli`) only for what is written in Python still: `run`, `speech`,
  `say`, `speech-test`, `-p`, and `webchat serve` with `start = "python"` under `[webchat]`.
  Python reads no command line: it gets `run` or `speech` alone, the request of `-p`, the options of `webchat serve` in
  full, and every argument of `say` and `speech-test` by its name, as one JSON object.
  When it was built from other sources than the checkout has, it does `doctor` and `update` and leaves `run`, `speech` and
  `webchat serve` to Python. For the rest it names the command that repairs it and ends with 127.
- `jarvis-ctl repair <Python environment>` gets the published programs of the commit that checkout is at. `install.sh
  --programs` asks it of a whole build that is kept beside a damaged one.
- `jarvis-ctl settings check` takes the text of a `config.toml` on its standard input and prints every setting as JSON, or
  why the file is refused and which keys are wrong. The long-running Python programs compare that with their own reading when they start
  ([ADR 0081](../docs/adr/0081-one-definition-of-the-settings.md), `settingscheck.py`).

| File | Holds |
|---|---|
| `ctl/src/door.rs` | The answer to each command, and the few that Python does |
| `line/src/lib.rs`, `ctl/src/help.rs`, `wrap.rs` | The command line, and its help laid out as `argparse` and `textwrap` do it |
| `line/src/read.rs`, `values.rs` | A line read as `argparse` reads it, with what is wrong with it, and what each value may be |
| `ctl/src/server.rs` | The model server, here or on another machine: its state, its name and how fast it answers |
| `ctl/src/logs.rs`, `journal.rs`, `status.rs` | `jarvisctl logs` on the log files and on the journal, and `status` |
| `ctl/src/overview.rs` | `jarvisctl` without a command: what runs, the Spotify login, then the live log |
| `ctl/src/control.rs` | `pause`, `resume`, `hush` and `unload`: sent once at most |
| `ctl/src/ask.rs` | `-p`: one request, typed or piped, answered in this process by `jarvis-agent` |
| `ctl/src/pace.rs` | How a long answer of `-p` goes on, in lines on a terminal |
| `ctl/src/archive.rs` | `archive`: the kept conversations and recordings in one ZIP, which has no name until it is whole |
| `ctl/src/forget.rs` | `forget --everything`: what goes is in `contracts/kept.json` |
| `ctl/src/memory.rs` | `memory`: lists, finds, corrects and forgets on the store of `cli-rs/memory` |
| `ctl/src/doctor/mod.rs` | `doctor`: every part on a thread of its own with a limit, and the order they are told in. It answers also when it was built from other sources |
| `ctl/src/doctor/sound.rs`, `models.rs`, `server.rs`, `programs.rs`, `around.rs` | The checks and notes, with their words from `contracts/doctor.json` |
| `ctl/src/doctor/digests.rs` | The digests of the model files, kept in `model-digests.json`: a file is read whole again when its size, inode or times changed |
| `ctl/src/doctor/children.rs` | Ends what the doctor started, and what that had started, when the doctor ends |
| `ctl/src/doctor/python.rs`, `ran.rs` | What only Python can tell (`doctorfacts.py`), and a program run with a limit |
| `ctl/src/plugins.rs` | `plugins`: what it prints and saves. The work is in `services/src/plugins/` |
| `ctl/src/agent.rs` | An answer as one line of JSON for an agent |
| `ctl/src/shown.rs` | The settings commands when they only show: the setting, and the voices and languages there are |
| `ctl/src/change.rs` | The settings commands with a value. All of it is checked before anything is saved. Only a voice service that runs is restarted, and the model never |
| `settings/src/voices.rs`, `languages.rs` | The voices and languages there are to choose from, with the user’s own from `[audio]` |
| `ctl/src/tools.rs` | `tools`: every tool that this PC can offer, with its setting |
| `ctl/src/lifecycle.rs`, `migrate.rs` | `start`, `stop` and `restart`, and `migrate-paths`, on the library `services` |
| `ctl/src/setup.rs` | `setup` and `uninstall`, on the library `services`: the options, the question and the key at a terminal |
| `ctl/src/update.rs` | `update` with all its options, for the timer's job too, on the library `services`. It goes on when the checkout, or the program itself, is replaced meanwhile. The new version checks itself (`finish.rs`) |
| `ctl/src/finish.rs` | `jarvis-ctl finish`: what the new version does itself of an update, asked by the one before: the files of the services, whether they can run and answer, and the Rust programs |
| `ctl/src/spotify.rs` | `spotify-login`: the server on 127.0.0.1 that the browser comes back to, for one login. The consent page and the saved login are `tools-spotify`'s |
| `ctl/src/webchat.rs` | `webchat`: who may enter Jarvis Web, tiers, use, maintenance and the web filters, by the rules in `accounts`; `serve` is Python's |
| `ctl/src/private.rs` | The user's own private files, read only when no one else can |
| `ctl/src/performance.rs` | What the model server says of its last request |
| `ctl/src/switch.rs` | `model` and `profile`, which show and switch |
| `settings/src/definition.rs` | `contracts/settings.json` as types |
| `settings/src/check.rs` | A file held against it: types, limits, defaults |
| `settings/src/rules.rs`, `address.rs` | The rules that are code, by their name in the contract |
| `settings/src/migrate.rs` | Files of older releases |
| `settings/src/older.rs` | What TOML 1.1 allows and Python, which reads 1.0, refuses |
| `settings/src/write.rs` | A change to a file that leaves the rest of it alone |
| `settings/src/folders.rs`, `words.rs` | Folders, paths and text as Python reads them |

Raise `PROTOCOL` in `ctl/src/main.rs`, `settingscheck.py` and the script `jarvisctl` when the answer changes its form. A new setting goes
into the contract, the Python model, `docs/configuration.md` and `config.example.toml`; `tests/test_settings_definition.py` says what is missing.

## `services`: the units, and what starts and stops them

The library behind `plugins`, `setup`, `start`, `stop`, `restart`, `uninstall`, `update` and `migrate-paths` of `jarvisctl`, with
parts for the doctor. It writes from `contracts/services.json`, and `contracts/cases/services.json` holds the bytes. The cases in
`lifecycle.json` hold `start`, `stop` and `restart` to the same calls, words and exit codes, with a script in the place
of `systemctl`. Those in `setup.json` and `uninstall.json` do so for `setup` and `uninstall`, and compare what they
leave behind. Those in `builds.json` do so for the programs an update brings, those in `strata-updates.json` for
Strata's updates, and those in `own-updates.json` for an update of Jarvis itself: Git runs for real there, on a made-up
checkout. These also hold the daily timer, Strata's step of an update and the lines of `jarvisctl doctor` about
updates. `stopped-updates.json` has the updates that a signal ends. The words of all of them are in `contracts/updates.json`.

| File | Holds |
|---|---|
| `services/src/units.rs` | The systemd user units, how a value is written into one, and why they are as they are |
| `services/src/profile.rs` | The profile the model server starts with: its run config with Jarvis's limits |
| `services/src/runconfig.rs` | Strata's run config of a model, and the model's name |
| `services/src/engine.rs` | What is installed of Strata: paths moved to the version in use, the picture reader |
| `services/src/strata.rs`, `place.rs` | `[strata]` in both modes, and where Jarvis's files are |
| `services/src/lifecycle.rs` | `start`, `stop` and `restart` |
| `services/src/migrate.rs` | Copies what the host kept in the terminal client's folders, each entry whole or not at all |
| `services/src/setup.rs` | `setup` in its three roles: all of Jarvis here, only the model server, or a client of one |
| `services/src/renew.rs` | The files of the services in an update, and whether the code that is still Python loads |
| `services/src/loading.rs` | The line on a terminal while the model loads |
| `services/src/systemd.rs` | `systemctl --user`: calls, states and when a unit started |
| `services/src/memory.rs`, `mode.rs` | Whether the model fits in the free memory; the mode and the locks it shares with Python |
| `services/src/server.rs` | What the model server says of its model, and the asking to load or unload it |
| `services/src/switching.rs` | The switch of modes, for `jarvisctl model` and all that Python asks for: whole, or put back; the way back when idle and the repair of a killed one |
| `services/src/profiles.rs` | The choice between live and the sandbox, with its folders, audit and note |
| `services/src/files.rs` | Files written whole, and private ones |
| `services/src/saving.rs` | Saves settings under the lock Python takes, too |
| `services/src/keys.rs`, `terminal.rs` | The model server's key, and how one is typed without being shown |
| `services/src/workspace.rs` | Makes Jarvis's folder among the user's files, or says why it cannot be used |
| `services/src/uninstall.rs` | What an uninstall stops, removes and keeps |
| `services/src/environment.rs` | Whether everything in the Python environment came with Jarvis, and its removal |
| `services/src/record.rs` | The record of what an install made, for `uninstall` |
| `services/src/programs.rs` | Whether a Rust program can be used: it is there, whole, and of the version and sources that are wanted |
| `services/src/builds.rs` | The builds of the Rust programs an update puts into a checkout: published ones after their checks, or Cargo's |
| `services/src/strataupdate.rs` | Strata's own updates: what its feed offers, the test start, and which old versions may go |
| `services/src/update.rs`, `checkout.rs` | `update`: what a newer Jarvis brings, and the checkout it moves forward |
| `services/src/unfinished.rs` | The note by which the next `update` finishes one that was cut short |
| `services/src/newer.rs`, `timer.rs` | A newer Strata, installed only while its server runs, and the timer of the daily update |
| `services/src/apply.rs` | One update while the services are down, and the way back. What was stopped stays so |
| `services/src/ran.rs` | Which services ran before an update, and which it still has to bring back |
| `services/src/steps.rs`, `ways.rs`, `runner.rs` | The steps of an update, one program each, and how a program is run and ended |
| `services/src/plugins/mod.rs`, `git.rs` | The plugins the user enabled: their lock, what a killed run left, and Git with only the settings and variables of `contracts/plugins.json` |
| `services/src/plugins/fetch.rs`, `heads.rs` | A commit brought beside, judged and put in its place whole, and the record of when each was first seen |
| `services/src/plugins/sync.rs`, `review.rs`, `install.rs`, `list.rs`, `change.rs` | What `jarvisctl plugins` does, and the doctor's notes |
| `services/src/signals.rs` | Which signals stay ignored, as after `nohup` |
| `services/src/statefile.rs` | A private file with a version |
| `services/src/python.rs` | Errors and lines as Python writes them |
| `services/examples/plugins.rs` | One thing done with the plugins of a made-up home, at a time and with a size limit that a test sets |
| `services/examples/served.rs` | Writes what the model server is given in a mode, or says it, for the tests of a switch |

## `operations`: what Jarvis can do

A library that reads `contracts/operations/` as Python does ([how a file is written](../contracts/README.md#operations)).
It runs no tool. A caller hands it the settings and what is there on the computer, and gets the tools of a front end
in the order in which the model has them. The cases in `contracts/cases/operations.json` hold both languages to the same
answers.

| File | Holds |
|---|---|
| `operations/src/offer.rs` | `Ask`, who asks and with what is there, and `offered`, the tools of it |
| `operations/src/contract.rs` | The files, who has a tool, and the order |
| `operations/src/reading.rs`, `given.rs` | A definition with its places filled in, and what fills them |
| `operations/src/operation.rs`, `check.rs` | One tool as the model gets it, and the check of a call's arguments |
| `operations/src/pc.rs` | What there is on the PC: `There::of_pc`, `boundary` for where files are open, and Jarvis's own files. For `jarvisctl tools`, and for whoever runs the tools here |
| `operations/src/groups.rs` | The groups that `use_tools` opens |
| `operations/src/web.rs` | The same tools in the words of Jarvis Web, and as the engine of its chats takes them |
| `operations/examples/told.rs`, `looked.rs` | Say what the library makes of a case, and compare what it finds on a PC, for a comparison with Python |

## `agent`: a whole request of the user of this PC

What `jarvis_host/app.py` and the agent of `packages/jarvis` do around a request on the PC. `jarvis-ctl`
answers `-p` with it (`ctl/src/ask.rs`).

| File | What it does |
|---|---|
| `agent/src/setup.rs` | What a front works with in a mode: its settings, limits, tools, and where they may read and write |
| `agent/src/prompt.rs`, `said.rs` | The system prompt, from `contracts/prompts/` and `contracts/prompt.json`, the same bytes as Python's |
| `agent/src/webprompt.rs` | The same for Jarvis Web, whose user is somebody at a browser |
| `agent/src/notes.rs` | What follows it and may change with each request: the day, the voice, the style, the user's details and their notes |
| `agent/src/limits.rs`, `mode.rs` | What a request may use, and the settings as coding mode has them |
| `agent/src/start.rs`, `room.rs` | What the engine is given for a request, and how much of the window the conversation may take |
| `agent/src/tool.rs` | What a call of a tool brings or how it fails, and the `Group` that a kind of tools is |
| `agent/src/groups/` | The groups of tools, a file for each: what the toolbox must know, what it asks back, and what it answers |
| `agent/src/request.rs` | A request from the user's words to the reply, with its audit log and transcript, what long-term memory has on it, and a change of mode in the middle |
| `agent/src/talk.rs`, `fit.rs` | What a front goes on with after a request: the conversation in its room, and its tools for each mode |
| `agent/src/modes.rs` | The mode that all programs share, as a request follows, leaves and changes it |
| `agent/src/voice.rs`, `groups/service.rs` | The requests of the voice service (`voiceagent.py`) over the private socket of `jarvis-tools`: what is said and asked while one runs, a stop, and the tools that only that service can do. The lines are in `contracts/voice_agent.json` |
| `agent/src/glance.rs` | One question to the model about a picture that a watch took: whether it shows what the user named |
| `agent/src/run.rs` | A request worked out by the engine in this process: its questions reach the model and the tools, its words the front, and a stop reaches all of them |
| `agent/src/calls.rs`, `gate.rs` | A call of the model from the check of its arguments, through `jarvis-gate`, to what the model reads of it |
| `agent/src/turn.rs` | What a request did so far, and what decides how it goes on |
| `agent/src/model.rs`, `server.rs` | What a request needs of the model, and the model server of the settings, with a client for each mode |
| `agent/src/conversation.rs` | The conversation a front goes on with: what of it fits, its summary, and its file, as `jarvis/memory.py` keeps it |
| `agent/src/expire.rs` | Deletes what was kept longer than `[privacy] keep_days` |
| `agent/src/audit.rs`, `endings.rs` | What the audit log and the log keep of a request, and what the user hears of one without an answer |

## `reader`: the client of `jarvis-reader`

Starts the Python process that makes text of pages and drives a browser, asks it, and lets it end after a minute without
a question ([ADR 0087](../docs/adr/0087-a-small-process-reads-pages.md)). `jarvis-web` and `agent` use it. `reader/src/talk.rs`
hands a talk over to it. What is said in one has the format of `speech/src/talk.rs`.

## `logs`: the log files

Writes Jarvis's log files for a program that no Python process started
([ADR 0074](../docs/adr/0074-one-log-format-for-every-program.md)). The head of `logs/src/lib.rs` shows how a program uses it.

| File | Holds |
|---|---|
| `logs/src/lib.rs` | `LogFiles`: opens the files for a program, and gives the places its lines go to |
| `logs/src/line.rs` | One line: what may be in it, in Python's order |
| `logs/src/files.rs` | The files of a process by day and size, the share of each account, and the clean-up of old files |
| `logs/src/model_log.rs` | The model server's log, moved aside once it is large |
| `logs/examples/written.rs` | Writes what `tests/test_log_program.py` says, which compares the files with Python's. Never installed. |

## `speech`: asking the speech service

A library for whoever speaks or listens through `jarvisctl speech`
([ADR 0069](../docs/adr/0069-one-speech-process.md)): `jarvisctl`'s Python client in Rust.

| File | Holds |
|---|---|
| `speech/src/lib.rs` | The connections, and the requests: how names sound, words of a recording, a text read aloud |
| `speech/src/request.rs` | One request until its last answer, how it is stopped, and why it failed |
| `speech/src/listen.rs` | A dictation and the wait for the wake word, which go on when the service comes back |
| `speech/src/talk.rs` | Messages of JSON and raw bytes over a socket, also those of `reader` |

## `model`, `records`, `pictures`: what every request needs

Libraries for whoever runs a request with the engine: Jarvis Web, and Jarvis on this PC.

| File | Holds |
|---|---|
| `model/src/server.rs`, `trust.rs` | The connection to the model server, and which certificate one on another machine may show |
| `model/src/client.rs` | One question to it and its answer: what is sent, the pieces as they come, a second try, and why there is none |
| `model/src/fault.rs` | Why there is no answer, in the user's words and in those of the audit log (`contracts/model_server.json`) |
| `model/src/pc.rs`, `openers.rs` | The server as the requests of this PC ask it, one client for each mode: the look at the memory before a load, whether it is off, and the first words that are made less likely. Nothing calls it yet |
| `model/src/calls.rs` | The model calls of one request, one at a time, each in the model's turn |
| `model/src/asks.rs`, `spent.rs` | The model as the filters ask it, and what a call costs |
| `model/src/stand.rs` | A stand-in for the model server, for tests (`--features stand`) |
| `records/src/transcript.rs`, `typed.rs` | What is kept of a request in its chat's transcript, without a password that was typed into a page |
| `records/src/actions.rs` | How many actions ran in a while, in a file that all programs of a profile share |
| `records/src/bytes.rs` | Digests, and names nobody can guess |
| `pictures/src/lib.rs` | A picture someone sent: checked, shrunk and written anew |

## `engine`: `jarvis-engine`

Answers requests in Jarvis Web's sandboxes ([ADR 0073](../docs/adr/0073-jarvis-web-on-the-rust-engine.md)). The
program itself is [`cli-rs/process`](../cli-rs/process/README.md). It is built from `host-rs/` so that it
carries a digest of its sources. `cli-rs/` cannot do that, because nothing there may depend on a file outside it.

## Checks

~~~sh
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo build --release --locked --bins --examples
export JARVIS_WEB_PROGRAM=$PWD/target/release/jarvis-web PYTHONPATH=tests
export JARVIS_APART_PROGRAM=$PWD/target/release/examples/apart
cd .. && uv run pytest $(grep -lE '^from (front_|speech_sides)' tests/test_webchat*.py)
export JARVIS_CTL_PROGRAM=$PWD/host-rs/target/release/jarvis-ctl JARVIS_PLUGINS_PROGRAM=$PWD/host-rs/target/release/examples/plugins
export JARVIS_TOOLS_RELAYED=$PWD/host-rs/target/release/examples/relayed JARVIS_SERVED_PROGRAM=$PWD/host-rs/target/release/examples/served
uv run pytest tests/test_plugins.py tests/test_pluginsync_git.py tests/test_ctl_*.py
uv run pytest tests/test_web_ops.py tests/test_web_leaves.py tests/test_web_addresses.py tests/test_web_services.py \
  tests/test_web_places.py tests/test_web_passages.py tests/test_web_zonetimes.py tests/test_web_answers_program.py
uv run pytest tests/test_webchat_web_state.py tests/test_webchat_gateway.py
uv run pytest -p rust_spotify_plugin tests/test_spotify_ops.py tests/test_spotify_more.py tests/test_spotify_shortcuts.py
uv run pytest tests/test_spotify_program.py
uv run pytest tests/test_media_download.py tests/test_media_watch.py
uv run pytest tests/test_pc_files.py tests/test_workspace.py
uv run pytest tests/test_rustfiles_program.py
uv run pytest tests/test_pc_shell.py
uv run pytest tests/test_pc_coding_shell.py
uv run pytest tests/test_longterm_ops.py
uv run pytest tests/test_memory_program.py tests/test_memory_tools_program.py
uv run pytest tests/test_notes.py
uv run pytest tests/test_notes_program.py
uv run pytest tests/test_session_search.py tests/test_transcript.py tests/test_agent_transcript.py
uv run pytest tests/test_session_search_program.py
uv run pytest tests/test_persona.py tests/test_owner.py
uv run pytest tests/test_persona_program.py
uv run pytest tests/test_rustcalc.py tests/test_client_office.py tests/test_client_pdf.py \
  tests/test_document_cases.py
JARVIS_LOG_PROGRAM=$PWD/host-rs/target/release/examples/written uv run pytest tests/test_log_program.py
cargo build --release --manifest-path host-rs/Cargo.toml -p jarvis-agent --example stand
uv run python tools/run_tests.py $(grep -lw rust_agent tests/test_*.py)
~~~

The tests of Jarvis Web start `apart`, a `jarvis-web` that takes what a test puts in the place of a real service
(`tests/front_server.py`); what it asks Python for reaches the test's own process. `tests/fixtures/web/*.json` holds what
Python's server answered before it was removed. The `-p` commands run the tests of Spotify with a program
doing the work. `examples/plugins` does one task of the plugins, with a `git` that asks the test, and `examples/served` writes what `jarvisctl` gives the model server. `test_spotify_program.py` has both languages renew one login at once and ends the program at bad
moments. `test_web_answers_program.py` holds look-ups over a made-up web to what both languages once said of it.
`test_rustfiles_program.py` stops the program with a write and lets it go on later. `test_memory_tools_program.py` ends recalls and changes
halfway. `test_notes_program.py` has several processes change one file of notes at once, and also ends the
program meanwhile; `test_persona_program.py` does the same with the style and the settings file. `contracts/cases/spotify_*.json` holds the rules for Spotify's requests, logins and names
(`tests/test_spotify_cases.py`), and `contracts/cases/web_*.json` holds what both languages must do with addresses,
redirects, bodies and Reddit's limits; `cargo test` and `tests/test_web_cases.py` run it.
`contracts/cases/session_search.json` holds made-up transcripts and what a search of them answers, for `cargo test` and
`tests/test_session_search.py`. `contracts/cases/sources.json` holds the digest to one rule in both.

The test files that import `tools/rust_agent.py` have the voice's agent work out their requests, with tools, a model and
hooks of their own. `JARVIS_AGENT_STAND` names its program; without it they take the debug build, and where there is none they are
skipped, or fail with `JARVIS_NEEDS_SANDBOX`.

The `Host programs` workflow
(`.github/workflows/host-programs.yml`) runs all of them: one job builds the programs, jobs side by side test
them, and one compiles them on Arch. Its runs on `dev` keep the built dependencies that a branch starts from.
A step there that lists its test files needs a new one added. The `Rust
advisories` workflow looks up known vulnerabilities in the locked crates, as `tools/check.sh` does with `cargo-deny`.

## `kinds`: what a file is

Tells programs, macros and archives that cannot be read from everything else, by their content
([ADR 0093](../docs/adr/0093-files-are-looked-at-before-they-are-kept.md)). `keep` also gives a zip or tar without the programs in it.
`jarvis-web look` runs it in a sandbox.

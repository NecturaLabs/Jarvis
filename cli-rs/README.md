# Native Jarvis client

Jarvis Web installs the standalone client as `jarvis`. Run it to sign in and
open a chat. Use `jarvis acp` in your editor. The development binary keeps
the name `jarvis-rs` so it can run alongside an installed copy.

From this directory, run `cargo test --locked` and `cargo build --release --locked`.
Run `target/release/jarvis-rs --agent server` to inspect the gateway for
the next login. The Windows executable ends in `.exe`.

The client keeps its settings and state in the XDG folders. Set absolute `XDG_CONFIG_HOME`,
`XDG_STATE_HOME` and `XDG_CACHE_HOME` paths to a disposable profile for testing.
The process tests create their own profiles.

Run `cargo test --locked -p jarvis-rs --test secure_transport` to check the
first secure WebSocket connection. Repeat with `--no-default-features` for
text-only builds. The gateway alone omits the updater’s TLS provider, and
plain HTTP fixtures skip TLS setup entirely.

## Contract checks

The client embeds files from the repository's [`contracts/`](../contracts/README.md), which the
server and the web page read, too. The crate `contracts` reads limits and lists from them
while it compiles. `catalog.json` holds the tool descriptions, and `help.json` the help
text and settings names. The prompt begins with `guides/system.md`. Edit them by hand.
The catalog lists all optional services. A running client must also
check availability, channel, trust and permission mode before dispatch.

The **Native client** workflow builds standalone archives for Linux and Windows
on x64 and for Macs with Apple silicon. These archives are test artifacts. They do not update
the public installer.

## Exercise a test build

The [distribution guide](distribution/README.md) covers the per-user launcher,
installation, migration, update, rollback and removal. CI packages two signed
offline builds per platform. They share a disposable public key for the
duration of that job. Each job discards the private key. These test builds
have no live update site.

Start in a disposable project and profile. With a configured gateway, interactive chat prompts for device sign-in on first use. Run `jarvis-rs login` to switch accounts,
`jarvis-rs` for chat, `jarvis-rs -p "your request"` for a single turn or
`jarvis-rs acp` from an editor. Settings, trust and sessions saved by the retired Python
CLI carry over.

[`disks`](disks/README.md) reads how healthy the computer's drives are. The client's tool `disk_health` and the host's `pc_stats` use it.

The [engine](engine/README.md) carries out each request and asks the client for
everything outside it. The voice agent and Jarvis Web will use the engine through
[`jarvis-engine`](process/README.md), a separate program that is not in the client. The [terminal](terminal/README.md) keeps chat on a temporary screen and
prints the transcript on exit. A line-based reader is also available.
The [local tools](local/README.md) apply the project's
permissions before reading or changing files. Document tools write a new
copy. PDF redaction requires sandboxed Poppler on Linux. Some PDF fonts
and form structures cannot be edited yet.

Voice is optional. Build with `--no-default-features` for a text client
or run with `--no-voice` to suppress microphone use and spoken replies.
On Linux the voice client uses PipeWire or PulseAudio command-line tools.
Windows and macOS use their system audio APIs. Wake listening runs Silero
locally and sends speech bursts to the signed-in gateway. The first use
downloads the VAD model. A cancelled download leaves the existing cache
intact. `listen --no-speak` prints replies without playing them. If a
transcription fails, the listener reports the error and can hear the next wake.

## Let the people in a call talk to Jarvis

`jarvis --pc-audio` hands Jarvis to the people in a call, on Linux with PipeWire. It is off until the client's
`config.toml` (`~/.config/jarvis/config.toml`) names the apps to hear:

    [pc_audio]
    enabled = true
    apps = ["discord"]

Only what those apps play is heard, never the microphone. An empty list means nobody. A request starts with
"Hey Jarvis". For 10 seconds after an answer another one needs no wake word, and the wake word stops an answer.
So that they hear Jarvis, share your **whole screen with its sound**. A shared window does not carry Jarvis's voice.
They then hear everything else your computer plays, too.

Callers can chat, ask for sums, the time and the weather, look things up on the web and Reddit, and control what
Spotify plays: play, pause, skip, seek, shuffle, repeat and queue. They can hear the names and sizes of your playlists.
Everything else is refused in code, whatever they say: files, commands, notes, volume, your other devices, your liked
songs and any change to a playlist. The time without a place tells them your time zone. How your account stands, such as
a limit that was reached, is shown to you and not told to them.
[The list](../contracts/callers.json) says it exactly, and [ADR 0078](../docs/adr/0078-callers-talk-to-the-terminal-client.md) why.

The mode is fixed: only `--effort` goes with it, and nothing leads in or out while it runs. The keys scroll, `Esc` stops
an answer and `Ctrl+C` twice quits. Only one can run at a time: a second one says so and ends. Its chats are kept in `sessions/callers` of the state folder. No other chat lists,
resumes or reads them. The next chat or call opened in the terminal or an editor deletes those older than `privacy.keep_days`
(30), but none that still runs. When it cannot, it says so and opens all the same. `jarvis archive` leaves them out, and `jarvis forget --everything` deletes them.

What the people in the call say goes to your signed-in server to find the wake word and to write requests down. Tell them.

## What Jarvis opens and searches for

An address that you wrote or piped in, that a search found or a page showed in the chat, or that belongs to one of your
hosted sites, opens as it is. One from a file, a preview or a command does too, until text of the web comes into the chat.
A file that an editor links to counts as a file: only its name comes with your message. In the chat of a call, what the
callers say counts like your own words do in yours.
One that Jarvis put together itself is refused when it holds a key, a token, a password or a card number, unless it leads to
this computer. The crate `outgoing` holds the rule, and `host-rs/tools-web` reads addresses with it, too. The chat keeps
digests of the addresses, never the addresses, so a resumed or compacted chat still knows them.

A search, or a place whose weather is looked up, is not sent when it holds a key, a token, a password or a card number.
Once the chat holds text from a page, a file or a command, it is not sent with an e-mail address, a phone number or the address of
a private network either, and in the chat of a call never. Jarvis is told which kind of text it was and searches without it.

## Answer a clarifying question

The interactive terminal highlights the recommended choice first. Use the arrow
keys or type your own answer. Enter accepts each choice and sends the answers
after the last question. Escape dismisses the picker without sending anything.

With local workspace permission, submitted media is copied to the session's
private scratch folder for tools. Files and artifacts use the existing workspace
permissions. The CLI has no controls for changing a Web profile.

Jarvis can also copy one file of any kind, up to 50 MB, from this computer to your files in Jarvis Web or back, and
give a file there another name. A copy never replaces a file. Keys and logins, such as `.env` or `id_rsa`, are never sent.
What comes from Jarvis Web is saved without the right to run, and Windows treats it like a download.

## Check the workspace

On macOS the temporary directory often starts with the `/var` symlink.
Run `export TMPDIR="$(cd -P -- "$TMPDIR" && pwd -P)"` before running the
tests directly. The [verification script](verify.sh) does this for CI.
Private profile directories must have no symlinks in their paths.

Run `cargo test --locked --workspace --all-features -- --test-threads=1`
with audio disabled. Tests use local fixtures, including a loopback gateway
for streaming, editor requests and permissions. Run `cargo fmt --all --check`
and `cargo clippy --locked --workspace --all-targets --all-features -- -D warnings`
before submitting changes.

One test of the voice crate needs a real PipeWire. [`voice/tests/private-pipewire.sh`](voice/tests/private-pipewire.sh)
runs it in a sandbox without a sound device:

    program=$(cargo test --no-run -p jarvis-voice --message-format=json | jq -r '.executable // empty')
    voice/tests/private-pipewire.sh "$program"

## Compatibility

Memory listings use the local calendar date. The JSON fields `saved`,
`changed` and `used` stay in UTC. The client and gateway use Jiff 1.1.1
under the MIT license for these time conversions.

`/compact [focus]` summarizes the conversation, with what its tools returned, into
a structured summary (requests, decisions, files, errors and fixes, open tasks,
where the work stopped, next step). The latest one or two turns stay word for word
while they take under 30% of the window. A longer one is summarized too. Every turn
stays in session history behind a compaction boundary. Optional focus words guide what the summary prioritizes,
and an earlier request's open tasks and touched files are included with the summary. Only one
terminal can compact a session at a time. Wait for the current request to
finish. Jarvis skips small exchanges, retries once if a summary hits the token cap
or says next to nothing, and declines a repeated identical attempt on unchanged history.
Incomplete summaries leave history intact. Before advancing the boundary it
saves a private copy in `sessions/<session-id>.before-compact` until the next
compaction or purge.

A finished tool call shows its argument and the start of its result. `Ctrl+O` shows
the rest. A `write_file` section is asked to stay under 3,000 characters, and a longer
one that arrives whole is accepted. A refused call tells the model which argument was wrong.

A request you stop, or one that fails after doing some work, stays in the session
with what it did. Changes it could not confirm are marked. The next request knows
of it and continues it only if you ask.

Each session also creates a private `0700` scratch folder under `[client] temp_dir`,
`JARVIS_TMPDIR`, or the system temp directory (`TMPDIR`), exported as `TMPDIR`
to local commands and swept after 24 hours. Tool outputs over 20,000 characters,
command outputs over 12,000 (the model reads their start and end), or outputs trimmed to fit context, are saved under `<scratch>/tool-results/` (read-only
to file tools) with a `<persisted-output>` reference so the model can inspect
them with `read_file`.

Set `auto_compact_percent` in `[chat]` to an integer from 1 to 100 (default 80).
Around 80% occupancy, Jarvis can summarize older turns before a request or
earlier tool exchanges during it. It also reserves room for the answer.
Each summary of work is written from the request, the exchange before it and
as much of every result as fits. A new result always reaches the model whole
unless it alone exceeds the window. Older results are shortened first, and only
when the window is full. If older conversation leaves a request too little room,
Jarvis summarizes it once, or sends less of it, and says so. A failed summary is
reported and tried again, at most three times in a request. If shorter results
are not enough without one, the oldest steps are left out. The model is told so,
with the actions in them and what came of each. A look-up whose result is gone may be made once more. An action never is.
The saved turn keeps the original work separately. On resume the model reads
the summary and subsequent exchanges. `/context` reports the last work summary's
size and timing without showing its contents. At the 32 MiB save limit the oldest tool details
go first, followed by already-summarized turns if needed. If dialogue alone
exceeds the limit the previous save stays readable.
After a conflict use `/resume` to load the newer copy. The meter uses the
selected model’s window and updates during a request. A length limit on plain
text can trigger up to three continuations with tools disabled.

Only the current sign-in can reopen a native conversation. A Python terminal
conversation without an account binding stays readable in its original
project and binds to the current sign-in on its first native save.
Simultaneous first saves of terminal history share a single lock file.
Python can read the new draft history and ignores its account markers. Avoid sharing
a profile between people. The editor keeps up to 200 closed conversations
and applies the configured privacy retention period.

The [media tools](media/README.md) prepare attachments for a vision model.
For each saved turn the terminal copies the original images and videos into
`sessions/<session-id>/media/` under the client state directory. This includes
clipboard attachments and the original video, even though the model receives
only stills. The transcript lists each type and relative path. Use `/status`
to find the directory and paste a saved path to attach it again. Later prompts
do not send the bytes automatically. Originals can contain private metadata.
Clearing the screen keeps earlier sessions. Forgetting all sessions or purging
session state deletes the copies. Conversation ZIP exports omit the binaries.
Linux previews run a second copy of the signed executable inside bubblewrap.
A preview needs Chromium and agent-browser. Local static hosting uses Bun.
None of these programs is needed to install or start a text chat.

The editor spends up to two seconds fetching a model name. It can process
cancellation requests during that lookup and uses a fallback name if the
gateway is unavailable. Opening an editor thread does not renew a login.
Opening the same session twice reports that it is busy. If the sign-in
changes, the next prompt releases the old session. A failed effort change
leaves the previous setting active. Disconnecting cancels pending work and
releases the session even if the editor stops reading replies. The editor
receives checked answers in bounded chunks. Loading a session replays saved
tool names, outcomes and plan entries when full detail was enabled.

A tool can replace or clear its task list. Items on that list grant no
additional permissions. After a command ends the turn, the client stops
the remaining actions in that batch.

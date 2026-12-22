# Native Jarvis client

Jarvis Web installs the standalone client as `jarvis`. Run it to sign in and
open a chat. Use `jarvis acp` in your editor. The development binary keeps
the name `jarvis-rs` so it can run alongside an installed copy.

From this directory, run `cargo test --locked` and `cargo build --release --locked`.
Run `target/release/jarvis-rs --agent server` to inspect the gateway for
the next login. The Windows executable ends in `.exe`.

The client shares settings with Python. Set absolute `XDG_CONFIG_HOME`,
`XDG_STATE_HOME` and `XDG_CACHE_HOME` paths to a disposable profile for testing.
The process tests create their own profiles.

Run `cargo test --locked -p jarvis-rs --test secure_transport` to check the
first secure WebSocket connection. Repeat with `--no-default-features` for
text-only builds. The gateway alone omits the updater’s TLS provider, and
plain HTTP fixtures skip TLS setup entirely.

## Contract checks

The native binary embeds the tool descriptions exported from the Python
registry. The exporter runs only during development. From the repository
root compare its output with the committed snapshot using
`uv run python cli-rs/contracts/export.py | cmp - cli-rs/contracts/catalog.json`.
The snapshot represents all optional services. A running client must also
check availability, channel, trust and permission mode before dispatch.

The **Native client** workflow builds standalone archives for Linux, macOS and Windows
on x64 and ARM64. These archives are test artifacts. They do not update
the public installer.

## Exercise a test build

The [distribution guide](distribution/README.md) covers the per-user launcher,
installation, migration, update, rollback and removal. CI packages two signed
offline builds per platform. They share a disposable public key for the
duration of that job. Each job discards the private key. These test builds
have no live update site.

Start in a disposable project and profile. With a configured gateway, interactive chat prompts for device sign-in on first use. Run `jarvis-rs login` to switch accounts,
`jarvis-rs` for chat, `jarvis-rs -p "your request"` for a single turn or
`jarvis-rs acp` from an editor. The client uses the gateway saved by
the Python CLI. Settings, trust and sessions can be shared with that CLI.
Do not run both clients against the same conversation at once.

The [terminal](terminal/README.md) keeps chat on a temporary screen and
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

## Answer a clarifying question

The interactive terminal highlights the recommended choice first. Use the arrow
keys or type your own answer. Enter accepts each choice and sends the answers
after the last question. Escape dismisses the picker without sending anything.

With local workspace permission, submitted media is copied to the session's
private scratch folder for tools. Files and artifacts use the existing workspace
permissions. The CLI has no controls for changing a Web profile.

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

## Compatibility

The [parity matrix](parity/MATRIX.md) names each comparison and tracks the
checks still needed before changing the default. The [offline runner](parity/README.md)
compares the two processes with the same input, including state and permissions.
From the repository root, check for help changes with
`uv run python cli-rs/contracts/export_help.py | cmp - cli-rs/contracts/help.json`.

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
reported and tried again, at most three times in a request. After a summary, a
look-up may be made once more. An action never is.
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
the remaining actions in that batch. The [comparison index](parity/COVERAGE.md)
tracks the tests and the remaining checks for these behaviors.

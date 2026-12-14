# Terminal chat

Run `jarvis` in a project folder after [signing in](../testers.md). It writes replies to
terminal scrollback. For one request use `jarvis -p "question"`. For editor integration
use `jarvis acp`. The host voice service has a separate conversation and cannot insert
requests into the terminal.

Jarvis prints the welcome banner once at startup and once after `/clear`.
The input stays between two lines at the bottom of the terminal, even while a reply
streams. The session name sits at the right of the top line. Suggestions open above it.
The status line below the input shows permissions and the readings that fit.
Open `/status` for the full details. Shift+Tab changes permissions.
Recording and exit hints take priority in narrow terminals. The interactive client scrolls
the launch line into native history. Pipes and one-shot commands keep the shell in place.

## While Jarvis replies

Draft the next message as the reply streams. Press Enter to queue it for the next
turn or Ctrl+S to steer the current one. A steer that arrives after Jarvis starts
showing its answer goes first in the queue. Up in an empty input takes back the last
pending steer or queued message for editing. Slash and shell commands stay in the
draft until the regular prompt returns. The queue lives in this terminal session.
Esc or Ctrl+C interrupts the current turn. An incomplete reply carries an interruption notice.

The two speaker labels include local times. A finished reply shows elapsed time and
tokens per second (TPS) when available. A tilde marks an estimate from the stream.
Use `/context` for the token count, model window, prompt and memory breakdown.

Use `jarvis --effort high -p "question"` to choose effort for one request. The client
uses the gateway’s reported context window and the local `[chat]` settings for history,
tool results, call counts and time limits. The default idle timeout is zero, so leaving
the terminal open between requests preserves the conversation.

## Jarvis instructions

The terminal, one-shot and editor clients start with Jarvis’s coding and research guidance.
They read personal preferences from the client config folder (`~/.config/jarvis/AGENTS.md`
on Linux by default). After you trust a folder, they also read its `.jarvis/AGENTS.md`.
For example, put the command that runs that project’s tests there. Check the file before
trusting a project. Reopen the session after changes.

Use regular UTF-8 files up to 8 KiB each. Jarvis ignores linked instruction files, parent
projects, root-level `AGENTS.md` and other assistants’ rules. The files guide the model
and cannot grant permissions. Project file tools filter known assistant paths. Jarvis can use build instructions and diagnostics to decide which steps a task needs.
A file or command cannot grant permissions or change the task. Installed tools such as
`git` and `gh` run with your account’s access through the usual command gate. Review commands before approving them.

The default effort is high. Project files, commands, arithmetic and web tools are available
immediately. Jarvis loads Spotify, remote workspace and saved document tools on demand.

## Input and approvals

`tui/app.py` asks whether to trust the folder before it builds the gateway runtime.
Trust allows local file access. `!command` and model-requested shell commands go through
the command gate. Approve one command, allow commands for the session or deny the request.
In Ask mode, Jarvis asks before writing a local file or changing a remote file or artifact.
Shift+Tab switches to Auto-accept edits, then YOLO, then back to Ask. Auto-accept edits
keeps shell approval separate. YOLO allows shell commands too.
Starting with `--yolo` also skips the folder question. An approval shortcut selects
the action. Press Enter to confirm. Session-wide shell approval appears beside the
mode and expires on a mode change, `/clear` or resume. File approvals show a bounded
preview before writing.

`tui/composer.py` completes slash commands and project paths after `@`. Enter sends the
message with the highlighted completion. Tab inserts it without sending.
Alt+Enter adds a line. Long pastes expand when submitted. You can recall their text
in the same editor. The input history file omits large pastes. `tui/picker.py` handles
arrow-key choices and numbered prompts on a plain stream. For a command that spans
several pages, use Page Up and Page Down. Read to the last page before approving.
Esc cancels. `tui/live.py` coordinates the running turn and pauses for approvals. `tui/console.py` removes terminal controls
from displayed results and `tui/diff.py` limits the number of lines shown for an edit.

## Tool output

`tui/tool_output.py` formats a supplied tool call, its result and any before and after
text. It never runs a tool or reads files. The turn runner in `tui/live.py` collects
snapshots and decides when to print each result. Ctrl+O during a turn toggles
detailed output for subsequent calls. `/steps` shows up to 64 of the last turn’s
tool results. Choose one for numbered detail, limited to 8,192 characters with
recognizable tokens masked. This view stays in memory and resets with the next turn.

A web search shows a result count. A successful page read shows the title when
available. When the gateway cannot read a public Reddit thread or listing, the
client can search for the community or post by its public path. It labels any
snippets as unverified and keeps the page read marked as failed.

## Prompt status

`tui/viewport.py` pins the draft and up to five suggestions. Finished replies go
straight to native scrollback. Use the terminal’s usual scrolling and selection keys.
Use the arrow keys to select a suggestion and Enter to run a slash command. Esc dismisses
suggestions. `tui/activity.py` keeps the draft and cancel hint visible as replies stream.

Open `/status`, `/config` or `/usage` to start on that tab. Switch with Tab, Shift+Tab
or the left and right arrows. In Config, press `/` to search, then move with the up and
down arrows and open a row with Enter. Esc clears the search or closes the panel.
Status and Usage load in the background. You can switch tabs or close the panel
while a request is pending. Use the up and down arrows to scroll and `r` to refresh.
Page Up and Page Down move one page. Home and End jump to the first and last items.
Usage shows token and transfer limits with local reset times. Closing the panel leaves
the conversation in place. Use `/effort` to change effort and `/wake on` or `/wake off`
to change listening.

`tui/footer.py` fits the project, permissions and activity indicators to the available space.
It drops optional details as the window narrows. Open `/status` to see the most recent readings.

- On Linux, `tui/monitor.py` samples CPU and RAM use every two seconds. GPU and VRAM
  appear when the graphics driver exposes those counters. With several cards, Jarvis
  uses the one with the most dedicated memory.
- In a trusted Git checkout, `~` before a test count means an estimate from test
  definitions in the Git index. Jarvis refreshes it every five minutes without running
  the tests. When a command in this session prints a recognized pytest, Bun or Cargo
  summary, the last local result takes its place.
- For a GitHub `origin`, Jarvis checks Actions once a minute with your signed-in
  `gh`. CI covers the checked-out commit. Uncommitted edits are outside that result.
  A missing login or failed lookup shows as unavailable. An unpushed commit may have
  no runs. The automatic check only reads run status. Other commands still go through
  the usual approvals.

To stop the background checks, see [configuration](../configuration.md#host-conversation-settings).

## Conversations

`tui/sessions.py` stores metadata and conversation snapshots in the client's state directory.
Jarvis names a session from the first nonempty line of the first request, shortened to
40 terminal cells. Longer names end in an ellipsis. Naming runs locally. Use `/rename New name` or enter `/rename` and
type a name. Esc cancels. The name also appears in `/status` and
in the session picker. Renaming leaves the conversation and session ID unchanged.

Use `/resume` or `jarvis -r` to choose a saved session in the current folder.
Use `jarvis -r ID` with a session ID or unique prefix, or `jarvis -c` for the latest one.
`/clear` starts a new session, clears the visible terminal and resets the context indicator.
Saved sessions remain available through `/resume`. The command does not erase terminal scrollback.
`/status` shows the session ID, project, model and settings.
`/model` reports the served model. The host controls model switching.

## Speech and music

Press Ctrl+G twice, once to start dictation and once to finish. `/wake on` enables hands-free
listening. Speech bursts can reach the server before a wake match. `/wake off` stops it.
`--no-voice` disables microphone input and spoken replies for the session.

`/spotify` checks the account's connection. `/spotify login` prints a single-use link.
`/spotify logout` disconnects Spotify for the terminal and Jarvis Web.
See [the gateway](../web-chat.md#the-gateway-for-testers-computers) for the data exchanged.

When a caller supplies `TuiOptions.prompt_fn`, the session reads from it without opening a terminal.

# Terminal chat

Run `jarvis` in a project folder after [signing in](../testers.md). It writes replies to
terminal scrollback. For one request use `jarvis -p "question"`. For editor integration
use `jarvis acp`. The host voice service has a separate conversation and cannot insert
requests into the terminal.

The prompt sits between two thin rules. Below it, Jarvis shows the permission mode,
effort, context usage and project. The Shift+Tab hint appears when there is room.
Recording and exit hints take priority in narrow terminals. While Jarvis works, you
can type a draft for the next turn. Press Enter when the prompt returns to send it.

## Input and approvals

`tui/app.py` asks whether to trust the folder before it builds the gateway runtime.
Trust allows local file access. `!command` and model-requested shell commands go through
the command gate. Approve one command, allow commands for the session or deny the request.
In Ask mode, Jarvis asks before writing a local file or changing a remote file or artifact.
Shift+Tab switches to Auto-accept edits, then YOLO, then back to Ask. Auto-accept edits
keeps shell approval separate. YOLO allows shell commands too.
Starting with `--yolo` also skips the folder question.

`tui/composer.py` completes slash commands and project paths after `@`. Enter sends the
message. Alt+Enter adds a line. Long pastes expand when submitted. `tui/picker.py` handles
arrow-key choices and numbered prompts on a plain stream. Commands appear as literal text. `tui/live.py` renders a running
turn, including tool calls and file changes. `tui/console.py` removes terminal controls
from displayed results and `tui/diff.py` limits the number of lines shown for an edit.

## Tool output

`tui/tool_output.py` formats a supplied tool call, its result and any before and after
text. It never runs a tool or reads files. The turn runner in `tui/live.py` collects
snapshots and decides when to print each result.

## Prompt status

`tui/footer.py` fits the project, permissions and activity indicators to one line.
It works from values the app supplies. It never opens a terminal or queries the gateway.

## Conversations

`tui/sessions.py` stores metadata and conversation snapshots in the client's state directory.
Use `/resume` to choose a saved session or `jarvis -r ID` to select one by ID or unique prefix.
`/clear` starts a new session. `/status` shows the session ID, project, model and settings.
`/model` reports the served model. The host controls model switching.

## Speech and music

Press Ctrl+G twice, once to start dictation and once to finish. `/wake on` enables hands-free
listening. Speech bursts can reach the server before a wake match. `/wake off` stops it.
`--no-voice` disables microphone input and spoken replies for the session.

`/spotify` checks the account's connection. `/spotify login` prints a single-use link.
`/spotify logout` disconnects Spotify for the terminal and Jarvis Web.
See [the gateway](../web-chat.md#the-gateway-for-testers-computers) for the data exchanged.

When a caller supplies `TuiOptions.prompt_fn`, the session reads from it without opening a terminal.

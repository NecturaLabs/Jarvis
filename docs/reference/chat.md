# Terminal chat

Run `jarvis` in a project folder after [signing in](../testers.md). It writes replies to
terminal scrollback. For one request use `jarvis -p "question"`. For editor integration
use `jarvis acp`. The host voice service has a separate conversation and cannot insert
requests into the terminal.

## Input and approvals

`tui/app.py` asks whether to trust the folder before it builds the gateway runtime.
Trust allows local file access. `!command` and model-requested shell commands go through
the command gate. Approve one command, allow commands for the session or deny the request.
Shift+Tab cycles through Ask, Auto-accept edits and YOLO. Only YOLO bypasses shell approval.
Starting with `--yolo` also skips the folder question.

`tui/composer.py` completes slash commands and project paths after `@`. Enter sends the
message. Alt+Enter adds a line. Long pastes expand when submitted. `tui/picker.py` handles
arrow-key choices and numbered prompts on a plain stream. `tui/live.py` renders a running
turn, including tool calls and file changes. `tui/console.py` removes terminal controls
from displayed results and `tui/diff.py` limits the number of lines shown for an edit.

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

# Terminal chat

Run `jarvis` in a project folder after [signing in](../testers.md). It writes replies to
terminal scrollback. For one request use `jarvis -p "question"`. For editor integration
use `jarvis acp`. The host voice service has a separate conversation and cannot insert
requests into the terminal.

The prompt sits near the bottom of the terminal. On wide screens the project, model,
effort and context usage appear above the prompt. Permissions stay below it. In a
small window Jarvis combines these rows and drops optional details first.
Recording and exit hints take priority in narrow terminals. While Jarvis works, you
can type a draft for the next turn. Press Enter when the prompt returns to send it.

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
and cannot grant permissions. Project file tools filter known assistant paths. A shell
command still runs with your account’s access. Review commands before approving them.

The default effort is high. Project files, commands, arithmetic and web tools are available
immediately. Jarvis loads Spotify, remote workspace and saved document tools on demand.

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
arrow-key choices and numbered prompts on a plain stream. For a command that spans
several pages, use Page Up and Page Down. Read to the last page before approving.
Esc cancels. `tui/live.py` coordinates the running turn and pauses for approvals. `tui/console.py` removes terminal controls
from displayed results and `tui/diff.py` limits the number of lines shown for an edit.

## Tool output

`tui/tool_output.py` formats a supplied tool call, its result and any before and after
text. It never runs a tool or reads files. The turn runner in `tui/live.py` collects
snapshots and decides when to print each result.

## Prompt status

`tui/viewport.py` lays out the draft, the latest short reply and up to five suggestions.
Use the arrow keys to select a suggestion and Enter to run a slash command. Esc dismisses
suggestions. `tui/activity.py` keeps the draft and cancel hint visible as replies stream.

Open `/config` to search with `/`, move with the arrow keys and open a row with Enter.
Esc clears the search or closes settings. `tui/settings.py` uses the same commands as
the prompt. Use `/effort` to change effort and `/wake on` or `/wake off` to change listening.

`tui/footer.py` fits the project, permissions and activity indicators to the available space.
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

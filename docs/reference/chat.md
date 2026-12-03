# The chat window

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## The chat window

### `chat/app.py`

**Owns.** `ChatApp`, which stands on a chain of layer classes, each in a module of its own and described below from `chat/base.py` up; `ChatApp` itself keeps the layout, the key bindings, mounting and sending what is typed. Together they are the Textual window for `jarvis chat`, laid out like Claude Code's: typed requests to the window's own agent, its replies rendered as Markdown while they are written (`Hooks.preview` from the first words, `Hooks.draft`), typed out or shown piece by piece as `chat.reply_text` says, steps shown by verbosity, the todo panel (`TodoPanel`, Ctrl+T) and the picker for the model's own questions (`AskList`, `_AskView`: its answers go to `Questions` and on to the request as `Hooks.notices`, or start one), the text pasted into the input passed on with the request so the transcript can note how much was pasted, Esc to stop a request, a dim row under the transcript that counts the entries that came while the owner read further up (End at the end of a line goes down), words typed meanwhile shown grey until the request takes them, slash commands, the `/config` panel, the toolbar, and pictures attached as `[Image #N]` tags (Ctrl+V, a dropped file, `/image`). Words the voice service hands over (`take_handoff`, from `handoff.py`) join the running request or start one like typed words, marked "spoken"; audit events with `via` `voice` (the voice service's own work) show only with `[channels] shared` on (`Services.show_voice`, ADR 0030), a request heard in PC audio among them, the request marked "PC audio" (in `/export` too).

**Must not.** Trust log text; it shows it as plain characters (a reply's Markdown draws nothing on the terminal).

### `chat/services.py`

**Owns.** What the window is given, as `cli/frontends.py` fills it: `Session` (what the window needs of its agent), `Tail` (the audit events since the last read), `Announcements` (the voice service's announcements as they come), `Services` (what it reads besides the agent, each part optional) and `SharedSetting` (one of Jarvis's own settings as `/config` shows it).

**Must not.** Import Textual or any part of the window.

### `chat/configrows.py`

**Owns.** The chat's own `/config` rows, `SETTINGS` (key, label, values, whether a change takes effect now, what it does), `SECTIONS` (the headings Jarvis's shared settings go under), and `SHARED_ROW`, the start of a shared setting's row id.

**Must not.** Save or apply anything; `ChatApp` does.

### `chat/base.py`

**Owns.** `ChatBase`, the bottom of `ChatApp`'s chain of layers (each in its own module, each subclassing the one below: base, feed, status, configure, asking, requests, prompt, slash): the window's state, set in `__init__`, and what every layer draws with: the transcript (`Transcript`, entries kept to `MAX_ENTRIES`, following the end, the row that counts entries below), notes, the footer (it names the environment, the sandbox in yellow), the toolbar and working line, the count of the command menu's rows out of sight (`↑ 2 more · ↓ 7 more`, under the menu), passing notices (`notify`: in the footer's place for `NOTICE_S` or the time given, a warning yellow and an error red, never Textual's toast over the input), and handing work to and from worker threads. It takes the terminal's own colours from the start (`ansi_color`), so `NO_COLOR` leaves every word in the terminal's colour.

**Must not.** Call into a layer above it; a layer calls only itself and those below.

### `chat/feed.py`

**Owns.** `ChatFeed`: the audit log read every `POLL_S` (events of other Jarvis processes, chained steps (a failed result turns its chain's dot red and has its own row), pictures Jarvis showed; with the voice shown, the reply it is saying typed out from its `saying` events (the words passed to the speaker so far; "" drops them, and its reply event or going idle replaces them), the voice's process on the working line from its `voice_state` events (`VOICE_STATES`: the wake word heard, in PC audio too while the voice is idle (`VoiceLoop._note_pc`), the words being made out, thinking, relabelled by its tool calls, waiting for an answer, speaking, the follow-up window), ended by its move back to idle, without "esc to interrupt", dropped after `HEARD_QUIET_S` with nothing from the voice, and shown only while the window has no request of its own) and the remembered turns the window opens on, with the owner's words and Jarvis's notes told apart.

**Must not.** Show the voice service's own work unless `Services.show_voice` is on.

### `chat/status.py`

**Owns.** `ChatStatus`: what the footer and toolbar read off the window's thread (the voice service's and model's state, the mode, the model, its effort, coding mode's project, the PC's load), and the voice service's announcements shown as dim lines.

**Must not.** Read anything on the window's thread.

### `chat/configure.py`

**Owns.** `ChatConfigure`: opening, filling and closing `/config` (the chat's own settings, Jarvis's shared ones and the tools), stepping and editing a setting, and saving the chat's settings; Jarvis's changed settings are applied once, when the panel closes.

**Must not.** Save Jarvis's own settings itself; `Services.set_shared` does.

### `chat/asking.py`

**Owns.** `ChatAsking`: the picker for the model's own questions (`AskList`, answers to `Questions`); a pick sooner than `ARM_S` after the question appears was meant for something else and is not taken.

**Must not.** Take a pick the owner did not make, or let an answer stand as permission for an action.

### `chat/requests.py`

**Owns.** `ChatRequests`: one request at a time on a worker (`Work`), its draft and steps as they come (the reply as far as it is written goes to the request's `Reveal`, and a frame every `FRAME_S` draws the draft, appending its new end to the Markdown, only while words are left to show; when the request settles, no frame draws again and the whole reply takes the draft's place; a hush clears it), the reply and its timing, words typed or spoken meanwhile (steering or the queue, `chat.while_working`), words handed over by the voice service (`take_handoff`), notes that start a request (a note of a question written after outside text starts it with that text marked, `steered_by`, kept in the queue beside the owner's typed words), and the request's `play` hook: a song the agent made goes to the voice service (`Services.sing`, `control.hand_over_song`), which plays it, and the song's words show as a `Singing: …` note; each request keeps the count of stops its last verse was answered with, and a refusal (no voice service, too many songs waiting, the owner stopped it) goes back to the agent.

**Must not.** Run two requests at once.

### `chat/reveal.py`

**Owns.** `Reveal`: how much of a reply being written shows, frame by frame (`chat.reply_text`). Animated, a frame moves on by the time since the last one, at least `CHARS_PER_S` and fast enough to show what is left in about `CATCH_UP_S`, never more than `MAX_BEHIND` characters behind; instant, a frame shows all that was written. An older, shorter copy of the words changes nothing, other words start again from what they share, `flush` shows everything and `clear` forgets it.

**Must not.** Keep frames going with nothing left to show, or show words the model did not write.

### `chat/prompt.py`

**Owns.** `ChatPrompt`: what is typed before it is sent: pictures attached by Ctrl+V, a dropped file or `/image` (`[Image #N]` tags), pasted text, the command menu while a `/` command is typed, and the input history on ↑ and ↓.

**Must not.** Read the clipboard without a key press.

### `chat/slash.py`

**Owns.** `ChatSlash`: running the slash commands that `chat/commands.py` names, from `/help` to `/export`; `/config` opens the panel of the configure layer and `/image` attaches through the prompt layer.

**Must not.** Delete anything but what `/forget` names.

### `chat/commands.py`

**Owns.** The slash commands and what the menu suggests while one is typed: prefix first, then letters in order, then a command's arguments.

**Must not.** Run anything; the window does.

### `chat/project.py`

**Owns.** `ProjectLine`: what coding mode's footer says of the git repository the chat was opened in (its folder's name, control characters shown as `?`), read off the window's thread and only in coding mode with `chat.project_line` on: the tests its tracked text files declare, counted every 5 minutes with `git grep -I -c` per language (`def test_`, `#[test]`, `it(`/`test(` in `*.test.*` and `*.spec.*`, `func Test`), as coding-agent status lines count them, and the CI state of the newest commit's GitHub Actions runs on the branch checked out, asked every 60 s (and at once on another branch) with `gh run list -R <owner/name> -b <branch> -L 10 --json headSha,status,conclusion`, the repository read from `git remote get-url origin` and the branch from `git branch --show-current` (no GitHub `origin` or a detached head: no CI part; `ci_state`: failing if any run failed, running while one runs, passing when every finished one passed, unknown for an answer of any other shape). Each command has fixed arguments, no shell, no input and a session of its own, without `GIT_DIR` and `GIT_WORK_TREE`, with prompts, update notices and optional locks off, and with the repository's `core.fsmonitor` command off for `git grep`. One 10 s deadline covers a whole refresh and `close` (the window closing) ends the running command and its process group, so the window does not wait for it. What fails or is missing (no `gh`, no repository) is left out, and the model's name stays.

**Must not.** Run a test runner or any other program; run outside coding mode.

### `chat/archive.py`

**Owns.** `ChatArchive`: every chat conversation in `chat-archive/` under the state folder (0700; files 0600 through `write_atomic`, read back through `read_private`): the conversation as `Conversation.save` writes it, its log of the window's own audit events (`.log.jsonl`, only added to), and a small file with its name, times and request count, which is all the list and the cap read (a first-format file, with the log inside, is moved to this one when read). Written only once a request ended in it or it changed after it was kept, never while the agent works on it (the window defers to the request's worker, which archives a request the closing window stopped); listed newest first, resumed through the agent (`Agent.resume`, which keeps the provenance flags and resets what operations remember), capped at `chat.archive_keep` (0 deletes what is kept when the chat opens) and at `privacy.keep_days` since it was last written (`expire`, at each save; the one being written stays). A conversation that cannot be listed (damaged, not private, from a newer Jarvis) keeps its files and does not count against the cap; `keep_days` deletes them once all are that old. The cap deletes a conversation with its set-aside copies; a file no meta data owns goes after an hour; meta data with no version and no log leaves the log file as it is. Deleted by `/forget all` (with the copies of a conversation that could not be read, `<file>.bad-<time>` or an earlier release's `<file>.unreadable-<time>`), which also forgets the conversation in the window and deletes the set-aside copies of the shared and the chat's own conversation; a delete that fails part way says how many conversations were gone (`ForgetError`) and the window says what was deleted.

**Must not.** Load a conversation into the model itself, or keep more than `archive_keep`.

### `chat/clipboard.py`

**Owns.** `read`: what Ctrl+V pastes, from `wl-paste` with a fixed argument list (a picture type before text, then a copied file's address), within 20 MB and 3 s; a reader over either is stopped with its process group.

**Must not.** Pass a media type the clipboard offered on to `wl-paste`, or read the clipboard without a key press.

### `chat/settings.py`

**Owns.** The `/config` screen, in the transcript's place, set as Claude Code's settings screen is: `SettingsPanel` with the sections (Chat, Mode, Voice, Listening, Persona, Tools) as tabs, a search line (typing anywhere filters every section) and `SettingList`, one line per setting (name, then only its value in an aligned column, `❯` on the selected one), and one footer for what the selected setting does, when a change applies (now, next chat or on close) and, only while a change waits for it, that the voice service restarts when the screen closes. Enter or space turns an on-or-off setting over, opens a list of values for any other (Esc leaves it as it was), and ← → step the values; a text setting (the Persona tab: `Row.edit`) opens an input in place (Enter sends the text as `Edited`, Esc keeps the old text, and a refusal from the save is said in the footer with the field left open); a tool's setting moves on to the next stricter one. A `risky` setting asks before it is turned on (`Pending`: the same step again to the same value, or Enter; a step to another value asks about that one; Esc, moving away or another tab leaves it off) and is marked `⚠` beside its value while on. The keys that work now are the footer line's hint (`SettingsPanel.hint`).

**Must not.** Save anything itself; the window and `cli` do, and audit it after the save.

### `chat/history.py`

**Owns.** `InputHistory`: the typed lines ↑ brings back, with what was pasted into each, kept 0600 in `chat-history` under the state folder.

**Must not.** Keep more than `chat.history_size` lines.

### `chat/widgets.py`

**Owns.** The window's pieces: requests, replies (Textual's Markdown, set as Claude Code sets them: dashes for lists, numbers at the text's edge), steps, the multi-line input, the input between two rules, its caret and words on the transcript's two columns, with the command menu opening under it (no frame, at most 8 rows), attached pictures listed under it, then the toolbar line (the PC's load at the left, the context meter at the right edge, fixed-width figures, whole items dropped to fit the width) and, under it, the footer (`footer_items`, `fit_footer`: at the left the model in the terminal's own colour, its thinking effort and, in coding mode, the project the chat was opened in with its CI state and test count from `chat/project.py`; at the right the voice service's and model's state, ending at the same edge; everything healthy dim, what failed red, what is otherwise not healthy yellow. A narrower window keeps as many whole items as fit, in this order of importance: anything not healthy, the model's name, the effort, passing CI, the repository, healthy states, the test count; before one is left out the less important ones take their short wording (`medium` for `effort medium`, `CI ✓`). While a menu or the settings are open, `footer_line` gives their keys at the left instead), `PointerList` (the menus and choices, the highlighted row pointed at with `❯`), `TodoPanel` (the list as lines or one line) and `AskList` (the options of a question, number keys and space), `Chain` (calls of one tool in a row as one step, `Web read(example.org/a, +1 more) · 2 calls`, with a dot that is grey while a call waits for its result, red once one failed and green when done, and the newest result, mounted with the first one so the verbosity alone decides whether it shows; every result listed with every detail; a result that fails ends it and keeps its own row, under the step's elbow `⎿` in yellow or red), a row under a step (a result, a failure, a detail) cut to its first `RESULT_ROWS` rows at the width it gets, then `… +N lines (ctrl+o to expand)` (`Clamped`), whole with every detail shown, and `PictureView`, a shown picture drawn by textual-image (kitty's graphics protocol, Sixel, or half cells), at most 64 cells wide and 24 rows tall.

**Must not.** Choose colours other than the terminal's own, or draw on its black, which Omarchy's terminals make the background.

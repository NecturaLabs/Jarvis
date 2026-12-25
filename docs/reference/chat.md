# Terminal chat

Run `jarvis` in a project folder after [signing in](../testers.md). It writes replies to
terminal scrollback. For one request use `jarvis -p "question"`. For editor integration
use `jarvis acp`. The host voice service has a separate conversation and cannot insert
requests into the terminal.

After the folder trust check, Jarvis checks the model and Spotify connection in
parallel. It loads the voice detector only when wake listening starts.
On Linux, macOS and Windows terminals with VT support, Jarvis pins the banner
when there are at least 12 rows. Older Windows consoles use native scrollback
and a static banner. Use `jarvis update` to check for updates there.
Shell and edit approvals appear above the prompt. Esc cancels. For long requests, use Page Down to review the full action before approving.
The banner lists the build and date, model, effort and working directory.
Once Jarvis verifies an update, the build and date give way to a restart message
with the current and new builds, such as `(b1400 > b1401)`.
Use the mouse wheel or Page Up and Page Down to scroll the conversation between the banner and prompt.
Scrolling up pauses automatic scrolling while Jarvis works. The first line of
the question stays above its answer, with the same dark background as your other
messages. Scroll to the end or press Ctrl+End to follow the latest output.
Click an HTTP or HTTPS link to open it in your browser.
Drag across a reply or your draft to copy the selection. The highlight stays
after you release the mouse. In a draft, type or paste to replace the selection,
or press Backspace or Delete to remove it. With at least six terminal rows, the
character count appears above the session name for three seconds.
Hold Shift in Kitty to use the terminal’s own selection.
On Linux, clipboard support uses `wl-clipboard` on Wayland or `xclip` on X11.

An empty prompt shows only the ❯ marker.
The input stays between two lines at the bottom of the terminal, even while a reply
streams. Below six rows the borders disappear to leave room for controls. The session name sits at the right of the top line. Suggestions open above it.
The status line shows permissions, context usage (CTX) and the readings that fit.
RAM and VRAM show used and total memory in whole gigabytes, such as
`RAM 12/16 GB (75%)`. Jarvis calculates the percentage before rounding the
memory sizes. Narrow terminals can show just the percentages.
Percentages turn yellow at 80% and red at 100%. For RAM and VRAM, the color
applies to the whole reading, including the slash, `GB` and parentheses.
Open `/status` for the full details. Shift+Tab changes permissions.
Recording and exit hints take priority in narrow terminals. The interactive client scrolls
the launch line into native history. Pipes and one-shot commands keep the shell in place.

File reads, searches and directory listings have separate continuation revisions.
Keep the same operation, path and search query when continuing a page. A mismatched
cursor can also mean the arguments differ. Three consecutive batches without new
inspection results lead to a report of what Jarvis learned and what it could not check.
New pages, changed files and guide text count as progress. A search that repeats
lines from a file already read in full adds no new evidence. A new direction can reopen
reads while an earlier refusal stays in force. Editor receipts include the source
number for a cited read and keep the file body private.

## While Jarvis replies

Enter steers the current turn by default. Pick **Enter while working** in
`/config` to queue the message instead. For text messages, Ctrl+S steers and Ctrl+Q queues regardless of the Enter setting.
Once the answer starts appearing, new steers go to the front of the queue.
A waiting message shows dimmed above the message box, below the task list, with
when Jarvis will read it. Press Up to take waiting messages back into the message box, one
per line above anything you typed. Enter sends them again. Clear the box to drop them.
A waiting command comes back alone, and only into an empty box.
With nothing waiting, Up and Down step through your earlier input, also while Jarvis works.
While Jarvis waits for a command, the line below its status shows the newest thing the command printed, and Ctrl+B
lets it go on [in the background](#local-edits-and-checks). Ctrl+P picks a command there to stop.

Ctrl+Enter prioritizes one message. The others remain separate.
A queued `/compact [focus]` runs after the current turn. Interrupt and compact
stops the turn first. Jarvis waits for active tools to settle before moving on.
Use Ctrl+X then Ctrl+S if your terminal sends plain Enter for Ctrl+Enter.
Attachments require an idle prompt.
The queue lasts for this session. Esc or Ctrl+C interrupts the current turn.
If nothing came of the request yet, it returns to the message box and leaves the conversation,
so you can edit and send it again. If Jarvis already read a file, ran a command or got another result, the
request stays with that work, so the next one can build on it. It also stays while other messages wait.
Check for changes before retrying an interrupted command.

When the connection to Jarvis drops, or the server restarts or is busy, the chat asks for the same step
again: up to ten times, waiting half a second at first and at most 32. The progress line shows why, how long is
left and which try it is, such as `Connection dropped · retrying in 8s · attempt 5/10`. Commands never run
twice because of this, since they start only after a whole answer arrived. If every try fails, the finished work
stays and your next message continues it. `jarvis -p` and editors try three times.

### Shell mode

Type `!` in an empty message box to run a shell command yourself. The lines around the box turn
pink and the footer says `! for shell mode`. Backspace or Esc on the bare `!` leaves it.
The conversation shows the command and its output, then Jarvis says what matters in it. Later
requests can refer to the output. Jarvis treats it as outside text, so it cannot save a note or
ask for a change by itself. The permission mode applies to these commands too.
A command sent while Jarvis works waits until the reply ends.

### Time and weather

Jarvis reads the time from the computer's clock, here or in another time zone, and sends nothing for it.
The weather comes from [Open-Meteo](https://open-meteo.com) (CC BY 4.0). Your computer sends it the city you
ask about. Jarvis gives the weather now and today, and more days or hours when you ask. Set `weather = "deny"`
under `[boundaries.classes]` to turn it off.

### The health of your drives

Ask how healthy your drives are, and `disk_health` tells what each one says of itself: how much of its life is used,
spare blocks, errors, temperature, hours and written data, with a warning where a figure calls for one. It works on
Linux, Windows and macOS, in every mode, and asks for no administrator rights. What the system tells only an
administrator, or not at all, is said to be unknown. Linux needs UDisks, which most desktops run.

The drives' names and figures go to your Jarvis server with the chat, and no serial number does. Jarvis Web does not have this
tool, and people in a call cannot use it. Turn it off with `disk_health = "deny"` under `[boundaries.classes]`.

### Compaction

When the context window fills, Jarvis replaces older work with notes. "Conversation compacted" marks the
spot, and Ctrl+O shows the notes. Notes that miss the expected headings are asked for once more and never
used, so the work stays as it is until the next try. The files Jarvis wrote and its task list go along with them.
Words after `/compact` are your instructions for the notes and come before the usual rules: name a topic to
focus on, or say what alone to keep.

### The conversation

A chevron marks your input and a dot marks the reply. Wrapped text, lists and
code have a two-space indent. The local time appears once beside the reply statistics.
A blank line separates the Thinking indicator from the previous action.
Progress messages stay in the conversation when the next action starts.
After a successful action, an opening “Done” and the description of that
action count as one result. Jarvis still checks for failures, even on a second edit.
During generation the terminal reports activity. Text appears once Jarvis has checked the answer
and saved the turn. Long replies reflow on resize, including replies over 4,000 characters.
Scrolling preserves your place even between paragraphs as a reply finishes.
A button under the conversation leads back down and counts the messages that arrived meanwhile. It takes
a blank line, so nothing else moves.
A changed file shows only the lines that differ, with three lines around them. Added and removed lines have a
backdrop, stronger under the words that differ. Terminals with sixteen colours show the signs alone.
A blank line separates
each answer from its elapsed time in whole seconds and
tokens per second (TPS) when available. The rate can be an estimate from the stream.
When a reply ends, its task list moves into the conversation above it. An unfinished list says how far it
came and returns above the message box when the next request starts.
Use `/context` for the token count, model window, prompt and memory breakdown.

Use `jarvis --effort high -p "question"` to choose effort for one request. The client
uses the gateway’s reported context window and the local `[chat]` settings for history,
tool results, call counts and time limits. The default idle timeout is zero, so leaving
the terminal open between requests preserves the conversation.

## Time format

In `/config`, choose **Time format** to see the current local time on both clocks.
The default is **12-hour** with AM or PM. Choose **24-hour** to switch.
The setting applies to reply times, including saved replies, the session list,
Usage reset times, `jarvis usage` and quota notices. Saved replies keep the local time recorded when Jarvis answered.
Elapsed times and token rates stay the same.

## Paste text

Pastes longer than five lines or 500 characters appear as one marker, such as
`[Pasted text #1 +54 lines]`. Backspace after the marker removes the whole paste.
This works while Jarvis replies, too. Esc keeps the unsent draft and any selection.
Use Alt+Enter to add a line without sending. Shift+Enter works too if your
terminal reports it separately from Enter. A line break replaces selected text.
When you send or steer, Jarvis receives the full text. You can recall large
pastes in the same editor. Jarvis leaves them out of the input history file.

## Paste an image or video

Press Ctrl+V to paste a screenshot or copied media. You can also paste a single
absolute file path or local `file://` address. Use the original file, without symlinks. Backspace after a marker removes it.
Review the markers and press Enter to send to a model that accepts images.

Jarvis reads PNG, JPEG, WebP, GIF and BMP images. For MP4, MOV, M4V, WebM or MKV,
local FFmpeg and FFprobe with the `fd` protocol sample four frames at quarter intervals.
The model sees stills and gets no audio. Each message can contain up to six images
including frames, 20 MiB per source image, 64 MiB of source media in total and
12 MiB of prepared images. If a clip fails, try a shorter MP4 with a known duration.

## Jarvis instructions

The terminal, one-shot and editor clients start with Jarvis’s coding and research guidance.
They read personal preferences from the client config folder (`~/.config/jarvis/AGENTS.md`
on Linux by default). After you trust a folder, they also read its `.jarvis/AGENTS.md`.
For example, put the command that runs that project’s tests there. Check the file before
trusting a project. Reopen the session after changes.

Use regular UTF-8 files up to 8 KiB each. Jarvis ignores linked instruction files, parent
projects, root-level `AGENTS.md` and other assistants’ rules. The files guide the model
and cannot grant permissions. Project file tools filter known assistant paths. Jarvis can use build instructions and diagnostics to decide which steps a task needs.

### Your files and sites on Jarvis Web

Ask for them and Jarvis can list, read, write and delete the files and documents in your Web workspace, and
manage your hosted [sites](../web-chat.md#hosted-sites): publish a workspace folder, update it, put it online
again, go back one release, rename it, choose who can open it, or stop hosting it. A new site is for you
alone until you ask to make it public. After reading a website or remote file, Jarvis does not publish
anything in that request, so a page cannot ask for it. Ask in a new message. The tools reach only the
account the CLI is signed in to. An older server cannot manage sites from the CLI and says so. Set
`site_change = "deny"` under `[boundaries.classes]` to turn changes off.

### What Jarvis remembers

In the interactive CLI, tell Jarvis what should last and it saves a short note with `remember`.
Each kind of guidance has its own place:

| Guidance | Where it lives | Who writes it | Reaches |
|---|---|---|---|
| Your instructions | `AGENTS.md` in the client config folder | You | Every folder |
| Project instructions | `.jarvis/AGENTS.md` in a trusted project | You | That project |
| Notes for every folder | `memory/everywhere.md` in the client state folder | Jarvis, from your words | Every folder |
| Notes for one project | `memory/<project>.md` in the client state folder | Jarvis, from your words | That trusted project |
| This chat only | The conversation and its task list | Both | The chat and its summaries |

What you want only for this session stays in the chat and is never saved as a note.
The transcript shows each note as it is saved. Ask Jarvis what it remembers or to forget a note.
Each list holds up to 8 KiB, with one note of up to 300 characters per line. You can edit the files.
Jarvis refuses a note that looks like a password or key, one that repeats a page, file or command
output, one that shares no word with what you wrote in the chat, and any note in a request that has read a website or remote file. Say it in a message of its own.
One-shot requests read the notes but cannot change them. Editors do not use them. Plan and Read-only modes
cannot save. Set `remember = "deny"` under `[boundaries.classes]` to turn saving off.
A file or command cannot grant permissions or change the task. Installed tools such as
`git` and `gh` run with your account’s access through the usual command gate. Review commands before approving them.

The client starts each coding session with a short rule to make the smallest
complete change, reuse existing project code, platform features and dependencies,
and check affected callers and tests. These principles ship with the CLI.
The host can separately enable [Ponytail](../configuration.md#plugins-skills-from-plugin-marketplaces).
The client does not read the host's plugin directory.

The default effort is high. Project files, commands, arithmetic and web tools are available
immediately in a trusted chat with the default permissions. Interactive sessions
also offer local hosting when Bun is available. Jarvis loads guides, browser
checks, Spotify, remote workspace, saved document and hosted site tools on demand.
The loader lists only groups with available tools. Disabling the loader hides
those groups. Disabling preview opening also hides controls that require a preview.

## Input and approvals

Jarvis asks whether to trust the folder before it starts.
Use relative paths in the project and absolute paths elsewhere on the PC.
For a location outside the project, grant access once or add the displayed
folder for the session. This does not load instructions from that folder.
Jarvis keeps the full path in local edit previews and undo records.

Shift+Tab cycles through Ask, Auto-accept edits, Plan, YOLO and YOLOFR.
The footer explains the current mode when space permits. Use `/help` for all modes.
In Plan, Jarvis can inspect files and research a proposal. It cannot run shell
commands, edit files, open previews or change remote services. Switch modes
and ask Jarvis to proceed when the plan is ready. See
[local permissions](../testers.md#local-permissions) for the differences.
Both YOLO modes skip the startup trust question. In Ask, Jarvis shows
the proposed diff before a local edit. When a local file or command output names another file or suggests a command,
Jarvis uses the selected mode for the edit or command. Simple reads
such as `dir` on Windows or `pwd` and `ls` on Linux can run without approval. Auto-accept edits also handles
simple file commands such as `mkdir reports` in the working folder.
On Linux, these shortcuts apply only when the command resolves to the
system utility, including through a symbolic link.
Compound commands and shell expansions still ask unless you granted
session approval or chose a YOLO mode.

An approval shortcut selects
the action. Press Enter to confirm. Session-wide shell approval appears beside the
mode and expires on a mode change, `/clear` or resume. Local file approvals show the proposed diff. Page through it before you decide.

The prompt completes slash commands and project paths after `@`. Enter sends the
message with the highlighted completion. Tab inserts it without sending.
Choose with the arrow keys, or by number on a plain stream. For a command that spans
several pages, use Page Up and Page Down. Read to the last page before approving.
Esc cancels. Jarvis removes terminal controls from displayed results and limits the number of lines
shown for an edit.

## Local edits and checks

Jarvis checks that it can open the private audit log before dispatching an edit
or command. It releases the lock after each write, even during a concurrent
process launch. If another process holds the lock, Jarvis refuses the action.

A command can run in the background while Jarvis goes on: a server, a watcher or a long build that it starts
that way, and any command that is not over after its time limit. The limit is `[chat]` `command_seconds`,
180 seconds by default, and Jarvis can ask for up to ten minutes for one command. Ctrl+B, or **Send now** on a
waiting message, moves the command that Jarvis waits for to the background. Up to 20 can run there at once,
each for four hours at most.

- One that Jarvis starts there is looked at for a moment first, and for up to four seconds when Jarvis watches for a
  line, such as that a server listens. So its first words, or that it failed at once, are known in the same step. A
  later wait ends with the next such line as well.
- `/tasks` lists what runs, `/tasks stop b1` ends one. Ctrl+P picks one and Del stops it.
- All that a command prints goes into a file in the private scratch folder of the chat. Of a long output Jarvis gets
  the first and the last part, how many lines are missing between them, and the file. A command that prints more
  than 256 MB is stopped.
- When a background command ends, Jarvis hears of it at its next step. After an answer a new turn begins by itself, and
  the conversation shows a notice instead of a message of yours. It has no more rights than the request before it.
  After 20 such turns in a row Jarvis waits for you. What you write always goes first.
- The line-based chat shows such a turn, too, and then asks for your next message again.
- Everything in the background ends with the chat, with `/clear` or another chat, and when you sign out or remove
  the folder from the trusted ones. `jarvis -p` and editors begin no turn by themselves.

On Windows, a command with PowerShell cmdlets runs in PowerShell, any other in `cmd.exe`. On Linux and macOS commands
run in `/bin/sh`.

Use `jarvis --read-only` for planning or review. This also works with `-p` and
`jarvis acp --read-only`. The agent can inspect trusted project files but cannot
write them, launch commands or previews, or change a remote workspace.

The native client offers `read_guide` from the first request with trusted
project access. Denying either `read_guide` or `use_tools` hides the reader
and its instructions. The remaining optional groups still use `use_tools`.
A guide can inform a read-only plan even if a command or preview it describes
is unavailable. Reading a guide grants no access to those tools.

Jarvis can combine guides for repairs, design, games, project setup, testing, databases, rendered UI checks, linting,
documentation and security. A repair to an upload handler calls for both
`project_repair` and `security_guidance`. Editing a file alone does not imply
a change to file handling. The client checks each call independently.
Reading a guide supplies instructions and cannot prove a change happened.

In every task that may change files, Jarvis is told to remove the scratch files, unused
scaffolding and packages it added, and to stop the servers it started that you no longer need.
It is told to delete only what it made in this chat, by exact name, and to mention anything
else that looks left over. These are instructions to the model. The client enforces them
only through the permission mode: in Ask mode you approve each command first.

If the conversation loses or shortens a guide page, the client allows one
reread of that page. Jarvis can look at the same thing again, run a command again and repeat a file
write. Other actions keep their duplicate checks.

If a file changes after inspection, the CLI lets Jarvis read its current
contents before proposing the edit again. A refusal or an uncertain outcome
does not qualify for this retry. A successful edit allows a new read for
verification. A later file change invalidates checks that covered the old
revision.

The linting guide starts with the project's
own scripts and installed tools for formatting, linting, type checking and tests.
Jarvis checks package scripts for risks and runs them by name using the project's
package manager. A project Jarvis starts gets the public
[NecturaLabs lint standard](https://github.com/NecturaLabs/lint-standards), downloaded with git,
or the usual strict tools of its language where the standard does not apply. In an existing
project without a linter Jarvis can offer to add one. A single script gets none.

Jarvis is told to write a failing test before new behavior and before a bug fix. If code changed in a project
that has a linter set up and none has passed on it since, Jarvis is sent back before it answers, up to three
times while it keeps working on the findings. It installs no linter for this. The reminder asks the model for
the work and does not prove that it was done well.

Frontend design includes React and Apple guidance for
matching targets. These short guides ship with the client. An untrusted editor
session has no project guides, local files, commands or previews, even with `--yolo`.

`search_files` finds text, files and folders by name (`glob` alone), or text in files of that name, in a file or
folder (`path`). What is nearest to the start comes first; hidden folders, caches and folders of the system come last
when the start is your home folder or a drive. One call takes at most 5 seconds. It then gives what it found, says how
far it got, and can go on from there. In YOLO and YOLOFR a name without a path is also looked for in your home folder and
on the other built-in drives; the other modes search the open folder and name the places Jarvis can ask you for. Network
and removable drives are searched only when named. It can read the text as a
regular expression, keep to the exact case, show up to three lines around a match, and give only the files or the
number of matching lines in each. It reads files of up to 2 MB, follows no link, leaves out `.git`, `.venv`,
`node_modules` and `__pycache__`, and says which folders and how many files it passed over. `list_files` shows hidden files and links too, can keep to
names such as `*.md`, and with `changed` tells when each file changed. Up to 60 files in the folders below are listed along
with the folder, so one look shows a small project. `contracts/cases/files.json` holds these tools and
those of the Python host to the same answers in what both can do.

`read_file` gives a part of a file by its lines (`offset` is the first one, `lines` how many). Without them a file of up
to 12,000 characters comes whole; of a longer one Jarvis gets the first part, how many lines there are, and an outline of
the rest with line numbers. Lines that a request was given already are not sent again while they are unchanged, unless Jarvis
asks a second time. To change a passage, that passage to the letter is enough.

A text file of several lines ends with a line break, unless the file had none before.
A write creates a file by default. Jarvis sends a file of up to about 12,000
characters in one call and appends the rest of a longer one. For a
larger complete call, the CLI splits the text at line or UTF-8 boundaries and
applies the whole change atomically after review. An incomplete call leaves
previous chunks intact. The CLI accepts `append: true` as an alternative
to `mode: "append"` and rejects conflicting modes.
A result names a revision only when it has a next page,
so that all pages are of the same text.

Within one request, Jarvis can append to or make an exact edit in a file it
created without reading it back while the bytes still match. The file can
mention its own name. Approvals and the 256 KiB limit still apply. An exact edit
needs a fragment that is in the file once, to the letter, and no read before it. To
replace or continue any other file Jarvis reads it first or shows a diff for review. A command that printed the whole file
counts as a read. In Auto-accept edits and both YOLO modes, a match
that spans the entire file follows the replacement rules. If a file changes during
approval, read it again.

A file keeps its encoding: UTF-8, or UTF-16 with a byte order mark. Text in any other encoding can be read, with `�`
in place of what could not be decoded, but Jarvis does not change it.

In Jarvis Web, where nobody sees a change before it is made, reading a part of a file is enough to change that part.
Replacing a whole file takes having read all of it, and Jarvis is asked once to look at the lines that would go.
There the limit is 4 MiB, not 256 KiB.

A one-shot Ask request can create, append or make an exact edit without
an interactive prompt. In that mode and in Auto-accept edits, the first
valid `write_file` proposal triggers a short check with the same model.
This also applies to simple file commands that Auto-accept edits would
run automatically. The check counts toward model usage. It uses the current
request and steering messages. A new steer invalidates its answer.
When you supply both a prompt and piped input, only the prompt goes to
the check. Name target files in the prompt because the CLI treats the pipe
as outside data. With no prompt, the pipe supplies the request.

A request to remember a personal preference applies to the conversation, unless
the interactive CLI saves it as a [note](#what-jarvis-remembers). The edit
check distinguishes this request from one to write a project file.
If the check cannot confirm an edit, one-shot Ask blocks the proposed change.
Interactive Auto-accept edits asks you to review the exact diff or command.
All access and revision checks still apply. Use `--read-only` to exclude
edits, service changes and commands.

After three consecutive batches of invalid or duplicate calls that never
started, Jarvis reports what remains. A successful guide read resets the
count, as does steering. A command that gives the same result for the fourth time, with
no file written in between, counts like such a call. After three failed searches through the same
tool without a success in between, Jarvis stops using it until your next
instruction. This includes searches made when a page has no readable text.
An empty result counts as a success. Other permitted tools stay available.

In Ask, whole-file replacement requires a reason and diff review. Auto-accept
edits can replace a file after a complete current read. Both YOLO modes can
replace a file without review. Jarvis checks whole-file replacements
for lines copied with angle brackets escaped for display. If it finds one, it
leaves the file unchanged. To convert characters to HTML entities, edit that
passage directly.

Ask Jarvis to undo its last edit to a file within 24 hours in the same session
if the file still matches. Recovery covers existing text files up to 256 KiB, and up to 4 MiB in Jarvis Web. A session
keeps up to 16 MiB of earlier texts; beyond that, the oldest go first.
Shell changes have no automatic undo.

After a refused edit, Jarvis stops offering writes, commands, local hosting and
web or Reddit lookups for that request. Local reads remain available. The
command runner rejects direct attempts to stop processes by name with
`pkill` or `killall`.

Direct checks run one executable with arguments. An exit code describes that
process alone. What only a shell understands, such as `*`, `cd` or a variable set
in front, runs as a shell command. To check a rendered measurement, run the production build as a
direct check and open its fresh output directory. An older build is available
for inspection but cannot verify the current project. A shell pipeline can hide an earlier failure. After a timeout, check
the files before continuing. Jarvis records which project entries changed and flags
gaps in the inventory. It cannot see every change outside the project.

For new content sites the frontend guide starts with semantic HTML, CSS and
local assets. It asks Jarvis to check links, keyboard controls, phone and desktop
layouts and to preserve an existing project's stack.

In a trusted interactive chat with Bun installed, `serve_site` can serve a copy
of a public static folder. Give it the exact entry path, for example
`public/index.html`, so the target is unambiguous. It follows command approval
and needs permission for both commands and previews. It binds to `127.0.0.1`,
lets the OS choose a free port unless you request one, and checks that the root
returns the copied page before sharing the URL. The client keeps the checked
address in the reply.
It leaves your browser closed.
Only public web assets belong in the folder. Hidden files and links are refused,
and the refusal names the first file in the way.
Edits require a fresh snapshot. Serving a new snapshot replaces the previous
server after the check succeeds. Closing the chat stops the server.
This session-only tool is absent from the one-shot `jarvis tools` list.

A local preview needs Linux, bubblewrap, an installed `agent-browser` and Chromium
at `/usr/lib/chromium/chromium`. Jarvis starts a muted browser with a fresh profile
in a network namespace. Its loopback listener serves a private copy of one static
build. Supply the directory containing `index.html` or the entry file itself.
A viewport change takes a width and defaults to 800 pixels tall. A wheel
action moves at most 2,000 pixels per axis. Larger amounts stop at that limit. If an action
lacks a required field, Jarvis names the field and keeps the handle usable.
In interactive CLI chat, opening or resizing a preview also sends a viewport
screenshot to the model through the signed-in gateway. Jarvis can request a
fresh screenshot after an interaction. Only the isolated page is captured.
The preview allows images embedded in the page and blocks external images.
The CLI limits image size, removes metadata and treats the pixels as outside
data. The terminal and audit log do not include the screenshot bytes. If
capture fails, the model receives measurements and a notice.

Each observation returns a new handle, a build digest, control references
and measurements, including the number of empty or missing fragment links and
up to eight examples. Previews count links to sample web domains without
visiting them and flag PDF downloads with conflicting file extensions or
inline media types. They also flag hidden main regions and list elements
that extend past the viewport when the page scrolls horizontally. They flag
section headings a fixed or sticky header may cover after a navigation jump.
At the two-preview limit, reopening an updated build can discard an older
snapshot of that same output. Reading a metric alone makes no verification claim. To compare
it, supply a requirement and an expected value. Incomplete comparisons leave
the handle usable. Use the newest handle. The default lifetime is three minutes,
up to 15 minutes within the session. Closing a preview discards the copy. If
isolation is unavailable, rendered checks stay blocked. The client never installs
a browser or attaches to an existing development server.

A busy gateway can ask Jarvis to wait before dispatch. Quota refusals, a broken
stream and an ambiguous network failure end the request. Resume the conversation
to inspect prior actions and continue explicitly. Jarvis checks local receipts
against the project and leaves uncertain actions pending. If a gateway call fails,
the terminal keeps the partial report alongside the error. An unreadable login,
a signed-out device and a changed account have separate messages. Before refreshing
a saved sign-in, the client checks that it can write to the file and its directory.

## Tool output

By default, writes
show line counts. Empty lists and searches show a count of zero.
Related local reads, searches, directory listings and commands share a summary
with their counts, time spent thinking and any failures. A progress message
starts a new group. Writes stay separate. Consecutive web searches and page reads share one summary. It counts
only searches that ran. Expand it to see the links and any failed reads.
Click a summary to expand it. Click the first line of the details to collapse it.
Ctrl+O toggles all details,
including during a reply. Only links in user messages and replies open on click.
When an answer relies on a file or page Jarvis read, it names the page as a link
or the file by its path. Jarvis labels each read for the model, checks that a
cited label exists and replaces it with the link or path before you see the
answer. A link shows where Jarvis looked. Open it to check that it supports the claim.

After a turn with local text edits, **File changes** groups attempts by path.
It compares the first and last confirmed versions, flags a gap between edits
and counts denied or unsuccessful attempts separately. The summary limits
stored versions to two million characters and reports unavailable counts
when that budget runs out. Check exit codes refer to direct checks run after
that file’s last edit. They do not establish test coverage. Shell changes
and shell exit codes stay out of the summary.

The CLI leaves tools set to `deny` in its local `[boundaries.classes]` out of
`jarvis tools` and model requests in interactive, one-shot and editor sessions.
The gateway also checks the host’s settings for each research request.
Reading a Reddit thread by URL requires permission to read Reddit posts.
Disabling web search disables indexed fallbacks. Disabling Reddit search
also disables the Reddit fallback. If a public news or releases page returns
no text, Jarvis can request indexed snippets for that section or article.
If a listing search is unavailable, Jarvis tries once more using the site
and section words. It keeps only links under the requested section.
It labels snippets separately from page text. The search omits the query
string, fragment and article slug. Results depend on search availability.

Web and Reddit searches show a result count.
Jarvis can use `reddit_search` across Reddit or within one subreddit. It passes a post ID
to `reddit_read` for the archived post and top comments. A successful page read shows the title when
available. When the gateway cannot read a public Reddit thread or listing, the
client can search for the community or post by its public path. It labels any
snippets as unverified and keeps the page read marked as failed.

## Prompt status

Jarvis pins the draft and up to five suggestions. On exit, Jarvis writes the conversation to native scrollback.
Use the arrow keys to select a suggestion and Enter to run a slash command. Esc dismisses
suggestions. The draft and cancel hint stay visible as replies stream.

Open `/status`, `/config` or `/usage` to start in that section. `/options` also opens Config.
The section heading starts selected. Left and Right change sections. Press Up from the first item to return to the headings.
Down or Enter moves from a heading to its items.
In Config, press `/` to focus the search box and use Up and Down to move through matches. Right or Enter opens
the selected row. Left returns from a list of choices. Choose an effort level, turn wake listening on
or off, or manage the Spotify connection. Enter applies your choice. Esc goes back
one level, clears the search or closes the panel. Model opens the same list as `/model`.
Status and Usage load in the background. You can switch tabs or close the panel
while a request is pending. Use the up and down arrows to scroll and `R` to refresh. Both lowercase and uppercase work.
Page Up and Page Down move one page. Home and End jump to the first and last items.
Usage shows the account tier, token limits and hourly transfers with local reset times.
Used amounts, percentages and filled bars turn yellow at 80% and red at 100%. Closing the panel leaves
the conversation in place. Use `/effort` to change effort and `/wake on` or `/wake off`
to change listening.

The footer fits the project, permissions and activity indicators to the available space.
It drops optional details as the window narrows. Open `/status` to see the most recent readings.

- On Linux, Jarvis samples CPU and RAM use every two seconds. GPU and VRAM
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

Jarvis stores metadata and conversation snapshots in the client's state directory.
After the first successful reply, Jarvis asks the selected model for a short title
based on the conversation. It asks again after later replies, and when a longer task
starts its task list, and changes the title if the topic changed. This counts toward usage.
Jarvis drops generated titles that copy filenames or project identifiers, and titles
in a different script for Latin-script requests. If naming fails, the picker
shows the session ID beside Untitled. Jarvis tries again after another reply.
Names fit in 40 terminal cells. Use `/rename New name` or enter `/rename` and
type a name. Esc cancels. The name also appears in `/status` and
in the session picker. A manual name always takes precedence and never changes on its own. Renaming leaves the
conversation and session ID unchanged.

Use `/resume` or `jarvis -r` to choose a saved session in the current folder.
The picker shows the session name, last activity in local time and estimated tokens in the saved conversation.
This includes retained tool results and summaries, excluding the fixed system prompt and tool definitions.
Use `jarvis -r ID` with a session ID or unique prefix, or `jarvis -c` for the latest one.
Resuming replaces the visible chat with the saved requests and replies. Scroll up to
read older turns.
Each reply keeps its original elapsed time, token rate and clock time when available.
Older sessions without saved timings still open. If earlier messages were condensed,
their saved summary appears first.
New messages continue the selected session. Cancelling or failing to load a session
leaves the current conversation in place.
`/clear` starts a new session, clears the visible terminal and resets the context indicator.
Saved sessions remain available through `/resume`. The command does not erase terminal scrollback.
`/status` shows the session ID, project, model and settings.
`/model` lists the models available to this account. The current choice is marked.
Use the arrow keys and Enter to choose a model for this CLI session. Esc cancels.
The model, effort, resume and tool result menus sit above the input and status line.

## Speech and music

Press Ctrl+G twice, once to start dictation and once to finish. `/wake on` enables hands-free
listening. Speech bursts can reach the server before a wake match. `/wake off` stops it.
`--no-voice` disables microphone input and spoken replies for the session.

`/spotify` checks the account's connection. `/spotify login` prints a single-use link.
`/spotify logout` disconnects Spotify for the terminal and Jarvis Web.
See [the gateway](../web-chat.md#the-gateway-for-testers-computers) for the data exchanged.

When a caller supplies `TuiOptions.prompt_fn`, the session reads from it without opening a terminal.

## Local document copies

In a trusted CLI project, `create_document` makes a short form from a title
and up to 16 name and value pairs. Choose a new .pdf, .docx or .xlsx path.
`edit_document` writes up to 32 changes to another new file. Address a plain PDF
text field by name, a two-column Word row by label, or an Excel cell by
`Sheet1!B2`. Clear keeps the field empty. Remove deletes the widget, row or
cell. Adding a PDF control takes a position in points from the bottom left.
For simple PDF text or Word paragraphs, supply one exact phrase to replace.
Use redact for a visible `[REDACTED]` marker. The phrase is then taken out of
the rest of the file too, such as notes, outlines and lists of choices. A PDF
that shows it a second time, holds another file, or has a font that does not
say which letters it draws, is refused.

`redact_docx`, `redact_xlsx` and `redact_pdf` find common phone numbers, emails,
and dates of birth and record numbers that stand beside or below their label.
Such a labelled value is then taken out wherever else it stands. Word and Excel
leave whole values blank. The PDF tool needs Linux with Poppler, bubblewrap and prlimit.
It rebuilds up to ten text pages without embedded images as marked page
images. Selectable text, links, forms and source metadata are lost.

These tools support simple documents. Complex formulas, external relationships,
images, macros and tracked changes can prevent processing. Review for unusual
formats, remaining identifiers, layout and calculation changes before sharing.

# PC operations

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## PC operations

### `pc/workspace.py`

**Owns.** Jarvis's own folder (`files.workspace`, [ADR 0025](../adr/0025-workspace-folder.md)): `workspace_problem` makes it mode 0700 or says why it cannot be used (a link, another user's, writable by others; an existing folder is never chmodded), and `Ledger` keeps the device, inode, times and size of each file Jarvis made there in the state folder, so Jarvis tells its own file from one the owner put there.

**Must not.** Change a folder the owner made, or take a file for its own that is not.

### `pc/boundary.py`

**Owns.** `Boundary`: the read and write roots, plus the workspace, resolved through links, and the secrets never touched (`SECRET_NAMES`, `SECRET_PATHS`, `files.deny`, Jarvis's state); hidden things directly under home shut unless `files.hidden_allow` opens them, except inside the workspace; a relative path is in the workspace. In a web chat's sandbox `opens_every_name` opens every name but `files.deny`'s; `unserved` still keeps credential files (`CREDENTIAL_NAMES`) out of previews (ADR 0067). Also the refusals a file operation gives (`FileRefusalError`, and `FileBoundaryError` for a path the boundary does not allow).

**Must not.** Judge a path before resolving its links, or open one: opening, one name at a time with no link followed, is `pc/files.py`'s.

### `pc/files.py`

**Owns.** `FileOps`, within a `Boundary` (`pc/boundary.py`): `list_dir`, `read_file` (text, in parts by line; a line too long for one part in pieces, read on with `from_char`; a picture file, by its name or its first bytes, is checked and shrunk as a screenshot is (`pictures.prepare`, up to 20 MB) and given to the model to see (`Result.look`, outside data like any picture, named to the model by Jarvis rather than by the file's own name, which stays in the wrapped result), with no window opened; a file named or begun like a picture whose bytes are text is read as text), `search_files` (text, or file names by glob, in a folder and below it, in plain Python, never a search program: every folder and file is walked by name from an open folder with `O_NOFOLLOW`, a link is passed over, and each one is judged by the `list_dir` and `read_file` rules (read roots, `secret`, `hidden_closed`, a second hard link under home) before it is read, so a shut file's name and lines never reach the result; regular expressions only when asked, refused when a repeat sits inside a repeat (a conditional group is read as a group, a stray bracket in a `(?x)` comment ignored), and matched by `pc/regexwork.py`'s child of this interpreter (`-I -S`, a fixed script, sent only lines already allowed), killed at the time limit (and killed at once when its first message cannot be sent), since `re` holds the interpreter's lock for as long as one match takes; capped at 20,000 files, 2 MB a file, 256 MB read and 8 seconds, and it says when a cap cut it short) and `write_file` (at most half of one answer's text a call, `app.write_part_chars`, so a long file goes in parts the coding prompt names the size of; the path, the folders it makes and a replaced file's size and identity (inode, modification and change times) bound in `prepare` and checked again before the write; a replace keeps the old file's read and write permissions; an `edit` changes one passage, `find`, found exactly once (checked in `prepare` and again on the file read through the opened folder, which must still be the one bound), and is then written as a replace; file text (`content`, `find`) is kept as written, not trimmed (`Operation.verbatim`), and only a whole file (`create`, `replace`) that is not empty gets a closing line break, never an `append` or an edit, so a file written in parts cut anywhere comes out as written; a read-only file is refused in `prepare`; inside the workspace a write may also touch a hidden name, and outside it never does). Every open walks the resolved path one folder at a time from `/` with `O_NOFOLLOW`, and a file under home with a second hard link is not read, added to, replaced or edited.

**Must not.** Read or write outside the roots, follow a link anywhere on the way, open a pipe or device, start a program to search (no `rg`; the regex child only matches lines it is sent), write a hidden file, make a file executable or a folder the call was not bound to, or pass file text on as trusted.

### `pc/rustfiles.py`

**Owns.** `RustFiles`: the operations of `FileOps` with `jarvis-tools` doing the work, when `[tools] pc` is `rust`
([ADR 0080](../adr/0080-the-pc-tools-move-to-rust.md)). `file_ops` chooses. Each call carries the whole `Boundary`. Python
shows pictures, and does everything when there is no program.

**Must not.** Make a write again that the program had when it ended or hung, or send one without the time after which the
program may not make it (`until`).

### `pc/filereport.py`

**Owns.** File results with structural path references and outside prose. The same size limit determines the displayed rows and their metadata.

**Must not.** Read a file, grant a write or infer a path from a snippet.

### `pc/hyprland.py`

**Owns.** Hyprland's own socket (`$XDG_RUNTIME_DIR/hypr/<signature>/.socket.sock`): `clients` (the windows, `j/clients`), `monitors` (`j/monitors`), `run_lua` (`hyprctl eval`), `start` (`hl.exec_cmd`) and `lua_string`, each answer read whole up to `MAX_HYPR_BYTES` within `HYPR_TIMEOUT_S`, or `START_S` for a start. A start that was sent and not answered raises `NoAnswerError`: it may have been done. `run_lua` says False only for what was not sent or was refused, so its callers look at the windows afterwards.

**Must not.** Start a program itself, or wait on Hyprland without a timeout.

### `pc/apps.py`

**Owns.** `AppOps`: `open_app` (`safe`): one program from `[apps]` (Spotify and Omarchy's terminal, browser and file manager by default), or with `apps.installed` any installed program by its launcher name (`pc/desktopapps.py`; a lone close name counts, else the closest names are given), on the workspace the owner named (1 to 10; `DEFAULT_WORKSPACE`, workspace 1, when they named none, and then an open program is not offered a move) or in the background (the special workspace `jarvis`), started by Hyprland with a `[workspace N silent]` rule, then read back through the socket until its window shows (a hush or barge-in ends the wait; one before the start opens nothing, nor does `open_url` then), moved if it landed elsewhere and checked again a second later. When more than one of its windows shows, the owner may have opened one meanwhile, so none is moved and the answer says where they are. PC audio needs an authority grant; what it opens is started with a mark, and only the one window of a process with that mark is moved and noted in `pc/spawned.py`. Refused on a workspace that has a fullscreen game (`pc/crashrisk.py`), and while a workspace on screen has one (a program may open where the owner looks), with a note that no other workspace helps; a window list Hyprland does not give refuses too. Its stray windows are never moved off a workspace with a fullscreen game, and a fullscreen window is never taken for the new one. The Steam client is not opened when the owner's words sound like an installed game's name (`said_name`, compared as letters run together): the model is told that name once, in `prepare` and as trusted text since the owner said nearly the same, and may ask for Steam again; opening the client says that no game runs yet.

`PageOps`: `open_url`: one http or https address handed to the owner's default browser (`uwsm-app -- xdg-open <address>`, an argv quoted for Hyprland's `hl.exec_cmd`). `bind` resolves the call to its exact address before it runs (a `web_search` result's number or `url`, through `WebOps.address`), so the call opens that address and its summary names the site. Only the owner's own request: PC audio, even with an authority grant, and a scheduled request are refused. An address with another scheme, a space, a control character or a `$` (systemd behind `uwsm-app` would expand a variable there), a sign-in, or a site name over 80 characters or not plain letters, digits, dots and hyphens (the summary must name the site a browser will open, with the port) is refused. `web_read`'s public-address and port checks are not applied, as the owner's browser opens it. Refused while a workspace on screen has a fullscreen game (the browser chooses where its window opens), and when Hyprland does not give its window list or names no workspace on screen. A window rule of the owner's that places the browser elsewhere is not known. Jarvis does not check that the page loaded.

**Must not.** Start a program neither in `[apps]` nor installed, choose a workspace itself, or open a program again that is already open (it says where that one is, and that `pc_window` can move it). Open an address in a request that is not the owner's own.

### `pc/desktopapps.py`

**Owns.** The installed programs, read from their desktop entries in the XDG data folders (the owner's own first): an application not hidden, started as Omarchy's menu does with `uwsm-app -- <entry id>`, its window known by `StartupWMClass` or the entry id. `program_is_game`: whether the installed program behind a window class is a game (the `Game` category, or started by Wine or Steam), or not known.

**Must not.** Run an entry's `Exec` line itself.

### `pc/steamgames.py`

**Owns.** The games installed through Steam (ADR 0054): the library folders `libraryfolders.vdf` lists under Steam's data folder and `~/.steam/steam`, each read once, and in each the `appmanifest_<id>.acf` of every app with `StateFlags` bit 4 (fully installed) whose name is not one of Steam's own tools (Proton, Steam Linux Runtime, Steamworks Common Redistributables); started with `uwsm-app -- steam steam://rungameid/<id>`, its window known by the class `steam_app_<id>`. A file over 256 KiB or not UTF-8 is skipped; at most 2,000 games. `app.installed_programs` adds them under the desktop entries, which win on a shared name.

**Must not.** Start a game itself, read Steam's binary app database or anything outside the library files.

### `pc/spawned.py`

**Owns.** `CallerSpawns`: the windows and programs that requests heard in PC audio opened (`open_app` adds them), the only ones such a request may change (`pc_window`), close (`pc_window_close`) or stop (`stop_process`), granted or not (#81, ADR 0031). Kept by identity, as addresses and PIDs are reused: a window by address, Hyprland's stable id, class and PID, forgotten once a window listing no longer shows it; a program by PID and start time, only when it started after `open_app` was asked (one already running stays the owner's). `carries` tells whether a process was started with the mark of such a request (`JARVIS_OPENED` in its environment).

**Must not.** Hold anything the owner opened.

### `pc/crashrisk.py`

**Owns.** `may_be_game`: whether a fullscreen window may be a game, which can crash when the windows around it change. One is, unless its class is an installed program's that is no game (`program_is_game`), one of Omarchy's terminal windows or a Chromium web app's; Hyprland's game content type and Omarchy's `game` window tag (`marked_game`) always make it one, as do Steam's, gamescope's and Windows programs' classes, and one whose program is not known.

**Must not.** Count a window it does not know as safe.

### `pc/windows.py`

**Owns.** `WindowOps`: `pc_windows` (`safe`, read-only; the mapped windows by number with program, title, workspace and whether each shows, read from Hyprland's socket, as `process` text), `pc_window` (`safe`; focus, move to a workspace without following it, fullscreen on or off, float on or off, each described to the model) and `pc_window_close` (Hyprland's polite close): a `program` the owner named with exactly one window open now (its class, or the class's last dotted part, in any case; none or several is an error that says to list the windows), or a number from the request's latest `pc_windows`, once the model has read it (`Request.message`: a call written beside the listing in the same model message is refused), bound to the window's address, stable id, class and PID in `prepare` and checked again before it runs (with no stable id the title too, which may otherwise change, as a browser tab's does), then read back until the window shows the change (Hyprland answers `ok` to a dispatch on a missing window). A request that ended before the first command changes and closes nothing. A window list Hyprland does not give is an error. Fullscreen is Hyprland's live `fullscreen` or `fullscreenClient`: such a window that may be a game (`pc/crashrisk.py`) is never resized, floated or closed (it can be focused or taken out of fullscreen, and moved on the owner's own words just now, not a schedule's, PC audio's or a request PC audio played over: out of fullscreen, moved and made fullscreen again, each step read back before the next, said as it stopped when one did not show, when the window closed or when a game became fullscreen meanwhile where it is or goes, and as uncertain when Hyprland was told and may still do it; a request that ends between the steps does not stop them, ADR 0080), nothing is moved onto its workspace, no other window there is touched, no special workspace is shown over a monitor showing one, and on a special workspace that is over one already no window is moved, made fullscreen or floated. `pc_window` and `pc_window_close` require an authority grant for PC audio, and act for it only on a window one of its requests opened (`pc/spawned.py`); `pc_window_close` also refuses a request that read outside text itself, other than the listing; text it only remembers from earlier turns does not count (`LISTING_OR_REMEMBERED`, ADR 0042), and the refusal names what was read (`wording.read_outside`). A program's class is cleaned and cut before it is said.

**Must not.** Start a program, act on a window that is neither in the latest listing the model read nor the one window of a program named, or touch a fullscreen game or its workspace beyond focusing the game, taking it out of fullscreen (once an action was tried in the request, the model is first told, once, to do so only if the owner asked for it) and moving it on the owner's own words.

### `pc/rustdesktop.py`

**Owns.** `RustWindows`: `pc_windows` with `jarvis-tools` asking Hyprland and writing the list, when `[tools] desktop` is `rust` (`window_ops` chooses), and `pc_window` and `pc_window_close` with the program looking at the window, changing it and reading it back, `RustScreenshots`: `pc_screenshot`, whose picture the program takes, saves and copies (`screenshot_ops` chooses), `RustApps` and `RustPages`: `open_app` and `open_url`, started by the program through Hyprland (`app_ops` and `page_ops` choose), and `installed_programs`: what `open_app` may open beyond `[apps]`, from the program or from `pc/desktopapps.py` and `pc/steamgames.py`. Each call tells the program Hyprland's socket, the folders to read or save in, and for a picture also whose request it is and the few variables that `grim` and `wl-copy` need; it keeps nothing. `RustVolume`, `RustMedia` and `RustPower` are `pc_volume`, `pc_media` and `pc_power` (`volume_ops`, `media_ops` and `power_ops` choose): the program runs `wpctl`, `playerctl` and systemd's programs itself, with the few variables that they need. It refuses a power change by itself unless it is the owner's own words just now, and does nothing for a call that does not say where systemd's programs are. It refuses a picture by itself when the request may not have one, whatever Python let through. Python shows the picture in the chat and to the model, and still takes those of a screen watch. The numbers of a listing, and what PC audio opened, stay in `WindowOps`; with a window's call the program is told the listed window's identity, what PC audio opened and whether the request read outside text, and it refuses by itself what Python refuses, a workspace that is none included. Python also says who may ask, before each call, which addresses may be opened, and that a request is told once that a game was meant; the program looks at who asks, at the address and at the workspace once more. A game leaves fullscreen only after the model was told once what that risks, which Python keeps too. When the program is missing, Python does all of them. When it ends, hangs (after 10 s) or answers in another form, Python reads the windows and programs again, but takes no second picture, and opens, changes and closes nothing again: that may have been done, so the error says that nobody knows (`UncertainOutcomeError`). A picture has 30 s in all, by the clock that also counts sleep. Then, or when the request is cut short, the program begins no capture, saves nothing and copies nothing. A program or page has 10 s to be started, a window to be changed or closed, a fullscreen window's move ends 25 s after its first step, and a program's window is moved only within 25 s of that, so never after the PC slept. Python shows only a regular file that has this picture's name in this folder. That Hyprland did not answer the program is an error, and Python does not ask again; when only the screens could not be read, that error still says which windows are open, so that what PC audio opened and is closed is forgotten. `host-rs/tools-desktop/` holds the rules, with the same cases as Python (`contracts/cases/desktop.json`).

**Must not.** Change a window that the call does not name, except to move the one `open_app` opened, hand the program the rest of the environment, or take a list Hyprland did not give for an empty one.

### `pc/screenshot.py`

**Owns.** `ScreenshotOps`: `pc_screenshot` (`safe`): the screen, a workspace, a listed window or the focused one, taken by `grim` (a window by its Hyprland id, so one off screen is taken without showing it; a workspace off screen, or under a shown special workspace, is made from its windows at the monitor's full resolution). Requires the owner's own request, or one heard in PC audio under the owner's grant (`may_act_for_owner`); PC audio without the grant is refused. Saved as `screenshot-<date>_<time>.png` (0600) where Omarchy saves screenshots, copied with `wl-copy`, shown in the chat; where the model can see pictures it is also given the picture in the next message (`Result.look`, shrunk to `MAX_SIDE`) as outside data, so the request is tainted like a shared picture and the conversation keeps its name only (`Agent._show_looks`, `kept_work`). Read-only toward the desktop.

**Must not.** Move, focus or resize anything.

### `pc/watch.py`

**Owns.** `ScreenWatch`: `pc_watch` (`safe`; a listed window, a workspace or the screen, the model's own `condition` with optional `say` line (`MAX_SAY`), or `frozen=true` on a window, or both, `every_s` 10 to 300, `for_min` up to 720, `repeat`), `pc_watches` (`safe`, read-only, with each `say` line) and `pc_watch_stop` (`safe`), at most two at once, PC audio needs an authority grant. Scheduled requests are refused. A condition requires a model that can see pictures. `prepare` binds the window from a listing the model has read. The voice service makes the checks between requests (`VoiceLoop._served_watch`, a thread of its own, never while Jarvis speaks, is paused, locked or the owner dictates; the lock is asked at most every 5 s, and twice as long each time it is still locked, up to a minute): the raw `pc_screenshot` capture is hashed, and only a changed frame for a condition is shrunk to `SHOWN_SIDE` for one model call without memory and with nothing run (`Agent.glance`: Jarvis's own prompt and tools for the server's pinned prefix, `no_action` forced, its `reply` read as YES or NO, the picture as outside data), dropped when a request begins. Scheduling and expiry use wall time. On a YES that follows a NO (`Watch.showing`), Jarvis says a fixed line built from the condition or the `say` line, never words read off the screen. Audited at start, stop and each line. A freeze watch uses the hash and CPU counters on shown workspaces and counts only awake time; its line says the picture has not changed and that the program may be frozen, never that it is. It reuses the process check, and a confirmed process problem takes precedence over a visual freeze. Watches live in the service's memory ([ADR 0021](../adr/0021-screen-watch.md)). A process watch (`of=process`, a PID `find_processes` listed in an earlier model message of the request, bound by its start time through the shared `ProcessOps.watched`, refused with outside text) reads only `/proc/<pid>/stat` and `status` at each check: gone, another process on the PID, or a zombie with one thread is said as exited and ends the watch; `T`/`t` as stopped; `D` at `STUCK_CHECKS` checks in a row spanning `STUCK_S` of awake time (a suspend does not count) as stuck (any other state breaks the wait); each change said once, and the return to running too. A line is said by program name with times rounded (no PID, no raw seconds); `ScreenWatch.written_lines` holds the same lines as they read written, with the PID and the exact seconds. No picture, no model call, up to `MAX_PROCESS_WATCHES` beside the screen watches.

**Must not.** Act on the desktop, run a tool, keep a picture, or say what the screen shows.

### `pc/rustwatch.py`

**Owns.** `RustWatch`: the looks of a watch through `jarvis-tools`, when `[tools] processes` is `rust` (`screen_watch` chooses). The program looks at the process, then the window, then takes the picture with `grim`, compares each with the last look and says what is new; a picture that the model has not judged comes back with it and is never written to disk. It keeps nothing: `Wait`, `Freeze` and the hash of the last picture are in `Watch` and go with each look. Whose request it is, the list, the limits, the audit, the model's question, the cool-down and the lines stay in `ScreenWatch`. Process, windows and picture are each waited for only so long (`watch` in `contracts/processes.json`); what hangs is not begun again until it comes back, and the look has failed. A look is left as soon as the voice service is busy. Without a program, or with an answer in another form, Python looks; one that hangs is a failed check.

**Must not.** Keep a picture, or log what was seen.

### `pc/processes.py`

**Owns.** `ProcessOps`: `find_processes` (`safe`; without a name, every program of the owner's with its processes' resident memory and CPU over `CPU_SAMPLE_S` added up, sorted by memory, CPU or newest, binding no PID; with one, the owner's own processes matching a spoken name by command, executable, argv[0], or Hyprland window class and title read from Hyprland's socket, at most 8, children folded into their program; a name nothing matches, which may be misheard, comes with the programs that have a window open) and `stop_process`: only a PID `find_processes` listed in the same request and the model read (an earlier model message, `_Shown.message`, as for window numbers), bound to its program and start time in `prepare`, checked again once held by a pidfd, then SIGTERM (SIGKILL with `force`); refused when a window of the process or its children shares a workspace with another program's fullscreen window that may be a game (the fullscreen program itself may be stopped); requires an authority grant for PC audio, and stops for it only a program one of its requests opened (`pc/spawned.py`) while every window of the program and its children was opened that way too (a window whose process is not known counts as one of them), and refuses outside text the request read itself, other than its own listing (`Request.outside`, noted by `Agent`; text it only remembers from earlier turns does not count, `LISTING_OR_REMEMBERED`). The protected list (`PROTECTED_PROGRAMS`, `PROTECTED_UNITS`, `PROTECTED_RULES`), each entry with its reason.

**Must not.** Stop anything by name or pattern, a PID it did not list in this request, another user's process, a protected one, or for PC audio anything that was not opened from there; start a program.

### `pc/rustprocesses.py`

**Owns.** `RustProcesses`: `find_processes` and `stop_process` through `jarvis-tools`, when `[tools] processes` is `rust` (`process_ops` chooses). The program reads the processes and Hyprland's windows, writes the list, checks that a listed process may be stopped (`check`), and ends it (`end`). Each call says where the processes are, whose they are, which one is Jarvis, the time, Hyprland's socket and where desktop entries are, and the program keeps nothing. It counts itself as Jarvis too. It also finds the window and the process a watch is to be set on (`target`). Whose request it is, which PIDs it was shown and `usage` stay in `ProcessOps`. Lists and checks only read: when the program is missing, ends, hangs or answers in another form, Python makes them. What is never stopped, the words and the limits are in `contracts/processes.json`; `contracts/cases/processes.json` and `stops.json` hold both sides to the same answers.

**Must not.** Take a PID the program did not list as shown, or tell a process to stop again when the program had the stop and gave no answer: `end` then looks whether it is gone, or raises `UncertainOutcomeError`.

### `pc/shell.py`

**Owns.** `ShellOps`: `pc_shell` (runs at once, [ADR 0041](../adr/0041-nothing-asks-before-an-action.md); `pc/serious.py` marks a serious command, refused for a caller, a scheduled request or one PC audio played over), offered only when `[shell] enabled` is set, starting in the workspace (the start folder bound into the arguments in `prepare`, so the audit and the run name the same one): one command the owner said, refused in `prepare` for any request heard in PC audio (under the owner's grant too), for a scheduled job, or when the request holds outside text. It runs once by `systemd-run --user --scope --expand-environment=no` with a fixed description and a minimal launcher environment (a unit of its own, with `MemoryMax`, no swap, `CPUQuota`, `TasksMax` and `RuntimeMaxSec`), behind `setpriv --no-new-privs` and `env -i` with only `PATH`, `HOME`, `LANG` and `TERM`; when it returns or times out, the scope is killed with SIGKILL, stopped (one with nothing in it does not end by a kill) and checked gone. The command is tied to the thread that starts it (`tied`), so it is killed with Jarvis, and never starts once Jarvis is gone. Output is read unbuffered, capped as it is read and returned as `shell` text: outside text, remembered as such, and private like a file's, so a later command or stopped process is refused; the audit keeps only its digest (`Operation.audit_text`).

**Must not.** Run a command the owner did not say, anything with raised rights, with Jarvis's environment, from PC audio (granted or not), from a scheduled job, after outside text, or for a microphone request PC audio played over.

### `pc/rustshell.py`

**Owns.** `RustShell`: `pc_shell` with `jarvis-tools` running the command, when `[tools] commands` is `rust`
([ADR 0080](../adr/0080-the-pc-tools-move-to-rust.md)). `shell_ops` chooses. The owner's request, the bound folder and the
scope's name stay with `ShellOps`, which also runs the command when there is no program.

**Must not.** Run a command again that the program had when it ended or hung, leave its scope alive, or send one without
the time by which it must have started (`until`).

### `pc/serious.py`

**Owns.** `serious_command`: why a shell command is serious, read from its words as bash reads them (quotes, escapes, backslash-newline, `#` only at a word's start, keywords only where a command starts) ([ADR 0033](../adr/0033-serious-actions-and-coding-commands.md)): raised rights, power changes, disks, ending programs or sessions, Omarchy's system and package commands, deleting folders or every name in one, recursive permission changes, `git push`, git commands that throw away work, git's own files and configuration writes, `gh`, publishing, a download piped into a shell, a shell or interpreter reading code from input or handed it as text, Jarvis's own command unless it only reports (`jarvisctl` alone, `--version`, `--help`, `status`, `doctor`, `help`; so `jarvisctl memory`, `jarvisctl forget`, `jarvisctl -p` and the settings are serious, by its name wherever its file is, also after a wrapper, `uv run` or `python`, where a path counts in a `bin` folder or when one of Jarvis's commands follows it (`env tools/jarvis forget`, not `ruff check src/jarvis tests`); a folder of that name given to another command, as in `ls src/jarvis`, is no run: they would act as the owner with no request behind them); each part of a pipeline or list, through wrappers (their command strings read again; the package runners are ones: `uv run`, `uvx`, `uv tool run`, `pipx run`, `poetry run`, `pdm run`, `hatch run`, `conda run`, `npx`, `pnpm exec`, `npm exec`, `yarn dlx`, `bunx` and `python -m uv run`; the command they start is judged, `npm test` and `poetry run pytest` are not serious), `sh -c`, `eval` and every `find -exec`. It fails closed: a command it cannot read for certain (an open quote, a here-document, a process substitution, an expanded or globbed command word, an expanded argument of a program whose arguments decide) is serious; a word the shell would expand by braces (`su{do,}`, `{1..3}`; not `{}`, `{a}` or quoted braces) counts as expanded. So is a command nested too deep or with too many wrappers to read. The names and limits are in `contracts/serious.json`, which the Rust copy (`host-rs/tools-pc/src/serious.rs`) reads too.

**Must not.** Be the boundary: it is a safety net.

### `pc/rustcoding.py`

**Owns.** `RustCodingShell`: `run_command` with `jarvis-tools` judging the folder, building the sandbox and running the
command, when `[tools] commands` is `rust` ([ADR 0080](../adr/0080-the-pc-tools-move-to-rust.md)). `coding_shell` chooses.
A command in the background is the program's too and ends with it; Python remembers its scope, so that `stop_command`
can say so, and ends one that the program let run just before it was told of a stop. The owner's request, the serious check and all of it without a program stay in `coding_shell.py`. The sandbox and its words are in `contracts/coding.json`.

### `pc/coding_shell.py`

**Owns.** `CodingShell`: `run_command`, offered in coding mode in the chat and `jarvisctl acp` when `[coding.shell] enabled` is set and `bwrap` is installed: one command in a project folder `Boundary.writable` allows (bound into the arguments in `prepare`), refused for a request not the owner's own, and serious in a request outside text came into; run in `pc_shell`'s limited scope (`[coding.shell]` limits) inside `bwrap` with `/usr` and `/etc` read-only, the `tool_paths` read-only on `PATH` (each opened first; a link a command could have put on the way is not followed, and that folder is left out), its own empty `/tmp` and home, the project folder the only writable bind (its `.git` folder a mount of its own, each opened from `/` following no link and given to `bwrap` open, so a command still running in a folder above can swap none of them; with `config`, `config.worktree`, `hooks` and `info` read-only, submodules' and worktrees' too; a repository the command makes, the `.git` file of a submodule or worktree inside the project and a new `.git/commondir` can still lead git to other configuration), the network shared but TCP connects fenced to ports 53, 80 and 443 by a Landlock domain the system `python3` sets before the shell (`FENCE`; nothing runs on a kernel without it; it first waits until the sandbox ends with the `bwrap` around it and leaves if that one is gone, which it hears from a pipe that `HELD` makes), a cleared environment with `CI=1` and commits in the persona's name; everything it started is killed when it ends. A command in the background is kept by `pc/background.py`: a thread of its own starts and watches it, as its sandbox ends with the thread that started it. The stop is looked at before the start and again last of all, and it is said to have ended only when its scope was seen to be gone. Output is `shell` text; the audit keeps only its digest.

**Must not.** Write outside the project folder, see the owner's home, or leave a process running.

### `pc/ownerrequest.py`

**Owns.** `refuse_unless_owner`: the one refusal the PC tools that only the owner's own request may use raise (`wording.owner_only`, with what the request was instead: heard in PC audio, scheduled, or reading outside text).

**Must not.** Let a tool run for a request that is not the owner's own, or refuse it in words of its own.

### `pc/power.py`

**Owns.** `PowerOps`: `pc_power` (serious but for `cancel`; nothing asks first): suspend, restart, shut down or log out, set on a user timer (`systemd-run --user --on-active=10 --collect`, unit `jarvis-power`, so a refused change leaves no failed unit) after the call so Jarvis answers first, or cancel the one waiting (the timer and the service stopped one at a time, a failed service cleared); refused for a request not the owner's own, and nothing is told to systemd for one that ended just before. A command that systemd did not answer may have been done, and is not told again.

**Must not.** Change the power from PC audio, a schedule, or a microphone request PC audio played over.

### `pc/stats.py`

**Owns.** `StatsOps`: `pc_stats` (first what is near its limit, `HOT_C` and `NEARLY_FULL`, or that nothing is; then specs, CPU, memory with what is free, swap, graphics card, VRAM, temperatures, disks (a file system once by its mount source, so its btrfs subvolumes count once), uptime, and the three programs using the most memory and CPU, from `ProcessOps.usage`, which makes the result `process` data (the processor's name and the disk labels are cut down to a few plain characters, `_safe_name`, so they are Jarvis's own words); `programs=false`, which the shortcuts pass, leaves them out and skips the sample; the CPU share is taken over `CPU_WINDOW_S` on every call, so it is the load now, not since the last question; the CPU counts as swamped only when the load average and the tasks able to run right now both pass the thread count, so tasks stalled on a disk do not) with its shortcuts, its spoken sentence and the same laid out as a Markdown list for a window (`Result.written`, never with program names).

**Must not.** Start a program.

### `pc/ruststats.py`

**Owns.** `RustStats`: `pc_stats` through `jarvis-tools`, when `[tools] processes` is `rust` (`stats_ops` chooses). The program reads each part (the processor, the sensors, the graphics card, each disk, the programs) on a thread of its own and words the answer; a part that does not come in time is left out and not begun again until it comes back. The words and limits are in `contracts/processes.json` (`stats`). Without a program, or with an answer in another form, `StatsOps` reads it all.

Only here `about` may be `disk_health`, and the description names it: the program asks the crate `cli-rs/disks` for the drives. That crate holds their figures, from when one is a warning, and the words. On Linux it starts `busctl`, the one program this tool uses. An answer that names a drive is process data, as one that names programs is: a drive gives itself its name. Without the program the answer begins with `NO_HEALTH`.

**Must not.** Read the same figures in Python after the program did not answer in time. Give a serial number or another name of one single drive to anyone, a log included.

### `pc/volume.py`

**Owns.** `VolumeOps`: `pc_volume` (`safe`): read, set, turn up or down, or mute PipeWire's default output, every program's sound, through `audio.wpctl` (`pc/soundcontrol.py`). A change that it did not answer in time is uncertain, and a request that ended just before changes nothing. A change is bound to the volume it starts from and ends at in `prepare`; never above 100 %. A change on a muted output says it is still muted (a new level does not lift the mute).

**Must not.** Change one program's volume, or pick an output device.

### `pc/hearing.py`

**Owns.** `PcHearing` and `HearingOps`: `pc_audio_listen` (`safe`, read-only), offered on the voice channel only with `audio.listen_to_pc`: the next 3 to 60 seconds of the frames the PC watcher reads, or with `audio.pc_audio_recall_s` the last ones, kept in memory (dropped on a pause or a PC audio mute, the recall also at the end of the stream; a listen ends on a pause, a mute or a suspend, and none starts while PC audio is muted), transcribed by the unhinted Voxtype transcriber and returned as `pc_audio` text: outside text, private like a file's, so a later stopped process or command is refused; the audit keeps only its digest. PC audio needs an authority grant. Refused for scheduled requests and outside the voice service; a listen ends when the request is stopped (`Request.cancelled`), and is shortened to end `RESERVE_S` before the request's time runs out, and refused when too little is left.

**Must not.** Open a capture of its own, write audio to disk, or hear while Jarvis is paused or speaks.

### `pc/media.py`

**Owns.** `MediaOps`: `pc_media` (`safe`): play, pause, skip or say what plays in other MPRIS players (a browser video, VLC) through `audio.playerctl` (`pc/soundcontrol.py`), none for a request that ended just before, and no further one once it ended between two; when some were told and others not, the answer names both. Spotify is left to its own tools unless `everything` is set. `player` (a plain name `status` said) picks one when several are open; left out, the first paused (play) or playing player is used, and the summary names it. Only a player's plain name is said, never a title.

**Must not.** Read a title, open a player, or seek.

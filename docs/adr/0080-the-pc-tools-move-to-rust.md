# ADR: Use the PC from Rust, with the rules that guard it first

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

The tools that use the PC are the last group to move from Python to Rust, after the web tools
([ADR 0072](0072-the-web-tools-move-to-rust.md)), Spotify ([ADR 0075](0075-spotify-moves-to-rust.md)) and videos
([ADR 0076](0076-videos-move-to-rust.md)). What they refuse matters more than what they do: secret files, folders that
are not open, commands that can harm the PC. A rule that reads a path or a command a little differently in the new
language is a hole.

## Considered options

1. The rules first, compared with Python's on generated input, then each tool on top of them.
2. The tools first, with Python judging every path and command for them.
3. New rules, written for Rust.

## Decision outcome

Chosen option: 1. With option 2 a path would be judged in one process and opened in another, and with option 3 nobody
could say what had changed.

- `host-rs/tools-pc` is the library and `jarvis-tools` serves it. `[tools] pc` is `python` or `rust` (the
  default since 2026-12-23). It covers the file tools now: `list_dir`, `read_file`, `search_files` and `write_file`. The rules for serious
  commands (`serious.rs`) are there too, for the shell tools that come next; nothing calls them yet.
- **Since 2026-12-23** `[tools] pc`, `commands` and `processes` and Python's own file, command and process tools are gone.
  The program also prepares a picture that is read. Without its answer nothing is read, written, run, listed or stopped,
  there are no figures of the PC, and a look of a watch has failed.
- **The names, limits and words are shared** in `contracts/files.json` and `contracts/serious.json`. Python reads them
  too. `contracts/cases/pc_files.json` and `serious.json` hold both sides to the same verdicts.
- **Each call carries the whole boundary**: the folders that may be read and written, the owner's own patterns, the folders
  that are never touched and the workspace. The program keeps nothing between two calls, so no setting there can be old.
- **A write that got no answer is not made again.** It may have been done, and Jarvis says so. What only reads is done
  again in Python.
- **A write that nobody waits for any more is not made late.** Python waits 60 seconds. It sends with each write the time
  after which the program must change nothing, 30 seconds on, by a clock that also runs while the program is stopped. The
  program looks at it right before it makes a folder or a file, adds to a file or puts one in another's place. So only a
  change that the system had already begun can still come after Jarvis said that it may have been done. A new file gets its
  name once it is whole.
- **A regular expression runs in a process of its own**, as in Python: the program starts itself again as
  `jarvis-tools match` and kills that when the search's time is up. The engine, `fancy-regex`, counts its steps back, and a
  line that takes too many is passed over, which the answer says. That count alone is not enough: some expressions go on
  for minutes without a step back. Each is read as Python reads it and written anew for the engine.
- **Shell commands have a setting of their own**, `[tools] commands`. It covers `pc_shell` and
  `run_command`. The words, the limits and the programs around a command are in `contracts/shell.json`, and the sandbox of
  `run_command` is in `contracts/coding.json`. Python still decides whose request may run one and what is serious, binds the
  folder that `pc_shell` starts in and names each scope.
- **A command that goes on in the background ends with the program that keeps it**, as it ended with Jarvis before. In a
  scope that outlives the program, a server could go on for hours after Jarvis was killed. When the program ends while
  Jarvis goes on, `stop_command` says that the command ended with it.
- **What the sandbox mounts is opened first, without following a link**, and given to `bwrap` by number, as in Python. The
  standard library cannot hand an open file to a program under its own number and the workspace forbids `unsafe`, so
  `command-fds` does it. The network fence is still the script for the system's `python3`; both sides read the same one.
- **Nothing of a command goes on after Jarvis has given it up.** What `systemd-run` starts in the scope is first a line of
  bash that waits. It says over a socket that it is there, and becomes the command only when the program tells it to. Right
  before that the program looks whether the request was stopped, whether 10 seconds have passed (by the same clock as a
  write) and whether Python has hung up. So a command that runs always has its scope, and whoever ends the scope ends the
  command. When the program is killed first, the line of bash hears the end of the socket and never starts the command.
  Killed later, the program takes the command with it (`setpriv --pdeathsig`), and Python ends the scope by its name, says
  that what the command did is not known, and does not run it again. Before, a command that was stopped in its first
  moments could go on in a scope that was made only after it had been "ended".
- **A command in the background that is stopped while it starts ends, too, and is never said to run.** Python looks at the
  stop once more after the program's answer. It is said to have ended only when its scope was seen to be gone. A stop that
  comes later, after the answer "Started" and before the model has written its reply, does not end the command. The user
  may then not hear of it, but the model reads it in the next request.
- **One case is left**, in Python as well: when Jarvis is killed, in Rust when the program is killed with it, nobody ends
  the scope of a `pc_shell` command. The shell itself is killed, but what it had started goes on until its time limit. A
  `run_command` is killed with all that it started, as its sandbox ends with it. Python ties a command to itself with
  `setpriv`, as the program does, and a line of `sh` then starts it only if Jarvis is still there.
- **What is tied to its starter is tied to a thread**, not to the program: `bwrap --die-with-parent` and
  `setpriv --pdeathsig` end a command with the thread that started it. So a command in the background is started by a
  thread of its own, which stays as long as the command does, in Python as in Rust.
- **A `run_command` begins only once its sandbox ends with Jarvis.** `bwrap` starts the sandbox's first process, which
  ties itself to `bwrap` in its own time. The script of the network fence, which runs before the command, waits until that
  is done and then looks whether that `bwrap` is still there. It hears so from a pipe whose writing end that `bwrap` alone
  holds (`--json-status-fd`), and it leaves when the pipe has hung up. The script and the line of bash that makes the pipe
  are in `contracts/coding.json`, so both languages do the same, and nothing new runs in the sandbox.
- **The end of a scope is a kill and then a stop.** A scope whose launcher was killed as it was made holds nothing, and a
  kill alone never ends that one.
- **Commands have a program of their own**, the same one started a second time with the first command. A call that hangs
  past its limit ends the program it was given to, so with one program for all a file or a web call could end a running
  command. The second one keeps about 2.5 MB of memory for itself and uses no processor while it waits.
- **The list of running programs has a setting of its own**, `[tools] processes`. It covers
  `find_processes` and `stop_process`. The program reads the processes and Hyprland's windows, says which of them are
  never stopped, and stops one. Python still decides whose request may stop one, remembers which PIDs a request was
  shown, and watches them.
  The program is not Jarvis's own process, so it is told that one and counts itself as Jarvis, too. The words, the limits
  and the names of what is never stopped are in `contracts/processes.json`.
- **A process is stopped only as it was listed**, by its PID, its program and when it started. The program holds it by a
  pidfd first, checks it while it is held and signals only what it holds, so a PID that another process got is never
  signalled. It signals nothing later than 5 seconds after Python asked. A stop that got no answer is not made again:
  Jarvis looks whether the process is gone, and else says that it may or may not have been told to stop.
- Python keeps the pictures that `read_file` shows the model, the operations' schemas and how a write is said aloud.

## Consequences

- **Good:** 180,000 generated commands and 100,000 paths got the same verdict from both, and 20,000 file calls the same
  answer. The comparison and the reviews found ten mistakes in Python, which are fixed there as well. Some lines stopped
  being serious with that, as neither bash nor Python runs in them what the old rule saw: `python -mfoomuv run sudo reboot`,
  `python -W -m uv run sudo reboot` and lines with digits that are not ASCII (`٣>x reboot`, `python٣ -c x`).
- **Bad:** two copies until Python's is removed. The web chat, the shell and the sites still use Python's boundary.
- A few expressions differ. Rust also accepts a look-behind whose length varies, and it does not know `\N{…}`. The reason
  it gives for a wrong expression can be worded differently.
- A few rare letters are judged differently. This may be made one later, and does not hold back the switch to `rust`.
  - When case is ignored, `\w` and `\W` inside a set (`[\w-]`, `[^\W]`) take the combining Greek iota `U+0345` for a letter
    in Rust and not in Python. No other character differs there.
  - An expression in ASCII mode, `(?a)` or `(?a:…)`, that ignores case: Python pairs only ASCII letters. Rust also pairs `k`
    with the Kelvin sign `U+212A`, `s` with `ſ` (`U+017F`), `é` with `É`, and `[a-z]` with these and `İ` and `ı`.
  - In `(?a:…)`, but not after `(?a)`, Python's `\W`, `\S` and `\D` miss a character that is a letter, space or digit only
    outside ASCII, such as `é`. That is Python's own mistake, and Rust finds it.
- A path that leads through more than 200,000 names and links is not followed to its end in Rust. It is refused when it is
  opened and left out of a listing, which then says that there is more. Python follows it, however long that takes.
- A listing that takes longer than a search may, 8 seconds, ends there in Rust and says that there is more. Python has no
  such end.

## Added 2026-12-23: a fullscreen window's move

`host-rs/tools-desktop` holds the tools for windows and programs, behind `[tools] desktop`. A fullscreen window is moved in
three steps: out of fullscreen, to its place, and fullscreen again there. Between two steps the desktop can change.

- **A request that ends between the steps does not stop them.** A window left half-way is worse than a move that nobody
  waits for any more. No step is begun 25 seconds after the first, as the PC may have slept.
- **What could harm does stop them:** a game that is fullscreen by then where the window is or goes, or below it. So does a
  window that closed, as Hyprland may give its address to the next one. Jarvis then says how far it got, and that the
  next one may have been changed: the window may have closed just before the last step was sent.
- Each step is judged by the same list of windows that showed the step before as done, so nothing is looked at twice.
  The programs and screens it is judged with are read before that list, so that no time is lost between it and the
  step.

## Added 2026-12-23: how the PC is doing, and the looks of a watch

- **`pc_stats` and the looks of `pc_watch` go under `[tools] processes`.** Both need the table of processes: `pc_stats` for the
  programs that use the most, a watch for a process and for a window that may be frozen. `host-rs/tools-processes`
  has it and uses `tools-desktop` already, for windows and for the picture. The other way round would be a circle, and a
  setting of their own would be one more to turn on.
- **A watch is cut between the look and the voice.** The program makes one whole look: at the process, the window and the
  picture, compared with the look before. The voice service keeps the list, asks the model about a picture it has not judged and
  chooses when to speak. What the next look goes on from is told with each call, so the program can be started again
  between two looks.
- **What can hang in Linux itself is waited for once.** A read of a graphics driver, a disk on another computer or a process
  can wait where nothing can end it. Python would end the whole program for a call that takes too long, and with it the
  other calls. So each part is read on a thread of its own, for 2 to 15 seconds. A thread that does not come back is
  left behind, and until it does, the same part is not begun again and counts as unknown at once.

## Added 2026-12-23: how healthy the drives are

`pc_stats` in Rust also tells what each drive says of its own health. Python did not get this.

- **One crate, `cli-rs/disks`, for every system.** The terminal client runs on Linux, Windows and macOS. What the figures
  mean, from when one is a warning and how it is said are the same everywhere; only where they come from differs.
- **UDisks gives the figures on Linux.** Reading a drive itself takes administrator rights, which Jarvis does not have and
  does not ask for. UDisks does it every ten minutes and tells any user. Jarvis asks only for what UDisks holds: no call
  reads a drive anew, wakes, tests or switches anything, and a UDisks that is not running is not started.
- **`busctl` asks it, not a D-Bus crate.** It comes with systemd. A call takes a few milliseconds and can be ended when it
  hangs. `zbus`, on which the crate `udisks2` is built, is a large tree of packages for three calls.
- **Windows is asked through its drivers.** A drive opened with no right to read or write it still gives its NVMe health
  log and its model and size, and needs no administrator. SATA attributes come only as far as Windows keeps them for
  its own forecast of a failure, and without the limits their maker set. The rest is said to need administrator rights,
  no prompt for them is shown, and such a drive is counted as one that did not give all of its figures.
- **macOS is asked through `diskutil`.** It comes with the system and gives the health log of internal drives. Calling
  IOKit would need `unsafe` and an interface that Apple does not document. Apple names the group of these figures "not
  guaranteed", so each one may be missing.
- **The terminal client has a tool of its own, `disk_health`.** It runs in the client and nowhere else. The engine that
  Jarvis Web starts refuses to begin with it, since it would tell of the server's drives. People in a call do not get it.
  The names of drives and folders in its answer are marked as text from outside.
- **No ready-made reader fits.** `diskwatch` (MIT), like most, is a program around `smartctl`, which needs administrator
  rights and a package more. The crate `smartmon` needs the rights too.
- **A figure is given only where its meaning is known.** SATA drives number their attributes as each maker likes. How much
  of its life is used is taken for the makers whose attribute the drive database of smartmontools explains.
- **What is not known is said, and never counts as well.** A drive that was not asked yet, one that gave only a part of its
  figures and one whose figures are older than an hour are told of as such. UDisks keeps the last answer of a drive that
  sleeps, and of one that stopped answering.
- **A drive's name is outside text.** A USB stick can call itself anything, so an answer that names a drive is process data.
- **Nothing that names one single drive leaves the source.** UDisks puts the serial number into the names it keeps drives
  under. They are used for the next question and are in no answer, error or log line.

## Added 2026-12-23: the documents of Jarvis Web

`create_document`, `edit_document`, `redact_pdf`, `redact_docx` and `redact_xlsx` move behind `[tools] documents`.
They were written twice, in Python for Jarvis Web and in `cli-rs/documents` for the terminal client.

- **`jarvis-tools` uses the terminal client's crate.** Nothing is written a third time. It runs inside the sandbox of the
  request, with the folder and the size limits as before. The programs that read PDF pages start in the same second sandbox.
- **What is taken out is written once**, in `contracts/document.json`: the shape of a phone number or a card, the words that
  name a date of birth. `contracts/cases/document.json` holds both languages to the same results.
- **A result that cannot be checked is refused**, in both. For a PDF that is also a font that only numbers its glyphs,
  and slanted text that may hold a value.
- **What a user may notice with `rust`:** a PDF field refuses Hebrew and control characters, which Python writes though they
  do not show, and a value longer than the field allows. A new value for Word may not hold characters that turn the
  direction of text. `€` in the text of a page is kept.
- A file that got no answer from the program is made again by Python only if nothing is there. Otherwise Jarvis says that it
  may have been made.

## Related

- [ADR 0025](0025-workspace-folder.md): the workspace; [ADR 0041](0041-nothing-asks-before-an-action.md): nothing asks
- [ADR 0068](0068-one-contract-folder.md): where the shared words and limits live
- `host-rs/tools-pc/`, `pc/files.py`, `pc/shell.py`, `pc/coding_shell.py`, `pc/boundary.py`, `pc/serious.py`
- `cli-rs/disks/`: how healthy the drives are
- `host-rs/tools-processes/`, `pc/processes.py`, `pc/stats.py`, `pc/watch.py`

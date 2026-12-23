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

- `host-rs/tools-pc` is the library and `jarvis-tools` serves it. `[tools] pc` is `python` or `rust`, with `python` as the
  default. It covers the file tools now: `list_dir`, `read_file`, `search_files` and `write_file`. The rules for serious
  commands (`serious.rs`) are there too, for the shell tools that come next; nothing calls them yet.
- **The names, limits and words are shared** in `contracts/files.json` and `contracts/serious.json`. Python reads them
  too. `contracts/cases/pc_files.json` and `serious.json` hold both sides to the same verdicts.
- **Each call carries the whole boundary**: the folders that may be read and written, the owner's own patterns, the folders
  that are never touched and the workspace. The program keeps nothing between two calls, so no setting there can be old.
- **A write that got no answer is not made again.** It may have been done, and Jarvis says so. What only reads is done
  again in Python.
- **A write that nobody waits for any more is not made late.** Python waits 60 seconds. It sends with each write the time
  after which the program must change nothing, 30 seconds on, by a clock that also runs while the program is stopped. The
  program looks at it right before it adds to a file, makes one or puts one in another's place. So only a change that the
  system had already begun can still come after Jarvis said that it may have been done.
- **A regular expression runs in a process of its own**, as in Python: the program starts itself again as
  `jarvis-tools match` and kills that when the search's time is up. The engine, `fancy-regex`, counts its steps back, and a
  line that takes too many is passed over, which the answer says. That count alone is not enough: some expressions go on
  for minutes without a step back. Each is read as Python reads it and written anew for the engine.
- Python keeps the pictures that `read_file` shows the model, the operations' schemas and how a write is said aloud.

## Consequences

- **Good:** 180,000 generated commands and 100,000 paths got the same verdict from both, and 20,000 file calls the same
  answer. The comparison and the reviews found ten mistakes in Python, which are fixed there as well. Some lines stopped
  being serious with that, as neither bash nor Python runs in them what the old rule saw: `python -mfoomuv run sudo reboot`,
  `python -W -m uv run sudo reboot` and lines with digits that are not ASCII (`٣>x reboot`, `python٣ -c x`).
- **Bad:** two copies until Python's is removed. The web chat, the shell and the sites still use Python's boundary.
- A few expressions differ. Rust also accepts a look-behind whose length varies, and it does not know `\N{…}`. The reason
  it gives for a wrong expression can be worded differently.
- **To settle before `rust` becomes the default:** a few rare letters are judged differently.
  - When case is ignored, `\w` and `\W` inside a set (`[\w-]`, `[^\W]`) take the combining Greek iota `U+0345` for a letter
    in Rust and not in Python. No other character differs there.
  - An expression in ASCII mode, `(?a)` or `(?a:…)`, that ignores case: Python pairs only ASCII letters. Rust also pairs `k`
    with the Kelvin sign `U+212A`, `s` with `ſ` (`U+017F`), `é` with `É`, and `[a-z]` with these and `İ` and `ı`.
  - In `(?a:…)`, but not after `(?a)`, Python's `\W`, `\S` and `\D` miss a character that is a letter, space or digit only
    outside ASCII, such as `é`. That is Python's own mistake, and Rust finds it.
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

## Related

- [ADR 0025](0025-workspace-folder.md): the workspace; [ADR 0041](0041-nothing-asks-before-an-action.md): nothing asks
- [ADR 0068](0068-one-contract-folder.md): where the shared words and limits live
- `host-rs/tools-pc/`, `pc/rustfiles.py`, `pc/boundary.py`, `pc/serious.py`

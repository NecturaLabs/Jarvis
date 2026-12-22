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

- `host-rs/tools-pc` is the library. The rules for serious commands (`serious.rs`) and for which files are open
  (`boundary.rs`) came first, then listing, reading and searching files; nothing calls them yet. Writing files comes
  next, then the shell tools.
- **The names, limits and words are shared** in `contracts/files.json` and `contracts/serious.json`. Python reads them
  too. `contracts/cases/pc_files.json` and `serious.json` hold both sides to the same verdicts.
- **A regular expression runs in a process of its own**, as in Python: the program starts itself again as
  `jarvis-tools match` and kills that when the search's time is up. The engine, `fancy-regex`, counts its steps back, and a
  line that takes too many is passed over, which the answer says. That count alone is not enough: some expressions go on
  for minutes without a step back. Each is read as Python reads it and written anew for the engine.

## Consequences

- **Good:** 180,000 generated commands and 100,000 paths got the same verdict from both. The comparison and the reviews found eight mistakes
  in Python, which are fixed there as well.
- **Bad:** two copies until Python's is removed.
- A few expressions differ. Rust also accepts a look-behind whose length varies, and it does not know `\N{…}`. The reason
  it gives for a wrong expression can be worded differently.

## Related

- [ADR 0025](0025-workspace-folder.md): the workspace; [ADR 0033](0033-serious-actions-and-coding-commands.md): serious commands; [ADR 0041](0041-nothing-asks-before-an-action.md): nothing asks
- [ADR 0068](0068-one-contract-folder.md): where the shared words and limits live
- `host-rs/tools-pc/`, `pc/boundary.py`, `pc/serious.py`

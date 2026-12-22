# ADR: Write what each setting may be once, and read it in Rust

**Status:** proposed
**Date:** 2026-12-22

## Context and problem statement

`jarvisctl` moves to Rust, and its commands need the settings. Their rules are in Python: 305 keys in Pydantic
models, 80 further checks and three steps that bring older files up to date. Rust cannot use those models. A second set in
Rust would drift from the first, as the page and the example file already had: `docs/configuration.md` gave a
persona's `personality` half its room and had no entry for 34 keys, and `config.example.toml`, which says it has every setting,
left out 56.

A reader that refuses a file the old one took would stop Jarvis from starting.

## Considered options

1. One definition as data in `contracts/settings.json`, and a Rust reader that runs from it.
2. Rust types with the rules on them, and a definition generated from those.
3. A JSON Schema.
4. Rust asks Python for the settings.

## Decision outcome

Chosen option: 1. Data can be read by both languages, by tests of the documents and by a reviewer. It names no language's
types. Option 2 makes Python depend on a build. A JSON Schema has no words for half of the checks, would need a
library in Rust, and reports errors in words of its own. Option 4 keeps the start of Python in every command.

- **The definition** has each key's type, default, limits, the names of further rules, and a sentence on what it
  does. It also has the words of every error. The rules that are more than a limit (an address on a private network, a
  folder Jarvis may use) are code in `host-rs/settings`.
- **What is accepted stays the same, and so do the words** for what is not: `"8080"` is still a port, and an error
  reads as it did. The cases in `contracts/cases/settings.json` are answered by both readers.
- **A changed setting** changes only its own line, and an older file only the lines that a step is about. Comments, order, and the terminal client's `[client]` section stay. A key
  that goes back to its default is taken out, as before. Only Rust commands will write this way; none does yet.
- **`[client]` is no longer read by the host.** Only the terminal client uses it, from its own file. An older host file
  may still have the section.
- **For one release the old reader decides.** The voice service, Jarvis Web, the speech process and `jarvisctl acp`
  let both read the file as they start. The logs name each key the new one reads otherwise (`settings.differed`),
  never its value, and names of the user's own as `*` or as the table they are in. A file
  that only the new reader accepts is logged as `file`. Without the program, Python reads alone.
- **After that release**, if no difference was logged, Python takes its settings from the program and the models
  lose their limits.

Until then a rule is written twice, in the definition and in the model, and `tests/test_settings_definition.py`
fails when they differ. The same test file fails when the page or the example misses a key or gives another default or limit.

## Consequences

- **Good:** a wrong limit or default in a document fails a test. A Rust command can read the settings without Python.
- **Good:** nothing changes for a running install, whatever the new reader does.
- **Bad:** a new setting needs four edits for one release: the definition, the model, the page and the example file.
- **Bad:** the two readers differ in places:
  - The TOML libraries differ. The words for a broken file are others, though both name the place. Rust takes TOML 1.1, such as a table in
    braces over several lines, and a byte order mark. It refuses numbers that 64 bits cannot hold. A `schema_version` that is a list or a table
    is refused by both, each quoting it in its own way.
  - Rust refuses a coordinate that is no number (`nan`) and an address of a kind of IP that does not exist yet (`[v1.a]`).
  - Rust refuses a speech server whose IPv6 zone has capitals (`[::1%LO]`).
  - Which letters can be printed follows each side's own Unicode version, so a new letter may be taken by one alone.
  - A program's `window` pattern is checked with another regular expression engine, so Python, which uses it, must go
    on checking it.

## Related

- [ADR 0068](0068-one-contract-folder.md): the folder of shared facts.
- [ADR 0070](0070-the-web-server-moves-to-rust.md), [ADR 0077](0077-builds-of-the-rust-programs.md): which build of a program is used, and how an install gets it.
- `host-rs/settings/`, `host-rs/ctl/`, `settingscheck.py`, `config.py`, `docs/configuration.md`

# ADR: One log format for every program, without anybody's words

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

Jarvis has become several programs: the voice service, the web server, an agent in a sandbox for each web message,
and Rust programs for the web's address, the tools and the engine. The voice service wrote structured log files. The web server
wrote none, its agents wrote theirs where nobody looked, and the Rust programs printed sentences. A failed
message could not be followed from one program to the next.

Log files must not become a second transcript. Jarvis Web serves other people, and the logs are read to find
faults, not to read chats.

## Considered options

1. One line format in `contracts/`, written by each program to its standard error. The Python process that started
   it checks the lines and writes the files.
2. The same format, but each program writes its own files.
3. The systemd journal for everything.
4. A tracing library with a collector, such as OpenTelemetry.

## Decision outcome

Chosen option: 1. The Rust programs get no environment and few rights, and a sandboxed agent may write only in its
user's folder. Writing files themselves, each would need a path, the settings and its own rotation. The journal mixes in
everything else on the PC and cannot be limited for Jarvis alone. A collector is one more service to run, for one PC.

**One format.** `contracts/logs.json` names the fields, levels, outcomes and events. Python writes with
`logline.event`, Rust with `cli-rs/log/src/lib.rs`. A test fails when an event is logged that the contract does not
name.

**No words.** The message of an event is a constant in the code. A field is a number, a boolean or a code: letters,
digits and a few signs, no spaces, 96 at most. An exception is told by its type and where it happened, never by its message, unless
its class says that it holds nobody's words. What a user wrote, said or received, page text, queries,
file contents, keys, cookies, e-mail and IP addresses stay out. An account appears as its opaque ID.

**One request ID.** The page makes it for a message, and other requests get one where they arrive. It goes along
to the sandbox, the tools and the model call. A client may send its own as `Jarvis-Request`. It is only a label: nothing is allowed because of
it.

**The front program names a request first.** `jarvis-web` makes the ID and hands it on beside the socket, since the bytes of a
request go on as they came. When the page or a client says its own ID, that one takes over, and `came_as` in the
Python server's line says the first. `jarvis-tools` gets the ID with each call, and `jarvis-engine` as `log_request` in
`start`: only its log lines name it.

**A web request on the engine has lines of three programs.** `jarvis-engine` logs its model calls and how each tool call
ended, `web-tools` what the tools beside it do, and `web` the rest. The engine's audit events are kept in the account's audit
log, but the server logs nothing of them, since nobody checked their names.

**A log never holds a program up.** The parent gives the program a pipe that does not block. A line that does not fit is
dropped, and the next one says how many were.

**A sandbox is not believed.** A command of the user could write to the pipe. The parent sets the program, request and
account itself and stops after 5,000 lines or 4 MB. It keeps only the events and fields that `sandboxed` in the contract
names, with the contract's own words, at most as errors. Of any other line it keeps the level and the place in the code, and
of an error its kind and frames. When the sandbox's launcher says why it did not start, the log names the launcher and the
system's error. A code or the name of an error can still be a short word of its choosing, but only in the records of its own
account.

**Limits.** Files roll over at 10 MB and at midnight. A week is kept, 500 MB at most, the oldest deleted first.
The requests of one account fill a twentieth of that a day at most, and so do those of no account in each program, such as before a sign-in. Then only their warnings
and errors are kept, up to as much again, so nobody can push out the records of others. Nothing runs on a timer.

## Consequences

- **Good:** one command shows what happened to a request in every program. One place limits, masks and deletes.
- **Bad:** what a sandboxed program logs besides its events has to be looked up in the code, by module and line.
- **Bad:** an error's own message is missing from the logs, so a new kind of error may need a code of its own before it can
  be understood. If the Python process dies, what its programs say afterwards is lost. Once no
  Python process starts them, a Rust program must write the files.

## Amendment (2026-12-23): a Rust program can write the files

A program that no Python process started has nobody to read its standard error. `host-rs/logs` writes the files for it.

- It is a crate beside `cli-rs/log`. That one goes into the terminal client and the sandboxed engine, which write no
  files, and it has no dependencies.
- The files are Python's: the same folders, names, rights, limits and clean-up. A line gets the checks that Python makes of
  one from a program it started, and is the same bytes. The numbers and sentences of both are in
  `contracts/logs.json` and `contracts/texts.json`.
- **Each process keeps to files of its own**, made with `O_EXCL`. So no lock is needed between programs or
  languages. Only the clean-up touches the files of others, and never today's.
- **A line is written where it is logged**, as in Python. A queue with a thread of its own would lose what waits when the
  program is killed. The cost is that a disk which hangs holds up the thread that logs, as it does in Python.
- What the disk does not take is counted, and the next line says how many (`dropped`). When someone deletes the open
  file, the next line begins another.

`jarvis-web serve` was the first program to use it (ADR 0070). It also checks and writes the lines of the page reader, which it
starts.

## Related

- [ADR 0068](0068-one-contract-folder.md): where the format lives
- [ADR 0071](0071-the-engine-is-a-process.md): why a sandboxed program is not believed
- `jarvis/logline.py`, `jarvis/logfiles.py`, `jarvis/logread.py`, `jarvis_host/childlog.py`, `cli-rs/log/src/lib.rs`,
  `host-rs/logs/`

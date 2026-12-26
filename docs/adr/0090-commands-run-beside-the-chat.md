# ADR: Let commands run beside the chat, and let their end begin a turn

**Status:** accepted
**Date:** 2026-12-25

## Context and problem statement

A command of the terminal client held the whole request until it was over, or was stopped at 180 seconds. Long builds and
tests were lost that way. A server had to be started with `&`, and its output was gone. Only a Python unit test
could go on in the background, on Linux and in a sandbox of its own. Jarvis had no way to look at a command again
later, so it slept in further commands or ran the same one once more. On Windows, a command that failed was still waited
for until the limit whenever something it had started kept its output open.

## Considered options

1. Any command can go on in the background, its output goes into a file, and its end reaches Jarvis by itself.
2. Raise the time limit. The chat would stand still for longer.
3. Tell Jarvis to redirect output and to poll with commands of its own. That needs shell knowledge for each system, and
   nothing ends what is left behind.

## Decision outcome

Chosen option: 1, because it is the only one with which Jarvis can work while something runs, and end its answer when only
waiting is left.

- `run_command` has `background`, `timeout_s` (up to 600) and `watch`, a pattern whose lines are told while it runs.
  `command_output` shows what is new and can wait up to 60 seconds. `stop_command` ends a command with all that it started.
- A command past its limit moves to the background instead of being stopped. So does one the user sends there.
- A command is over when its own process is, whatever it left running.
- On Linux and macOS a command has a process group, on Windows a job object that also ends with Jarvis itself.
- The end of a command is data. The turn that it begins holds no words of the user and permits nothing new.
- Twenty commands at once, four hours and 256 MB of output each, 20 turns in a row without the user.
- They end with the chat, the sign-in and the trust in the folder. Nothing survives the client.
- Only the terminal chat begins turns by itself. One-shot requests, editors and calls are told to wait instead.

The sandboxed background run of unit tests and its setting `background_checks` are gone.

## Consequences

- **Good:** long work goes on without a limit in the way, and a failed command returns at once.
- **Bad:** a unit test no longer runs in a sandbox in any mode. It needs the same approval as every other command.
- **Bad:** a program that leaves its process group on Linux or macOS on purpose is not ended with the chat.

## Related

- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md): the terminal client and its approvals
- `cli-rs/local/src/tasks.rs`, `cli-rs/local/src/process.rs`, `cli-rs/src/interactive.rs`

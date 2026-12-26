# ADR: Keep the engine of a Web chat while its commands run

**Status:** accepted
**Date:** 2026-12-25
**Amends:** [ADR 0090](0090-commands-run-beside-the-chat.md), which left Jarvis Web out

## Context and problem statement

In the terminal client a command may run beside the chat, and its end begins a turn (ADR 0090). Jarvis Web stopped every
command that was not over in time, because the sandbox, the way out to the web and the engine all ended with the request.
The owner wants both to work alike. On Web other people's commands run on the owner's computer, so what goes on
without a request needs the limits that a request has.

## Considered options

1. Keep the engine with its sandbox after the request, and hand it the chat's next one.
2. Start such commands in a scope of their own beside the engine, with files between them.
3. Keep refusing them, and only raise the time that one command may take.

## Decision outcome

Chosen option: 1. The engine already serves one request after another, so the commands stay where they began: under the same
limits of memory and processors, with the same folders shut and through the same network process, whose traffic is counted for the
account. Option 2 needs a second way to limit, count and stop a command. Option 3 does not give what was asked for.

- `engine/rooms.rs` holds the engine of each chat with commands. The next request of the chat takes it over, unless a file
  or a name was shut since: then the commands end and the chat is told.
- A command may go on for 4 hours, or 1 hour for a tester, in at most 3 chats of an account at a time.
- What a command has to tell becomes an entry of the chat's queue. It stands behind what the user sent, and a message of
  the user takes it along. The turn it begins counts for the account's usage and waits in line like any other, with the
  rules of whoever asked last. No words in it are the user's: it is told as data of the shell, to the engine, to the tools and to
  every check of what the user asked for. What the turn may do follows from the last request that the user sent, unless
  they stopped it since.
- After 20 such turns in a row the queue is held until the user sends something.
- Deleting the chat, revoking the account, a restart and, for a tester, maintenance end the commands. Signing out ends only the
  reply. A file in the profile's folder names what runs and holds the news that wait, so that after a restart the page and
  the next request say what was cut and what ended.
- While no request runs, a command reaches only the hosts that were already allowed when it did. A host that was not judged by then is refused.

## Consequences

- **Good:** long builds and jobs work with the page closed, and no request waits for them.
- **Bad:** an engine with a command holds its memory for as long as it runs. Each command keeps a network of its own, so a server that
  one command started cannot be reached by the next one. Sharing it would share the way out as well, which is judged command by command.

## Related

- [ADR 0090](0090-commands-run-beside-the-chat.md): the same in the terminal client
- [ADR 0067](0067-the-workspace-is-the-limit.md)
- `host-rs/web/src/engine/rooms.rs`, `host-rs/web/src/runs/life.rs`, `host-rs/web/src/runs/queue.rs`, `cli-rs/local/src/tasks.rs`

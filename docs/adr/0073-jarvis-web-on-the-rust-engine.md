# ADR: Answer Jarvis Web with the Rust engine

**Status:** accepted
**Date:** 2026-12-22
**Amends:** [ADR 0048](0048-webchat-transport-and-egress.md)

## Context and problem statement

A request in Jarvis Web is answered by a Python worker, started for each request in a sandbox with the
profile's files and the network. The terminal client's agent is the engine in Rust, which also runs as a process for
other programs ([ADR 0071](0071-the-engine-is-a-process.md)). One agent is easier to keep right than two. The server must
then speak the engine's protocol and check every line of it, because the engine works beside the user's own commands.

## Considered options

1. The engine in a sandbox without network. The server makes its model calls and gives each command its own way to
  the network.
2. The engine in the worker's sandbox, with the model server's key and the network, as the worker has them.
3. The engine outside any sandbox, with only its commands confined.

## Decision outcome

Chosen option: 1. The engine can then reach only the workspace and a private folder of its own. Option 2 gives a
process that reads hostile text the key and the network. Option 3 gives it the server's files.

- The engine answers every account since 2026-12-23. Until then a setting chose between it and the Python worker, for
  everyone or for single accounts, and the engine became the default once it had done the same tasks as well on the
  served model (2026-12-22).
- Without a usable program the server starts all the same and tells people that it is under maintenance. It looks
  again when the program's file changes.
- A request cut by a restart continues only from a checkpoint of the engine, which has its own version and is saved
  before the engine starts. Any other is reported as interrupted: nobody can say what it had done, and nothing is to be
  done twice.
- The server takes only the messages, tools and limits of a model call. The server alone sets the model,
  the key, the sampling and the request's place in the queue. Before each model call, tool and action it checks the sign-in and the stop again.
- For each command the server opens a proxy and closes it when the command is over. It keeps the record of
  outside text, also through a restart, that decides which hosts stay shut ([ADR 0067](0067-the-workspace-is-the-limit.md)).
- Tools that need the network or the profile run in a second sandbox, the worker's own (`toolhost.py`), started when
  a request first needs one. They are the Python operations with their guards. The server passes on the engine's
  calls and starts nothing the request was not offered. The engine never sees the profile. Neighbouring look-ups run
  side by side, at most four, as in the Python worker.
- What the user rules out in a request ("only answer", "run no commands", "only this folder") is asked of the model once,
  by the server (`turn/allowed.rs`), with the worker's own question. The engine asks the server before each edit and
  command, and the tools' sandbox gets the same answer.
- A finished site is compared and handed over as before (`SiteTools.deliver`), and only if the engine saw nothing
  fail or stay open.
- The engine's reminder to run a linter is for a computer with the user's own tools (`lints` in `abilities.rs`), so Jarvis
  Web does not switch it on. In the empty sandbox the model spent up to two minutes looking for one to download.
- The server caches the profile's instructions and tools until the date, a setting or a profile file changes,
  so most requests start without Python.
- The line above a reply that says what was saved, failed or not checked is written by the server, in the worker's own sentences
  (`told.rs`). It counts the engine's files and commands, and the tools' sandbox adds its own.
- Everything the page and the chat receive from a request passes the same checks as a worker's lines
  (`WorkerEvents`). The arguments of a call,
  the thinking and the token counts come from the model's answers, which pass through the server.
- A turn is kept in the same fields by both, so either can go on with a chat the other answered.

## Consequences

- **Good:** the key and the network are out of the sandbox, and going back is one setting.
- **Bad:** without a usable engine nobody is answered. An update that cannot get one refuses itself.
- **Bad:** a request that uses a tool the engine cannot run still starts Python, once.
- **Bad:** the engine changes a file that only a page or another file named. The worker's file tool refuses that for the
  rest of a request, but its commands never did: the workspace is the limit
  ([ADR 0067](0067-the-workspace-is-the-limit.md)). What the user rules out holds for both.
- The engine's file tools have other names and texts than the Python worker's. On 13 tasks with the served model
  (2026-12-22) that did no harm: all were solved, in 167 seconds against 234 with the worker and 203 in the terminal
  client. In one of four runs of one task the reply was wrong about a file that had never been there.

### The Python worker is gone (2026-12-23)

With it went the way back to Python: the settings `engine` and `engine_accounts`, which now give a warning in an old
configuration, and the worker's own file tools and commands. Undoing what a command did to a file went too. The engine
undoes only its own edits, and tells the model so. `Proof` stays for what the user ruled out and for the tools beside the engine.

### The tools beside the engine moved (2026-12-24)

`jarvis-web tools` runs them, with the same checks
([ADR 0072](0072-the-web-tools-move-to-rust.md), last amendment). `toolhost.py`, `Proof` and `SiteTools` above are now
`host.rs`, `record.rs` and `sites.rs` under `host-rs/web/src/toolhost/`.

## Related

- [ADR 0071](0071-the-engine-is-a-process.md): the protocol and what the other side must check
- `host-rs/web/src/engine/`, where the files named above are, and `webchat/engine.py`, `turn_front.py`
- `host-rs/web/src/toolhost/`: the tools beside the engine
- [Web chat](../web-chat.md) and the [configuration](../configuration.md#webchat-the-programs-behind-jarvis-web)

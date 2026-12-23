# ADR: Answer Jarvis Web with the Rust engine, one account at a time

**Status:** proposed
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

- `[webchat] engine` is `rust` or `python`. The default was `python` until the engine had done the same tasks as well
  on the served model (2026-12-22). `engine_accounts` lists the accounts
  answered by the one `engine` does not name. The server reads both when it starts, and without a usable program the Python worker answers.
- `webchat/engine.py` decides for each request. A request cut by a restart continues with the program
  that began it: the engine's checkpoint has its own version, and one is saved before the engine starts. This also
  holds after switching back to `python`, if the engine's program is still there and matches the checkout.
  Otherwise the request is reported as interrupted.
- The server takes only the messages, tools and limits of a model call. The server alone sets the model,
  the key, the sampling and the request's place in the queue. Before each model call, tool and action it checks the sign-in and the stop again.
- For each command the server opens a proxy and closes it when the command is over. It keeps the record of
  outside text, also through a restart, that decides which hosts stay shut ([ADR 0067](0067-the-workspace-is-the-limit.md)).
- Tools that need the network or the profile run in a second sandbox, the worker's own (`toolhost.py`), started when
  a request first needs one. They are the Python operations with their guards. The server passes on the engine's
  calls and starts nothing the request was not offered. The engine never sees the profile. Neighbouring look-ups run
  side by side, at most four, as in the Python worker.
- What the user rules out in a request ("only answer", "run no commands", "only this folder") is asked of the model once,
  by the server (`engine_scope.py`), with the worker's own question. The engine asks the server before each edit and
  command, and the tools' sandbox gets the same answer.
- A finished site is compared and handed over as before (`SiteTools.deliver`), and only if the engine saw nothing
  fail or stay open.
- The engine's reminder to run a linter is for a computer with the user's own tools (`lints` in `abilities.rs`), so Jarvis
  Web does not switch it on. In the empty sandbox the model spent up to two minutes looking for one to download.
- The server caches the profile's instructions and tools until the date, a setting or a profile file changes,
  so most requests start without Python.
- The line above a reply that says what was saved, failed or not checked is written by the server, in the worker's own sentences
  (`engine_receipts.py`). It counts the engine's files and commands, and the tools' sandbox adds its own.
- Everything the page and the chat receive from a request passes the same checks as a worker's lines
  (`WorkerEvents`). The arguments of a call,
  the thinking and the token counts come from the model's answers, which pass through the server.
- A turn is kept in the same fields by both, so either can go on with a chat the other answered.

## Consequences

- **Good:** the key and the network are out of the sandbox, and going back is one setting.
- **Bad:** while both exist, a change to how requests run has to be made twice or wait for the switch.
- **Bad:** a request that uses a tool the engine cannot run still starts Python, once.
- **Bad:** the engine changes a file that only a page or another file named. The worker's file tool refuses that for the
  rest of a request, but its commands never did: the workspace is the limit
  ([ADR 0067](0067-the-workspace-is-the-limit.md)). What the user rules out holds for both.
- The engine's file tools have other names and texts than the Python worker's. On 13 tasks with the served model
  (2026-12-22) that did no harm: all were solved, in 167 seconds against 234 with the worker and 203 in the terminal
  client. In one of four runs of one task the reply was wrong about a file that had never been there.

### What goes with the Python worker

It stays until the engine has run for a while without trouble. Then these go: `answer` and what only it uses in
`worker.py`, `Sandbox.reply`, the worker's file and command checks in `proof.py`, `edits.py` and `shell.py`, and the
settings `engine` and `engine_accounts`. The engine's side still needs from `worker.py` the settings and limits of a request
(`web_config`), the question about what the user ruled out (`task_check`), `site_complete` and the log and heartbeat of
`toolhost.py`. It also needs the documents, instructions and sites of `proof.py`.

## Related

- [ADR 0071](0071-the-engine-is-a-process.md): the protocol and what the other side must check
- `webchat/engine.py`, `engine_sandbox.py`, `engine_network.py`, `engine_model.py`, `engine_turn.py`, `engine_chat.py`,
  `engine_scope.py`, `engine_tools.py`, `engine_receipts.py`, `toolhost.py`
- [Web chat](../web-chat.md) and the [configuration](../configuration.md#webchat-the-programs-behind-jarvis-web)

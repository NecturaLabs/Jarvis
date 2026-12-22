# ADR: The engine runs as a process that asks for everything it cannot do itself

**Status:** proposed
**Date:** 2026-12-22

## Context and problem statement

Jarvis carries out requests with two agents: the Rust engine (`cli-rs/engine/`) in the terminal client, and a
Python agent for the voice, `jarvisctl` and Jarvis Web. A rule fixed in one can stay broken in the other. The
plan is one agent, the Rust engine, for all of them.

The voice and the web server stay in Python for now, so they need a way to use it. They also hold what the
engine must not: the model's key, Spotify and other accounts, the PC tools, the chats and the audit log. In
Jarvis Web the file and shell tools run in each user's sandbox (ADR 0067), where any command could
tamper with a program of the same user.

## Considered options

1. A separate process, `jarvis-engine`, that another program drives over its standard input and output.
2. A Python extension module that runs the engine inside the voice agent and the web server.
3. A service on a local port, shared by all users.

## Decision outcome

Chosen option: 1. A process can run inside a user's sandbox and cannot take the voice or the web server
down with it. An extension module would run the web's file tools outside the
sandbox. A shared service would hold several users' requests in one memory and need its own sign-in.

**What runs where.** The engine decides: the prompt, the steps, whether a call is allowed, what an answer
claims, and when to summarize. For everything else it asks the other side: a reply from the model, an approval,
and each tool that needs a key, an account, the PC or another user's data. `start` lists the tools of the
request and says for each whether it runs `here`, in this process, or `there`. Only the file, search, shell,
calculation and guide tools can run here, and only in a process started with a folder. For the web that is
inside the user's sandbox. For the voice and `jarvisctl` every tool runs there. A tool that is not
listed does not exist.

**The protocol.** One JSON message per line, with a version agreed first. One request at a time. Every question
has its own ID, and every line has a size limit. An unknown message, field, request or question ends the
process, because the two sides no longer agree on what is going on. The messages are in
[the process's README](../../cli-rs/process/README.md).

**One process per request or user.** A process serves one user and never two. It may stay for that user's next
request, which starts from nothing but its own `start`. Another user gets another process, so a mistake in the
engine cannot show one user's words to another.

**What the other side checks for itself.** In the web, a command in the sandbox runs as the same user as the
engine. On Linux a command, or a program that an earlier command left behind, could open the engine's
input and output through `/proc`. The process therefore works in a folder only when its user cannot read the program
file, which makes Linux close it from its first moment. The web server still treats every message as if
the sandbox's user had written it. The other side:

1. runs a tool only if it offered it as `there` in this request, and checks the arguments again
2. applies its own limits on paths, accounts, addresses and targets. `tool_call` grants no permission, and its `outside`,
   `reviewed` and `automatic` are hints: the web server keeps its own record of the text it brought in
3. shows the action it was sent, answers with that action's hash, accepts one answer, checks the sign-in and
   the target again after it, and runs an action that needs a yes only if `approved` names one for this tool and these
   arguments
4. builds the request to the model itself, from the fields it allows, as the sandbox controls the whole `body`
5. keeps its own limits on time, steps, sizes and usage
6. names the origin of every text in a request that the user did not write, and sends only the user's own words as `steer`
7. treats `event`, `finish` and the turn in it as text from the sandbox when it shows or saves them
8. writes its own audit event for each tool it runs, and does not take the engine's events as proof
9. keeps checkpoints and chats with the account they belong to, limits their size, and never lets a message name
   another account
10. starts no request when it cannot read the user's settings, instead of using defaults that allow more
11. ends everything in the sandbox after a stop, a sign-out or the end of the process, since a killed process cannot
    stop its commands and a command can detach itself

The engine checks what it receives as well. For example, it drops `tool_outcome`, `model_text` and `own_words`
from results, as only its own tools may set them.

**Restarts.** With `checkpoints` on, the engine sends its state at each step and around each action, and an action
waits until the other side has stored it. After a restart another process goes on from there, in the same mode and
with everything that was refused. An action that was running is reported to the model as unknown and is not
repeated. One that still waited for its approval is asked about again.

The released `jarvis` client links the engine directly and does not contain this program.

## Consequences

- **Good:** one set of rules for the terminal, the voice and the web. A crash ends one request. Measured on
  2026-12-22 on the maintainer's PC over 60 starts: ready in 0.5 ms (median, 14 ms at most), first call to the
  model after 15 ms (36 ms at most), 10 MiB while idle.
- **Bad:** one more program to build and ship with the host, and a protocol to keep compatible while the server
  and the process are updated at different moments. The engine repeats the whole conversation in each
  `model_call`, so long requests write megabytes to the pipe. Nothing uses the process yet: its speed and
  behaviour behind the voice and the web are unmeasured.

## Related

- [ADR 0002](0002-typed-operation-policy.md): the checks that stay on the other side for the voice
- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) and [ADR 0065](0065-native-client.md): the client that links the engine
- [ADR 0067](0067-the-workspace-is-the-limit.md): the sandbox in which the web's process runs
- `cli-rs/process/`, `cli-rs/engine/src/agent/checkpoint.rs`, `cli-rs/local/`

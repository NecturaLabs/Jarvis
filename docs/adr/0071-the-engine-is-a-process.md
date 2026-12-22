# ADR: The engine runs as a process that asks for everything it cannot do itself

**Status:** proposed; amended 2026-12-22 (below): outside text alone does not stop a site in Jarvis Web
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
listed does not exist. The other side can define a tool of its own in `start`, with its text for the model, its targets and
where its results come from. The engine then holds it to the same rules, so no list of the web's tools is copied.

**The protocol.** One JSON message per line, with a version agreed first. One request at a time. Every question
has its own ID, and every line has a size limit in both directions. An unknown message, field, request or question ends the
process, because the two sides no longer agree on what is going on. The messages are in
[the process's README](../../cli-rs/process/README.md).

**One process per request or user.** A process serves one user and never two. It may stay for that user's next
request, which starts from nothing but its own `start`. Another user gets another process, so a mistake in the
engine cannot show one user's words to another.

**What the other side checks for itself.** In the web, a command in the sandbox runs as the same user as the
engine. On Linux a command, or a program that an earlier command left behind, could open the engine's
input and output through `/proc`. Two things can prevent that:

- The user who runs the process cannot read the program file. Linux then closes the process to that user's other
  programs from its first moment. The process checks this and works in a folder only if it holds.
- Every command gets a process list of its own, in which the engine does not exist and which ends with the command, so
  nothing is left behind. The process builds that sandbox itself, with `bwrap` and a seccomp filter, and tries it
  once before it says it is ready. The file named with `--commands` only says what a command may see. The process
  refuses one that shows its private folder, this file, `/proc` or the network's socket, or lets a command change the
  program. This suits a PC where one user installs and runs everything.

The web server still treats every message as if the sandbox's user had written it. The other side:

1. runs a tool only if it offered it as `there` in this request, and checks the arguments again
2. applies its own limits on paths, accounts, addresses and targets. `tool_call` grants no permission, and its `outside`,
   `reviewed` and `automatic` are hints: the web server keeps its own record of the text it brought in
3. decides on its own whether a tool there may act. A yes counts if the other side recorded it itself, in this request, for
   exactly this tool and these arguments, and has not used it yet. `approved` in a `tool_call` is a hint: anyone can compute
   a hash. The user sees the `op` and `args` that the yes is bound to, not the free `text`. The other side checks the
   sign-in and the target again after the answer
4. builds the request to the model itself, from the fields it allows, as the sandbox controls the whole `body`
5. keeps its own limits on time, steps, sizes and usage
6. names the origin of every text in a request or a `steer` that the user did not write. Only it can say that words heard in PC
   audio may name a target, and it checks that again before each action.
   It repeats two refusals of the engine: no note (`remember`) in words the user did not write, and no site published
   once a request has read text from outside (Jarvis Web does not have the second one, see the amendment)
7. treats `event`, `finish` and the turn in it as text from the sandbox when it shows or saves them. The turn's marks
   `outside`, `private` and `pictures` can only add to what the other side knows itself of the tools it ran, the parts it
   sent and the earlier turns, and never take from it
8. writes its own audit event for each tool it runs, and does not take the engine's events as proof
9. keeps checkpoints and chats with the account they belong to, limits their size, and never lets a message name
   another account
10. starts no request when it cannot read the user's settings, instead of using defaults that allow more
11. ends everything in the sandbox after a stop, a sign-out or the end of the process, since a killed process cannot
    stop its commands and a command can detach itself

**Who asks before a change there.** The engine asks before a remote change, such as music, remote files or sites: its arguments
say all there is to show. It does not ask for `write_file`, `run_command`, documents, previews and `serve_site` that run
there. The other side applies the mode to these and asks for itself. Only it knows the real path, what the file
holds now and whether a command just reads, and it may not rely on a yes from the engine's line anyway. With two
askers the user would answer twice. The voice has its own policy for the PC tools (ADR 0002), and in the web these
tools run here, where the local tools ask. A no to a command there ends commands for the request, as it does here.

The engine checks what it receives as well. For example, it drops `tool_outcome`, `model_text` and `own_words`
from results, as only its own tools may set them.

**Speech.** With `speaks` on, the engine decides which words of an answer are said and when, since it checks their
claims. The other side has the speakers. It only plays the sentences in order and drops what waits on a `hush`. The voice's own
lines, such as those while the model loads, stay there. Words the user says over an answer cut it, and the request ends only once the
other side says that the answer was heard, as only it knows. The model is told what was heard, so it neither repeats that nor relies on the rest.

**Time.** The engine does nothing between requests, so it keeps no clock of a silence. The other side says how long a chat was idle and after
how long to forget it, and the engine decides what goes, as it knows what text from outside marks. It also only reads ahead when it is asked to, since
the other side knows whether the model is loaded and what it read last.

**Restarts.** With `checkpoints` on, the engine sends its state at each step and around each action, and an action
waits until the other side has stored it. After a restart another process goes on from there, in the same mode and
with everything that was refused. An action that was running is reported to the model as unknown and is not
repeated. One that still waited for its approval is asked about again. A restart does not count as a cancel by the user.

A process that is told to end, or loses its input, sends no more checkpoints, results or events: an action cut off with it has
no result. It still sends the audit event of a command or edit that had begun in it. A stop or sign-out that came before it still counts, and the request does not go on. A checkpoint stays
under 32 MiB. Old work in it is shortened. If it had to leave out text from outside, the request acts only on what the
user named afterwards, commands included. A change without a name or text, such as pausing music, is still asked about
as always. If it had to leave out other results, it saves no notes.

A checkpoint passes through the sandbox, so it can be changed there. The user's words, their origin, the mode and the
effort come from `start`, and the words added later from the other side. A checkpoint with other words is refused, also
where they stand in the user's place among the work. Words the user added late count only for calls the model makes after
it read them. The marks that a summary holds outside or private text only ever get stricter. The rest of the work in a
checkpoint, such as answers, results and the engine's own notes, is text from the sandbox like the `body` of a model call. What the
checkpoint alone holds could be lowered, so the other side keeps its own record of these and enforces them:

- that the request read text from outside, and which
- what the user refused
- in the mode `auto_edit`, whether the user asked for a change to files. A changed answer lets an edit run without a question
- how many steps, calls and how much time the request has used
- the effort, where a tool raised it. A higher one costs at most the `thinking_raised_tokens` of `limits`

If a checkpoint cannot be read, the request fails and its words stay in the chat. The format has a number, a stored example
of each format is read in the tests, and a new field gets a default.

The released `jarvis` client links the engine directly and does not contain this program.

## Consequences

- **Good:** one set of rules for the terminal, the voice and the web. A crash ends one request. Measured on
  2026-12-22 on the maintainer's PC over 60 starts: ready in 0.5 ms (median, 14 ms at most), first call to the
  model after 15 ms (36 ms at most), 10 MiB while idle.
- **Bad:** one more program to build and ship with the host, and a protocol to keep compatible while the server
  and the process are updated at different moments. The engine repeats the whole conversation in each
  `model_call`, so long requests write megabytes to the pipe. Jarvis Web can use the
  process ([ADR 0073](0073-jarvis-web-on-the-rust-engine.md)), and so do your own requests,
  spoken and typed (`engine` under `[agent]`, `rust` by default).

## Amendment (2026-12-22): a site the user asks for goes out, whatever the request has read

Point 6 of "The other side" asked Jarvis Web to publish no site once a request has read text from outside. Jarvis Web never had
this rule, and it does not get it with the engine. Users build many sites from pages they asked Jarvis to read, and the
user's own words are acted on: only what outside text asked for is refused.

In Jarvis Web a site goes out only if the user's newest words ask for it, under the address they name, and only as
the exact build that was checked. The terminal client keeps its rule.

## Amendment (2026-12-23): nobody answers in the engine's place

Python's own agent answered your requests when the engine could not be used. That hid the fault, and it meant keeping
two programs that do the same. Now such a request does nothing and gets one sentence that says so, aloud and in the
text fronts. The log has the reason and `jarvisctl doctor` fails. The engine is looked for again with each request, so
no restart is needed once it is there. After three crashes in a minute it is left alone for the rest of that minute,
unless its file changed.

An update gets the programs before it changes anything ([ADR 0077](0077-builds-of-the-rust-programs.md)). Its check of
the new version now also asks the engine that `engine_program` names for its protocol, and goes back when that is
another one. Requests heard in PC audio, `engine = "python"` and Jarvis Web's worker are as before.

## Amendment (2026-12-23): the engine answers what PC audio asks, too

Python answered these requests, as the engine knew no words but the owner's. It has since learned them for the terminal
client ([ADR 0078](0078-callers-talk-to-the-terminal-client.md)). So the voice service and a job that a caller had set
now give it their words as heard, with a note of whose they are. They still get only the caller's own conversation, and
`CallGate` still refuses every action without the owner's grant. A job that is due has none, whoever is granted at that
time. When a long request of this kind is summarized, its words are data, not the user's request, and the summary lasts
for that request: it never enters the owner's conversation. A request that the owner took over stays theirs when it
changes to another mode.

## Related

- [ADR 0002](0002-typed-operation-policy.md): the checks that stay on the other side for the voice
- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) and [ADR 0065](0065-native-client.md): the client that links the engine
- [ADR 0067](0067-the-workspace-is-the-limit.md): the sandbox in which the web's process runs
- `cli-rs/process/`, `cli-rs/engine/src/agent/checkpoint.rs`, `cli-rs/local/`

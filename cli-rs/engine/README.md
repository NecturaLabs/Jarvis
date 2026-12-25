# jarvis-engine

How Jarvis carries out one request: the prompt, the calls to the model, the checks before a tool
runs, the checks on what an answer claims, and the summaries that keep a long request in the window.

The engine draws nothing, signs in nowhere and opens no connection. The program around it passes
a `Host` to `agent::Runtime::new` and an `Interaction` to each `turn`. The traits are in
`cli-rs/engine/src/host.rs`:

| Trait | What the program supplies |
|---|---|
| `Model` | One reply from the model, with drafts as they arrive |
| `Tools` | Runs a tool call the engine has passed, and reads web pages |
| `Workspace` | The project folder: access, mode, instruction files, notes and private temporary files |
| `Store` | The saved chat and the audit log |
| `Clock` | The time, the date and the pause before a retry |
| `Interaction` | Shows events, asks for approval and brings words added while a request runs |

`Settings` holds the limits for a request. `Host::active` says whether the sign-in, the folder's
trust and the saved chat still hold. The engine asks before each step and every tool.

`Runtime::new` also takes `Abilities`: what a request may do besides its tools, such as save notes,
ask a question or go past the limits, and what the program can show. All are off by default. No rule
depends on the name of a channel.

With the ability `drafts` an answer is shown while it is written, as far as the checks on its claims
let it through. With `speaks` it is said sentence by sentence instead, each past the same checks and none
twice. With `shown` the reader sees what ran before an answer. Then its claims are checked only when
nothing ran at all, or when nobody knows how an action ended. With `checkpoints` the engine hands `Store::checkpoint` its state at each step and
around each action, and `Runtime::resume` goes on from it in another process. An action that was
running is reported to the model as unknown, never repeated.

## Checks on both sides

The engine refuses a call when the tool is not offered in this chat, its arguments do not fit
the schema, or a remote change has a target, listed under `targets` in the catalog, that appears in
text the user did not write. The program's `Workspace::named_outside` does that comparison. The
engine also asks the user before every remote change. `Call::outside` carries the text, so the
program can refuse a local action whose target comes from it.

The program's `Tools` must check its own boundaries before it acts, because a passed `Call` grants
no permission. An answer to `approve` can take minutes, so the program must check `Host::active`,
the cancel flag and the target again after it. The engine also believes some fields of a result:
`tool_outcome` says the program wrote its own audit event, `model_text` replaces what the model
reads, and `own_words` says a preview brought no text from outside. Remove them from anything a less
trusted process returns.

## Where to find things

- `agent.rs` starts a request, `agent/steps.rs` runs its steps and `agent/record.rs` saves what it
  leaves.
- `agent/arguments.rs` compares a call with its schema. `agent/dispatch.rs` checks its target and
  makes it.
- `given.rs` holds the tools that the program defines itself (`Runtime::given`), beside or in place of those of the
  catalog. They follow the same rules.
- `agent/prompt.rs` builds the instructions from its own rules and the opening text in
  `contracts/guides/system.md` at the top of the repository. The tool descriptions are in
  `contracts/catalog.json` there.
- `agent/begin.rs` prepares a new or resumed request. `agent/checkpoint.rs` saves and reads its state.
- `agent/window.rs` fits a request in the window. `agent/summary.rs` replaces older work with notes.
- `agent/speech.rs` says an answer while it is written. `sentences.rs` finds where a sentence ends and `openers.rs` drops
  stock words at an answer's edges.
- `claims.rs` cleans an answer, and compares what it says was done with what the tools reported.
- `../secrets` recognizes a command that carries a password. The engine masks it and the local tools refuse it.

`cli-rs/src/host.rs` implements `Host` for the client. `interactive.rs`, `acp.rs` and `main.rs`
beside it each implement `Interaction`. The program [`jarvis-engine`](../process/README.md) offers
the engine to programs not written in Rust. The client's tests run it against a scripted gateway. The
engine's own tests need no client: run `cargo test --locked -p jarvis-engine` in `cli-rs/`.

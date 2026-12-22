# jarvis-engine

How Jarvis carries out one request: the prompt, the calls to the model, the checks before a tool
runs, the checks on what an answer claims, and the summaries that keep a long request in the window.

The engine draws nothing, signs in nowhere and opens no connection. The program around it passes
a `Host` (`cli-rs/engine/src/host.rs`) and the engine asks through these traits:

| Trait | What the program supplies |
|---|---|
| `Model` | One reply from the model, with drafts as they arrive |
| `Tools` | Runs a tool call the engine has passed, and reads web pages |
| `Workspace` | The project folder: access, mode, instruction files, notes and private temporary files |
| `Store` | The saved chat and the audit log |
| `Clock` | The time, the date and the pause before a retry |
| `Interaction` | Shows events, asks for approval and brings words added while a request runs |

`Settings` holds the limits for a request. `Host::active` says whether the sign-in, the folder's
trust and the saved chat still hold. The engine asks before every model call and every tool.

## Checks on both sides

The engine refuses a call when the tool is not offered in this chat, its arguments do not fit
the schema, or a remote action takes its target from text the user did not write. `Call::outside`
carries that text, so the program can check a local action's target too. The program's `Tools`
must check its own boundaries before it acts, because a passed `Call` grants no permission.

## Where to find things

- `agent.rs` starts and finishes a request. `agent/steps.rs` runs its steps, and
  `agent/dispatch.rs` checks and makes one tool call.
- `agent/prompt.rs` builds the instructions. Their text and the tool descriptions are in
  `../contracts/catalog.json`.
- `agent/window.rs` fits a request in the window. `agent/summary.rs` replaces older work with notes.
- `claims.rs` compares what an answer says was done with what the tools reported.

`cli-rs/src/host.rs` implements the traits for the terminal and editors.
The tests run a real client against a scripted gateway. Tests that need no client are here:
`cargo test --locked -p jarvis-engine`.

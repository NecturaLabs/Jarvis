# jarvis-engine-process

The program `jarvis-engine` carries out requests with the [engine](../engine/README.md) for a program that is
not written in Rust, such as the voice agent or the web server. Why it is a process and what the other
side must check for itself is in [ADR 0068](../../docs/adr/0068-the-engine-is-a-process.md).

```text
jarvis-engine [--folder PATH --state PATH]
```

`--folder` is the project the file and shell tools work in, and `--state` a private folder outside it.
Starting the process with a folder grants access to it. Commands inherit the process's environment, so start
it without secrets there. Put temporary files in a folder of the user's own with `TMPDIR`.

## The line

Both sides write one JSON object per line. Every message has a `type`, and all but `hello` and `error` carry
the `request` they belong to. An answer repeats the `id` of its question.

To the engine:

| Type | Fields | Meaning |
|---|---|---|
| `hello` | `versions` | First message, with the versions the other side speaks |
| `start` | see below | Begin a request. One at a time |
| `model_delta` | `id`, `delta` | A part of the reply, as the model sends it |
| `model_result` | `id`, `response` | The whole reply, in the format of a chat completion |
| `model_error` | `id`, `text`, `code`, `passing`, `busy` | No reply. `passing` allows another try. `code` returns in `finish` |
| `tool_result` | `id`, `result` | `result` has at least `ok` and `text` |
| `pages` | `id`, `pages` | Answers `read_results` with a list of `url` and `text` |
| `approval` | `id`, `hash`, `answer` | One of the action's `choices`. Anything else is a no |
| `steer` | `id`, `text` | Words the user adds while it works |
| `stop` | | Stop now |
| `revoked` | | The sign-in or the access ended. Nothing more runs |

From the engine:

| Type | Fields | Meaning |
|---|---|---|
| `hello` | `version`, `engine` | The version in use |
| `model_call` | `id`, `body`, `timeout_ms` | Get a reply from the model |
| `tool_call` | `id`, `name`, `args`, `outside`, `reviewed`, `automatic`, `action` | Run a tool. `outside` holds text the user did not write that was read since the last call |
| `read_results` | `id`, `found`, `query`, `count` | Open the first pages of a search |
| `approve` | `id`, `hash`, `action` | Ask the user about exactly this action. `hash` is the SHA-256 of its JSON with sorted keys and no spaces |
| `cancel` | `id` | The answer is no longer needed. Stop the work. A tool has two seconds to say how it ended |
| `steered` | `ids` | These words reached the model. What is not confirmed before `finish` was not read |
| `event` | `event` | What to show: progress, calls, and `draft`, whose `text` replaces the answer from character `from` |
| `audit` | `event` | A decision or result, for the log |
| `checkpoint` | `state` | Save this to go on after a restart |
| `alive` | | Every ten seconds during a request |
| `finish` | see below | The request ended |
| `error` | `text` | The line cannot be trusted. The process ends with status 2 |

A late answer to a cancelled question, or anything late for the request that just ended, is ignored. A `start`
may be 64 MiB, a result 16 MiB and any other message 256 KiB.

At the end of its input the process stops its commands and exits. Close the input to end it.

## A request

`start` needs `request`, `session`, `parts`, `tools`, `mode`, `effort`, `window` (the model's context in tokens) and
`abilities.outside`, one word for what text from outside is called in the saved chat. The rest is in
[`messages.rs`](src/messages.rs): `pictures`, `model`, `vision`, `limits`, `chat`, `instructions`, `notes`, `timezone` and `resume`.

- **Parts.** Each has `text` and `origin`. Only `user` counts as the user's own words. Any other origin reaches the
  model as data, and the tools refuse a target that only such text names.
- **Tools.** Each has a `name` and `runs`, `here` or `there`. What is not listed is refused. That includes
  `use_tools`, without which the model cannot open the groups of optional tools, `todo_write` and `no_action`.
  The engine answers these three itself, so it does not matter where they run.
- **Abilities** are off unless named ([`abilities.rs`](../engine/src/abilities.rs)).
- **Modes** are `ask`, `auto_edit`, `plan`, `read_only` and `yolo`.
- **Instructions, notes and the chat** come from the other side only. The process reads none from the folder.

`finish` has an `outcome`: `completed` with `reply`, `stopped`, or `failed` with `code` and `error`. The code is
`invalid_start`, `revoked`, `no_answer`, `invalid_response`, one from `model_error`, or empty. It also has the `turn` to append to
the chat (null when there is none), the `chat` fields that may have changed, `receipts` and `checks`.

To go on after a restart, send the same `start` with `resume`: the last `checkpoint` and, in `finished`, each result that arrived
after it under the `action` of its `tool_call`.

## Tests

[`process.rs`](tests/process.rs) plays the other side. Run `cargo test --locked -p jarvis-engine-process` in `cli-rs/`.

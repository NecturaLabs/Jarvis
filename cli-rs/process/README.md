# jarvis-engine-process

The program `jarvis-engine` carries out requests with the [engine](../engine/README.md) for a program that is
not written in Rust, such as the voice agent or the web server. Why it is a process and what the other
side must check for itself is in [ADR 0069](../../docs/adr/0069-the-engine-is-a-process.md).

```text
jarvis-engine [--folder PATH --state PATH]
```

`--folder` is the project the file and shell tools work in, and `--state` a private folder outside it.
Starting the process with a folder grants it access to that folder. Whoever does so must also:

- on Linux, install the program so that the user who runs it cannot read or change its file: another owner and mode
  0711. The system then keeps that user's other programs, which commands may have left behind, from opening its
  input and output from the first moment. The process refuses a folder otherwise.
- start it directly, not through a shell, which would hold the same input and output in the open.
- start it without secrets in its environment, which commands inherit. Set `TMPDIR` to a folder of the user's own.
- after a stop, a sign-out or the end of the process, end what is left in the sandbox. A killed process cannot
  stop its commands, and a command can detach itself.

## The line

[`contracts/engine.json`](../../contracts/engine.json) holds the fields of every message with an example. Both
sides write one JSON object per line. Every message has a `type`, and all but `hello` and `error` carry
the `request` they belong to. An answer repeats the `id` of its question. `call` names the tool call that a
question is about. It is null unless `checkpoints` is on and the tool changes something.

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
| `saved` | `id` | The checkpoint is stored. Answers a `checkpoint` that has an `id` |
| `steer` | `id`, `text` | Words the user adds while it works. Never text of any other origin |
| `stop` | | Stop now |
| `revoked` | | The sign-in or the access ended. Nothing more runs |

From the engine:

| Type | Fields | Meaning |
|---|---|---|
| `hello` | `version`, `engine` | The version in use |
| `model_call` | `id`, `body`, `timeout_ms` | Get a reply from the model |
| `tool_call` | `id`, `call`, `name`, `args`, `approved`, `outside`, `reviewed`, `automatic` | Run a tool. `approved` lists the hashes of the approvals given for it. `outside` holds what was read since the last call from the web, Spotify, previews, remote files and parts that are not the user's, but no ordinary result of a file tool or command |
| `read_results` | `id`, `found`, `query`, `count` | Open the first pages of a search |
| `approve` | `id`, `call`, `hash`, `action` | Ask the user about exactly this action. `hash` is the SHA-256, in lowercase hex, of its JSON in UTF-8 with sorted keys, no spaces between tokens and no escapes for letters outside ASCII |
| `cancel` | `id` | The answer is no longer needed. Stop the work. A tool has two seconds to say how it ended |
| `steered` | `ids` | The engine took in these words. With `checkpoints` it says so once a checkpoint holds them. What is not confirmed before `finish` was not read |
| `event` | `event` | What to show: progress, calls, and `draft`, whose `text` replaces the answer from position `from`, counted in Unicode characters |
| `audit` | `event` | A decision or result, for the log |
| `checkpoint` | `state`, `id` | Store this to go on after a restart. With an `id` an action waits for `saved` |
| `alive` | | Every ten seconds during a request |
| `finish` | see below | The request ended |
| `error` | `text` | The line cannot be trusted. The process ends with status 2 |

A late answer to a cancelled question, or anything late for the request that just ended, is ignored. A `start`
may be 64 MiB, a `model_result`, `tool_result` or `pages` 16 MiB and any other message 256 KiB.

At the end of its input, or on SIGTERM, the process stops its commands and exits.

## A request

`start` needs `request`, `session`, `parts`, `tools`, `mode`, `effort`, `window` (the model's context in tokens) and
`abilities.outside`, one word for what text from outside is called in the saved chat. The rest is in
[`messages.rs`](src/messages.rs): `pictures`, `model`, `vision`, `limits`, `chat`, `instructions`, `notes`, `timezone` and `resume`.

- **Parts.** Each has `text` and `origin`. Only `user` counts as the user's own words. Any other origin reaches the
  model as data, and the tools refuse a target that only such text names.
- **Tools.** Each has a `name` and `runs`, `here` or `there`. What is not listed is refused. This
  also applies to `use_tools`, `todo_write` and `no_action`. The engine answers these three itself, so either side
  is fine. Without `use_tools` the model cannot open the groups of optional tools.
- **Abilities** are off unless named ([`abilities.rs`](../engine/src/abilities.rs)).
- **Modes** are `ask`, `auto_edit`, `plan`, `read_only` and `yolo`. **Efforts** are `none`, `low`, `medium` and `high`.
- **Instructions, notes and the chat** come from the other side only. The process reads none from the folder.

`finish` has an `outcome`: `completed` with `reply`, `stopped`, or `failed` with `code` and `error`. The code is
`invalid_start`, `revoked`, `ended` (the process was told to end, so another can go on), `no_answer`, `invalid_response`, one from `model_error`, or empty. Except after `invalid_start`, `finish` also has the `turn` to append to
the chat (null when there is none), the `chat` fields that may have changed, `receipts` and `checks`.

To go on after a restart, send the same `start` with `resume`. The mode and the effort must be those of the checkpoint.

- `checkpoint`: the last `state`
- `finished`: each result that arrived after it, under the `call` of its `tool_call`
- `waiting`: the `call` of an `approve` that is still unanswered. The user is asked again. For a no, put a result with
  `ok` false and the `reason` `denied` in `finished`

An action that was running, and of which neither says anything, is reported to the model as unknown and not repeated.

## Tests

[`process.rs`](tests/process.rs) plays the other side. Run `cargo test --locked -p jarvis-engine-process` in `cli-rs/`.

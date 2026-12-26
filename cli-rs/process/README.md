# jarvis-engine-process

The program `jarvis-engine` carries out requests with the [engine](../engine/README.md) for a program that is
not written in Rust, such as the voice agent or the web server. Why it is a process and what the other
side must check for itself is in [ADR 0071](../../docs/adr/0071-the-engine-is-a-process.md).

```text
jarvis-engine [--folder PATH --state PATH [--commands FILE]]
```

`--folder` is the project the file and shell tools work in, and `--state` a private folder outside it.
Starting the process with a folder grants it access to that folder. Whoever does so must also:

- on Linux, keep that user's other programs, which commands may have left behind, from opening its input and output,
  in one of two ways ([ADR 0071](../../docs/adr/0071-the-engine-is-a-process.md)). Either the program file is one its user
  cannot read or change: another owner and mode 0711. The process checks this and refuses a folder otherwise. Or
  `--commands` names a file, and every command runs in a sandbox of its own ([below](#a-sandbox-for-each-command)).
- start it directly, not through a shell, which would hold the same input and output in the open.
- start it without secrets in its environment, which commands inherit. Set `TMPDIR` to a folder of the user's own.
- after a stop, a sign-out or the end of the process, end what is left in the sandbox. A killed process cannot
  stop its commands, and a command can detach itself.

## A sandbox for each command

With `--commands` a command sees its own process list, no network and only what the file shows. It ends with all it
started. The process builds the sandbox with `/usr/bin/bwrap` ([`confined.rs`](../local/src/confined.rs)) and does not
start if that fails. Linux only.

| Field | Holds |
|---|---|
| `mounts` | A list of `from`, `to`, and optionally `write` and `optional` (left out where missing). The project is mounted anyway |
| `links` | Links by their place, such as `"/bin": "usr/bin"` |
| `unreadable` | Files under `/proc` that a command cannot read |
| `environment` | Its whole environment |
| `one_folder` | Variables that change where a command may write in one folder only |
| `filter` | The path of a compiled seccomp filter, as `bwrap --seccomp` reads it |
| `open_files` | How many files a program may have open |
| `network` | Optional: the path of a Unix socket where the other side opens a way out |
| `apps` | Optional, with `network`: an empty folder for the sockets of what commands serve |

The process connects to `network` once for each command. The other side answers with one line,
`{"socket": NAME, "key": NAME}`: two files beside that socket, a Unix socket that speaks HTTP proxy and its
`user:password`. In the sandbox the usual proxy variables lead there. When the command is over, the process ends its
side of the connection. The other side closes the way out and answers `{"note": TEXT}`. The model reads that text
beside the command's output, or nothing if it is empty. If the other side answers before the command is over, the
process ends the command.

With `apps` and the ability `live_apps`, `run_command` takes a `port` for a server in the background. The process puts a Unix socket named
`ID.PORT.sock` in that folder, such as `b1.5173.sock`, and leads whoever connects there to the port inside the command's
sandbox. It goes when the command ends. Two commands of a chat may have one at a time, and no command sees the folder
([ADR 0096](../../docs/adr/0096-an-app-is-looked-at-through-its-own-socket.md)).

## The line

[`contracts/engine.json`](../../contracts/engine.json) holds the fields of every message with an example. Both
sides write one JSON object per line. Every message has a `type`, and all but `hello` and `error` carry
the `request` they belong to. An answer repeats the `id` of its question. `call` names the tool call that a
question is about, by the model's name of it. It is null for work that the engine does by itself.

To the engine:

| Type | Fields | Meaning |
|---|---|---|
| `hello` | `versions`, `log_level` | First message, with the versions the other side speaks and the least severe lines to log |
| `start` | see below | Begin a request. One at a time |
| `model_delta` | `id`, `delta` | A part of the reply, as the model sends it |
| `model_result` | `id`, `response` | The whole reply, in the format of a chat completion |
| `model_error` | `id`, `text`, `code`, `passing`, `busy` | No reply. `passing` allows another try. `code` returns in `finish` |
| `model_waits` | `id` | The call has not begun: the model loads, or answers others first. Send it again before `timeout_ms` is over, and once as the call begins. The time up to the last one does not count for the call or the request |
| `tool_result` | `id`, `result` | `result` has at least `ok` and `text` |
| `pages` | `id`, `pages` | Answers `read_results` with a list of `url` and `text` |
| `approval` | `id`, `hash`, `answer` | One of the action's `choices`. Anything else is a no |
| `heard` | `id`, `stopped_at` | Answers `heard_out`: the answer was heard to its end, or the user spoke over it. In that case their `steer` comes before this. `stopped_at` holds what was heard if the user stopped it before its end. The chat keeps that and no more |
| `checked` | `id`, `ok`, `text`, `reason`, `read_only`, `folder` | Answers `check`. Without `ok` nothing runs and the model reads `text`. `read_only` lets a command change nothing, `folder` only that one, by its path from the project. `text` then follows the command's output |
| `cut_args` | `id`, `args` | Answers `cut_call` with the arguments of the start that can stand alone. Without `args` there is none |
| `saved` | `id` | The checkpoint is stored. Answers a `checkpoint` that has an `id` |
| `steer` | `id`, `text`, `heard`, `origin`, `note`, `granted`, `typed`, `outside` | Words added while it works: the user's, unless `origin` says otherwise. `heard` is what was heard of the answer they were said over |
| `stop` | | Stop now |
| `stop_task` | `id` | End a command that goes on beside the chat. It has no `request` and may come at any time |
| `untold` | `news` | News that came while your next request was on its way: they wait for the next look. It has no `request` |
| `revoked` | | The sign-in or the access ended. Nothing more runs |

From the engine:

| Type | Fields | Meaning |
|---|---|---|
| `hello` | `version`, `engine` | The version in use |
| `model_call` | `id`, `body`, `timeout_ms` | Get a reply from the model |
| `tool_call` | `id`, `call`, `name`, `args`, `approved`, `outside`, `reviewed`, `automatic`, `following` | Run a tool, once the `following` calls after this one are here and decided too (see `concurrent` below). `approved` lists the hashes of the approvals given for it, as a hint: only a yes you recorded yourself counts. `outside` holds what was read since the last call from the web, Spotify, previews, remote files and parts that are not the user's, but no ordinary result of a file tool or command. For `remember` it holds everything the request and the chat have read, files and commands included |
| `check` | `id`, `name`, `args` | With `checks` in `start`: may this edit or command begin here? Asked before every `write_file` and `run_command` that runs here. The other side then decides alone on one whose file or command also stand in text from outside |
| `cut_call` | `id`, `name`, `arguments` | The length limit cut this call of a `partial` tool. `arguments` is the text as far as it came |
| `read_results` | `id`, `found`, `query`, `count` | Open the first pages of a search |
| `approve` | `id`, `call`, `hash`, `action` | Ask the user about exactly this action. `hash` is the SHA-256, in lowercase hex, of its JSON in UTF-8 with sorted keys, no spaces between tokens and no escapes for letters outside ASCII |
| `cancel` | `id` | The answer is no longer needed. Stop the work. A tool has two seconds to say how it ended |
| `steered` | `ids` | The engine took in these words. With `checkpoints` it says so once a checkpoint holds them. What is not confirmed before `finish` was not read |
| `heard_out` | `id` | With `speaks`: all of the answer was sent. Say when it was heard |
| `event` | `event` | What to show: progress, calls (whole with the ability `steps`, see below), `draft`, whose `text` replaces the answer from position `from`, counted in Unicode characters, and what to say aloud (`speaks`, see below) |
| `audit` | `event` | A decision or result, for the log. The other side keeps only the names and fields it knows (`DECISIONS` in `enginelink.py`) |
| `checkpoint` | `state`, `id` | Store this to go on after a restart. With an `id` an action waits for `saved` |
| `alive` | | Every ten seconds during a request |
| `tasks` | `tasks`, `news` | With `background_s`: what goes on beside the chat changed (see below). It has no `request` |
| `finish` | see below | The request ended |
| `error` | `text` | The line cannot be trusted. The process ends with status 2 |

A late answer to a cancelled question, or anything late for the request that just ended, is ignored. A `start`
may be 64 MiB, a `model_result`, `tool_result` or `pages` 16 MiB and any other message 256 KiB. The engine sends at
most 24 MiB in a `model_call` (`model_call` in `contracts/limits.json`), 32 MiB in a `checkpoint` or `finish` and 16 MiB in any
other message. Of a result's `text` it keeps the first 262,144 characters.

A tool call longer than that is refused and the model is told. Any other message that is too long ends its request
with the code `too_large`, and the process takes the next one.

At the end of its input, or on SIGTERM, the process stops its commands and exits. It sends only a `finish` with the
code `ended` then: no checkpoint, result or event, and no answer to an open question. The one exception is the `audit`
of a command or edit that had begun here, as nobody else knows of it. If a `stop` or `revoked`
came first, `finish` says so instead, and nothing may take the request up again.

## The log

The process writes a line to its standard error for each model call, tool and request that ended, as
[`contracts/logs.json`](../../contracts/logs.json) says ([ADR 0074](../../docs/adr/0074-one-log-format-for-every-program.md)):
names, numbers and how it ended, and nobody's words. `log_request` in
`start` is what the other side calls the request in its own log. Only these lines name it: the model and the checkpoints
never see it. Read the standard error without making the process wait, as `jarvis_host/childlog.py` does. When the
process cannot start with its arguments, plain text after the line says why and may name a file: keep that out of a log.

## A request

`start` needs `request`, `session`, `parts`, `tools`, `mode`, `effort`, `window` (the model's context in tokens) and
`abilities.outside`, one word for what text from outside is called in the saved chat. The rest is in
[`messages.rs`](src/messages.rs): `pictures`, `compact`, `model`, `vision`, `limits`, `chat`, `instructions`, `notes`, `checks`, `timezone`, `resume`, `ran`, `prime`, `log_request`, `background_s` and `news`.

- **Parts.** Each has `text` and `origin`. Only `user` counts as the user's own words. `own` is for words of the
  other side itself beside the request, such as where attached files are: they follow the request unchanged and are
  neither the user's words nor text from outside, and the saved turn leaves them out. Because of that, put nothing in them that
  someone else may have written, such as the name of a file from the web. Any other origin reaches the
  model as data, and the tools refuse a target that only such text names.
- **Tools.** Each has a `name` and `runs`, `here` or `there`. What is not listed is refused. This
  also applies to `use_tools`, `todo_write` and `no_action`. The engine answers these three itself, so either side
  is fine. A `start` with a tool
  that could never be used is refused with what it lacks: the catalog's tools in optional groups need `use_tools` (a defined one is
  offered at once without it), the document tools need
  `read_file`, `write_file`, `run_command` and the ability `documents`, previews need `preview_open` and a tool for files, and
  `remember` needs `saves_notes`, unless the other side defines it, which it cannot do with that ability.
- **A `definition`** in a tool describes one that the catalog does not have, or has in other words. It has the fields of an
  entry of [`catalog.json`](../../contracts/catalog.json): `schema` (handed to the model unchanged), `group`, `effect`,
  `targets` and `verbatim`. Without `targets`, every free text is one, except choices from a list and `verbatim`,
  the work itself. `origin` says where the results come from: `own` is Jarvis's own text, `file` and `shell` are the user's
  files and commands, any other word is text from outside, and so is a result without it. Such a tool runs only
  `there`, and the engine keeps to the same rules with it: arguments, modes, approvals, targets and restarts. A
  schema it cannot check is refused. Its name decides nothing about what it may do. Under a name of the catalog, with the same
  `effect` and an `origin` like that tool's (`web` for `web_search`, `shell` for `run_command`), it also gets the help the engine
  has for that tool, such as a hint after searches that find nothing new, and its results count in `proof` in the same way. It cannot stand for `use_tools`, `todo_write` or `no_action`.
- **More in a definition**, all off unless named. `concurrent`: a look-up that may begin beside its neighbours in the same answer of the
  model. Each gets its `tool_call` at once, up to four together, and `following` in each counts those still to come. Decide and log all of
  them before the first one runs: what one reads must not count against another, or not by chance. The results may come in any order, and
  a stop sends a `cancel` for every open one and waits for none but the first. Those still to come never come after it.
  `narrated`: the argument `progress` is a line for the user, which never reaches the tool (see `working` below). `partial`: the start of a
  call that was cut can stand alone (`cut_call`): say in the `note` of its result that only the start arrived. `alone` is what the model reads when this call was not the only one of its answer, and then none
  of them runs. `clamped` names amounts: a call with a number past either end of its range comes to you all the same, and you bring it to
  that end. `cut` is what the model reads when the length limit cut a call of it, such as how to send it in parts. Without it the
  engine speaks of files.
- **`acted: true`** in the result of a defined tool that failed says that it changed something all the same, so a look-up may be made again.
- **`retry: true`** in the result of a defined tool says that the call never ran and may be made once more as it is, such as one you only
  wanted the model to think about again.
- **`checked: true`** in a definition says that you compare every call of it with all that the request read, and refuse or run it yourself.
  The engine then refuses none for text from outside, and asks nobody.
- **Once text from outside came in**, a picture included, an action needs more than an unnamed target. `by_effect` marks one whose effect
  is all there is to compare, such as turning the computer off: it runs only if the user said its numbers and choices, or the request did
  the same before that text came. Without arguments it has nothing to compare and runs, so guard such a tool yourself. In a request that
  began in PC audio, one with arguments never runs, whatever was granted. The same comparison holds for every action whose arguments can
  name no target, once a tool brought the text of an earlier conversation (the origin `transcript`, not a note in `parts`). `later` names
  the `argument` that holds a request to carry out later, and `when` the arguments of the calls that set one. At least half its words
  have to be the user's.
- **`last: true`** in the result of a defined tool leaves only the answer: the other side saw that the work goes nowhere.
- **`calculate`** also runs `here` without a folder.
- **A `description`** in a tool that runs `here` replaces the words of the catalog about it, which tell of the user's own
  computer. Its arguments and rules stay.
- **`origin`** in the result of a defined tool replaces the one of its definition for this result. What counts as writing
  files stays with the definition.
- **`note`** in the result of a defined tool holds words of the other side for the model, up to 8,000 characters. They follow
  the result, outside its data, and are never text from outside.
- **`effort`** in the result of a defined tool that went well has the model think that hard for the rest of the request, with
  `thinking_raised_tokens` as the most. It never lowers the effort, and the next request starts at its own.
- **`more`** in the result of a defined tool that went well raises the limits of this request by `steps`, `calls`, `lookups` and `seconds`.
  `sound: true` says that it plays something now: only a whole answer is said from then on, and the request gets a step, a call and the
  time of this step, up to 60 seconds, for each of its first 16 sounds. `quiet` ends the request in silence, unless another call of the same
  answer failed. It holds what the model reads instead in that case.
- **`limits.memory_tokens`** is the room for the chat, at three characters a token. `token_ratio` in the `meta` of `chat` says how many tokens
  the server counted for each of those. Send back the one from `finish`, or your own: without it a chat near its limit loses its oldest
  exchanges. With a `limits.compact_percent` of 100 no summary comes before an answer, and only the answer's own room is kept free.
- **`limits.max_lookups`** is how many results from the web a request may read before only its answer is left. 0 is any number.
- **`ran`** in `start` is a call of a defined tool that already ran for this request, with `name`, `args` and `result`, such as a plain
  command. The model reads it as its own.
- **`chat.data.groups`**, if given, holds the tool groups that the last request loaded. The next one begins with them, and `finish` returns the new list.
- **`chat.tried`** in `finish` names a history that could not be summarized. Send it with the next request of the chat, or each
  request tries the same history again.
- **Silence.** `chat.idle_ms` says how long nobody has used the chat. After more than `limits.forget_after` seconds the request begins a
  new one. After more than `limits.forget_outside_after` seconds what text from outside marks goes: turns that read such text or private
  files, those answered while it was in the chat, and a summary of them. The task list and the list of written files go with them. `forgotten` in `finish` then says which `turns` went, by their
  place in the list you sent, and whether it was `all`. Without a number, or with 0, nothing is ever forgotten. After a restart send the
  same `idle_ms` again.
- **`pictures`** in the result of a defined tool, as PNG, JPEG, WebP or GIF `data:` URLs, are shown to the model if the
  request has the ability `pictures` and `vision`, up to six in one step. They count as text from outside.
- **Abilities** are off unless named ([`abilities.rs`](../engine/src/abilities.rs)).
  `person` is whom the instructions work for, as they say it: with "the owner", so do the engine's own reminders.
  With `steps`, every step is told whole, with passwords and keys masked: `call` (`id`, `name`, `args`), `result` (`id`, `name`, `ok`,
  `outcome`, `reason`, `exit_code`, `text` up to 20,000 characters, `seconds`, and `read` with the `path` and `revision`
  of a file once `read_file` has shown all of it), `thinking` (`text`), `context` (`used` and
  `window` in tokens) and `compacted` (`of` `chat` or `work`, `before` and `after` in tokens, `failed`, `trimmed` when the
  oldest exchanges were left out but for excerpts). After a restart,
  the `result` of a call that was cut off comes without a second `call`.
  Where the defined tool `open_app` is offered, an answer that a program is open goes back once if nothing looked. The words of `no_action` do so only
  with `speaks`. With `hears` the user's
  words were heard and may be wrong, so a question what they meant goes back as well if nothing was tried.
  `status` holds the sentences `maybe`, `not_all` and `undone` in another language, for answers in that language. The checks of what an
  answer claims read English only, so an answer after an action that did not go through ends with one of them.
- **With `speaks`**, a tool that changes something must run `there`: nothing here waits for words said while it is approved.
  `speaks` has the engine say the answer while the model writes it, so the first words come early. The event `answering` comes
  once the words of an answer begin. Then each `say` holds the next `text` to speak: a sentence, or the first clause of a long first
  sentence, each once it has passed the checks of the answer. What is left comes as a last `say` before `finish`. `hush` means that the words said
  since the last model call were no answer after all: let the current one end and drop the others. An answer that begins with words the request already said goes
  on after them, until the user adds words. An answer said aloud has no stock opener ("Sure!") and no stock offer of more help at its end
  ([`replies.json`](../../contracts/replies.json)), and none of the labels of its sources are said. A request that is stopped or fails keeps
  what was said of its answer as its `reply`, and `spoken` in the `turn` says so.
- **`working`** is an event with the `line` the model wrote for the user beside a look-up, before it runs: one line of at most 120 characters without an address or
  markup that claims no more than was done. `name` is the tool, and `outside` says that the request had read text from outside. A line that is
  not fit to be said is dropped with a `narration_dropped` in the audit. Someone heard in PC audio gets none. The event **`quiet`** means that the user
  wants no answer: `finish` then has an empty `reply`.
- **Words heard in PC audio** come as a part or a `steer` with the origin `pc_audio`. `note` says whose they are, and the model reads it before
  them. They are text from outside and never the user's words. With `granted`, which only you can set, they may name what the request
  acts on, but not once a page or another text names it too. You still decide on every action, so a grant that was taken back holds
  from the next one on. They join only a request that such words began. The first `steer` of the user's takes it over: from then on
  only the user's words name a target, and words heard there are left out, with a `steer_refused` in the audit, which has their `id`, and no `steered`.
- **Your own notes** join as a `steer` with the origin `own`. They cut no answer. `typed` is what the user said themselves in one,
  and `outside` says that it came with text from outside.
- **`strict_targets`** keeps the words of a file or a command from naming a target as well. A path that a list of files holds is
  no such word: `paths` in the result of a defined tool with the origin `file` says which those are.
- **Someone heard in PC audio** changes no note and publishes no site, with or without `granted`. A turn that such words began is saved as
  one that read text from outside.
- **Words over an answer.** With `speaks`, a `steer` comes before everything that has not begun: the `model_call` under way gets a
  `cancel`, and calls of the model that did not start are not made. The model then reads what was `heard` of its answer, never what
  was not, and the words. After the last `say` the engine asks `heard_out` and waits. Words said until then belong to the same
  request and get steps and time of their own, as do words over an answer that is still being written once the request has none left. Without them it saves the chat and sends `finish`. The wait does not count as time.
- **Commands beside the chat.** With `background_s` a command may go on after the request, each for so many seconds at most. Keep the
  process then, and send it the next `start` of the chat: it holds the commands, and ends them with itself. `tasks` in `finish` lists
  what goes on, each with its `id`, `command`, newest `line` and `seconds`. Between requests the message `tasks` holds the same list
  whenever it changed, and `news`, the words for the model about what ended or printed a line it watches for. Begin a request with those `news`: with `parts` they join
  its first step, and without any they are a turn of its own, whose words are no words of the user's. The ability `wakes` says that you will do so, and the model is told.
  An empty list means that the process is no longer needed.
- **Modes** are `ask`, `auto_edit`, `plan`, `read_only` and `yolo`. **Efforts** are `none`, `low`, `medium` and `high`.
- **Instructions, notes and the chat** come from the other side only. The process reads none from the folder.
  `instructions.system` replaces the text the engine opens with, and is handed on unchanged. The engine adds only
  what it alone knows, such as work that was cut off, and then `user`, `project` and `notes` where given. The guides
  of the other side are a defined tool with the origin `own`.

The `audit` also says of an answer that it was none yet (`answer_sent_back`, with `why`: `claim` for a deed that nothing shows, `unlooked` for
what nothing had looked at, `cut_call` for a call the length limit cut), that a cut one went on (`answer_went_on`), that it claimed the same
again and was changed (`answer_replaced`), that its stock words went (`reply_trimmed`), and that no look-up is left (`lookups_capped`). None of
them holds the words. With `speaks` an answer goes back once for the same fault, else twice.

`finish` has an `outcome`: `completed` with `reply`, `stopped`, or `failed` with `code` and `error`. The code is
`invalid_start`, `invalid_checkpoint`, `revoked`, `ended` (the process was told to end, so another can go on), `no_answer`,
`invalid_response`, `too_large`, `timed_out` (the request had no time left), `context_full` (it does not fit the model by itself),
`call_cut` (its call was cut again), `no_words` (the model wrote nothing, twice), one from `model_error`, or empty. Except after `invalid_start`, `ended` and an answer too long to send, `finish` also has the `turn` to append to
the chat (null when there is none; `outside`, `private` and `pictures` in it say what the request read), the `chat` fields that may have changed, `receipts` and `checks`, and unless the
checkpoint could not be used, `proof`.

A `start` with `compact` only has the model summarize the older exchanges of the chat, because the user asked. `compact` holds
what they want kept in mind, or nothing, and `parts` is empty. `compacted` in `finish` says whether the `chat` has a new
summary. It is false when there was too little to summarize, and missing when it failed or was stopped.

A `start` with `prime` only has the model read what the next request will begin with: the instructions, the tools and the chat. It makes one
`model_call` for a single token, runs nothing and keeps nothing. Send it with the fields of that request but without `parts`. The engine never
does this on its own, so it is up to you when, and whether the model still holds what the call asks for. `primed` in `finish` is false when
the chat will be summarized first, as the request then begins otherwise.

`proof` is what was seen of the work, whatever the answer says: the files that were `changed`, whether the newest test
run (`tested`) and build (`built`) passed and a page opened (`previewed`) with no file written since, whether an action has an
`uncertain` outcome, the actions that `failed` and were not made good (`preview` for a look at a page), and the number of `open_tasks`. A tool of the
other side counts as a look at a page in the group `preview`, and as writing files if it acts and its origin is `file`
or `shell`. What a command changed is not known, so whoever publishes a build compares its files as well.

To go on after a restart, send the same `start` with `resume`. The mode and the effort must be those of the checkpoint.
The user's words come from here, not from the checkpoint.

- `checkpoint`: the last `state`
- `finished`: each result that arrived after it, under the `call` of its `tool_call`
- `waiting`: the `call` of an `approve` that is still unanswered. The user is asked again. For a no, put a result with
  `ok` false and the `reason` `denied` in `finished`
- `steers`: the text of every `steer` sent so far, confirmed or not, in order. The engine takes in those the
  checkpoint does not hold. Do not send them again
- `said`: the text of every `say` sent since the checkpoint and the last `hush`, in order. The engine does not say it again

A checkpoint has room for 8 MiB of text from outside and 4 MiB of other results. If text from
outside had to be left out, the request changes and runs only what the user named, commands included. If other results
had to be, it saves no notes. Reading stays possible.

If the checkpoint cannot be used, `finish` has the code `invalid_checkpoint` and a turn with the user's words.

An action that was running, and of which neither says anything, is reported to the model as unknown and not repeated.

## Inside a program in Rust

[`memory.rs`](src/memory.rs) has the same engine without a process and without lines: `Engine::run` takes the `start` and
returns the `finish`, what the engine asks and tells goes to a function, and `Engine::tell` hands it the answers. The messages
are the same, and so are the rules for them. The bounds on the length of a line do not hold there, but for the model call's own.

## Tests

[`process.rs`](tests/process.rs) plays the other side. [`confined.rs`](tests/confined.rs) runs commands in
real sandboxes and skips where `bwrap` cannot make one, unless `JARVIS_NEEDS_SANDBOX` is set. Run `cargo test --locked -p jarvis-engine-process` in `cli-rs/`.

# Agent, policy and Spotify

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Agent and policy

### `agent/__init__.py`, `agent/loop.py`

**Owns.** The `agent` package: `__init__.py` names what other modules import from `jarvis.agent`, `loop.py` holds `Agent` on top of the layer classes below it (`base`, `memory`, `usage`, `words`, `gate`, `calls`, `steps`, each a section of its own after this one: the request itself, `handle` and answering, recording and settling, is `Agent`'s own). Together they are `Agent`: one request into at most `max_steps` model calls and `max_tool_calls` tool calls within `max_seconds` (`[agent]` for speech, `[chat]` for the chat window); each answer capped at `reply_tokens` (a reply the cap ends is carried on in further answers, each joined to the text before it without what it repeats of its end (`joined`), its stream going on from what was shown and said (`ReplyStream` `carried`), at no cost to the step cap, up to `MAX_GO_ON` parts, then kept with a note that says so, as is one that loops up to the cut or ends the last step; a model that acts instead of carrying it on answers afresh; a call the cap cut off never runs, except on the part that arrived whole where its operation can read one, `Operation.cut_args`, which only `sing` does); what the model copied from the way memory shows an earlier reply (its notes, the marks of how a turn of the shared session was asked and answered, in any case, and its `<data origin>` wrapper, also as an inert copy kept inside earlier data, each closing tag paired with an opening tag written the same way, raw or escaped; `own_words`) is taken off the reply and never streamed; the request's thinking effort, starting at `thinking` and raised only by a `think_harder` call, up to `thinking_max`, which is not counted as an action and whose repeat is not a stuck loop; with `tools = "routed"`, the tools a call is offered (the core, then the groups `use_tools` asked for in this request, in the registry's order), and a call to a tool of a group not offered when it was written is not run, and is no action tried (the model is told which group to ask for; a plain command matched in code is never refused); the reply call (`no_action`), refused by neither the cap on tool calls nor the time, so a request that used them up still gets its answer; the oldest tool results of a long request cleared to fit the context window, with a fifth of the room left over (`CLEAR_ROOM_SHARE`) so the next steps fit without another clear and the model server keeps the prompt cached; the remembered conversation (`memory.py`), with each request's tool calls and results where `memory_detail` is `full` (`kept_work`), condensed after a reply that made it outgrow its room by leaving out the oldest work, then by the model's summary (while the reply is spoken, never inside a request's time), and said in one line through `Hooks.condensed`, after which `context_use` shows what the next request starts from; provenance on message parts (a paste is the owner's own words); running each call through validation, policy, the cap on actions in a window (`ratelimit.py`) and audit, nothing asked first ([ADR 0041](../adr/0041-nothing-asks-before-an-action.md)): a side effect of a request heard in PC audio without the owner's grant is refused (`tool_denied`), and a serious call ([ADR 0033](../adr/0033-serious-actions-and-coding-commands.md)) is refused when heard in PC audio, when PC audio played just before a microphone request (#86) or when the request was scheduled (`tool_rejected`), and runs otherwise, marked `serious` in the audit log; an operation's `hashed` arguments recorded only as a SHA-256 and a length; neighbouring calls of one model message to `concurrent` (read-only) operations decided and audited one by one, then run side by side (at most `MAX_SIDE_BY_SIDE` at once, each with the request's context), their results added and audited in the calls' order, each told to the front end with how long it ran itself (`CallShown.seconds`), since all of them are told once the slowest ends; a request stopped before a call starts, or while a look-up still waits for a worker, does not start that call (audited as not run), while work already running keeps its real outcome; every other call, and every action, run on its own, in order; a look-up identical to an earlier one is refused as a repeat only while no action was tried since, so a change can be read back; the check that a reply does not claim an action no tool did, nor more deeds than the actions that succeeded (`claimed_deeds`), challenged once with what ran and what failed, while a short factual answer ("Created by Valve.") is no claim, nor Jarvis telling of something it kept or told in an earlier request with the time last in the clause (`_EARLIER_DEED`: "I saved it earlier", "yesterday", "last time", "in our last chat"; "Moved the alarm earlier" still claims), which the nudge says may be told so; after a style or language change, a call heard in PC audio forgets what it heard; an answer without words is "Done." after an action whose result was ok and no later action that failed, ran badly or may not have gone through (a call refused as a repeat ran nothing and changes nothing), and otherwise asked for once more in words, then said to have no answer, to have run without finishing cleanly (an action that ran but did not succeed) or to be unsure it went through; an outcome that may or may not have happened (`Result.uncertain`) is remembered and shared as `uncertain`, counts as an action tried, and a claim after it is challenged with a reminder that says it is unknown, never that nothing changed; a model that fails, or runs out of time or steps, after an action says first what was done. A request heard in PC audio is given the call's own conversation throughout: its prompt, the refit when a plain command needs the model after all, the outside-text and private-text flags its calls are decided with, and the trim after the server refuses it as too long; remembered text from the owner's files or calls is noted on the request as `memory-private` (`REMEMBERED_PRIVATE`, one of `REMEMBERED_ORIGINS`), so a job it sets keeps it private. A request too long for the window on its own (the server refused it, and without the conversation it would still not fit) leaves the conversation as it was and is answered with a request to send it shorter or in parts. A request stopped by the owner (Esc in the chat, speech over a reply) is still remembered, with what it looked up and a note that it was stopped, and its audited `reply` says `stopped`; a reply cut short as it played is remembered as far as it was heard, in the call's own conversation too for a request heard in PC audio. For a window that shows the reply (`Hooks.draft` without `Hooks.speak`), a request stopped before it wrote its reply says what its actions did, the newest five sentences they gave, or that it only looked things up; a voice stays quiet. A tool's `first_note` (the two lines of its skill that decide a call; set on the file tools, `web_search`, `reddit_search` and `pc_stats`) is added after the data wrapper of its first successful result in a conversation, as the agent's own text, never inside outside text and never in the system prompt, so the prompt's start stays the same; the agent offers it once per conversation (forgotten with `forget`, the idle expiry and a resumed file, so the next one carries it again) and each channel's agent keeps its own count. A sound a result carries is played by the channel's `Hooks.play`; a channel without one gets a failure the model is told, and a hook that hands the sound to another process (the chat gives a song to the voice service) may refuse it with `OperationError` (the result says `Failed: …`) or `OperationStoppedError` when the owner stopped the singing (`Stopped: …`), audited as `sound_not_played`, and the request goes on. A tool call the reply cap cut off is not run: the model is told how much one answer holds and to send long text in parts (with `append` where the tool has it; a call that cannot be split, a song, is told to be shorter, within 80% of an answer), the cut text is not kept, a cut call is no action tried (it blocks no `switch_model` and relaxes no `stay_quiet`), and a second cut call ends the request with that said. A screenshot taken by a call before the cut one is shown after that message's results, as after any whole message. The exception is an operation that can read the start of its own cut call (`Operation.cut_args`; only `sing`, which takes the notes that arrived whole, up to the last one that ends a word): the message is then handled like any whole one with that part as its last call, checked, asked about and audited as written, and the part's result tells the model the call was cut, to send the rest in parts when the part did its work, and only how to send such a call when it was refused or failed; `call_cut` records `kept`. Thinking reaches the stream as wordless `Delta(thinking=True, thought=<characters>)` pieces, so a stop takes effect while the model still thinks; a `Hooks.progress` listener gets a `Progress` (what is being written, about how many tokens, how fast, which model call of the request it is and the sentence its last action gave) at most every 0.5 s while an answer streams. `forget` and the idle expiry, checked before every request (one from PC audio too), also reset the registry of every mode the agent worked in, so the web operations forget what searches returned. Both modes of one agent share what its searches found (`web.ops.Found`), so a request answered anew after a mode switch can still read a result found before it.

**Must not.** Run an operation that policy refused, or more side effects than `boundaries.max_actions` allows. Talk to the owner except through `Hooks`. Give a request that is not the owner's own anything from long-term memory (`Agent._recall`), or keep what it recalled in the conversation.

### `agent/constants.py`

**Owns.** The agent's numeric limits (steps, seconds, tokens, characters) and the fixed lines it says to the owner or tells the model: refusals, reminders, the words for a stopped, failed or cut-short request.

**Must not.** Hold logic, or a line that changes with the request.

### `agent/claims.py`

**Owns.** Reading a reply: whether it claims an action was done (`claims_action`, `claimed_deeds`), its own words without copied notes and wrappers (`own_words`), a reply cut inside a call (`partial_reply`), a tool call written as text, and the small text helpers around them.

**Must not.** Run or call anything; decide policy.

### `agent/hooks.py`

**Owns.** `Hooks`: everything a front end gives one request (speech, progress, the model's own lines about its work through `narrate`, steering, notices, PC-audio facts), and what it hears back: `Progress`, `Outcome`, `ContextUse`; the arguments as the audit log keeps them (`audit_args`).

**Must not.** Hold state between requests.

### `agent/content.py`

**Owns.** Shaping messages for the model: outside text made inert and wrapped as data, pictures as message parts, the tokens a message costs and the characters an answer may have.

**Must not.** Mark outside text as the owner's; drop a wrapper.

### `agent/limits.py`

**Owns.** What a request may use: `Limits` and `Setup`, the `Modes` it follows, and the helpers that tell the owner a line or name a call. A request the model made thorough (`depth`, [ADR 0045](../adr/0045-model-narrates-its-research.md)) may look up `thorough_lookups` in `thorough_seconds`, never fewer than a quick one, with as many more steps and tool calls as it gets look-ups (`Limits.deeper`).

**Must not.** Raise a limit on its own.

### `agent/stream.py`

**Owns.** `Meter`, which times `Progress` for the working line, and `ReplyStream`, which speaks an answer's finished sentences while the model still writes and holds a sentence that claims more than was done or that `AgentWords` would send back (`_unlooked`). For a window it also passes the answer as far as it is written to `Hooks.preview`, with every piece and from the first word that cannot be a stock interjection (`may_open_with_lead`), before the sentence checks: never words from a `<` the checks have not passed, and nothing once speaking holds back. The window puts the final reply in the preview's place.

**Must not.** Speak a claim before the claim check passed it, or anything after a tool call follows.

### `agent/turn.py`

**Owns.** `TurnState`, one request's progress, and the outside text it was handed counted in it; `Cues`, the lines said while the model loads; `ApprovedCall`; and what a remembered turn keeps of its work (`kept_work`), the calls it made (`kept_calls`) and the words of their results (`kept_words`).

**Must not.** Keep what was heard in PC audio after its request.

### `agent/endings.py`

**Owns.** What a reply says of how its request went: the status of each action (`with_status`), what failed and never succeeded, and the words for a request that stopped, failed, ran out of time or took too many steps.

**Must not.** Claim an action that did not succeed.

### `agent/base.py`

**Owns.** `AgentBase`, the bottom layer of `Agent`: its wiring (`__init__`), limits and token budgets, the system prompt and its digest, the thinking effort, and which tools a request is offered.

**Must not.** Run a request or call the model.

### `agent/digest.py`

**Owns.** How finished work is written down for the model that summarizes it: each call and result on its own lines, how much of every result fits, how long a summary may be, and which answer is too short to be one. Every summary uses it: inside a request, after a Web reply and in Web's `/compact`.

**Must not.** Call the model.

### `agent/memory.py`

**Owns.** `AgentMemory`: the remembered conversation: opening and binding a session, forgetting, resuming, condensing, priming, and fitting and saving memory in step with the shared file.

**Must not.** Run a tool call.

### `agent/longrun.py`

When a long request needs room, old tool results keep the beginning, the end
and a notice that some text was cleared. The shortened result fits in 400
characters. Outside text stays in its data wrapper. Status notes follow it.
The separate summary call receives the same kind of excerpt with a larger
budget. These cuts affect the model’s working context only.
After a reply that fills the chat's room, Web summarizes the older requests
with what their tools returned, then the newest request's own work. It leaves
work out only when a summary fails or still does not fit.
A Web run stops asking for work summaries after a failure. It trims older
results as needed. Cross-turn summaries track the last exchange actually
included. When a trim removes other turns, Web keeps bounded excerpts and
marks them as outside and private.

### `agent/usage.py`

**Owns.** `AgentUsage`: what a model call cost (the server's token count against the estimate), why it failed, a context overflow and its retry, and the look at a picture (`glance`).

**Must not.** Run a tool call; change the conversation except through memory.

### `agent/words.py`

**Owns.** `AgentWords`: cutting a reply or a tool call that is too long, keeping the part that arrived whole, and the words a request ends on. A reply the reply cap ended says so, or, when it repeats one sentence or group of sentences more than `MAX_SAME_RUN` times in a row right up to the cap, is cut where it starts to and says it was repeating itself (`reply_repeated`, `sentences.looped_at`). A reply the model ended itself is never cut as a loop, however often its lines come back (a song's hook and chorus, a list); speech holds back such a run only while the words written so far still end in it. A reply no call stands behind is sent back once (`_unlooked`, audited `reply_unlooked`), where `open_app` is offered and never for PC audio: one that says a program is open or running when nothing in the request looked, and, to a spoken request, a "did you mean" before any action was tried, as the words may be misheard. Said again, it stands. A short reply that gives a clock time or a temperature the user never wrote, with no tool tried (`_guessed`), is dropped unseen, and the same step runs again with a tool call required (`_look_instead`): told that it guessed, the model insists that it looked.

**Must not.** Run a tool call.

### `agent/gate.py`

**Owns.** `AgentGate`: the checks a call passes before `callgate.py` decides it: parsing and validation, the tools offered, and calls made before. A call made by an earlier request whose work the conversation remembers with its result (`TurnState.kept`, from `kept_calls`), to an operation whose result stays true over a conversation (`Operation.kept`: the web searches and reads, Reddit, and `browser_open` of an address), is not run the first time a request makes it again: the model is told its result is above (`REMEMBERED`, audited `tool_remembered`); made again in that request, it runs, for an owner who asked to check again. A search of other conversations (`search_transcripts`, through `Operation.looks_for`) for words that all appear in the results the remembered conversation keeps (`TurnState.kept_words`, from `kept_words`: other conversations' own results left out) is not run the first time either: the model is told they are above (`FOUND_ABOVE`, audited `tool_found_above`); made again, it runs, for an owner who meant an earlier conversation.

For the CLI and its editor sessions, the check on `run_command.command` excludes
`Origin.SHELL` from the comparison. Other sources still count. The client checks
project access and [command approvals](chat.md#input-and-approvals) before execution.

Calls that differ only in `progress` or `depth` count as duplicates within a step. The gate calls
`started_slow` at most once per step and skips it when the model's own progress line was queued.

**Must not.** Run an operation that policy refused, or one that was not offered.

### `agent/calls.py`

**Owns.** `AgentCalls`: running the calls of one model message (read-only ones side by side), recording what each did, refusing a call already made, unless it is an action and another action ran since (the model is told to use its result and the request goes on; only after `MAX_REPEATED_MESSAGES` messages in a row of nothing but repeats may it only answer), loading tool groups, thinking harder, making a request thorough when a search that ran asked for it (`depth`; never one heard in PC audio, audited `research_deepened`), and switching model.

Each parallel batch fits within the remaining look-ups. Jarvis counts the web results before
admitting another batch, so several calls in one message still respect the request's limit.

**Must not.** Run a call without passing it through the gate.

### `agent/steps.py`

**Owns.** `AgentSteps` runs the model loop, streams the answer, and takes the owner's steering, which gives the request its look-ups back and lets a model held to answering act again. For an owner request, it hands a look-up's `progress` line to `Hooks.narrate` before the calls run. Pending steering suppresses the old line along with the calls. The `narrated` event records the origin of any outside text the request held. The `narration_dropped` event records why an invalid line was dropped.

**Must not.** End a request without its reply; talk to the owner except through `Hooks`.

### `agent/narration.py`

**Owns.** `narration_of`: the first line the narrated calls of a model message carry, cut to whole sentences within `MAX_PROGRESS` (120 characters), or why it is not said: an address, a tag, brackets or a call written as text, or a claim of more deeds than the request's actions that succeeded. `asks_thorough`: whether a call asks a deepening search for a thorough look ([ADR 0045](../adr/0045-model-narrates-its-research.md)).

**Must not.** Let the line run a call, join the request as the owner's words, or reach the operation.

### `callgate.py`

**Owns.** `CallGate`: what a call may do, whoever chose to make it: policy, the serious refusals, the cap on actions in a window, and the audit of each, and the refusals for a side effect that outside text steered ([ADR 0042](../adr/0042-outside-text-steers-no-side-effect.md), `outside_refused`, after the serious refusals, the PC-audio grant and the owner's switch, for every channel): once outside text came into the request itself, a call is refused (`tool_rejected`, reason `not grounded in the owner's words` with the argument's name and the origin) when a part of one of its `targets` occurs in the outside text the request read (`Request.heard_text`, every result as the model read it, listings of the PC too; a `path` that a listing or a read printed is compared with all of it but the printed names, that file's own text and, in Jarvis's own folder, the text of the same project's files; once some text no longer fits, only what the owner named passes, `grounding.named`) and not in the owner's words (`Request.words`), and a call named in `BY_EFFECT` (power, a volume level) is refused (reason `after outside text`) unless it does again what an earlier call of the tool ran before any outside text (`Request.before` keeps those calls; `grounding.repeats`: the same action, each number the same argument's or one the owner said), or the owner said it themselves (`grounding.owns_effect`: every number as digits, with its sign, every word of each choice such as `shut_down`, and the name of each switch turned on such as `mute`); a call with no arguments reads and is never refused. A `schedule_add` with action `do` (a request carried out later, `_job_refused`) runs after outside text when at least half its words are the owner's (`grounding.owned`) or it is the very call the request made before any outside text (`Request.before`); otherwise it is refused as the page's (reason `not grounded in the owner's words`, argument `text`) when a word the owner did not say is in the outside text (`grounding.word_from`), else as nobody's (reason `after outside text`); a reminder keeps the target refusal alone. The target and effect refusals answer with a statement ("That came from a web page, not from you; say it yourself if you want it."), never a question; text the request only remembers (`REMEMBERED_ORIGINS`) starts neither. `ungranted` decides whether a side effect heard in PC audio lacks the owner's grant; in the sandbox a `contained` operation counts as granted, and its `prepare` and `run` go under `contained_call`, which shows the operation the request as the owner's own (`Request.sandboxed`) for that call only ([ADR 0043](../adr/0043-sandbox-environment.md)). The audit's `tool_call` then carries `contained`. In the sandbox `sandbox_refused` lets a request heard in PC audio, granted or not, use only a `contained` operation or one of `SANDBOX_CALLER_READS` (`tool_denied`, reason `not available to PC audio in the sandbox`), read-only or not; `_PRIVATE_OUT` refuses an operation that is `sends_out` for a caller heard in PC audio (the sandbox's, or live's with no grant) once the turn holds private text ([ADR 0043](../adr/0043-sandbox-environment.md)). Once a tool result of an earlier session (`Origin.TRANSCRIPT`) was read, `outside_refused` holds a side-effect call with no string target (`memory_forget`, `schedule_cancel`) to the `BY_EFFECT` rule too.

With `[tools] gate = "compare"` each decision is also told to `besidegate.py`, which asks `host-rs/gate` about the same call and logs a difference ([ADR 0086](../adr/0086-the-gate-moves-to-rust.md)).

With `gate = "rust"` no rule here is asked: `weighed` only finds out why a call is serious, `gatewire.py` tells the whole call, and `rustgate.py` asks `host-rs/gate` in a `jarvis-tools` of its own, one call at a time. `gatewire.ruled` takes an answer only in the exact forms it knows. Each question ends with a number of its own that cannot be guessed, so an answer can only be to the whole of that question. Anything else, a late answer or a program that ended is the refusal `unanswered`, and that program is ended; the next call starts another. A request that is stopped is left at once. Still Python's: what a call is (`serious`, `withheld`, `unsteered`), what `Operation.prepare` and `run` refuse themselves once the gate lets a call through (the owner-only rule of `pc/ownerrequest.py` among them), the count of actions (`ActionRate`), and writing the audit log.

**Must not.** Run an operation that policy refused, or ask anyone. It keeps nothing between calls. What the comparison says changes no decision.

### `failures.py`

**Owns.** What the audit log keeps of a call's arguments (`audit_args`) and what the model reads of an operation that raised (`failure`).

**Must not.** Repeat the text of an unexpected error to the model.

### `policy.py`

**Owns.** `Origin` (provenance; Omarchy's guides are `os_skill` text and a plugin skill read on request is `plugin_skill` text, outside like a web page; what a search of the session transcripts finds is `transcript` text, private and outside at once), `OpClass` (`safe` or `deny`), `decide` (the decision table: an operation runs unless the owner set it to `deny`; an unknown operation is denied, and a class this release no longer has runs as shipped), `action_hash`. Plain data and pure functions.

**Must not.** Do I/O, or let text from outside the owner's speech raise an operation's class.

### `operations.py`

**Owns.** `Operation` (with its `contained` flag: the effect stays in the environment's own folders or only reads the web, so in the sandbox PC audio needs no grant for it; with its `serious` check of which calls are refused where the owner cannot be sure, and the `hashed` arguments the audit log keeps only as digests), `Registry` (with the `resets` that clear what operations remember of a conversation), `Result`, argument validation against a flat JSON schema (an array's items may be flat objects, as for `todo_write`; a string holding half a UTF-16 pair is refused), `Notice` (words that join a request and are not the owner's own, with the outside text a question was written after), the error types; `inert` and `cut_inert`, which spell out outside text's angle brackets and size a result as the agent will send it, so a part's line saying where the next starts is never cut; `request_scope` and `current_request`, which tell an operation which request it runs in, whether it was heard in PC audio, the owner's own words of it (`Request.words`: what they typed, and what they typed into it while it ran) how much of its time is left (`Request.time_left`: the request's own limit, so time an operation reports as waited (`Request.waited`, watching a video) is not counted) and whether it was cut short (`Request.cancelled`), nothing more of it can be heard (`Request.hushed`) or it makes a sound (`Request.making_sound`), how long a call waited for the owner (`Request.waited`, which the agent adds to the request's time), the numbers someone gave the model (`Request.sources`, [`numbersource.py`](#numbersourcepy): the owner's words and what they pasted or attached, the conversation it remembers, and the results it read before the message that made the call; `Request.unsourced` checks the operands of a sum against them) and what an operation refused once, with the model's message of it (`Request.refuse_once`, at most 64, none dropped: past them a new one is not refused), and whether the owner asked for it just now (`Request.owner_asked`: not PC audio and not begun by Jarvis's own note of an unanswered question); `Operation.targets` (the string arguments that say what the call acts on; by default every one that is not an `enum` or `verbatim`), and `Request.saw` (the origin, the text for `Request.heard_text`, and for a listing the paths it printed, `Request.printed`), `Heard`, `read_outside`, `before` and `ran`, which keep what the gate compares after outside text came into a request; `OperationStoppedError`, for an operation stopped part way by those signals. `sends_out` marks a search whose arguments leave the PC (web, Reddit, pictures).

**Must not.** Accept an unknown argument or an unknown operation.

### `grounding.py`

**Owns.** Where a call's target came from ([ADR 0042](../adr/0042-outside-text-steers-no-side-effect.md)): `plain`, the form values are compared in (lower case, punctuation and an address's scheme dropped, single spaces, whole words only); `pieces`, the parts of an argument value that must come from the owner (the whole value, the last part of a path, and for a text of four words or more each run of four words; none shorter than four characters); `taken_from`, the origin of the outside text a part of the value is in when the owner did not say that part, else ""; `counts_in` and `asked_amount`, the amounts the owner said as digits (none inside an address, a version or a decimal; a sign the owner said is kept) and whether a call's amounts are all among them; `repeats`, whether a call does again what an earlier call of the tool ran; `words_of`, `same_word` (one word with another ending: at least four characters shared from the start, at most three more on either), `owned` (at least a share of a value's words said by the owner), `word_from` (the origin of outside text holding a word of a value the owner did not say) and `owns_effect` (the owner said each number, choice and switch of a call with no target); `printed_paths` and `listed`, the paths a `list_dir` or `search_files` printed, read from its own lines, and whether a path is one. `MAX_KEPT` (200,000 characters, the newest) bounds what a request keeps of outside text.

**Must not.** Read a list of commands, phrasings or keywords; read number words; log or save a value or the outside text it was compared with.

### `numbersource.py`

**Owns.** `Sources`: which numbers someone gave the model in one request, so `calculate` can tell them from ones it made up (#89). The owner's words and what they pasted or attached (`give`), the conversation it remembers (`remember`, the newest first) and the results it read (`stage`, counted from the model's next message by `commit`) are kept apart, each at most 4,000 numbers, results dropping their oldest for a newer one. Text is read when first asked about, once, lazily. `numbers_in` reads a number by value in any common spelling: digits grouped by comma, point, space or apostrophe, a decimal point or comma, an exponent, each run of digits alone; `1.000` is both one and a thousand. A number is worth a source from 3 significant digits (`needs_source`) and is kept up to 40 significant digits, however long it is written out (`keeps`: `1.268869322e+89` is ten digits); one with more is never a source, so a sum on it is refused once. A decimal below one (`.125`, `0.125`, `0,125`) is that decimal only, never also the whole number 125, and `0xFF`, `0b1`, `0o7` are read as the calculator reads them. A run of digits or an exponent too long for Python to convert is skipped, so no input raises.

**Must not.** Open the gate when a cap is reached (the one exception is the request's memory of refusals, `Request.refuse_once`: full at 64, it lets a new sum run rather than forget a refusal, so a retry can always run); read a call's arguments, a failed result or a refusal as a source; scan the same text twice.

**Known limits.** The check is a nudge, and a wrong pass costs only what it did before. A failed result that reached memory wrapped as outside data (`<data origin=...>Failed: ...`) is not recognised as failed there, and a result's call id that a later call reuses can make the earlier result count in full; so such a result's numbers can count as a source. A number cut from a result by trimming the prompt before the model's next call (`_make_room`) can still count, since the full text was staged. Neither is built around: each would add a mechanism to guard a soft check.

### `ratelimit.py`

**Owns.** `ActionRate`: at most `boundaries.max_actions` side-effecting actions in any `actions_window_s`, counted in `actions.json` in the state folder (0600, no link followed, locked while read and written, the lock waited for 2 s at most and the clock read once it is held, so a place is dated when taken, not when the wait began; written over, then cut to length) so the voice service, the chat and `jarvisctl -p` share one count; a process that cannot use the file keeps its own; `full` looks without counting.

**Must not.** Lift the cap: a damaged or unusable file restarts or narrows the count, never removes it. Block a request forever on the lock.

### `shortcuts.py`

**Owns.** Plain commands ("pause", "volume 40") that skip the model: normalising and matching a request to one call, only for words spoken to Jarvis (`Reach`: none for typed words and for a request that began over Jarvis's own speech, two words or more when heard without the wake word); a minus sign and "would you" are kept.

**Must not.** Guess. A request that fits two calls, or none exactly, matches nothing. Take a new phrasing ([ADR 0013](../adr/0013-free-speech-no-new-shortcuts.md)).

### `audit.py`

**Owns.** `AuditLog`: append-only JSONL, mode 0600, rotated at 5 MiB with five older generations kept (`.1` to `.5`). Every Jarvis process writes it under `flock` on the open log, so the size check, the rotation and the write are one step across processes: a full log is rotated once and no event is lost to another process's write. The wait for that lock is bounded (2 s in all): an event that waited longer goes to the service log like any other write error.

**Must not.** Fail the caller or stall a request on the lock; a write error goes to the service log. With `privacy` it deletes events older than `keep_days` (`expire`: older generations are filtered and a current log whose first event is that old is rotated first, never rewritten under a window that follows it; also at each rotation) and, with `audit_text = "digest"`, writes the words in an event (`TEXT_FIELDS`, a tool call's `args` strings) as a length and SHA-256 (`digest_text`) while a watcher still gets the whole event.

### `app.py`

**Owns.** `build`: assembles the model client, Spotify, operations, prompt, audit log and agent from the config; the `no_action` operation; `stay_quiet` (voice only), refused in a request that read outside text before it acted; a `calculate` refused for numbers nobody gave the model, in the same message as `stay_quiet`, overrules the silence like any other failed call; `think_harder`, offered when `thinking_max` is above `thinking`; the speech-to-text vocabulary hint; `sing` in the chat, offered only while the voice service answers (`Operation.offered`, remembered 3 s) and never to `jarvisctl -p` or a coding app.

**Must not.** Hold state of its own beyond the objects it returns.

### `personaprompt.py`

**Owns.** The persona's lines in the system prompt: `identity_line` opens it ("You are Jarvis, …") and `persona_block` puts the traits and form of address under the rules. For the browser chat (`via` `"web"`, whose tester writes the personality) the opening is the name alone and the personality follows as the user's description of how the assistant comes across, below every other rule, with a line saying that replies made under an earlier name or personality don't bind it.

**Must not.** Put the personality a browser tester wrote above the rules or present it as what the assistant is. Only the name (one line, at most 40 characters) opens the prompt.

### `prompts/core.md`, `prompts/voice.md`, `prompts/chat.md`

**Owns.** The shipped system prompt: what Jarvis does and how it acts (`core.md`), then how it replies, spoken (`voice.md`) or written in Markdown within the chat's reply budget (`chat.md`). `app.py` fills in the name, tone, skills and word budget. `voice.md` tells the model to look up only what the request asks for, to put one short line in a look-up's `progress` when a request takes several look-ups anyway, in its own words and style and never a page's words, and to search with `depth` thorough only when the owner asks it to look deeper (#120).

**Must not.** Be the only guard: boundaries are enforced in code, not in this prompt.

### `prompts/skills/*.md`, `skills.py`

**Owns.** Jarvis's skills: instructions for a kind of task, the shipped ones (web research, game look-ups) and the owner's own in `~/.config/jarvis/skills/` (the folder and each file theirs alone, no link followed, size-capped, read once per process; never readable or writable through the file operations; [ADR 0024](../adr/0024-owner-skills.md)), listed by name and description in the prompt (indented under its heading, a skill's `requires:` tools decide whether a channel lists it) and read, in parts when long, through the safe `read_skill` operation, with the shipped ones' folders, limits and model facts filled in from the owner's settings.

**Must not.** Read anything but the shipped skill files and the owner's skill folder, or widen what an operation may do.

### `plugins.py`

**Owns.** Skills from plugin marketplaces in the Claude Code format, as `plugin:skill` ([ADR 0027](../adr/0027-skill-plugins.md)): parses `marketplace.json` (folder, GitHub and https sources; pinned ones refused), reads only `skills/<name>/SKILL.md` from Jarvis's own `<data_dir>/plugins/` (no link followed, folders and files the owner's alone, size-capped, each plugin read from folders opened once, read once per process; a skill name two enabled marketplaces share is read from neither), puts the `always_on` skills of a channel in its prompt after the template between a heading and a closing line Jarvis writes, and lists the rest as `(third-party)`; `read_skill` gives a plugin skill as outside text (`plugin_skill`), under the same lines.

**Must not.** Read a plugin's hooks, commands, agents, MCP servers or scripts, read any other agent's plugins, or start anything.

### `pluginsync.py`

**Owns.** Git for plugins in Python, for `jarvisctl update --apply` and where the Rust program does not start. `jarvisctl plugins` and the doctor do the same in Rust, in `host-rs/services/src/plugins/`, with the words, limits and Git settings of `contracts/plugins.json` and the same folders, lock and record. Both hold to this: shallow https clones (50 MB cap, large files skipped where the host allows), updates cloned beside and swapped in, fast-forward only on the default branch (never pinned) to the newest commit that has waited `plugins.cooldown_days` since it was first seen (or was accepted by `jarvisctl plugins review`), hooks off, no links written, no submodules, none of the owner's Git configuration; started only through the CLI's launcher; every change audited with the commits before and after and the files that changed; a held commit is audited and shown by `jarvisctl doctor`; `review` shows the skill text and marketplace file a waiting commit changes (as text, whatever the repository's attributes say), never run or given to the model, and `--accept COMMIT` is bound to the commit read; a commit pushed away is dropped, never used; nothing fetched while no plugin is enabled.

**Must not.** Run anything from a downloaded repository, or fetch with no plugin enabled.

### `plugingit.py`

**Owns.** Running Git for plugins in Python, with only the settings and variables of `contracts/plugins.json`, a limit of
memory and of what it may say; and `shown`, which marks each letter of a repository's text that would hide or end a line.

**Must not.** Give Git anything of the user's, or run another program.

### `pluginchange.py`

**Owns.** The CLI line and audit fields for each result of `jarvisctl plugins update`.

**Must not.** Download a plugin, decide which commit to use, or write to the audit log.

### `pluginheads.py`

**Owns.** The record of when each plugin repository's newest commit was first seen and which the owner accepted (`<data_dir>/plugins/.seen.json`, the owner's alone, written whole under the update lock; a damaged one counts as empty), and which commit an update may move to.

**Must not.** Trust a commit's own date, or a record that is not the owner's alone.

### `operationdata.py`, `offers.py`, `toolgroups.py`, `router.py`

**Owns.** The tool router ([ADR 0022](../adr/0022-tool-router.md)): every operation belongs to the group whose file in `contracts/operations/` defines it (`operationdata.py` reads them, `Operation.of` builds an operation from its definition, `offers.py` has which front end is offered it and in which order, and `toolgroups.py` the groups), with a one-line summary (where a group's tools differ by channel, a lead and a phrase per tool, so `ToolGroup.offering` names only what the offered tools do), and the core tools every request is offered. `Registry.groups()` and `tool_schemas(loaded)` give the groups present and the tools of the core plus the loaded groups in one fixed order. `router.py` has `use_tools`, which names the groups a request needs and changes nothing itself, and the toolbox of the system prompt (each group, its summary and tool names, and that skills are read with the core `read_skill` while Omarchy's guides need the guides group) that a routed agent has.

**Must not.** Match the owner's words against a group, or run a tool.

### `rustguides.py`

**Owns.** `Guides`: the guides for one configuration, for the prompt (`section`) and for `read_skill` and `os_skill`, and `RustGuides`, the same through `jarvis-tools` when `[tools] guides` is `rust` (`guides_for` chooses). The program reads every folder of guides, once per process, writes the list for the prompt and gives each part of a guide. Python tells it where the guides lie, whose Omarchy's must be, which tools are offered and what fills a guide's places, keeps what was read, and builds the schemas. Everything only reads: when the program is missing, ends, hangs or answers in another form, Python does it. The words and limits are in `contracts/skills.json`; `contracts/cases/skills.json` holds both sides to the same answers.

**Must not.** Take a plugin's text that the program does not mark as outside text, or read a guide again after the start.

### `osskills.py`

**Owns.** Omarchy's guides for agents (`/usr/share/omarchy/default/agents/skills/`): listed at start (real folders and Markdown files only, root's and writable by nobody else, each opened from `/` with no link followed; at most `MAX_CATALOG_CHARS` in all), shown in the prompt by Jarvis's own summary of each guide it knows (a crash is not diagnosed by voice; the app guide is for coding mode only), and read one file at a time, in parts, through the safe `os_skill` operation as `os_skill` origin text, each part with a read-only note after its wrapper (Jarvis's own word, which the guide's text cannot imitate) and, in part 1, a list of the file's headings.

**Must not.** Read a path the model wrote, follow a link, or treat the guides' commands as something Jarvis may run.

### `memory.py`

**Owns.** `Conversation`: the remembered turns and a summary of older ones, measured in estimated tokens against a budget (a message's tool calls counted with their arguments); with `memory_detail = "full"` a turn keeps its work, the tool calls and results between its request and reply as the model last read them, and the oldest work goes first when room runs short (`shed_work`); a turn that drew on outside text is kept as `<data>`; any other finished turn keeps the first `MAX_THOUGHT` characters of the thinking behind its reply, as a model that reads back replies without any answers without any too, and makes up what it should look up; the chat's conversation is saved 0600 in the state folder between sessions.

**Must not.** Decide what is trusted: the agent marks outside turns and keeps the mark while one is remembered.

## Operations and Spotify

### `spotify/ops.py`

**Owns.** `SpotifyOps`: the fourteen `spotify_*` operations (`spotify_seek` bound to its position, `spotify_resume` to a named device, and `spotify_library` to the song playing and, only with `spotify.playlist_changes` on, one of the owner's own or collaborative playlists, all in `prepare`; with it off the tool offers only `unlike` and a playlist change is refused in code; with it on, a request that is not the owner's own is refused unless `spotify.playlist_changes_by_others` is on), name matching (by spelling and by sound, `likeness`; a close hit gives way only to an item of the owner's that is more alike still; with nothing close on the first page the search widens (`_widened`: the title alone and the next page of title and artist when an artist is named, else the next pages; at most `WIDER_SEARCHES` more), and a hit still unlike the request (`_alike`: by the artist named, and like it by its name, its name with its artists, or, for a playlist, the request found inside its name) or by another artist is never played or queued (an artist asked for must be like the artist named; the owner's own library item too), nor several songs of an artist Spotify does not know: the failure names the closest hit, so the owner can be asked; a genre plays Spotify's own best playlist; after a play the player is read back (`_took`), the play sent once more when Spotify did not start it, and a second miss is a failure that names what plays instead; a device or playlist name said that fits two or more about equally well, such as "Bedroom 1" and "Bedroom 2" for "the bedroom", is asked about, never picked by list order), device handling, the library cache and its refresh thread (every `library_refresh_s`; after a refresh that failed or in which no part of the library loaded, a minute, then two, four and so on up to one period; with no login file it waits quietly and looks for the file once a minute; an expired login waits for the next period). A load in which every part failed is not asked again for a minute, whatever age a request allows. A song Jarvis queued is remembered for half an hour, or, once Spotify's own queue was read, only for the song's length (and a minute), so a song that has played can be queued again.

**Must not.** Call Spotify except through `spotify/api.py`. Tell the model a Spotify-written string as trusted.

### `spotify/api.py`

**Owns.** The Web API client: playback, search, library, devices; retries, rate limits (a `Retry-After` in seconds or as a date; a wait is capped at one hour, after which the next request goes out as a probe, and is told in seconds, minutes or hours).

**Must not.** Replay a request whose outcome is unknown (`UncertainOutcomeError`).

### `spotify/auth.py`

**Owns.** The PKCE login, the loopback-only callback, and `TokenStore` (file-locked refresh).

**Must not.** Use a client secret, or listen on anything but `127.0.0.1`.

### `spotify/rustspotify.py`

**Owns.** `RustSpotifyOps`: the same operations with `jarvis-tools` behind them, when `[tools] spotify` is `rust`
([ADR 0075](../adr/0075-spotify-moves-to-rust.md)). `spotify_ops` chooses, for the owner and for the accounts connected
to the server. It checks whose request may change a playlist, says how names sound, and keeps Spotify's limits and what
was queued lately, so both hold when the program ends.

**Must not.** Send again a command that the program had. Give a playlist change to the program before the check.

### `spotify/errors.py`

**Owns.** `SpotifyError` and friends, with the origin of their words.

**Must not.** Mark Spotify's own text as trusted.

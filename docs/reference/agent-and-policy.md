# Agent, policy and Spotify

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## Agent and policy

### `voiceagent.py`, `voicesetup.py`, `modelclient.py`

**Owns.** `VoiceAgent`: a spoken request handed to `jarvis-tools` over its private socket, and what the program says and asks while it works on it. `jarvis-agent` works the request out ([`host-rs/agent`](../../host-rs/README.md)); there is no agent in Python. `voicesetup.build` puts the voice service's parts together: the agent, the audit log, the tools that only a running voice service has (`voicetools.py`), the mode switch, the picture watch and the hint for speech to text. `modelclient.chosen_model` makes the client that loads the model, says whether it is ready and frees it.

**Must not.** Decide whether a call may run, or say whose words a request is by anything but how they were heard.

### `limits.py`

**Owns.** `Limits`: how much one request may do and how much of a conversation is kept, from a mode's settings, for the operations and the prompt that Python still makes for the tests.

**Must not.** Say more than the settings do.

### `hooks.py`

**Owns.** `Hooks`: everything a front end gives one request (speech, progress, the model's own lines about its work through `narrate`, steering, notices, PC-audio facts), and what it hears back: `Progress`, `Outcome`, `ContextUse`.

**Must not.** Hold state between requests.

### `summaries.py`

**Owns.** How finished work is written down for the model that summarizes it: each call and result on its own lines, how much of every result fits, how long a summary may be, and which answer is too short to be one. Every summary uses it: inside a request, after a Web reply and in Web's `/compact`.

**Must not.** Call the model.

### `host-rs/gate`

**Owns.** What a call may do, whoever chose to make it: policy, the serious refusals, the cap on actions in a window, and the audit of each, and the refusals for a side effect that outside text steered ([ADR 0042](../adr/0042-outside-text-steers-no-side-effect.md), after the serious refusals, the PC-audio grant and the owner's switch, for every channel): once outside text came into the request itself, a call is refused (`tool_rejected`, reason `not grounded in the owner's words` with the argument's name and the origin) when a part of one of its `targets` occurs in the outside text the request read (every result as the model read it, listings of the PC too; a `path` that a listing or a read printed is compared with all of it but the printed names, that file's own text and, in Jarvis's own folder, the text of the same project's files; once some text no longer fits, only what the owner named passes) and not in the owner's words, and a call named in `by_effect` (power, a volume level) is refused (reason `after outside text`) unless it does again what an earlier call of the tool ran before any outside text (the same action, each number the same argument's or one the owner said), or the owner said it themselves (every number as digits, with its sign, every word of each choice such as `shut_down`, and the name of each switch turned on such as `mute`), or, in the owner's own request, it turns Spotify's volume up or down by at most 30 points after a look at Spotify alone, whose text holds none of its numbers (`after_a_look`); a call with no arguments reads and is never refused. A `schedule_add` with action `do` (a request carried out later) runs after outside text when at least half its words are the owner's or it is the very call the request made before any outside text; otherwise it is refused as the page's (reason `not grounded in the owner's words`, argument `text`) when a word the owner did not say is in the outside text, else as nobody's (reason `after outside text`); a reminder keeps the target refusal alone. The target and effect refusals answer with a statement ("That came from a web page, not from you; say it yourself if you want it."), never a question; text the request only remembers starts neither. In the sandbox a `contained` operation counts as granted, and the operation sees the request as the owner's own for that call only ([ADR 0043](../adr/0043-sandbox-environment.md)). The audit's `tool_call` then carries `contained`. In the sandbox a request heard in PC audio, granted or not, may use only a `contained` operation or one of a few reads (`tool_denied`, reason `not available to PC audio in the sandbox`), read-only or not; an operation that `sends_out` is refused for a caller heard in PC audio (the sandbox's, or live's with no grant) once the turn holds private text ([ADR 0043](../adr/0043-sandbox-environment.md)). Once a tool result of an earlier session (`Origin.TRANSCRIPT`) was read, the gate holds a side-effect call with no string target (`memory_forget`, `schedule_cancel`) to the `by_effect` rule too.

The rules are in `host-rs/gate/src/decide.rs` and the lists of tools they name in `contracts/gate.json`. Not the gate's: what a call is (`serious`, `withheld`, `unsteered`), what an operation refuses itself once it may run (the owner-only rule among them), and writing the audit log. `gatewire.py` writes a request as the gate reads it, for what a sandbox and the tests ask.

**Must not.** Let a call run that policy refused, or ask anyone. It keeps nothing between calls.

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

**Owns.** The operations and the system prompt in Python, which only the tests put together now: they hold the Rust programs to both. The services use `voicesetup.py` and the programs.

**Must not.** Hold state of its own beyond the objects it returns.

### `personaprompt.py`

**Owns.** The persona's lines in the system prompt: `identity_line` opens it ("You are Jarvis, …") and `persona_block` puts the traits and form of address under the rules. For the browser chat (`via` `"web"`, whose tester writes the personality) the opening is the name alone and the personality follows as the user's description of how the assistant comes across, below every other rule, with a line saying that replies made under an earlier name or personality don't bind it.

**Must not.** Put the personality a browser tester wrote above the rules or present it as what the assistant is. Only the name (one line, at most 40 characters) opens the prompt.

### `prompts/core.md`, `prompts/voice.md`, `prompts/chat.md`

**Owns.** The shipped system prompt: what Jarvis does and how it acts (`core.md`), then how it replies, spoken (`voice.md`) or written in Markdown within the chat's reply budget (`chat.md`). `app.py` fills in the name, tone, skills and word budget. `voice.md` tells the model to look up only what the request asks for, to put one short line in a look-up's `progress` when a request takes several look-ups anyway, in its own words and style and never a page's words, and to search with `depth` thorough only when the owner asks it to look deeper (#120).

**Must not.** Be the only guard: boundaries are enforced in code, not in this prompt.

### `contracts/guides/*.md`, `skills.py`

**Owns.** Jarvis's skills: instructions for a kind of task, the shipped ones (web research, game look-ups) and the owner's own in `~/.config/jarvis/skills/` (the folder and each file theirs alone, no link followed, size-capped, read once per process; never readable or writable through the file operations; [ADR 0024](../adr/0024-owner-skills.md)), listed by name and description in the prompt (indented under its heading, a skill's `requires:` tools decide whether a channel lists it) and read, in parts when long, through the safe `read_skill` operation by `jarvis-tools`, with the shipped ones' folders, limits and model facts filled in from the owner's settings.

**Must not.** Read anything but the shipped skill files and the owner's skill folder, or widen what an operation may do.

### `plugins.py`

**Owns.** Skills from plugin marketplaces in the Claude Code format, as `plugin:skill` ([ADR 0027](../adr/0027-skill-plugins.md)): parses `marketplace.json` (folder, GitHub and https sources; pinned ones refused), reads only `skills/<name>/SKILL.md` from Jarvis's own `<data_dir>/plugins/` (no link followed, folders and files the owner's alone, size-capped, each plugin read from folders opened once, read once per process; a skill name two enabled marketplaces share is read from neither), puts the `always_on` skills of a channel in its prompt after the template between a heading and a closing line Jarvis writes, and lists the rest as `(third-party)`; `read_skill` gives a plugin skill as outside text (`plugin_skill`), under the same lines.

**Must not.** Read a plugin's hooks, commands, agents, MCP servers or scripts, read any other agent's plugins, or start anything.

### `host-rs/services/src/plugins/`

**Owns.** Git for plugins, for `jarvisctl plugins`, `update` and the doctor, with only the words, limits, settings and variables of `contracts/plugins.json`, and a limit of memory and of what Git may say: shallow https clones (50 MB cap, large files skipped where the host allows), updates cloned beside and swapped in, fast-forward only on the default branch (never pinned) to the newest commit that has waited `plugins.cooldown_days` since it was first seen (or was accepted by `jarvisctl plugins review`; both are in `<data_dir>/plugins/.seen.json`, the owner's alone, where a damaged record counts as empty), hooks off, no links written, no submodules, none of the owner's Git configuration; every change audited with the commits before and after and the files that changed; a held commit is audited and shown by `jarvisctl doctor`; `review` shows the skill text and marketplace file a waiting commit changes (as text, whatever the repository's attributes say), never run or given to the model, and `--accept COMMIT` is bound to the commit read; a commit pushed away is dropped, never used; nothing fetched while no plugin is enabled.

**Must not.** Run anything from a downloaded repository, fetch with no plugin enabled, give Git anything of the user's, or trust a commit's own date.

### `operationdata.py`, `offers.py`, `toolgroups.py`, `router.py`

**Owns.** The tool router ([ADR 0022](../adr/0022-tool-router.md)): every operation belongs to the group whose file in `contracts/operations/` defines it (`operationdata.py` reads them, `Operation.of` builds an operation from its definition, `offers.py` has which front end is offered it and in which order, and `toolgroups.py` the groups), with a one-line summary (where a group's tools differ by channel, a lead and a phrase per tool, so `ToolGroup.offering` names only what the offered tools do), and the core tools every request is offered. `Registry.groups()` and `tool_schemas(loaded)` give the groups present and the tools of the core plus the loaded groups in one fixed order. `router.py` has `use_tools`, which names the groups a request needs and changes nothing itself, and the toolbox of the system prompt (each group, its summary and tool names, and that skills are read with the core `read_skill` while Omarchy's guides need the guides group) that a routed agent has.

**Must not.** Match the owner's words against a group, or run a tool.

### `rustguides.py`

**Owns.** `Guides`: the guides for one configuration, for the prompt (`section`) and for `read_skill` and `os_skill`, by `jarvis-tools`. The program reads every folder of guides, once per process, writes the list for the prompt and gives each part of a guide. Python tells it where the guides lie, whose Omarchy's must be, which tools are offered and what fills a guide's places, keeps what was read, and builds the schemas. When the program is missing, ends, hangs or answers in another form, no guide is listed until it answers, and one asked for is not read. The words and limits are in `contracts/skills.json`.

**Must not.** Take a plugin's text that the program does not mark as outside text, or read a guide again after the start.

### `osskills.py`

**Owns.** Omarchy's guides for agents (`/usr/share/omarchy/default/agents/skills/`): which of them fit a channel, and the operation `os_skill`. The program lists them at the start (real folders and Markdown files only, root's and writable by nobody else, each opened from `/` with no link followed; at most the catalog's size of `contracts/skills.json` in all), shown in the prompt by Jarvis's own summary of each guide it knows (a crash is not diagnosed by voice; the app guide is for coding mode only), and read one file at a time, in parts, through the safe `os_skill` operation as `os_skill` origin text, each part with a read-only note after its wrapper (Jarvis's own word, which the guide's text cannot imitate) and, in part 1, a list of the file's headings.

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

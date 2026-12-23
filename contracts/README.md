# Contracts

What the terminal client, the server and the web page must agree on. Each fact is written here once, and each side
that needs it reads it ([ADR 0068](../docs/adr/0068-one-contract-folder.md)).

| File | Holds |
|---|---|
| `limits.json` | How large and how long things may be, which fields a computer’s model call may have, by the type each must be, how many chat sockets there are and for how long, how long a client may be silent while it is listened to, and how long who hears a reply waits for its next words. Where a name has a unit, it says so, such as `bytes`, `characters` or `_s` for seconds. |
| `choices.json` | The values each option may have, in order, most with the label shown. |
| `texts.json` | Sentences that more than one side says, or that one side recognizes when the other says it. Installed clients compare some of them, so reword one only if it is acceptable that an older client no longer recognizes it. |
| `errors.json` | The error numbers an editor gets over ACP. |
| `audit.json` | How the audit log is written: the name of the time and the one older clients gave it, the fields that hold words (`privacy.audit_text = "digest"` keeps only their length and SHA-256), how large a log gets, how many older ones stay, and the longest wait for its lock. |
| `commands.json` | The slash commands: what each does in a few words, and the client's menu in order. |
| `patterns.json` | How the text of some values must look, whole, as regular expressions that every language can run. |
| `document.json` | What the document tools take out of a file: `values`, the shape of each field, `labels`, the words that name a date of birth or a record number, and `before_label`, what may stand before one in a cell. Both are matched without regard to capitals, after characters of `unseen` are left out and those of `dashes` made one. `written` lists the attributes of Word and Excel in which people write, by element. |
| `masks.json` | What is masked wherever text is kept or shown: `secrets`, `password_input` (how `sudo` is told to read a password), and `set_up`, what names how Jarvis is set up. `{space}` in a pattern stands for `space`, white space in every language, and `{line_space}` for the same without a line break. The case of letters outside ASCII never counts. Of a match, the groups `before` and `after` stay. Four patterns are only a first look, and code decides. A `key_id` counts with a digit in it; without one, only in capitals that do not go on from another. A `jwt` needs the group `signed`. A `value` like `no_secret` ("None") stays. A `token_or_word` can be the end of an ordinary word ("risk-assessment"): after `_`, `-` or a digit it needs a digit to count, and after a letter it counts only with a run of `token_run` small letters, capitals and digits together, or of `long_token_run` digits and one of the others. Where `word_ends` matches before it, as after a terminal's colour, no word goes on. `unseen` is what a reader does not see, and is taken out before the text is masked; where it stood between a letter, digit, `_` or `-` and what `key_begins` matches, a space takes its place, or the key would look like the end of that word. Of a command of `sudo`, the first `longest` characters are split into words. `named_cut` goes first: it drops an ESC between a secret's name and its `=`, which `unseen` would take away together as a terminal's `ESC =`. The joiners U+200C and U+200D and the tag characters of flags are left on purpose: words of some languages and emoji need them, though one inside a key hides it. The patterns of `set_up` look around a match, so in Rust they need `fancy-regex`. |
| `voices.json` | The voices Jarvis can speak with: Kokoro’s and BlueTTS’s with what each sounds like, which one `female` and `male` mean, how many a blend may have, and the words for the user’s own voices. A voice of the user’s own may not take the name of one of BlueTTS’s. |
| `doctor.json` | What `jarvisctl doctor` looks for (the programs Jarvis runs, where a browser may lie, the protocol of each Rust program, the model's efforts, least first) and every check, fix and note it says. The names in `programs` are the programs, each number the protocol both ends must speak. |
| `models.json` | The model files Jarvis loads: `known` by role with the sha256 of their release, its licence, its size and its place in the data folder; the files each engine's `voices` need; and the `singer` with every file of its runner. |
| `languages.json` | The languages Jarvis hears, by speech model (`whisper` with their names, `others` that only another model hears, `models`, and how a GGUF file is told: by its name, else by the architecture in it), those it speaks (`spoken`: the name of each, its voice in espeak-ng and the words that name it), and why one cannot be added or taken away. |
| `calculator.json` | How large a sum may be, and why one is not worked out, in the words of the calculator (`cases/sums.json` holds its answers and reasons). |
| `memory_tools.json` | What the memory tools, `remember`, `set_persona` and `set_owner_details` say. Under `notes` and `persona` also how long a note or a style may be, how many notes are kept and how long a change waits for the file (`cases/notes.json` and `cases/persona.json` hold what a change must do). |
| `memory.json` | What long-term memory goes by: the `tables` of its file, their `version` and the `tokenizer` of its index, how many memories a search reaches, how many days of use are kept, the longest wait for the file, `ranking` (how much is read, and when a memory bears on a request or is close to another), `grammar`, the words of each language that say nothing about what a text is about, as the index keeps them (lower case, no accents; English always counts, another language only when replies are in it), and `secret`, the shape of a long key and how many digits a card number has, how it begins and in what groups one is written. |
| `session_search.json` | The search of earlier sessions (`search_transcripts`): how much it reads and shows, why it refuses, and the words of its answers. |
| `messages.json` | What the server, the page and the terminal client send each other, by channel: for each message the fields it always has and the ones it may have, each with an example whose JSON kind is its type. An example of `null` may be a number. Every event of a run but `audio` and `ping` also has its number, `seq`. |
| `engine.json` | What the engine's process and the program that runs it send each other, in the form of `messages.json`. `call` and `turn` may be null. `decisions` names what the engine decides by itself and what of each the audit log keeps. [Its README](../cli-rs/process/README.md) says what each message means. |
| `operations/` | What each operation of the host is, one file for each tool group: what the model is told of it, its arguments, how it is treated, and its words for Jarvis Web. `index.json` has their order and who asks. [How to write one](#operations) is below. |
| `catalog.json` | The tools the terminal client offers the model, with their descriptions and arguments. |
| `callers.json` | What the people in a call may have the terminal client do ([ADR 0078](../docs/adr/0078-callers-talk-to-the-terminal-client.md)): the `tools` of the catalog that are theirs with each argument they may use (`true`, or its only values), the arguments and values that are `withheld`, other `descriptions` for those tools, and every tool that is `refused`. A test fails when a tool, or an argument of theirs, is on neither side. The client and the server's Spotify route keep to it and refuse what is not listed. `refusal`, `failed` and `done` are what the model reads in place of an answer that would tell of the user's account, player or queue. `running` names the file in the runtime folder that the client holds locked while the mode runs, so that the voice service on the same PC can tell. |
| `help.json` | The terminal client's commands, help text and settings names. |
| `replies.json` | What Jarvis's own answers are checked for. By the engine and in Python: the words that the result of a call begins with when it did not work (`failed_call`), what is said of one that may have taken effect (`uncertain_call`) and of a fault in Jarvis itself (`defect`), the stock interjections before one (`openers`), and as regular expressions a stock offer of more help after one (`offer`). What a call is answered in Jarvis's own words (`calls`) and how a request ends without an answer, or before it (`endings`; `mark` is left in the conversation of a stopped one) are said by Python and `host-rs/agent`. In Python so far: the claim that a program is open or running (`program_state`; a match with the group `then` does not count) and a question about what was meant (`asked_meant`). They are matched without regard to case, and never against what the user says. |
| `logs.json` | What a log line of any program holds: its fields, levels and outcomes, how a code and an error of Python look, every event with what it means, the reasons of a refusal that may be named (`reasons`), and how the files are named, limited and cleaned up. |
| `model_server.json` | What Python and Rust share about the model server: what the user is told when it gives no answer (`said`), what the audit log keeps of that (`failed`), and the first words of a reply that are made a little less likely (`openers`). |
| `web.json` | What the web tools of the host share: the services and limits, the words of each answer and failure, how much of what was found is told and kept (`answers`), the signs of a verification screen, what may go out with a search, a place or an address, how many given addresses a chat keeps, the tables of countries, regions and weather, in `lookups` what a signed-in computer may ask the web for, in `leaves` which tool sends what to the web, for the filters, and in `public_code` the hosts that builds read from. |
| `spotify.json` | What Python and Rust share about Spotify: its addresses, what a login asks for, every limit and wait, and the words of each answer and failure. |
| `settings.json` | Every setting of the host: its type, default, limits, further rules and what it does, with the words of each error ([ADR 0081](../docs/adr/0081-one-definition-of-the-settings.md)). Rust reads `config.toml` by it. The Python models have the same rules for one more release, and a test compares them. |
| `jarvisctl.json` | What `jarvisctl` takes on its command line, and its help: every command, action and option. It also holds what `status` says without a model and what bare `jarvisctl` says, the settings commands (`shown`), `pause`, `resume` and `hush`, `unload`, `webchat`, what `archive` writes, which commands the sandbox refuses, and which have no answer for an agent. Python builds its parser from it, and `host-rs/ctl` writes the help pages from it. |
| `accounts.json` | The tables of the files with the accounts of Jarvis Web: who may enter, what each used, their consent, computers, artifacts and sites, and the columns that a file of an earlier release may lack. Python and Rust make them from it. |
| `page.json` | Each file of Jarvis Web's page with its type, what the page and a hosted site may do in a browser, and which terms of use are in force. |
| `sign_in.json` | The providers people sign in with at Jarvis Web: their addresses, what is asked of them and what they are told. |
| `kept.json` | What the host keeps in its state folder: what `jarvisctl forget --everything` deletes, in order, what it leaves and why, and what it says. A new file in that folder goes into one of the two lists. |
| `services.json` | What the host writes for systemd and Strata: the lines of each user unit, the numbers of the model server's profile, and the words of each refusal. `{name}` is filled in, and a line that is only `{name}` stands for a block of lines. Python and Rust both write from it. |
| `plugins.json` | How the plugins are fetched, the same in Python and in Rust: what Git is told on every call and may inherit, the limits, what of a plugin is never used, which letters print as nothing, and all that `jarvisctl plugins`, the update and the doctor say. |
| `programs.json` | The Rust programs of `host-rs/`, the files and folders they are built from, and which names inside those folders are left out. An installed Jarvis reads the new version's list before it updates, so the form of this file can only change in two steps. |
| `updates.json` | What Python and Rust share about updates: where the builds of the Rust programs are published and by which workflow, their limits, and the words of each failure. An installed Jarvis updates itself with what it has, so the addresses and names stay as they are. |
| `media.json` | What Python and Rust share about downloading and watching videos: the limits, and the words of each answer and failure. |
| `desktop.json` | What Python and Rust share about the desktop: the limits, how a game's window and a program's entry are told, and the words of the window list, of a screenshot, of what is opened, and of what is done to a window, the volume, the media players and the power. |
| `about.json` | What Python and Rust share about what Jarvis says of itself: every sentence, the limits of a settings file that is read, and which names of a setting say that it holds a secret. |
| `prompt.json` | The sentences of the system prompt around its templates: who Jarvis is, what its tools can do, what it hears, how it writes numbers, its toolbox, the user's own instructions, the notes after the prompt (`notes`, `earlier`), what it is told of a call that was cut or came with others (`calls`), and what Jarvis says about its own work in each language (`status`). `rules` differ between the PC and the web. `{name}` is filled in. |
| `prompts/` | The templates of the system prompt: `core` for every front end, one for each channel and answer length, and `coding`; those with `-web` are Jarvis Web's. A line that begins `- [[tool]] ` is there only while that tool is offered. |
| `skills.json` | What Python and Rust share about the guides the model reads: their limits, which of Jarvis's own are for the web only, what is said of Omarchy's, and the words of the prompt's list, of each part and of why a file is left out. |
| `processes.json` | What Python and Rust share about running programs: the limits, the words of a spoken name that name no program, what is never stopped and why (`programs` by name, `beginnings` by how a name begins, `units` by systemd unit, `rules` for what a process is), and the words of the lists and of a stop that is not made. `stats` and `watch` hold the limits of `pc_stats` and of a look of a watch, with how long each part is waited for. |
| `pages.json` | The pages that others see of a shared artifact, line by line. Each server fills in the names in braces once, with text it has already made safe. `document` is what an HTML artifact may do in its frame, with the hashes of the scripts that may run and the tags that are left out. |
| `acp.json` | What Jarvis is to a coding app (`jarvisctl acp`), the same in Python and in Rust: the limits and waits, the types of pictures, and the words it says by itself: refusals, errors, and the lines for each call and for a long answer. |
| `files.json` | What Python and Rust share about the user's files: the names that stay shut, what the sandbox opens, the limits, and the words of each answer and refusal. |
| `gate.json` | What decides whether a tool call may run: the lists of tools a rule is about, where text may come from (`origins`), how long a value must be to be compared and how much outside text a request keeps, and the reason and the words of each refusal. |
| `serious.json` | Which shell commands are serious, by the names of programs and their options, and why, in words. |
| `schedule.json` | What Python and Rust share about reminders and scheduled requests: the limits, how late is too late, and the words for a time, for a job that came late and for what is wrong with a time. |
| `filters/` | What nobody but the owner may use web access for, one file each ([ADR 0079](../docs/adr/0079-two-uses-the-web-is-refused-for.md)): what the filter refuses, what stays allowed, what is said on a refusal, whether it is about people being hurt, whether it has a switch, and its cases. `host-rs/filter` has every file of the folder built in, so a new filter is a new file, with a link to it for Python (`contract.py`). The model reads `refuses` and `allows`: measure a change with `tools/filter_bench.py`. |
| `coding.json` | The sandbox of a command in a project folder: what it shows, what in a git folder is for reading only, the network fence, how a command goes on in the background, and the words for all of it. |
| `shell.json` | How a shell command is run and what is said of it: the programs around it, where it finds its own, and the words of each end. |
| `guides/` | `system.md`, the text the terminal client's prompt begins with, `callers.md`, all that it reads when the people in a call ask, and the guides the server gives the model, one of them also the client's. |
| `sandbox/` | Of the sandbox a web chat works in: the defaults of Git, its hosts, and in `view.json` which of the PC's programs, libraries and shared files it shows. |
| `cases/` | Inputs with the answer each side that has the rule must give, for rules that more than one language has to run. `cases/agent/` holds whole requests: the replies of a scripted model and the results of its tools, then what must have run, what the user reads and what the chat keeps. Where Python still answers otherwise, `python` says how and which side wins. |

How each side reads them:

- **Rust:** the crate `cli-rs/contracts` embeds the files the client needs.
  `LIMITS.at("message").at("characters").whole()` is read while the client is compiled, so a name that is missing is a build error.
  Of `host-rs/`, `acp` reads `acp.json`, `errors.json` and `doctor.json`, `web` `web.json`, `limits.json` and `texts.json` among others, `tools-web` `web.json`, `tools-spotify` `spotify.json` and `texts.json`, `tools-media` `media.json` and
  `files.json`, `tools-pc` `files.json`, `serious.json`, `shell.json` and `coding.json`, `tools-about` `about.json`, `tools-desktop` `desktop.json`, `tools` through `cli-rs/documents` `document.json`, `tools-processes` `processes.json`, `tools-memory` `memory_tools.json`, `languages.json` and `session_search.json`, `tools-guides` `skills.json` and `guides/`, `gate` `gate.json`, `schedule` `schedule.json`, `settings` `settings.json`, `voices.json` and `languages.json`,
  `accounts` `accounts.json` and `patterns.json`, `line` `jarvisctl.json`, `ctl` `kept.json`, `doctor.json` and `models.json`, `serving` `page.json`, `sign_in.json`, `accounts.json`, `limits.json` and `prompt.json` among others, `filter` the folder `filters/`, `model` `model_server.json` and `texts.json`, `reports` and `tools-artifacts` `limits.json`, `choices.json` and `texts.json`, and `services` `services.json`, `updates.json` and `plugins.json`. The programs of `host-rs/` carry
  a digest of this folder without `cases/` and this file, so any other change here asks for a new build of them.
- **Python:** `jarvis/contract.py` reads them once at import: `contract.LIMITS["message"]["characters"]`.
  The folder `contracts` beside it holds a link to each JSON file that `contract.py` reads. A new one needs its
  link. Jarvis's own guides and the templates of `prompts/` are read through their links in `jarvis/prompts/`.
- **The page:** `import { message } from "@contracts/limits.json"`. Types come from the file, too. A list whose
  values make a type is an object, because TypeScript keeps only the names of an object.

## Operations

A file of `operations/` holds the `summary` of its group, `parts` where a summary names only what is there, and
its `operations` by name. One operation has:

- `description` and `parameters`, the JSON schema, both as the model gets them;
- `summary`, what the call does in a few words: `{path|that folder}` is its argument `path`, or "that folder" when it
  has none. One that has to work something out stays in the code;
- the fields of `Operation` (`packages/jarvis/src/jarvis/operations.py`) that are not their default, such as
  `side_effect`, `targets`, `clamped` or `contained`. `prepares` says that it finds what a request names before it runs;
- `offered`, who has it: only the `channel` "voice" or "chat", `only_to` or `not_to` some front ends, `when` all of the
  named flags hold, and `always` for how Jarvis answers, which nobody can switch off. Without it everyone has it. One of
  the whole file holds for each operation that has none of its own;
- `web`, for Jarvis Web: another `description` or `more` behind it, changed `properties` of the schema (null takes one
  away), other descriptions of single `arguments`, and `brief` when the rest have none.

A name in braces is filled in by the code that builds the operation. With dots it is a value of another contract:
`{schedule.repeats}`. A text that is nothing but such a name becomes the value itself, a number or a list, and
`{*names}` puts each item of a list into another. `"$when": "flag"` keeps an argument for when `flag` is given as true,
`"!flag"` for when it is not. Within a list, `{"$when": "flag", "$say": "…"}` does the same for one item, and a
`description` may be such a list, whose pieces are joined. A name that is missing or that nobody asked for is an error.

`name@web` is the same tool with another definition for Jarvis Web.

`index.json` has the `groups` in their order, the `fronts` with the channel of each, what each of the `flags` means, what
`[boundaries.classes]` may name although nobody here is offered it (`classes`: the tools that need one of its `flags`, and `names`), how
much the model can write in one `answer`, the arguments the agent itself adds to a look-up, what the web's engine does itself (`web`), and the `order` in which the
model gets the tools. Its cached prompt begins with them, so a new tool goes where it belongs and moves no other.

`tests/test_contract_copies.py` fails when code names a constant with the number of one of these limits and a word of
its name, writes out a whole list of two or more options, or repeats a sentence. A constant that has the same number
for another reason goes on its list, with what it is.

After a change, rebuild the page (`bun run --cwd webchat-ui build`) and run the tests of all three. The model reads
`catalog.json` and the guides, so a change there needs the tool benchmark first.

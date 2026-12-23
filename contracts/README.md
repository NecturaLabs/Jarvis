# Contracts

What the terminal client, the server and the web page must agree on. Each fact is written here once, and each side
that needs it reads it ([ADR 0068](../docs/adr/0068-one-contract-folder.md)).

| File | Holds |
|---|---|
| `limits.json` | How large and how long things may be, which fields a computer’s model call may have, by the type each must be, and how many chat sockets there are and for how long. Where a name has a unit, it says so, such as `bytes`, `characters` or `_s` for seconds. |
| `choices.json` | The values each option may have, in order, most with the label shown. |
| `texts.json` | Sentences that more than one side says, or that one side recognizes when the other says it. Installed clients compare some of them, so reword one only if it is acceptable that an older client no longer recognizes it. |
| `errors.json` | The error numbers an editor gets over ACP. |
| `audit.json` | How the audit log is written: the name of the time and the one older clients gave it, the fields that hold words (`privacy.audit_text = "digest"` keeps only their length and SHA-256), how large a log gets, how many older ones stay, and the longest wait for its lock. |
| `commands.json` | The slash commands: what each does in a few words, and the client's menu in order. |
| `patterns.json` | How the text of some values must look, whole, as regular expressions that every language can run. |
| `masks.json` | What is masked wherever text is kept or shown: `secrets`, `password_input` (how `sudo` is told to read a password), and `set_up`, what names how Jarvis is set up. `{space}` in a pattern stands for `space`, white space in every language, and `{line_space}` for the same without a line break. The case of letters outside ASCII never counts. Of a match, the groups `before` and `after` stay. Four patterns are only a first look, and code decides. A `key_id` counts with a digit in it; without one, only in capitals that do not go on from another. A `jwt` needs the group `signed`. A `value` like `no_secret` ("None") stays. A `token_or_word` can be the end of an ordinary word ("risk-assessment"): after `_`, `-` or a digit it needs a digit to count, and after a letter it counts only with a run of `token_run` small letters, capitals and digits together, or of `long_token_run` digits and one of the others. Where `word_ends` matches before it, as after a terminal's colour, no word goes on. `unseen` is what a reader does not see, and is taken out before the text is masked; where it stood between a letter, digit, `_` or `-` and what `key_begins` matches, a space takes its place, or the key would look like the end of that word. Of a command of `sudo`, the first `longest` characters are split into words. `named_cut` goes first: it drops an ESC between a secret's name and its `=`, which `unseen` would take away together as a terminal's `ESC =`. The joiners U+200C and U+200D and the tag characters of flags are left on purpose: words of some languages and emoji need them, though one inside a key hides it. The patterns of `set_up` look around a match, so in Rust they need `fancy-regex`. |
| `memory.json` | What long-term memory goes by: the `tables` of its file, their `version` and the `tokenizer` of its index, how many memories a search reaches, how many days of use are kept, the longest wait for the file, `ranking` (how much is read, and when a memory bears on a request or is close to another), `grammar`, the words of each language that say nothing about what a text is about, as the index keeps them (lower case, no accents; English always counts, another language only when replies are in it), and `secret`, the shape of a long key and how many digits a card number has, how it begins and in what groups one is written. |
| `messages.json` | What the server, the page and the terminal client send each other, by channel: for each message the fields it always has and the ones it may have, each with an example whose JSON kind is its type. An example of `null` may be a number. Every event of a run but `audio` and `ping` also has its number, `seq`. |
| `engine.json` | What the engine's process and the program that runs it send each other, in the form of `messages.json`. `call` and `turn` may be null. [Its README](../cli-rs/process/README.md) says what each message means. |
| `catalog.json` | The tools the terminal client offers the model, with their descriptions and arguments. |
| `callers.json` | What the people in a call may have the terminal client do ([ADR 0078](../docs/adr/0078-callers-talk-to-the-terminal-client.md)): the `tools` of the catalog that are theirs with each argument they may use (`true`, or its only values), the arguments and values that are `withheld`, other `descriptions` for those tools, and every tool that is `refused`. A test fails when a tool, or an argument of theirs, is on neither side. The client and the server's Spotify route keep to it and refuse what is not listed. `refusal`, `failed` and `done` are what the model reads in place of an answer that would tell of the user's account, player or queue. `running` names the file in the runtime folder that the client holds locked while the mode runs, so that the voice service on the same PC can tell. |
| `help.json` | The terminal client's commands, help text and settings names. |
| `replies.json` | What Jarvis's own answers are checked for. By the engine and in Python: the words that the result of a call begins with when it did not work (`failed_call`), the stock interjections before one (`openers`), and as regular expressions a stock offer of more help after one (`offer`). In Python so far: the claim that a program is open or running (`program_state`; a match with the group `then` does not count) and a question about what was meant (`asked_meant`). They are matched without regard to case, and never against what the user says. |
| `logs.json` | What a log line of any program holds: its fields, levels and outcomes, how a code and an error of Python look, and every event with what it means. |
| `web.json` | What the web tools of the host share: the services and limits, the words for each failure, and the tables of countries, regions and weather. |
| `spotify.json` | What Python and Rust share about Spotify: its addresses, what a login asks for, every limit and wait, and the words of each answer and failure. |
| `settings.json` | Every setting of the host: its type, default, limits, further rules and what it does, with the words of each error ([ADR 0081](../docs/adr/0081-one-definition-of-the-settings.md)). Rust reads `config.toml` by it. The Python models have the same rules for one more release, and a test compares them. |
| `jarvisctl.json` | What `jarvisctl` takes on its command line, and its help: every command, action and option. It also holds what `status` says without a model and what bare `jarvisctl` says, `speed`, `pc-audio` and `wake` without a value, `pause`, `resume` and `hush`, `unload`, what `archive` writes, which commands the sandbox refuses, and which have no answer for an agent. Python builds its parser from it, and `host-rs/ctl` writes the help pages from it. |
| `kept.json` | What the host keeps in its state folder: what `jarvisctl forget --everything` deletes, in order, what it leaves and why, and what it says. A new file in that folder goes into one of the two lists. |
| `services.json` | What the host writes for systemd and Strata: the lines of each user unit, the numbers of the model server's profile, and the words of each refusal. `{name}` is filled in, and a line that is only `{name}` stands for a block of lines. Python and Rust both write from it. |
| `programs.json` | The Rust programs of `host-rs/`, the files and folders they are built from, and which names inside those folders are left out. An installed Jarvis reads the new version's list before it updates, so the form of this file can only change in two steps. |
| `media.json` | What Python and Rust share about downloading and watching videos: the limits, and the words of each answer and failure. |
| `desktop.json` | What Python and Rust share about the desktop: the limits, how a game's window and a program's entry are told, and the words of the window list, of a screenshot, of what is opened, and of what is done to a window, the volume, the media players and the power. |
| `pages.json` | The pages that others see of a shared artifact, line by line. Each server fills in the names in braces once, with text it has already made safe. `document` is what an HTML artifact may do in its frame, with the hashes of the scripts that may run and the tags that are left out. |
| `files.json` | What Python and Rust share about the user's files: the names that stay shut, the limits, and the words of each answer and refusal. |
| `serious.json` | Which shell commands are serious, by the names of programs and their options, and why, in words. |
| `schedule.json` | What Python and Rust share about reminders and scheduled requests: the limits, how late is too late, and the words for a time, for a job that came late and for what is wrong with a time. |
| `filters/` | What nobody but the owner may use web access for, one file each ([ADR 0079](../docs/adr/0079-two-uses-the-web-is-refused-for.md)): what the filter refuses, what stays allowed, what is said on a refusal, whether it has a switch, and its cases. `host-rs/filter` has every file of the folder built in, so a new filter is a new file, with a link to it for Python (`contract.py`). The model reads `refuses` and `allows`: measure a change with `tools/filter_bench.py`. |
| `coding.json` | The sandbox of a command in a project folder: what it shows, what in a git folder is for reading only, the network fence, how a command goes on in the background, and the words for all of it. |
| `shell.json` | How a shell command is run and what is said of it: the programs around it, where it finds its own, and the words of each end. |
| `guides/` | `system.md`, the text the terminal client's prompt begins with, `callers.md`, all that it reads when the people in a call ask, and the guides that both the client and the server give the model. |
| `sandbox/` | Of the sandbox a web chat works in: the defaults of Git, its hosts, and in `view.json` which of the PC's programs, libraries and shared files it shows. |
| `cases/` | Inputs with the answer each side that has the rule must give, for rules that more than one language has to run. `cases/agent/` holds whole requests: the replies of a scripted model and the results of its tools, then what must have run, what the user reads and what the chat keeps. Where Python still answers otherwise, `python` says how and which side wins. |

How each side reads them:

- **Rust:** the crate `cli-rs/contracts` embeds the files the client needs.
  `LIMITS.at("message").at("characters").whole()` is read while the client is compiled, so a name that is missing is a build error.
  Of `host-rs/`, `tools-web` reads `web.json`, `tools-spotify` `spotify.json`, `tools-media` `media.json` and
  `files.json`, `tools-pc` `files.json`, `serious.json`, `shell.json` and `coding.json`, `tools-desktop` `desktop.json`, `schedule` `schedule.json`, `settings` `settings.json`,
  `ctl` `jarvisctl.json` and `kept.json`, `filter` the folder `filters/`, `reports` and `tools-artifacts` `limits.json`, `choices.json` and `texts.json`, and `services` `services.json`. The programs of `host-rs/` carry
  a digest of this folder without `cases/` and this file, so any other change here asks for a new build of them.
- **Python:** `jarvis/contract.py` reads them once at import: `contract.LIMITS["message"]["characters"]`.
  The folder `contracts` beside it holds a link to each JSON file that `contract.py` reads. A new one needs its
  link. The security guide is read as a skill, through its link in `jarvis/prompts/skills/`.
- **The page:** `import { message } from "@contracts/limits.json"`. Types come from the file, too. A list whose
  values make a type is an object, because TypeScript keeps only the names of an object.

`tests/test_contract_copies.py` fails when code names a constant with the number of one of these limits and a word of
its name, writes out a whole list of two or more options, or repeats a sentence. A constant that has the same number
for another reason goes on its list, with what it is.

After a change, rebuild the page (`bun run --cwd webchat-ui build`) and run the tests of all three. The model reads
`catalog.json` and the guides, so a change there needs the tool benchmark first.

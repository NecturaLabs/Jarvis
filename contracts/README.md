# Contracts

What the terminal client, the server and the web page must agree on. Each fact is written here once, and each side
that needs it reads it ([ADR 0068](../docs/adr/0068-one-contract-folder.md)).

| File | Holds |
|---|---|
| `limits.json` | How large and how long things may be. Where a name has a unit, it says so, such as `bytes`, `characters` or `_s` for seconds. |
| `choices.json` | The values each option may have, in order, most with the label shown. |
| `texts.json` | Sentences that more than one side says, or that one side recognizes when the other says it. Installed clients compare some of them, so reword one only if it is acceptable that an older client no longer recognizes it. |
| `errors.json` | The error numbers an editor gets over ACP. |
| `audit.json` | How the audit log is written: the name of the time and the one older clients gave it, the fields that hold words (`privacy.audit_text = "digest"` keeps only their length and SHA-256), how large a log gets, how many older ones stay, and the longest wait for its lock. |
| `commands.json` | The slash commands: what each does in a few words, and the client's menu in order. |
| `patterns.json` | How the text of some values must look, whole, as regular expressions that every language can run. |
| `masks.json` | What is masked wherever text is kept or shown: `secrets`, `password_input` (how `sudo` is told to read a password), and `set_up`, what names how Jarvis is set up. `{space}` in a pattern stands for `space`, white space in every language, and `{line_space}` for the same without a line break. The case of letters outside ASCII never counts. Of a match, the groups `before` and `after` stay. Four patterns are only a first look, and code decides: `small_key_id` needs a digit, `jwt` the group `signed`, a `value` like `no_secret` ("None") stays, and `token_or_word` can be the end of an ordinary word ("risk-assessment"): after a letter, digit, `_` or `-` it counts only with a run of `token_run` letters and digits of two kinds, unless a terminal's `colour` ends there. `unseen` is what a reader does not see, and is taken out before the text is masked. The joiners U+200C and U+200D and the tag characters of flags are left on purpose: words of some languages and emoji need them, though one inside a key hides it. The patterns of `set_up` look around a match, so in Rust they need `fancy-regex`. |
| `memory.json` | What long-term memory goes by: how many memories a search reaches, how many days of use are kept, the longest wait for the file, `grammar`, the words of each language that say nothing about what a text is about, as the index keeps them (lower case, no accents; English always counts, another language only when replies are in it), and `secret`, the shape of a long key and how many digits a card number has, how it begins and in what groups one is written. |
| `messages.json` | What the server, the page and the terminal client send each other, by channel: for each message the fields it always has and the ones it may have, each with an example whose JSON kind is its type. An example of `null` may be a number. Every event of a run but `audio` and `ping` also has its number, `seq`. |
| `engine.json` | What the engine's process and the program that runs it send each other, in the form of `messages.json`. `call` and `turn` may be null. [Its README](../cli-rs/process/README.md) says what each message means. |
| `catalog.json` | The tools the terminal client offers the model, with their descriptions and arguments. |
| `help.json` | The terminal client's commands, help text and settings names. |
| `replies.json` | What Jarvis's own answers are checked for. By the engine and in Python: the words that the result of a call begins with when it did not work (`failed_call`), the stock interjections before one (`openers`), and as regular expressions a stock offer of more help after one (`offer`). In Python so far: the claim that a program is open or running (`program_state`; a match with the group `then` does not count) and a question about what was meant (`asked_meant`). They are matched without regard to case, and never against what the user says. |
| `logs.json` | What a log line of any program holds: its fields, levels and outcomes, how a code looks, and every event with what it means. |
| `web.json` | What the web tools of the host share: the services and limits, the words for each failure, and the tables of countries, regions and weather. |
| `spotify.json` | What Python and Rust share about Spotify: its addresses, what a login asks for, every limit and wait, and the words of each answer and failure. |
| `programs.json` | The Rust programs of `host-rs/`, the files and folders they are built from, and which names inside those folders are left out. An installed Jarvis reads the new version's list before it updates, so the form of this file can only change in two steps. |
| `media.json` | What Python and Rust share about downloading and watching videos: the limits, and the words of each answer and failure. |
| `files.json` | Why a file of the user's is not read, in the words of every tool that opens one. |
| `guides/` | `system.md`, the text the terminal client's prompt begins with, and the guides that both the client and the server give the model. |
| `cases/` | Inputs with the answer each side that has the rule must give, for rules that more than one language has to run. `cases/agent/` holds whole requests: the replies of a scripted model and the results of its tools, then what must have run, what the user reads and what the chat keeps. Where Python still answers otherwise, `python` says how and which side wins. |

How each side reads them:

- **Rust:** the crate `cli-rs/contracts` embeds the files the client needs.
  `LIMITS.at("message").at("characters").whole()` is read while the client is compiled, so a name that is missing is a build error.
  Of `host-rs/`, `tools-web` reads `web.json`, `tools-spotify` `spotify.json`, and `tools-media` `media.json` and
  `files.json`. The programs of `host-rs/` carry a digest of this folder without `cases/` and this file, so any other change here
  asks for a new build of them.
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

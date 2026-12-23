# ADR: One Rust store holds long-term memory, and Python asks it

**Status:** accepted; amended 2026-12-23: notes, style and details follow the same setting
**Date:** 2026-12-22
**Amends:** [ADR 0040](0040-long-term-memory.md)

## Context and problem statement

Two programs read and change the long-term memory file: `jarvis/longterm/store.py` in Python (1,114 lines) and
`cli-rs/src/memory.rs` in the terminal client (664 lines). The format is the same, the rules are not. With Spanish as the
language of replies, a search for "el perro de la casa" puts another memory first in each. The two also refuse
secrets by different rules, and only Python can save, recall or make the file.

The Python host is being moved to Rust and deleted. Until then Python code uses the store in three places: the voice
service (a recall before every request, and the tools the model calls), `jarvisctl memory`, and the memories page of
Jarvis Web. With the voice on the Rust engine these tools still run in Python.

Measured on 2026-12-22 on a busy PC, with invented memories:

| | |
|---|---|
| Python, recall for a voice request, median with 200, 2,000 and 20,000 memories | 1.0, 1.2 and 2.0 ms |
| Python, search, the same sizes | 1.1, 1.9 and 3.5 ms |
| Python, importing the store in a new process (Python alone: 12 ms) | 89 ms |
| The client, one whole `jarvis memory search` with 2,000 memories | 5.6 ms |
| Asking the running `jarvis-tools` for the time, median and 95th percentile | 0.06 and 0.25 ms |
| Starting `jarvis-tools` with its first call | 6 to 12 ms, once 64 ms |
| A Rust function called inside Python through PyO3 (measured for the plan) | 0.001 to 0.005 ms, 0.25 ms to load |

So speed decides nothing: each way is far below what a person notices. What counts is one set of rules, what an install
needs, and how much is thrown away when the Python goes.

## Considered options

1. A Rust crate that every Rust program links, and that Python asks through `jarvis-tools`.
2. The same crate as a compiled Python module (PyO3).
3. Python keeps its store, and the client its own, held together by shared cases until the Python is deleted.

## Decision outcome

Chosen option: 1. The host already starts `jarvis-tools` for the web, Spotify and videos, an update already brings it
([ADR 0077](0077-builds-of-the-rust-programs.md)), and the crate is what `jarvisctl` and the web server need when they
move. Only the few lines by which Python asks are thrown away later.

Option 2 has the cheapest calls, but every install would need a module built for its Python version. Without a published
one, `uv sync` would need Cargo. That is a second way to deliver Rust programs, for code that is about to go. Option 3 costs
least now, but every change is made twice, and the Rust store has to be written anyway before the Python can go.

This departs from the plan for the move to Rust, which named PyO3 for this step. The plan chose it for its cheap calls. The
numbers above show that a call to `jarvis-tools` is cheap enough, and it needs no second way to deliver a program.

- **The crate** `cli-rs/memory` holds the file, its checks, ranking, refusals and changes. The client links it, later
  `jarvisctl` and the web server too.
- **The tools** `memory_save`, `memory_search`, `memory_forget` and each request's recall follow the same setting
  (`host-rs/tools-memory`). The program does a call whole. Python tells it five facts of the request with every call of a
  tool: the user asked for it, it was heard, it was scheduled, outside text came into it, and it was told that nothing is
  kept. One that is missing or not understood is a refusal. A recall is no tool of the model's: it says only whose memories
  these are, whether those saved beside outside text count, and until when the answer is of use. Python keeps what an operation is for the model, and the audit events. The
  text the model reads stays the same (`contracts/memory_tools.json`).
- **Whose memories.** A call says whether they are the owner's or an account's. For an account the program refuses the
  owner's file, by whatever path, link or second name it comes. For that it is told at its start where the owner's state is.
- **When nobody waits any more** the program stops: a recall ends and notes no use, and a change is made whole or not at all.
- **`[tools] memory`** chooses, `"rust"` since 2026-12-23. While both exist, Python answers by itself when the program cannot be asked.
  A change that was sent and got no answer is not repeated: Jarvis says that it does not know whether it was kept.
- **Once the Python store is deleted,** a missing program means that a request goes on without memories, and that a tool says
  the memory cannot be used.
- **The rules** are data in `contracts/`, with cases for both languages, before the owner changes: the grammar words of the
  five languages that have a list, the limits, the shapes of a long key and a card number. The ranking is Python's.
- **The program keeps nothing.** Each call names the file, and nothing of a memory stays in the program after its answer. No
  log line, error text or panic message holds a memory's words.
- **A recall has a limit of its own,** 250 ms: 125 times the slowest median above, and short beside the first word of a
  reply. It holds for all of it: a program that has to start, a file that another program has, and Python's own reading when
  there is no program. When it is over, the request goes on without memories, no use is noted, and nothing is asked twice.
- **The file** keeps its format, so either version opens it. A stricter rule never changes or drops what is kept.
- **Links.** The folder of the file may be reached by a link, as when `~/.local/state` is on another drive. The store looks
  up once where that is, and uses that folder for the file, its copy and SQLite's own files. A link at one of these files
  is never followed. The terminal client and the folders of a web account allow no link above the file either, and check that themselves.
- **The backup.** Before its first change the new store writes a copy beside the file from SQLite's own bytes of it
  (`sqlite3_serialize`: SQLite's backup would wait for ever for the lock it is under), mode 0600. The copy goes at the
  first correction or forgetting, before that change is there for good: the program may end right after it. If it
  cannot be deleted, the answer says so. After a change that got no answer, or for a memory that is not there any more,
  Jarvis tries again and says what stays. Otherwise the copy goes after 30 days, with either store. The
  host's `forget --everything` deletes it with the memories. No `archive` holds memories, and the client's
  `forget --everything` leaves them, so neither knows the copy. The client only corrects and forgets, so it never makes one.
- **Only our copy.** It has a name nobody chooses, `memory.sqlite.jarvis-before-first-change`, and a mark in SQLite's
  header (`application_id`). Without the mark a file of that name is the user's: both stores leave it, no copy is made,
  and Jarvis names it when something is forgotten.

## Amendment (2026-12-23): the search of earlier sessions

`search_transcripts` ([ADR 0036](0036-session-transcripts.md)) follows `[tools] memory`, too. It reads the same kind of
private words for the same requests, so it needs no setting of its own.

- **A call names no folder,** only whose sessions are meant: the owner's (with the sandbox's), the sandbox's or an
  account's. The program finds them in the state folder it was given at its start. For an account it refuses when the
  owner's state is there, as that program is not the account's.
- **What the caller has to say:** that the user asked, that it was not heard, that it was not scheduled, whose sessions, and
  which one is in progress or that there is none. One that is missing or not understood is a refusal.
- **What is read:** at most 64 MiB of one folder, the newest first, and no folder or file that is a link. A compressed
  transcript that comes to nothing takes what was unpacked of it from these. What was found comes back as outside text.
  The log gets no word of it.
- **How long it takes:** at most about 20 seconds, then the search says that it took too long. After 30 Python takes the
  program to hang and starts another, which would end the other calls in it.
- **Lines of others.** A program in an account's sandbox can write any line into its transcripts, so the reader checks a
  line as Python's does, without calling itself for what is nested. Nothing new is linked for compressed transcripts:
  `ruzstd` was in `jarvis-web` already.
- **Without an answer** Python searches by itself, since a search changes nothing.

## Consequences

- **Good:** one set of rules, no new part to install, and the store is ready for `jarvisctl` and the web server.
- **Good:** Python and the client can still use one file at once, as SQLite's lock and format do not change.
- **Bad:** `jarvis-tools` also reads what web servers send. It runs as the same user and could read the file before, but
  now it holds memories in its own memory, too. The security review has to weigh this. The way out is a program of its own,
  for about 8.5 MB more.
- **Bad:** until the Python store goes, there are still two, and the cases have to hold them together.
- **Not measured:** the calls on a slow disk. That `uv sync` needs Cargo
  for option 2 is how such builds work; it was not tried here.

## Amendment (2026-12-23): notes, style and details follow the same setting

`remember` changes the notes, a small JSON file and not the memories' database. With `[tools] memory = "rust"`
`jarvis-tools` makes these changes too, so that one setting covers what Jarvis keeps for the user.

- The file, its lock (`notes.json.lock`, `flock`) and its format stay as they are, and Python may change it at the same time.
  It is written through `host-rs/system/src/state.rs`, as the reminders are.
- No copy is made before the first change: the format is the same, and either side can go back to the other.
- Python still makes the list for the prompt and forgets notes for the Memories page.

`set_persona` (`persona.json`) and `set_owner_details` (`[owner]` in `config.toml`) are the rest of what Jarvis keeps about
the user on request, so they follow the setting as well, by the same rules.

- `persona.json` has a lock now (`persona.json.lock`), in Python too: the style and the language can change at the same moment.
- `config.toml` is saved as `jarvisctl` saves it (`Place::save_what`), under the lock of `config.save`: only the details that
  were given change.
- The program is told where the user's folders are (`HOME` and the three `XDG_*_HOME`), so that it can tell their settings
  from an account's.

## Related

- [ADR 0040](0040-long-term-memory.md): what long-term memory is and how it finds things
- [ADR 0068](0068-one-contract-folder.md): where shared rules live
- [ADR 0072](0072-the-web-tools-move-to-rust.md): how Python and `jarvis-tools` talk
- `jarvis/longterm/`, `cli-rs/src/memory.rs`, `jarvis_host/toolprogram.py`, `jarvis_host/webchat/memories.py`

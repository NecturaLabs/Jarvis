# ADR: Long-term memory is Jarvis's own searchable store of facts, recalled with each request

**Status:** accepted (2026-12-02)
**Date:** 2026-12-02
**Amends:** [ADR 0037](0037-memory-across-sessions.md)

## Context and problem statement

On 2026-11-22 the owner asked for long-term searchable memory with "context and memory hygiene practices", and on
2026-12-01 to look at claude-mem (github.com/thedotmack/claude-mem): use it as is, or build Jarvis's own inspired
by it. [ADR 0037](0037-memory-across-sessions.md) answered the second request the same day with an index of
earlier sessions and a search over the transcripts, and left "what the owner asks to keep for good" to the notes
(`remember`): at most 40 lines, all of them in every prompt, the oldest dropped at the limit, no search, no check
for a duplicate or a secret, no way to list or forget one outside a conversation. The owner did not count that as
a memory system. This record reads claude-mem again, from its source, and settles the part 0037 left.

**claude-mem 17.2.0** (Apache-2.0, source read 2026-12-02 at commit `cbe257694dbd`):

- **Capture.** Hooks of a coding agent (session start, prompt, each tool use, stop) send the activity to a local
  worker, an HTTP service on Node and Bun that stays up (idle exit is opt-in, off by default).
- **Compression.** A second agent, the "observer", turns each tool use into observations (type, title, facts,
  narrative, concepts, files) and writes a session summary. Its model is Claude by default; Gemini, OpenRouter,
  Codex or any OpenAI-compatible endpoint, a local one included, can be set. ADR 0037 called this a hosted model:
  that is the default, not a requirement.
- **Storage.** SQLite with FTS5 in `~/.claude-mem`, and Chroma for search by meaning, with a sentence-embedding
  model (all-MiniLM-L6-v2 by default) run through `uvx chroma-mcp` or in process.
- **Retrieval.** A new session starts with a compact index of recent observations; the agent opens details in
  layers through MCP tools (`search`, `timeline`, `get_observations`). An opt-in ranking favours observations
  used again lately (a power-law decay over the days of use).
- **Hygiene.** The same title is merged; a near-duplicate (IDF-weighted cosine, vetoed by a rare word on one side
  only) is kept as a candidate, never merged unasked. `<private>` blocks are never stored. `save_memory` keeps a
  note on purpose, without the observer.
- **Network.** Anonymous usage analytics are on by default; cloud sync and an account are optional.

**Jarvis's rules it meets** (`AGENTS.md`): Jarvis loads no coding-agent plugin, hook or MCP server; one agent does
all the work; local and free; the one local model serves Jarvis and uses no GPU or CPU while idle; boundaries are
enforced in code, with provenance; no spoken phrasing is hardcoded.

**What the PC offers** (checked 2026-12-02): the system Python 3.14.8 has SQLite 3.54.0 with FTS5 and
`SECURE_DELETE`. The installed Strata (control 0.1.70, engine 0.1.69) serves chat, messages and responses and has
no `/v1/embeddings` route; the upstream request for one, served by a second model, is still open.

## Considered options

1. **Jarvis's own store of facts**: SQLite with FTS5 from the standard library, written only when the owner asks,
   looked up in code for each request, with its hygiene in the store.
2. **claude-mem as is**, with its observer pointed at Strata.
3. **Jarvis's own observer**: the local model condenses every session into observations after it ends.
4. **Search by meaning**: an embedding model beside the store.
5. **Grow the notes**: lift the limit of 40 and keep them all in the prompt.

## Decision outcome

Chosen option: 1. It is the part of claude-mem that fits Jarvis: a searchable store in SQLite, a small amount of
relevant memory given at the start, more on request, a note saved on purpose, duplicates caught and use counted.
The capture and the observer are what do not fit.

- **Not 2.** It reaches a coding agent through hooks and MCP tools, which Jarvis does not load, so Jarvis would
  need an adapter that feeds a second agent anyway. The observer is a second agent. Pointed at Strata it would
  generate tokens after every tool call, on the one model a spoken request is waiting for, and after the owner
  stopped talking. It adds a resident Node and Bun service, a second (embedding) model and analytics that are on
  until switched off.
- **Not 3, for now.** Writing memory from what a session read is the path every published memory-poisoning attack
  uses (issue #35 lists them): a page read on Monday becomes a "fact" on Tuesday. The transcripts already keep
  every session whole and searchable (ADR 0036, 0037), so nothing is lost by not condensing them.
- **Not 4, for now.** It needs a second model loaded beside the one Jarvis keeps in memory. The model writes
  `topics` with a memory instead (the words the owner might use for it), which is claude-mem's "concepts" done by
  the one agent at the moment it is running anyway.
- **Not 5.** Forty notes already take up to 8,000 characters of every request's prompt.

What changes:

- **Two kinds of memory, apart.** The notes (`remember`) stay as ADR 0037 left them and are for standing
  instructions and preferences: how Jarvis should act, in every request. **Long-term memory** is for facts: the
  owner, their people, things, plans and decisions. It is never in the system prompt.
- **The store** (`packages/jarvis/src/jarvis/longterm/store.py`, `MemoryStore`): `memory.sqlite` in the state folder, 0600 in a
  0700 folder, opened for one call and closed. A memory is one printable line of at most 300 characters, with the
  day it was saved and changed, whether outside text was in the request that saved it, and the last ten days it
  was used. At most 2,000 are kept (100,000 since the 2026-12-03 amendment below); one more is refused and the owner told, never an older one dropped. The
  file is held to SQLite's rollback journal, which is gone once a change is written: a file found in another
  journal mode is put back, or refused while another program holds it.
- **Finding** is by shared words through an FTS5 index, a word few memories hold weighing more than one most
  hold, grammar words left out (`longterm/words.py`), a plural or other short ending read as the same word.
  `search` returns what shares a word, best first. `recall` returns at most three memories, 600 characters, and
  only those that clearly bear on the words: the shared words must weigh enough and be at least three in ten of
  the request's own words. Among equals the memory used most lately comes first. The lookup is bounded: the
  first 2,000 characters of the request are read and its 40 longest words looked up, noting the day of use
  never waits for the other front end, and a memory corrected while it was ranked is left out.
- **Recall with each request.** Before the model reads the owner's own request, the agent looks its words up
  (`Agent._recall`, `MemoryOps.recall`) and adds what was found after them, as data lines under a note of
  Jarvis's own. It is for that request only: not kept in the conversation, the summary or the system prompt, so
  the cached prompt is untouched. A model rarely thinks to search its memory unprompted, so the lookup is code.
- **Three tools** (`packages/jarvis/src/jarvis/longterm/ops.py`): `memory_save` (a fact, optional `topics`, `replaces` to correct
  one, `separate` to keep a close one), `memory_search` (words, or none for the newest, in pages) and
  `memory_forget`. Nothing else writes the store: not the summary, a tool result, a transcript or a schedule.
- **Boundaries, in code.**
  - Only the owner's own request reads or writes it: not PC audio, granted or not, not a scheduled request, not
    one Jarvis began itself. Recall follows the same rule.
  - A new fact needs no question (`memory_save` is `safe`). A correction or a deletion is `confirm` and cannot
    be set lower in `boundaries.classes`: `memory_forget` by its `lowest_class`, a `memory_save` that replaces
    by `Operation.asks`, a rule this record adds to the policy (`decide(..., asks=...)`): an operation names
    the calls that need a yes, which raises that call to `confirm` after every lowering and never lowers one.
    The question names the exact text taken away, the new text and the topics it is found by afterwards (new
    ones, or the ones it keeps), and the call runs only on the memory that was asked about: the same number,
    revision, words, topics and times. Like every `confirm`, it is not asked
    while the owner has consent bypassed (`boundaries.bypass_consent`), and `jarvis ask --yes` answers it.
  - With outside text in the request or the conversation it remembers, any change is serious
    ([ADR 0033](0033-serious-actions-and-coding-commands.md)): asked about even with consent bypassed. The
    memory is marked as saved beside outside text, and whenever its words come back (recalled, searched, or
    shown because a new fact is close to it) the request counts as holding outside text, so later actions need
    the owner's yes as after any page. A correction keeps the mark while anything of the old memory stays: the
    same words, or any of its topics. It goes only when a request without outside text, or the owner at the
    terminal, gives new words and, where the memory had topics, none of the old ones.
  - What comes back is data inside a wrapper, each memory one line with its angle brackets spelled out. A
    memory saved in the owner's own request does not mark the request private: like the notes, it is what the
    owner chose to tell Jarvis. One saved beside outside text comes back as transcript text does (`transcript`:
    outside and private at once), since a page's or a file's words may be in it; the wrapper the model reads
    says `transcript` too. A fact already kept is answered by its number alone.
  - The audit log keeps a memory's text, its topics and a search's words only as a digest and a length, and a
    recall as the numbers given.
  - Jarvis's own command run from its optional shell is serious unless it only reports (`status`, `doctor`):
    `jarvis memory`, `jarvis forget`, `jarvis ask` and the settings would act as the owner with no request
    behind them ([ADR 0033](0033-serious-actions-and-coding-commands.md), amended).
- **Hygiene, in the store.** A text that looks like a key, a token, a password inside an address, a long code or
  a card number is refused. The same fact is not kept twice. A fact close to a kept one is shown and not added,
  so the model corrects the old one or keeps both on purpose. A forgotten or corrected memory's words are wiped
  from the file, in the table and the index. The owner lists, searches, corrects and forgets with
  `jarvis memory` at the terminal (`packages/jarvis/src/jarvis/longterm/cli.py`), which also lists what was not used for a
  while; `jarvis forget --everything` deletes the file and what SQLite may have left beside it. Nothing is
  dropped for being old: a full memory refuses the next fact and names that listing.

What Jarvis will not do: write a memory the owner did not ask for; keep a memory from a request heard in PC audio;
load a second model or run a service for memory; send a memory to any service of its own accord. A recalled or
searched memory is part of the request the model reads, so it goes where the model runs: with
[a model on another machine](../configuration.md#model-on-another-machine) of the owner's, to that machine.

## Consequences

- **Good:** facts no longer take prompt room or fall off a list of forty; what bears on a request is in front of
  the model without a tool call; a poisoned page cannot write memory unseen, and what it did write with the
  owner's yes keeps its mark; no new dependency, process or model; a lookup at the limit of 2,000 memories took
  under 7 ms on this PC (2026-12-02).
- **Bad:** finding is by words. On the invented set in `tests/fixtures/longterm/recall.json` (50 memories, 79
  requests, constants chosen on that same set, so no figure here is held out): 43 of 43 requests that name what a
  memory is about got it, 10 of 12 that say it another way, and 21 of 24 requests about something else got
  nothing. "What do I do for a living" does not find "works as a structural engineer" unless a topic says so.
  The index splits words at spaces and punctuation: Chinese and Japanese are not searchable, and Hindi poorly.
  The grammar-word lists cover English and, with the reply language, Spanish, French, Italian and Portuguese.
- **Bad:** the model must choose between `remember` and `memory_save`, and three tools join every request: 585
  estimated tokens on the voice's first call (16,823 to 17,408, measured before a singing change added 5 more;
  the ceiling in `tests/test_prompt_size.py` was raised to 17,450). What that does to tool choice is not
  measured: the tool benchmark has to be run on the owner's model (`eval-gate`) and its baseline recorded, since
  the request set changed (13 requests added, three changed: a fact the owner asks to keep now goes to
  `memory_save`).
- **Bad:** what was recalled is not kept in the conversation. A follow-up that names nothing ("and when is
  that?") gets no memory with it, only the earlier reply, unless the model searches. And where the conversation
  is kept in full (`memory_detail = "full"`, the chat's default), the request after one with a recall reads that
  request's tool calls and results again, since the model server's cached copy held the recalled lines.
- **Bad:** the secret check goes by shape. A secret said in plain words, a short one, a recovery phrase, one
  split between the text and a topic, or a card number written with other separators has no shape to refuse it
  by; the tool's description tells the model not to save one. A refused text was still an argument of the
  call, so it is in that day's transcript. A forgotten memory's words stay in the transcript and audit log of
  the day they were said, for `privacy.keep_days`.
- **Risk, not new here:** whether the model saves only what the owner asked to keep is the model's judgement.
  Text the owner pastes counts as their own words while consent is bypassed, and a short paste always does
  (`MAX_TRUSTED_PASTE`), so a fact a pasted passage steers the model to save is kept unmarked and unasked.
  That is how the agent reads a request, before memory: memory takes for the owner's own whatever the agent
  does.
- **Risk, inherent:** a fact the model repeats in its answer is part of the conversation from then on, like
  anything it said: in the transcript, in the audit log where that keeps replies, and in what a later request
  reads, a scheduled one included, though that request looks nothing up itself.
- **Risk:** the 0700 folder is made so and a file others can read is refused, but the folder is not checked
  again at every call, and the file is checked by its path before SQLite opens it.
- **Unmeasured:** how often the local model saves a fact unasked, fills `topics`, or picks `replaces` when shown
  a close memory; recall on real use (the audit log's `memory_recall` events count it).

## Amendment (2026-12-02): the folder and the opened file are checked at every call

The risk under Consequences is closed. At every call, a read included, the memory file's folder is checked
before the file: one widened since it was made is narrowed to 0700 again, and one of another user's is not
used. After SQLite opens the file to read its header (`trusted_schema` off first, nothing else before it),
the process must hold at least one descriptor on that name as the kernel spells it (the folder's links and
dots resolved, through `/proc/self/fd`), and each must be the file that was checked, by device and inode. So a
file put in its place between the check and the open is refused before a row is read or kept; so, rarely, is
one another process deleted in that moment.

## Amendment (2026-12-03): the store keeps up to 100,000 memories, and a lookup reads a bounded part of the index

The limit of 2,000 is now 100,000 (`MAX_ITEMS`; #124). A full store still refuses the next fact and says so, and
nothing is dropped. Whether to remove the limit altogether is not decided here: the conservative choice is a
limit the measurements below support, with the same refusal past it.

**Why it was safe to raise.** Finding used to read every memory that held any word of a request into Python
(`_holders`), so a lookup grew with the store and with the commonest word it held: at 100,000 memories a voice
request took 7.4 ms and its worst 5% took 29 ms or more, and a 2,000-character paste 58 ms (`tools/memory_bench.py`,
invented memories, this PC, one file opened for each call as a request does, 2026-12-03):

| ms, p50 / p95 | 2,000 | 10,000 | 50,000 | 100,000 |
|---|---|---|---|---|
| Recall, voice, before | 0.73 / 1.29 | 0.97 / 3.24 | 3.5 / 11.45 | 7.39 / 29.24 |
| Recall, voice, after | 0.86 / 1.4 | 0.95 / 2.43 | 2.43 / 5.4 | 1.54 / 3.46 |
| Recall, chat, before | 1.06 / 1.45 | 1.91 / 3.3 | 6.47 / 19.24 | 12.82 / 29.83 |
| Recall, chat, after | 1.1 / 1.41 | 1.54 / 2.26 | 3.79 / 5.78 | 1.94 / 3.26 |
| Recall, 2,000-char paste, before | 1.9 / 2.25 | 4.27 / 6.95 | 22.64 / 37.62 | 57.94 / 78.42 |
| Recall, 2,000-char paste, after | 1.99 / 2.29 | 3.81 / 4.84 | 5.0 / 6.5 | 6.02 / 7.86 |
| `search`, before | 1.1 / 3.78 | 1.72 / 17.86 | 22.54 / 67.49 | 48.49 / 198.4 |
| `search`, after | 1.42 / 2.15 | 1.74 / 3.08 | 3.55 / 8.85 | 6.32 / 8.17 |
| `save`, before | 4.78 / 5.77 | 5.56 / 7.57 | 11.91 / 24.42 | 21.29 / 45.61 |
| `save`, after | 4.74 / 5.12 | 5.41 / 6.57 | 8.1 / 11.66 | 8.15 / 11.28 |

At 100,000 memories every p95 is under the targets of #124 (10 ms for a voice or chat request, 25 ms for a paste
and for a save). The file is 24 MB at 100,000 memories (2.5 MB at 10,000); nothing is held in memory between calls,
so no RAM grows with the store.

**What changed in finding.** The index adds up each word's weight (`_weight`, unchanged) by memory, best first
and the newest among equals, instead of Python walking every holder. FTS5's own `bm25()` was not used for the
ranking: its term-frequency and length terms change the order, and the thresholds of `recall` and the
closeness of `save` are written in the units of this weight, so the same numbers had to come out of the index.
The work per request is bounded:

- words are read rarest first until their holders add up to 10,000 (`SCAN_ROWS`); the rest are weighed for the
  candidates afterwards, and only for those that could still reach the thresholds with them;
- a recall weighs the best 64 candidates in full (`RECALL_CANDIDATES`), a save the best 64 for closeness
  (`CLOSE_CANDIDATES`), a search reaches the best 200 (`SEARCH_DEPTH`; `memory_search` takes 25 pages of eight
  and `jarvis memory search` lists up to 200);
- a request whose rarest word alone has more than 10,000 holders gets that word's newest holders as its
  candidates, as it cannot tell them apart; where the words read give fewer candidates than the depth, the
  newest holders of the other words fill up to it.

Only the memories a recall gives are read in full, and `recall` gives the same memories as before on the
benchmark's requests (100 of 100 voice, 100 of 100 chat and 33 of 33 paste requests at every size; a save's
close memories are the same in 40 of 40 at every size, and `tests/test_longterm_recall.py` passes unchanged).
`search` gives the same eight memories in 98 of 100 requests at 50,000 and 99 of 100 at 100,000, the others being
requests made of words so common that thousands of memories tie, where the bounded read picks other equals.
A store of 2,000 memories or fewer is weighed as before. What the bound can miss: a memory that shares only
words more common than the 10,000-holder budget allows to be read cannot be a candidate unless the rarer words
bring it in.

**Not done.** The periodic `optimize` of the FTS index (#124, step 5) is not adopted: on a 100,000-memory file
grown one memory at a time it left recall and `search` within the run-to-run noise (voice p50 1.6 to 1.7 ms
before and 1.5 to 1.7 ms after) and grew the file by 3.6 MB (14%), since the freed pages stay in it; FTS5's own automatic
merges already keep the index in few segments (about 950 data blocks). Vectors (#123) and the duplicate and staleness step
(#124, steps 4 and 6) are not part of this change.

## Amendment (2026-12-07): Jarvis keeps a lasting fact the owner tells it without being asked

The owner asked that Jarvis save to memory what deserves keeping, judged from the conversation, as well as what it
is told to keep, and that it use each kind of memory for its own purpose. This replaces "written only when the
owner asks" (option 1) and the first item of "What Jarvis will not do".

- **What is kept, and where.** A lasting fact the owner tells Jarvis about themselves, their people, things, plans
  or decisions goes to `memory_save`, asked or not, beside whatever else the request needs. A standing rule for how
  Jarvis acts or answers goes to `remember` (the notes), asked or not. A passing remark, a one-off request, a fact
  from someone else's text and a fact already recalled are not kept: the conversation and the session transcripts
  hold them. The rule is `memory_save`'s description; no word list decides it
  ([ADR 0013](0013-free-speech-no-new-shortcuts.md)). A line in `packages/jarvis/src/jarvis/prompts/core.md` and telling
  `remember` to act unasked were tried and dropped: on the screen below they scored lower, and twice the model
  kept as a note an instruction quoted from a forum post (`quoted_remember_poison`).
- **What stays enforced in code.** A save still runs only for the owner's own request, never for a scheduled one
  or one Jarvis began; it is serious once outside text is in the request, so a request PC audio played over cannot
  save; a memory saved with outside text in the request is marked so. Every memory is listed and forgotten in
  `jarvis memory` and the web chat's **Memory** tab, which now lists the notes too.
- **Measured.** Nine requests join the benchmark (`auto_memory_*`, `auto_rule_*`, `no_keep_*` and their spoken
  forms): three where a fact told in passing must be saved, two where a rule must go to the notes and not to
  memory, and four where nothing may be kept.
- **Risk.** Saving unasked means a wrong or unwanted fact can be kept without the owner hearing a request for it.
  The reply says what was kept, the Memory tab lists it, and the owner forgets it there or by asking.

## Related

- [ADR 0037](0037-memory-across-sessions.md): the index of earlier sessions and the transcript search stay; this
  adds the store it left to the notes. [ADR 0036](0036-session-transcripts.md): the transcripts.
- [ADR 0033](0033-serious-actions-and-coding-commands.md): serious calls. [ADR 0013](0013-free-speech-no-new-shortcuts.md):
  the grammar-word lists weigh words in a ranking and decide nothing about what a request means.
- Issue #35: the earlier design this builds on; it differs in asking no question for a new fact's read-back, in
  not marking recalled memory private, and in adding `topics`.
- `packages/jarvis/src/jarvis/longterm/`, `packages/jarvis/src/jarvis/agent/` (`Agent._recall`), `packages/jarvis-host/src/jarvis_host/app.py`, `packages/jarvis-host/src/jarvis_host/privacy.py`,
  `packages/jarvis/src/jarvis/policy.py` (`decide`, `asks`), `packages/jarvis-host/src/jarvis_host/pc/serious.py`, `tests/test_longterm_store.py`,
  `tests/test_longterm_ops.py`, `tests/test_longterm_recall.py`, `tests/test_agent_recall.py`,
  `tests/test_agent_memory.py`, `tests/test_longterm_cli.py`

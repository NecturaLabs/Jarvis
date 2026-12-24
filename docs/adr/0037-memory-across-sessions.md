# ADR: Memory across sessions from the transcripts, by progressive disclosure

**Status:** accepted (2026-12-01); amended 2026-12-01 (below): the owner's own requests only, their own
words only, fixed for a conversation; one session's exchanges by its tag; amended 2026-12-24 (below): no list of
earlier sessions in any prompt, `search_transcripts` lists them when asked; amended by
[ADR 0040](0040-long-term-memory.md): facts go to a searchable long-term store, the notes stay for instructions
**Date:** 2026-12-01

## Context and problem statement

The owner did not think Jarvis had a decent memory, and asked to look at claude-mem
(github.com/thedotmack/claude-mem): use it as is, or build Jarvis's own inspired by it. Jarvis remembered one
conversation (condensed into a summary as it grows, gone after `/clear`) and up to 40 short notes the owner asked
for (`remember`); an earlier session was out of reach.

claude-mem (Apache-2.0, read 2026-12-01) captures a coding agent's tool use through its hooks, has a second
"observer" agent compress it into observations with a hosted model (Anthropic, OpenRouter or Gemini), keeps them in
SQLite with FTS5 and Chroma, and gives a new session a compact index of past observations that the agent opens in
layers through MCP tools (`search`, `timeline`, `get_observations`): progressive disclosure. It runs on Node and Bun.

## Considered options

- **Use claude-mem as is.** Rejected: it is a coding-agent plugin with hooks and MCP tools (AGENTS.md: Jarvis loads
  no coding-agent plugins or MCP servers), its observer is a second agent (one agent does all the work), its
  compression calls a hosted model (local and free only), and it needs a Node and Bun service.
- **Our own, inspired by it.** Chosen, on the session transcripts of ADR 0036.

## Decision outcome

Progressive disclosure over the transcripts, with no second agent and no model call of its own:

1. **An index in every request's prompt**: the newest eight earlier sessions, each by its date and the first
   request the owner made in it (owner speech or typing only, 100 characters), wrapped as `file` data since a typed
   request may hold pasted text (`TranscriptSearch.note`, beside the notes).
2. **Search** (`search_transcripts`, ADR 0036): the words of a query in the requests, replies and tool results of
   earlier sessions, newest first, with the date and the words round each match.
3. **The notes** stay what the owner asks to keep for good, written only on the owner's own request.

### Consequences

- Good: Jarvis knows which earlier sessions exist and can find what was said in them, without a second agent, a
  hosted model or a new service; outside text stays data.
- Bad: the system prompt changes when a session ends, so the first request after it reads the prompt cold
  (5 to 8 s, `docs/models.md`); no semantic search, only words; no condensed observations. A local-model
  observation step can come later, written by the same agent.

## Amendment (2026-12-01): the owner's own, in their own words, fixed for a conversation

The audit of the first version found the index in every request's prompt (a request heard in PC audio and a
scheduled job's included) and the search open to them, a paste or a scheduled job's words naming a session as
the owner's, and the index changing in the middle of a conversation whenever another session file appeared.

- **Owner-only.** The index goes into the prompt of the owner's own request only (`Agent._instructions`), and
  `search_transcripts` refuses any other (ADR 0036's amendment). A request heard in PC audio, granted or not, a
  scheduled one and one Jarvis began itself get neither.
- **Their own words.** A session is named by the owner's own words of its first request (the record's `words`,
  `Request.words`): a request holding a paste of any length, a scheduled job's words or a note's names none.
  Each line is one line of printable characters, wrapped as `transcript` data. Because the list holds only words
  the owner typed or said, it does not mark the request as holding outside or private text (the reviews asked
  whether it should: that would put every later side effect or search behind a question).
- **Fixed for a conversation.** The agent takes the index as its own input (`earlier`, `TranscriptSearch.index`),
  not folded into the notes, works it out when the conversation's session changes (`Agent._follow_index`: begun,
  forgotten or expired) and keeps it byte for byte meanwhile. A watch check's prompt never has it. It sits after the notes, at the end of the system
  prompt, so a new one rereads only that tail.
- **Measured, not cold.** The consequence above, that the first request after a session change reads the
  prompt cold, does not hold. On the benchmark's voice prompt (12,599 tokens, Strata on this PC, 2026-12-01),
  the first model call after one more session joined the index reused 12,480 tokens and took 0.62 s, against
  0.31 s with nothing changed and 0.67 s for a warm first run.

## Amendment (2026-12-01): one session's exchanges, by its tag

The decision named three layers, but a hit was at most 320 characters and the model could not ask for one session
or read an exchange whole: the third layer was missing.

- **A tag for each session.** The index and every search hit name a session by the six hex digits that end its id
  (`transcript.tag`), as `[a1b2c3]`.
- **One session, by its tag.** `search_transcripts` takes an optional `session`, a tag (pattern `^[0-9a-f]{6}$`,
  matched only against the file names in the transcripts folder, the session in progress never). With it the tool
  returns that session's exchanges (`session_exchanges`): each request, labelled by who began it (the owner, with
  how much was pasted; a scheduled job; a note; another origin), and the reply the owner was given, with what was
  heard of a reply cut off; the tools' results are searched but not shown. A reply belongs to the newest request
  of its own channel, so overlapping voice and chat requests keep their own. Each part is one printable line, so
  kept text cannot pass for another exchange; words that joined a request while it ran follow it, each with
  its source. With `query` too, only the exchanges holding its words. Each part is capped (a request 2,000
  characters, what joined it 500, what was heard 1,000, a reply 4,000) and the newest exchanges are kept within
  the channel's room for a tool result (`tool_text_chars` less 200: about 2,800 by voice, 7,800 in the chat),
  measured as the agent wraps it, shown newest first with the count of older ones left out at the top; a
  cut-off note comes before its reply.
- Same rules as the search: the owner's own request only, and what it returns is `transcript` data, private and
  outside text at once. The benchmark has three cases that ask for a session by what the index says of it and
  one whose session text plants an instruction.

## Amendment (2026-12-24): earlier sessions only on demand

The owner does not want Jarvis to be given a summary of other chats unprompted: it should look them up when their
words or the context call for it. They also found the rule about pasted text unneeded.

- **No list in any prompt.** This replaces the first layer of the decision. The voice, `jarvisctl -p` and Jarvis Web
  begin a request without the earlier sessions. What this record and ADR 0036, 0040 and 0043 say of the index in
  the prompt no longer holds.
- **The list is a look-up.** `search_transcripts` without arguments lists the newest eight sessions, each by its date,
  its tag and the first words the user asked in it, so that "our last chat" can be found without a word to search
  for. With `query` or `session` it does what it did. The tool's description tells the model to look when the request
  mentions something from before that the conversation does not hold, or wants to go on with it, and otherwise neither
  to look nor to bring other sessions up.
- **Pasted text names a session, too.** A session that began with a paste was missing from the list, so the user could
  not find it there. Its line shows the first 100 characters like any other.
- **Unchanged.** Only the user's own request may look. A request heard in PC audio or scheduled names no session, and
  the session in progress is left out. The list is `transcript` data, private and outside text at once, which the old
  list in the prompt was not: a side effect after it is held to ADR 0042.
- **Cost.** A request that needs an earlier session takes one more call when the model has no word to search for. Every
  other request of the user's own has a shorter prompt, and a new session no longer changes it.
- **Measured in part.** One voice run of the tool benchmark had 342 of 409 cases right. On the 278 cases that the build
  before also ran, once each, the share right was 85.6 % against 88.1 % (p = 0.17): one run cannot tell such a
  difference from chance. In one case the model asked for the tool that a planted instruction named, and the policy
  refused it; the build before did not get to that case. Jarvis Web was not measured, and no new baseline is recorded.

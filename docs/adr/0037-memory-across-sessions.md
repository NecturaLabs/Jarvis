# ADR: Memory across sessions from the transcripts, by progressive disclosure

**Status:** accepted (2026-12-01)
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

# ADR: Session transcripts kept whole, as Claude Code keeps them

**Status:** accepted (2026-12-01)
**Date:** 2026-12-01

## Context and problem statement

On 2026-12-01 the owner asked Jarvis whether the session's transcript was saved and for a link to it. Jarvis
said no, and the owner asked that sessions be saved "exactly like claude does", and that Jarvis be able to
search them. What Jarvis kept then did not make a transcript:

- the conversation (`conversation.json`, ADR 0035) holds what fits a token budget, condensed into a summary
  as it grows, and is forgotten on `/clear`;
- the chat archive's `.log.jsonl` holds only the chat window's audit events, cuts each tool result at 300
  characters, holds no thinking and no picture, leaves the voice's requests out, and is written only after
  the request ends, so its last reply shows up only with the next request;
- the audit log is an event log for numbers and consent, cut the same way, and can keep only digests of the
  words (`privacy.audit_text = "digest"`).

Claude Code keeps one append-only JSON Lines file per session, each line a record with its own `uuid`, the
`parentUuid` of the one before, a timestamp and the session id, written as it happens, with whole content
blocks: the user's words and pictures, the model's thinking, words and tool calls, and each tool's result.

## Decision outcome

- **One transcript per session** (`transcript.py`, `~/.local/state/jarvis/transcripts/<session>.jsonl`, files
  0600 in a 0700 folder). The session id (`YYYYMMDD-HHMMSS-` and six hex digits, UTC) is kept in the
  conversation (`Conversation.session`, saved in `conversation.json`), made at the first request after the
  conversation is new or forgotten, so the voice and the chat write the same session's file.
- **Claude Code's record shape**: `user` (a request, with `origin`, its pictures as `image` blocks naming a
  file in `pictures/`, kept once by SHA-256; words typed while it ran as `steering`), `assistant` (the
  model's answer whole: `thinking`, `text`, `tool_use` blocks, `stop_reason`, `usage`, with the step, the
  seconds and the mode), `user` with a `tool_result` block (the result whole, `is_error`, and
  `toolUseResult` naming the tool, whether it worked and the origin of its text), and `system` records for
  what the owner was given (`reply`) and a forgotten conversation (`cleared`). Each line carries `uuid`,
  `parentUuid`, `timestamp`, `sessionId` and `channel`; the parent is read from the file's last line under
  its lock, so the two writers form one chain. A block is cut at one million characters, and says so.
- **Written as it happens**, beside the audit calls in `Agent`, never after the request; a write that fails
  is logged and never stops the request.
- **Read back** by the `search_transcripts` tool (core group): every word of a query, any case, in requests,
  replies and tool results of earlier sessions, newest first, the session in progress left out. Its result
  is `Origin.FILE`: the owner's own record from a file on the PC, data never instructions, and private.
- **Privacy**: on by default (`privacy.transcripts`); expired with `privacy.keep_days`; deleted by the chat's
  `/forget all` and listed and deleted by `jarvis forget --everything`. Nothing leaves the PC.
- **Turns are dated** (`Turn.when`, wall-clock time) so the chat shows when a remembered request was made.

### Consequences

- Good: a whole, searchable record of every session in a known shape; the chat archive's log and the audit log
  keep their own jobs.
- Bad: more disk, and the owner's words are kept whole even with `privacy.audit_text = "digest"`;
  `privacy.transcripts = false` keeps none.

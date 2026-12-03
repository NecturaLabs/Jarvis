# ADR: Session transcripts kept whole, as Claude Code keeps them

**Status:** accepted (2026-12-01); amended 2026-12-01 (below): one session per request, nothing heard in PC
audio kept, tokens masked, owner-only search of `transcript` text; amended by [ADR 0044](0044-voice-library.md)
(2026-12-03): with `audio.keep_request_audio` on, a PC-audio request's audio and words are kept in the voice
library, still never in a transcript; amended 2026-12-03 (below): requests heard in PC audio are kept in the
transcripts too, marked, and read back as outside data
**Date:** 2026-12-01

## Context and problem statement

On 2026-12-01 the owner asked Jarvis whether the session's transcript was saved and for a link to it. Jarvis
said no, and the owner asked that sessions be saved the way Claude Code saves them, and that Jarvis be able to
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

## Amendment (2026-12-01): what is kept, in which session, and who may read it

An audit the same day, and the reviews of its fixes, found these faults in the first version:

- **One session per request.** The id was taken before the conversation was expired or read again from the
  shared file, so after an idle pause, or after the other channel forgot, a request went into the old session
  and its answers and reply were dropped; when the other channel spoke first, one request was split over two
  files. The id is now settled once a request, after both (`Agent._bind_session`), and every record of it uses
  that id. A shared conversation without one claims it under the file's lock (`Session.claim`), so the two
  channels starting together agree. A request begun anew in another mode is kept once.
- **Nothing heard in PC audio is kept.** `docs/privacy.md` and ADRs 0003 and 0015 promise it stays in RAM. A
  request heard there writes no record at all, and what a tool heard there is kept as its length only; so are
  the model's thinking and tool arguments after it, which may repeat it. The reply to the owner's own request
  about it is kept, as the remembered conversation keeps it.
- **Token-shaped secrets are masked** in every record, as the audit log masks them (`redact_value`). Shell
  output and written files stay otherwise whole: the owner asked for whole results.
- **A request record says how it came**: the owner's own words of it apart (`words`, `Request.words`),
  `scheduled`, the `noted` kind and how many characters were `pasted` as outside data.
- **Search is the owner's alone** (ADR 0037's amendment): `search_transcripts` refuses a request heard in PC
  audio, granted or not, a scheduled one and one Jarvis began itself. Its result is `Origin.TRANSCRIPT`, not
  `file`: an earlier session can hold a page's or a caller's words, so the text counts as private and outside
  at once, and the consent floor under bypass is armed by it alone (ADR 0033's amendment).
- **Writes and reads.** Every failure of a write is contained; text the model sent that is
  not valid Unicode is kept escaped. A last line a crash cut off is ended before the next record, and a short
  write is finished. Search and the index split lines at newlines only (U+2028 hid a record), read regular
  files without following links, within the newest 200 sessions and 64 MB a search, newest first, and cap what they
  print. `/forget all` forgets the conversation before deleting, and a `cleared` record never creates a file.
  A picture shown again is fresh for the expiry. `Turn.when` is when the request began.
- **What the owner was given.** A reply cut off while it played adds a `reply_cut` record with what was heard;
  words that joined a running request (typed while it ran, an answer picked or typed under Other) are
  `steering` records.
- **Where it goes.** "Nothing leaves the PC" above is not quite so: what Jarvis reads from the transcripts for
  the owner's own request (the index and search hits) goes to the configured model, which with a remote Strata
  is the owner's own machine on their network.

Bad: a search that would need more than its budget misses older sessions; unmeasured on real use.

## Amendment (2026-12-03): requests heard in PC audio are kept, marked as heard there

**Context.** The owner asked that a session transcript hold both the owner's voice and PC audio, each request
marked with where it was heard (#125). The amendment above kept nothing heard in PC audio.

**Decision.**

- **Kept, in the owner's session.** A request heard in PC audio writes its records like the owner's: the
  request whole, with `origin: "pc_audio"` and no `words`, and its reply. It goes into the session the owner's
  conversation has (`Agent._call_session`); with none, into a session of the call's own, so a stranger's request
  never gives the owner's conversation a session or claims the shared one.
- **Never the owner's words.** `words` (`Request.words`) stays empty for it, as the agent never counts a request
  heard in PC audio as the owner's words; grounding (ADR 0042) reads the live request, not the transcript. The
  index of earlier sessions (ADR 0037) still reads only the owner's own requests' `words`, so it never names a
  session by a caller's words.
- **Read back as outside data.** `search_transcripts` stays the owner's alone, and its result stays
  `Origin.TRANSCRIPT` (outside and private at once). A hit or an exchange from such a request is labelled
  `request heard in PC audio, not the owner` and `Begun by someone heard in PC audio, not the owner`.
- **Its steps are kept as the owner's are.** The model's thinking, tool calls and results for such a request are
  kept whole: they can only repeat words the transcript now holds anyway.
- **Unchanged.** What a tool hears in PC audio (`pc_audio_listen`), and the model's thinking and tool arguments
  after it, are still kept as their length only: the owner asked for the requests heard there, not for what the
  owner had Jarvis listen to.

**Consequences.** A caller's words are on disk for `privacy.keep_days`, searchable by the owner, and deleted
with the transcripts. Their provenance is outside text wherever they are read back.

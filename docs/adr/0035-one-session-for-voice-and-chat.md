# ADR: One session for voice and chat, speech like dictation into the chat

**Status:** superseded by [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) (2026-12-13); previously accepted (2026-12-01) and amended 2026-12-01 (below)
**Date:** 2026-12-01
**Supersedes:** how [ADR 0030](0030-one-conversation-across-voice-and-chat.md) shared the conversation (its
copied turns and the idle limit on them); what ADR 0030 decided about answering each request the way it was
asked still holds.

## Context and problem statement

ADR 0030 gave each channel its own conversation and copied the owner's requests and replies between them
through a turns file. The owner found Jarvis forgetting: a name said a few requests earlier was gone. The audit
log showed why:

- The voice service kept its conversation in memory only. Every restart (a voice change restarts it, as does
  each update) left it with only the copied turns of the last 15 minutes, without their summary or work.
- The voice forgot everything after 15 minutes without a request (`agent.memory_idle_s`), and the shared turns
  went with it, while the chat never forgot.
- Each channel condensed its own copy, so each summary held a different part of the talk.

On 2026-12-01 the owner asked for one session: "voice session / chat session is one transcript / session it
shouldnt be separare, imagine diction in claude session chat for example". Research into how Anthropic's own
products keep a session (Claude Code's transcript, Claude apps' voice mode) found one transcript per session,
with speech entering turns like typing, and facts that must outlive it kept apart from it.

## Decision outcome

- **One conversation file** (`session.py`, `~/.local/state/jarvis/conversation.json`, 0600, a lock file beside
  it) holds the whole session the voice service and the chat window keep: every owner request either was asked,
  its reply, what was done and looked up, the kept work and the summary of older turns. With `[channels] shared`
  off, ADR 0028 holds as before: the chat keeps `chat-conversation.json` and the voice keeps its own in memory.
- **Both write it, one at a time.** An agent reads the file again before an owner's request when the other
  side wrote it since (each save carries a new revision), and writes its conversation back after the request,
  under the lock. When the other side wrote in between (both answered at once), the write keeps the other's
  conversation and adds this side's new turns after it, so no turn is lost; what this side condensed meanwhile
  is condensed again later. A write that fails (a full disk, the lock held past 2 s) leaves the turns it could
  not write in this side's conversation, and the next read keeps them after the other side's newer turns, so
  they are written with the next request. A file that is there but cannot be read is set aside (kept beside it as
  `.unreadable-<time>`), and the side that holds the session writes its conversation in its place; a side that
  holds none of it yet (one just started) goes on as if the session were new, so saving never stalls. When that
  side answers first, the session goes on from it. Claude Code's own documentation names two processes writing one transcript as a way
  to lose messages; the lock and the revision are what keep that from happening here. A single writer (the chat
  window sending its words to the voice service) was weighed and left: the chat's tools, coding mode, pictures
  and browser live in its own process.
- **Speech is dictation into the session.** Each turn records how the owner made the request (`said`) and how
  it was answered (`answered`); the model reads "(said aloud)" or "(typed in the chat)" before a request and
  "(answered aloud)" or "(answered in the chat)" before a reply, and a reply written in the chat reaches the
  voice's model as plain words, so it keeps to its spoken register. A scheduled request is kept as "(a
  scheduled request ran)", since its words are the model's, written when the job was added, and a request
  begun by Jarvis's own note carries only that note: neither reads as the owner's words. This replaces ADR
  0030's rule that a scheduled request was never shared: in one session, what a job did is part of the talk.
- **The session has no idle reset.** As in a chat, the conversation lasts until the owner clears it
  (`forget_conversation`, `/clear`, which clear it for both) and is condensed as it grows; `agent.memory_idle_s`
  applies only with sharing off. A chat window started with `chat.resume = false` starts a new session.
- **Only what was heard is written.** A spoken reply is written once what played of it is known, as ADR 0008
  keeps: a reply cut off is written as far as it played.
- **Unchanged:** a request heard in PC audio keeps its own conversation, in memory only, and is never written;
  `jarvis ask`, an ACP session and a speech test keep their own; the voice's turn that handed words to the
  chat (`chat_hand_off`, ADR 0028) is not kept, since the chat keeps those words as said aloud.
- **What must outlive a session** (the owner's name, a standing instruction) is kept apart from it, as the
  owner's notes (`remember`), read into every request's instructions.
- The first time, the chat's saved conversation becomes the session (copied privately under the lock) and is
  removed, with the old turns file, so no second copy of the talk outlives a clear. With sharing off later, the
  chat starts a new conversation of its own.

## Consequences

- A restart of either side, an update or a voice change keeps the whole session.
- A long session costs both channels: its summary and newest turns fill each one's `memory_tokens`. The file
  is condensed only to the larger of the two budgets; the channel with the smaller budget reads its own view
  (its own summary of the older turns, then the newer turns) and condenses only that, so it never folds away
  detail the other still reads (amended 2026-12-01, practices audit A-07; see Amendments).
- Two requests at the same moment cost the slower one its own condensing, not its turn.
- Clearing the conversation by voice clears what the chat window remembers too, and the other way round. A
  request already in flight when the other side clears it is still kept, after the clear.
- Every chat window opened while sharing is on is part of the one session, not only the first; one opened with
  `chat.resume = false` starts a new session for all of them and the voice.
- With no idle reset, the marks for outside text and private file text in the session (a page read, a file
  shown) would stay until the session is cleared, and every action would need a yes meanwhile. So after
  `channels.outside_idle_s` (15 minutes, the voice's old idle limit) without a request on either side (counted
  from the file's last save), the turns that hold such text, the turns answered while it was there, and a
  summary written from them are dropped; the other turns stay (amended 2026-12-01, practices audit A-08;
  audited as `outside_expired`).

## Amendment (2026-12-01): each side keeps its own view

Practices audit A-07: the smaller budget no longer condenses the session for both. Each side
records its own budget in the file (`budgets`), the file is folded only past the larger, and a side with
less room keeps its own summary in the file (`views`, keyed by channel, naming the last turn it covers by
the turn's own random `uid`, saved with it; a turn saved before uids is named by its reply, actions and
look-ups). A request reads that view; a view whose turn the file
has since folded away falls back to the file's summary and is written again when it outgrows its room. A
view keeps the marks of what it was written from, and goes with them when they expire. When the model
server refuses a request as too long, the file is still trimmed to this side's room, as before. A budget
read from the file above 1,000,000 tokens is ignored, and a push that finds the other side wrote first
keeps this side's budget and view.

## Amendment (2026-12-01): a file that cannot be read is kept as `.bad-<UTC time>`

The conversation file, like every JSON state file of Jarvis's, is now read and written through
`statefile.StateFile` (practices audit C-04). A file set aside is kept as `<file>.bad-<UTC time>` with mode
0600 instead of `<file>.unreadable-<time>`, and only the newest three are kept. A file without a `version` is
read as version 1. `/forget all` and `privacy.keep_days` delete both names, so copies an earlier release set
aside still go.

## Amendment (2026-12-01): set-aside copies go with their conversation

The amendment above says `/forget all` and `privacy.keep_days` delete both names. They deleted neither name of
the shared conversation or of the chat's own one, and `jarvis forget --everything` did not list any copy. Now
`jarvis forget --everything` deletes every set-aside copy of a file it deletes (`statefile.set_aside_copies`),
`/forget all` deletes the copies of both conversations, and `privacy.keep_days` deletes a copy once the file it
was is that old. A file that cannot be read (not text, or not private) is now set aside before a write replaces
it, as a damaged one is.

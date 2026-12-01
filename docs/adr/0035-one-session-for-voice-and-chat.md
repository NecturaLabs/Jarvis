# ADR: One session for voice and chat, speech like dictation into the chat

**Status:** accepted (2026-12-01)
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
  is condensed again later. Claude Code's own documentation names two processes writing one transcript as a way
  to lose messages; the lock and the revision are what keep that from happening here. A single writer (the chat
  window sending its words to the voice service) was weighed and left: the chat's tools, coding mode, pictures
  and browser live in its own process.
- **Speech is dictation into the session.** Each turn records how the owner made the request (`said`) and how
  it was answered (`answered`); the model reads "(said aloud)" or "(typed in the chat)" before a request and
  "(answered aloud)" or "(answered in the chat)" before a reply, and a reply written in the chat reaches the
  voice's model as plain words, so it keeps to its spoken register.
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
- The first time, the chat's saved conversation becomes the session, and the old turns file is removed.

## Consequences

- A restart of either side, an update or a voice change keeps the whole session.
- A long session costs both channels: its summary and newest turns fill each one's `memory_tokens`, and the
  channel with the smaller budget condenses the session for both.
- Two requests at the same moment cost the slower one its own condensing, not its turn.
- Clearing the conversation by voice clears what the chat window remembers too, and the other way round.

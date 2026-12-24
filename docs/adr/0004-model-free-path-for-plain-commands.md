# ADR: Answer plain commands without the model

**Status:** accepted; no new shortcuts since [0013](0013-free-speech-no-new-shortcuts.md)
**Date:** 2026-11-21

## Context and problem statement

Anything the model answers costs one read of the whole prompt (about 2,100 tokens, about 3.3 s at about 640
tokens/s on the reference machine) before it writes a word, and a model that was freed after idling has to load
first (about 107 s cold). Most of what the owner says to Jarvis is "pause", "next song" or "volume 40", which
needs no reasoning. The owner wants those to feel instant.

## Considered options

1. Send every request to the model.
2. Guess intent from fuzzy matching or a small classifier and run the operation.
3. Match a short, exact list of phrasings per operation, run them through the normal path, and leave everything
   else to the model.

## Decision outcome

Chosen option: "exact phrasings, normal path", because it can only save time, never guess: a request that is
not exactly one of the listed phrasings, however close, goes to the model.

- Each operation may have `Shortcut` phrasings. `shortcuts.match` lowercases the request, drops
  punctuation, politeness ("please", "can you", "could you") and the assistant's name, and then requires a full
  match. Requests over 80 characters, and requests that fit two different calls, match nothing. A minus sign
  before a number stays, written as a hyphen, a dash or a minus sign ("volume -10" is not "volume 10"), and "would you" and "will you" stay too, as they ask
  a question ("would you like this song?").
- Only words spoken to Jarvis take a shortcut (`shortcuts.Reach`, set by the voice channel through
  `Hooks.commands`). Typed words (the chat, T3 Code through `jarvis acp`, `jarvis ask`) always reach the
  model, so "continue" answers its question and does not start the music. A request that began as a barge-in
  over Jarvis's own speech ("Jarvis, stop" means stop talking) takes none, and one heard in the follow-up window
  without the wake word takes only a phrasing of two words or more ("next song"; not a lone "stop"). A
  scheduled request's words are the model's, so they take none either (amended 2026-12-01; before, any
  words that reached the agent could take one).
- The matched call goes through the same argument validation, policy decision, confirmation and audit log as a
  call the model writes (`Agent._shortcut`). It is added to the conversation as a model-style tool call, so
  when its result has nothing ready to say, or it fails, the model continues from it and words the answer.
- An operation sets `Result.spoken` to a finished sentence ("Paused.", "Back one.", "Volume's at 40.") when its
  result needs no wording. A sentence built from Spotify's words keeps Spotify's origin; a failure sets none.
- Today these operations have shortcuts: pause, resume, next, previous, set volume, louder and quieter, shuffle
  on and off, like, and now playing. "Pause in five minutes", "shuffle my liked songs" and similar go to the
  model.

### Consequences

- **Good:** about 0.3 s for a plain command, with no model load. Boundaries are unchanged, including the PC-audio
  rules in `docs/adr/0003-pc-audio-is-not-the-owner.md`.
- **Bad:** replies on this path are fixed sentences in the operation's code, and a new operation gets the fast
  path only when someone writes its phrasings and a spoken sentence.

## Amendment (2026-12-24): one table for Python and Rust

The phrasings are in `contracts/shortcuts.json`, one table for all tools, instead of in each operation's code. The
Rust program that works out spoken requests (`host-rs/agent/src/shortcuts.rs`) reads the same table and does the same
with a match: the same gate, the same audit log, and the model goes on from a result that needs words. None was added.

## Related

- `packages/jarvis/src/jarvis/shortcuts.py`, `packages/jarvis/src/jarvis/agent/` (`Agent._shortcut`), `packages/jarvis/src/jarvis/operations.py`,
  `packages/jarvis-host/src/jarvis_host/spotify/ops.py`
- `docs/models.md`: latency

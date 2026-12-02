# ADR: Keep the audio of microphone wakes, off by default, to retrain the wake word

**Status:** proposed
**Date:** 2026-12-01

## Context and problem statement

The microphone wake word sometimes fires on singing. Real and sung wakes score alike, so no score separates
them: a higher threshold, chosen without the audio, would also lose real wakes. Measured from the service's
journal for the seven days to 2026-12-01 (counts and scores only): 360 microphone wakes, 318 followed by a request
and 20 by none. While idle (threshold 0.76) the 9 wakes with no request scored 0.76 to 0.81, the 183 with one 0.76
to 0.95 (median 0.85). A threshold of 0.80 would have dropped 7 of the 9 and 42 of the 183; 0.82 all 9 and 65 of
the 183. A sung line that Jarvis took as a request counts as a request there, so the counts cannot tell the two
apart; only the audio can. [ADR 0012](0012-lower-wake-score-while-speaking.md)
lowered the score needed while Jarvis speaks after measuring what its voice does to recall, and
[models.md](../models.md#wake-word-and-end-of-speech) records the thresholds measured on synthetic and media
audio. Neither includes the owner's own false wakes.

A retrained model needs those false wakes as hard negatives, and Jarvis kept none: wake audio stayed in memory.
Keeping it means recording the microphone, which only the owner can decide, and
[ADR 0003](0003-pc-audio-is-not-the-owner.md) keeps what is heard in PC audio apart from the owner's words.

## Considered options

1. Keep each microphone wake's audio and how it ended, off by default, and retrain on it later.
2. Raise `audio.wake_threshold` (or a model's `audio.wake_thresholds`) now.
3. A threshold per context, such as a higher one while music plays.

## Decision outcome

Chosen option: 1. With sung and real wakes scoring alike, options 2 and 3 trade real wakes for false ones with
nothing to measure the trade on. The clips give that measure and the training data; any change of threshold or
model is a later decision.

- **Setting.** `audio.keep_wake_clips`, `false` by default (`config.AudioConfig`).
- **What a clip is.** What the LiveKit detector scored up to the wake, since its last reset and 3 s at most
  (`audio.Detection`), and about a second of the microphone after it, as 16 kHz 16-bit mono WAV, with a JSON
  file: the wake word model's name, its score, the score it needed, the UTC time and how the wake ended.
- **How it ended.** `no_request`: nothing was made out after the wake (silence, too little speech, or a
  transcript that is empty or a known say-nothing hallucination). `cut_off`: the request or its reply was interrupted, hushed, paused, dropped, not
  admitted or failed, speech to text included. `answered`: the request got its reply, a reply that says it
  failed included. The label says what Jarvis did, not whether the wake was meant: a sung line taken as a
  request is `answered`.
- **Where.** `~/.local/state/jarvis/wake-clips/` (`paths.wake_clips_dir`), 0700 with files 0600, the newest 200.
  Expired with `privacy.keep_days`, listed and deleted by `jarvis forget --everything`.
- **What it records besides you.** A clip is microphone audio. Whatever the speakers play that the microphone
  picks up in about the 3 s before and the second after a wake is saved, a call's voices among it, also with
  `listen_to_pc` on. Accepting that is the owner's decision when turning the setting on.
- **Not kept.** Audio taken from the PC-audio stream; a wake the PC wake word heard too, or whose request
  the echo check found the speakers played (#86); a wake in the
  follow-up window or at the confirm key while PC audio held speech, since the PC wake word is not listened for
  then; a wake said while the owner dictates or whose request dictation takes; a wake ignored while Jarvis is
  idle at the lock screen (one dropped at the lock screen after a reply is kept as `cut_off`); a wake the Azure
  model heard, which has no score. The audio before a wake never reaches back past the follow-up window, a
  point where the microphone was drained or failed, or dictation.
- **Writing** (`wakeclips.WakeClips`) is on a thread of its own, two seconds after the wake ended; a wake not
  that far past its end when Jarvis stops is dropped. A failure is logged and the voice loop goes on.

Jarvis does not send, play or train on the clips by itself.

## Consequences

- **Good:** the owner's own false and real wakes can be measured and trained on before the wake word changes.
- **Bad:** with the setting on, microphone audio is on disk, the start of requests included, and whatever the
  room or the speakers played. With `listen_to_pc` off, a wake the speakers caused cannot be told from the
  owner's.
- **Bad:** a clip with its JSON file is about 128 KiB at most, so 200 take about 26 MB.
- **Unmeasured:** whether 3 s before and 1 s after are enough to train on, and how often `answered` clips are
  false wakes. Labelling them is by ear.

## Related

- [ADR 0003](0003-pc-audio-is-not-the-owner.md): PC audio is not the owner
- [ADR 0010](0010-azure-keyword-wake-word.md): the Azure wake word, which reports no score
- [ADR 0012](0012-lower-wake-score-while-speaking.md): the lower score while Jarvis speaks
- `src/jarvis/wakeclips.py`, `src/jarvis/voice.py`, `src/jarvis/privacy.py`, [privacy.md](../privacy.md)

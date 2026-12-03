# ADR: Keep every request said to Jarvis, microphone and PC audio, off by default, as a training library

**Status:** proposed
**Date:** 2026-12-03
**Amends:** [ADR 0003](0003-pc-audio-is-not-the-owner.md), [ADR 0036](0036-session-transcripts.md),
[ADR 0038](0038-keep-wake-clips.md)

## Context and problem statement

On 2026-12-03 the owner asked Jarvis to record their voice and PC audio whenever they address it, from the wake
word through what is said after it, to build a library of recordings and to train on it where that helps
(#125). Until then Jarvis kept:

- the wake clips of [ADR 0038](0038-keep-wake-clips.md): about 3 s before a microphone wake and a second after
  it, never a wake PC audio heard, never the request said after the wake;
- the transcripts of [ADR 0036](0036-session-transcripts.md): the owner's words as text only, and nothing of a
  request heard in PC audio;
- PC-audio requests in RAM only, as [ADR 0003](0003-pc-audio-is-not-the-owner.md) and `docs/privacy.md` say.

So nothing held a whole request as audio with what was made of it, which is what a wake word retrain (the wake
segment, the owner's own voice as hard negatives) and a speech-to-text check (audio with its words) need. Keeping
it means recording the microphone and other people's voices in PC audio, which only the owner can decide.

## Considered options

1. A library of every request that starts with a wake word, and of follow-ups, from the microphone and PC
   audio alike: the audio from the wake's start through the transcribed capture, with a sidecar and its
   transcript as the label, off by default, size-capped, written off the request path.
2. Lengthen the wake clips (ADR 0038) to cover the request.
3. Keep the audio of microphone requests only, as `JARVIS_DEBUG_AUDIO_DIR` does for debugging.

## Decision outcome

Chosen option: 1. The owner asked for PC audio and their voice both, and for a library, not clips. Option 2
would make the clips (kept 200, expired with `privacy.keep_days`, PC audio never) something else, and option 3
leaves PC audio out.

- **Setting.** `audio.keep_request_audio`, `false` by default (`config.AudioConfig`). `audio.request_audio_max_gb`
  (5 by default) caps it.
- **What a recording is.** For each request the voice loop transcribes (`VoiceRequest._answer`), from the
  microphone or PC audio: what the wake word detector scored before it fired (`audio.Detection.frames`, since its
  last reset and 3 s at most), then the request capture that was transcribed, as one 16 kHz 16-bit mono WAV
  (`voicelibrary.Recording`). A follow-up heard without a wake word is the capture alone, marked `follow_up`. Its
  JSON sidecar (`voicelibrary.sidecar`) holds `source` (`mic` or `pc`) and `app` (the PC-audio app when only one
  is listened to, else null), `origin` (how Jarvis took it: `owner_speech` or `pc_audio`), `wake_word`, `score`
  and `threshold`, `wake_end_sample` (the sample where the wake ends and the request begins), `duration_s`, `time`
  (UTC, when the capture ended), `session` (the transcript session, `Hooks.session`; "" when none),
  `outcome` (`answered`, `cut_off`, `no_request` for no words or a say-nothing hallucination, `duplicate` for
  the microphone's copy of a PC capture, #115), `text` (the transcript, the label) and `heard_in_pc_audio` (PC
  audio heard the same wake, reported up to `SETTLE_S` late).
- **Not kept.** A wake with nothing transcribed after it (silence, too little speech, dictation took it, the
  PC slept, a pause); those are the wake clips' `no_request` (ADR 0038). Speech `pc_audio_listen` hears for the
  owner. Audio from before a drain, a failed capture, the follow-up window's end or dictation, which the
  detector forgets as for the clips (`wakeclips.TappedMic`). An Azure wake has no detection: its recording is the
  request capture, which holds the keyword's tail, with the wake fields null.
- **Where.** `~/.local/state/jarvis/voice-library/YYYY-MM-DD/` (`paths.voice_library_dir`, the UTC day), each
  folder 0700 and of the owner's own, files 0600, a link in the library's or a day's place refused, with
  `index.jsonl` beside the recordings (a line per recording, the sidecar's).
- **Writing** (`voicelibrary.VoiceLibrary`) is on a thread of its own, started at the first recording, `SETTLE_S`
  (2 s) after the request ended; at most `MAX_PENDING` (8) wait, and one more is dropped with a warning, never
  waited for. A failure is logged and the voice loop goes on. Stopping writes what is held.
- **Kept until the cap.** Past `request_audio_max_gb` the oldest recordings go first, a day left with none
  goes whole, and a day's index drops their lines. `privacy.keep_days` does not expire the library: it is meant
  to last. `jarvis forget --everything` and the chat's `/forget all` delete it (`privacy.forget_voice_library`).
- **Detectors.** With the setting on the microphone's detector holds its lead-in even with the wake clips off,
  and PC audio's detector does too: `WakeWord.keep_audio(tries=False)` holds the last 3 s of frames it scores
  anyway, and follows no tries at the wake word (only the clips do, ADR 0038).
- **Training** (`tools/voice_library.py`) exports, to a folder only the owner opens: `positive/`, the wake
  segment of microphone recordings taken as the owner's whose request was answered or cut off; `negative/`, the
  owner's request bodies (wake cut away) with no wake phrase in their label; `stt/`, audio and label pairs; and
  `manifest.jsonl`. The request's transcript starts after the wake, so `--asr-filter` hears each wake segment
  with Jarvis's speech-to-text and drops one that does not start with a wake phrase.

Jarvis does not send, play or train on the library by itself. Nothing leaves the PC except by the owner's copy,
and no recording is committed.

### What this changes in earlier records

- [ADR 0036](0036-session-transcripts.md): a request heard in PC audio is still never written to a transcript.
  With this setting on, its audio and transcribed words are kept in the library, because the owner asked.
- [ADR 0003](0003-pc-audio-is-not-the-owner.md): with this setting on, a request heard in PC audio is no longer
  in RAM only; it is on disk in the library, for training. It is still answered as someone else's.
- [ADR 0038](0038-keep-wake-clips.md): the clips stay as they are. A wake PC audio heard is still not a clip,
  but its request is a recording here, marked.

## Consequences

- **Good:** whole requests with their words, from the owner's room and from PC audio, for retraining the wake
  word and checking speech to text, without a recording session.
- **Bad:** with the setting on, other people's voices in calls and videos that said the wake word are on disk,
  as is whatever the microphone picked up around the owner. A label is Jarvis's own transcript, not a checked
  one.
- **Bad:** about 31 KiB a second of audio; at 5 GiB that is about 46 hours of requests. The library is
  listed in full once per recording to apply the cap.
- **Unmeasured:** how many recordings `--asr-filter` drops, and whether the owner's request bodies make useful
  hard negatives.

## Related

- [ADR 0003](0003-pc-audio-is-not-the-owner.md), [ADR 0036](0036-session-transcripts.md),
  [ADR 0038](0038-keep-wake-clips.md), amended here
- `src/jarvis/voicelibrary.py`, `src/jarvis/voice/request.py`, `src/jarvis/voice/pc.py`, `src/jarvis/privacy.py`,
  `tools/voice_library.py`, [privacy.md](../privacy.md), [wake training](../playbook/wake-training.md)

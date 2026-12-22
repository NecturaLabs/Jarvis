# ADR: Load the speech models once, in a process that voice and web share

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

The voice service and the web server each load the same voices. Measured on the maintainer's PC on
2026-12-22, the web server held 1,019 MiB, about 914 MiB of it speech models (Kokoro 424, Pocket TTS 288,
BlueTTS 202), and the voice service 1,089 MiB with its own copies. Jarvis runs beside games, so the second copy is
memory taken for nothing.

Jarvis's host is moving from Python to Rust one part at a time. The speech models stay in Python with
ONNX Runtime for now, so whatever replaces the web server or the voice service has to reach them from another
language.

## Considered options

1. One Python process with the speech models, reached over a private Unix socket.
2. Map the model files into both processes. ONNX Runtime copies and rearranges the weights as it loads them, so
   little would be shared, and the web server would still need NumPy and ONNX Runtime.
3. Have the voice service serve the web. The web would then be silent while the voice service is stopped or
   restarts, and the voice loop would share its process with web users' work.
4. HTTP on loopback. Every program on the PC could connect, so it would need a secret of its own.

## Decision outcome

Chosen option: 1. `jarvisctl speech` (`jarvis-speech.service`) holds the models. It is off by default
(`audio.speech_process`); with it off each process loads its own, through the same code (`speechproc/engine.py`).

**What moves:** Kokoro, BlueTTS with its Hebrew reader, Pocket TTS, Piper, the noise removal, and for the web also
speech detection, the wake words, live dictation and driving Voxtype or the speech server.

**What stays in the voice service:** its microphone's wake word and speech detection, which score every 80 ms
frame and must work with the speech process down; the check of its own voice for the wake word; PC audio; the
RVC converter, which already runs apart and has one user; Praat; and driving Voxtype, which holds no model there.

**The protocol**, version 1:

- An `AF_UNIX` stream at `$XDG_RUNTIME_DIR/jarvis-host/speech.sock`, 0600 in a 0700 folder. A peer with another user ID
  (`SO_PEERCRED`) is cut off unanswered.
- A message is one line of JSON, at most 128 KiB. With `"bytes": N` in it, N raw bytes follow (at most 1 MiB): 16-bit
  little-endian mono samples, or 32-bit floats for `timed`.
- The client opens with `{"hello": "jarvis-speech", "version": 1, "as": "voice"|"web"|"tool", "data_dir", "audio"}`, where
  `audio` is its `[audio]` table. The answer is the same `hello` and `version`, or
  `{"error": "version", "version": 1}`.
- Then one request at a time: `{"id", "do", …}`. Every message about it carries its `id`. It ends with
  `{"id", "done": true, …}` or `{"id", "error": kind, "message"}`, and `{"id", "alive": true}` comes every 5 s while it is
  worked on.
- `speak` (`voice`, `fallback`, `language`, `speed`, `text`) answers with sound in pieces, `{"id", "bytes", "rate"}`. `load`
  (`voice`, `speed`, `language`) makes a voice ready. `timed` gives a Kokoro voice's sound, then its `symbols`, `frames` and
  `lead`, for each chunk; `symbols` the phonemes alone.
- `hear` and `clean` take sound in pieces and then `{"id", "end": true}`. They answer with `words`, or with the sound
  cleaned. `video_s` in a `hear` is the time limit for a video's sound.
- `listen` and `wake` answer `ready`, then each piece of sound with `heard`: with `words` and `ended`, or with `frame` and
  `phrase` at a wake word. `end` finishes a `listen` with its `words`. `status` says whether anything can hear.
- `{"id", "cancel": true}` stops a request before its next piece of speech, and so does closing the connection.
- Kinds of error: `voice`, `nothing` (no sound for the text), `hearing`, `stopped`, `too_big`, `busy`, `refused`, `failed`.
- Limits: 20,000 characters of text, 10 MiB of sound and 15 minutes a request, 64 connections, of which 8 are kept for the
  voice service. A side that hears nothing for 20 s gives up.

**Whose turn it is:** the voice service's speech is made at once, beside the one piece another request may be at, and
no other piece begins until it is done. Web users take turns, a piece each. The limits per person stay in the web
server.

**When it is down:** a request fails at once and is handled as a voice that cannot load. It waits up to 5 s only when the
process was there within the last 10 s or Jarvis has just started. The voice service listens without it, repeats a
sentence its end cut off, and loads its voice again once it is back; recordings are then transcribed uncleaned. The
unit restarts it after 1 s, up to 30 s apart. A dictation goes on with the next process, from the recording kept here.

**Its unit** starts with the voice service or `jarvis-webchat.service` and stops with the last of them. `jarvisctl setup`
writes and enables it, or removes it when the setting is off. No text or sound is logged or written to disk, except
the private file Voxtype reads, as before.

## Consequences

- **Good:** one copy of each voice. The web server loads no NumPy or ONNX Runtime with the setting on. Either
  side can be replaced by a program in another language. A crash in a speech model no longer takes the voice loop or
  the web server with it.
- **Bad:** one more process and unit. A crash there now silences voice and web together until it is back. Both sides
  must speak the same version: `jarvisctl restart` and `jarvisctl update` restart the speech process, while the web server is
  restarted by whoever runs it.

## Related

- [ADR 0057](0057-speech-server.md) and [ADR 0058](0058-webchat-live-speech.md): the speech server and the web's live
  words, whose work moves here
- `speechproc/`, `unixsocket.py`, `services.py`; [Configuration](../configuration.md#audio-microphone-wake-word-speech-and-voice)

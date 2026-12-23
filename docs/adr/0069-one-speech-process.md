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

Chosen option: 1. `jarvisctl speech` (`jarvis-speech.service`) holds the models. It was off by default until 2026-12-23
(`audio.speech_process`); with it off each process loaded its own, through the same code (`speechproc/engine.py`).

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
  `audio` is its `[audio]` table; a setting of it that is not known here is left out. The answer is the same `hello` and `version`, or
  `{"error": "version", "version": 1}`. Each side checks the other's user ID.
- Then one request at a time: `{"id", "do", …}`, `id` a whole number. Every message about it carries its `id`. It ends
  with `{"id", "done": true, …}` or `{"id", "error": kind, "message"}`, and `{"id", "alive": true}` comes every 5 s while
  it is worked on, never after its end.
- `speak` (`voice`, `fallback`, `language`, `speed`, `text`) answers with sound in pieces, `{"id", "bytes", "rate"}`. `load`
  (`voice`, `speed`, `language`) makes a voice ready. `timed` (`voice`, `text`, `speed`) gives a Kokoro voice's sound, then its
  `symbols`, `frames` and `lead`, for each chunk; `symbols` (`voice`, `text`) the phonemes alone, in its last answer.
- `sounds` (`names`) answers with how each name sounds, as phonemes, so that a name heard wrongly is found by ear. It
  takes 50 names of 200 characters (`names_heard` in `contracts/limits.json`). Added 2026-12-23.
- `read` (`voice`, `fallback`, `whole`) speaks a text that was written to be read. The text comes as raw bytes in UTF-8,
  at most 1 MiB, and then `{"id", "end": true}`. The process makes it sayable and speaks each sentence for itself, at most
  4,000 characters in all; after the sound of each comes `{"id", "said": n}`, how many characters it had. A `whole` text is
  one such sentence. Added 2026-12-23.
- `hear` and `clean` take sound in pieces and then `{"id", "end": true}`. They answer with `words`, or with the sound
  cleaned. `video_s` in a `hear` is the time limit for a video's sound.
- `listen` and `wake` answer `"ready": true`, then each piece of sound with `"heard": true`: with `words` and `ended`, or
  with `frame` and `phrase` at a wake word. With `"request": true` a `listen` is a request after the wake word, which
  `ended` when its speaker stopped. `end` finishes a `listen` with its `words`. `status` answers with `hearing`:
  `available` or `unavailable`. (`degraded` went with the fallback to Voxtype: [ADR 0057](0057-speech-server.md),
  amended 2026-12-22.)
- `{"id", "cancel": true}` stops a request before its next piece of speech, and so does closing the connection.
- Kinds of error: `voice`, `nothing` (no sound for the text), `hearing`, `stopped`, `too_big`, `failed`. `busy` (too many
  connections) and `refused` (what came is no request) have no `id`. After these two, `version` and `too_big` the
  connection is closed.
- Limits: 20,000 characters of text, 10 MiB of sound to a `hear`, `clean` or `listen` (a `wake` has no limit), 256 MiB
  of an answer, a `speed` from 0.5 to 3, a `video_s` up to 900, 2 s for a hello and 10 s for a message to be read.
  There are 64 connections, of which 8 are kept for the voice service, and beside them 16 that have not said hello yet;
  one more of those ends the oldest.
- The client gives up a process that is silent for 20 s during a request, and one that takes 15 minutes for the next
  part of an answer. The process gives up a `hear` or `clean` whose sound stops for 20 s; a `listen` or `wake` may be
  silent for as long as the client stays.

**Whose turn it is:** the voice service's speech is made at once, beside the one piece another request may be at, and
no other piece begins until it is done. Everyone else, web users and tools, takes turns, a piece each. A turn ends when
its piece is made, not when it was read. The limits per
person stay in the web server. Sixteen voices with their settings stay loaded for the voice service and sixteen for the
others, so web users' voices never displace the one Jarvis speaks with.

**When it is down:** a request fails at once: speech as a voice that cannot load, a recording as one that could not be
transcribed. It waits up to 5 s only when the process was there within the last 10 s or Jarvis has just started. The
voice service listens without it, asks once more for a sentence its end cut off, and loads its voice again once it is
back; meanwhile recordings are transcribed uncleaned. The unit restarts it after 1 s, up to 30 s apart. A dictation
goes on with the next process, from the sound the web server kept, and the web's wake word is listened for afresh;
when no process comes back, the page is told that listening ended.

**Its unit** starts with the voice service or `jarvis-webchat.service` and stops with the last of them. A web server
started in any other way counts too: while it runs it holds a small systemd scope that wants the unit. `jarvisctl setup`
writes and enables the unit. No text or sound is logged or written to disk, except
the private file Voxtype reads, as before.

## Consequences

- **Good:** one copy of each voice. With the four voices and the noise removal in use, all processes together held
  2,962 MiB before and 1,913 MiB after (proportional set size, 2026-12-22); the first sound comes no later than it did.
  One start of a process differs from the next by up to 50 ms, more than the socket adds. The web server loads no NumPy or ONNX Runtime. Either
  side can be replaced by a program in another language. A crash in a speech model no longer takes the voice loop or
  the web server with it.
- **Bad:** one more process and unit. A crash there now silences voice and web together until it is back. Both sides
  must speak the same version: `jarvisctl restart` and `jarvisctl update` restart the speech process, while the web server is
  restarted by whoever runs it.

## Amendment (2026-12-23): it is always used

`audio.speech_process` is gone. The voice service and the web server load no speech model of their own any more; `jarvis-web`
asks the process itself ([ADR 0070](0070-the-web-server-moves-to-rust.md)). A file that still has the key is read as before,
whatever its value, and Jarvis says that the key can go.

- **The unit** is written and enabled by every `jarvisctl setup` and every update. It runs only while the voice service or the web
  chat does. A computer that only serves the model (`strata.mode = "backend"`) has none.
- **An update** has the new version enable the unit, so that an update made by an older Jarvis does it, too. It starts the process
  where the voice service or the web chat runs afterwards, and nothing that was off. If the unit cannot be enabled the
  update goes back, and going back disables and removes a unit that was not there before.
- **`jarvisctl doctor`** fails when the voice service or the web chat runs and the process does not answer.
- **Commands that run once** may still load a voice in their own process: `jarvisctl say` when the process is not there,
  `jarvisctl speech-test`, which scores with nothing else running, and the scripts in `tools/`.
- **Without the process** nothing is spoken, and the page says that speech is unavailable, where before each of the two
  could go on by itself. systemd restarts it after 1 s.

**What it holds and takes,** with one Kokoro voice, one BlueTTS voice and the noise removal loaded, silent, on the
maintainer's PC. Memory is the proportional set size, and the first sound the median of 10 short sentences:

| | A process with its own models | The speech service |
|---|---|---|
| Memory | 1,175 MiB in each of two | 1,181 MiB once, and 37 MiB in each of two that ask |
| First sound, Kokoro | 307 ms | 301 ms for the web, 290 ms for the voice |
| First sound, BlueTTS | 165 ms | 112 ms for the web, 132 ms for the voice |

The voice service holds its microphone's models besides, before and after. They are not in these figures.

## Related

- [ADR 0057](0057-speech-server.md) and [ADR 0058](0058-webchat-live-speech.md): the speech server and the web's live
  words, whose work moves here
- `speechproc/`, `unixsocket.py`, `services.py`; [Configuration](../configuration.md#audio-microphone-wake-word-speech-and-voice)

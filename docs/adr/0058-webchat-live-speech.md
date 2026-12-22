# ADR: The web chat hears speech while it is said, and its wake word runs in the browser

**Status:** accepted; amended by [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) (2026-12-13): private wake weights stay server-side behind browser Silero VAD gating
**Date:** 2026-12-10
**Amends:** [ADR 0046](0046-browser-chat-profiles.md)

## Context and problem statement

The web chat's microphone button recorded up to a minute, uploaded it and showed the words afterwards. The owner
asked for two things: to see the words in the message box while they speak, and a continuous mode that waits for
the wake word and then sends what is said to the open chat, or to a new one. Only the microphone may be heard,
never what the computer plays.

Since [ADR 0057](0057-speech-server.md) a Whisper server keeps its model loaded and answers in about 0.3 s, so
speech can be transcribed again and again while it is still going on.

## Considered options

For live words:

1. **Passes over the growing recording**, over a WebSocket, with the same Whisper model as everything else.
2. **A streaming speech model.** Words come sooner, but from another model, with other mistakes, that would also
   have to be loaded beside Whisper.
3. **Uploading short pieces over HTTP.** No new protocol, but Whisper loses the words around each cut, and every
   piece pays for a new request.

For the wake word:

1. **In the browser**, with the same model files as the voice service.
2. **On the server**, with the microphone streamed to it all the time. Simpler, but everything said near an open
   page would leave the device.

## Decision

Passes over a WebSocket, and the wake word in the browser.

- `GET /api/listen` is a WebSocket (`webchat/listen.py`, framed by `wsproto`). It is held to the page's own
  origin, the session and the accepted terms, and the session is checked again every second. A profile has one at
  a time, the service eight.
- `speechproc/dictation.py` transcribes the sound since the last cut about every 0.6 s, always with Whisper's full
  window. After 20 s the sound is cut at its quietest moment and the words before it are settled, so a pass takes
  as long in the fifth minute as in the first. A pass that would wait is skipped: whole recordings go first.
- Live words come only from the speech server. Without one, the words come once, at the end, from Voxtype; one
  that does not answer gives none ([ADR 0057](0057-speech-server.md), amended 2026-12-22). If the connection
  fails, the page still holds the recording and uploads it as before.
- Hands-free, the page runs the models `audio.wake_words` names in a worker, on ONNX Runtime's WebAssembly build,
  with their own thresholds. Signed-in people's pages fetch them from the backend and keep them. Before a wake
  word is heard no sound leaves the device and none is kept.
- After the wake word the same socket ends by itself, by the voice service's own waits (`audio.end_silence_s`,
  `no_speech_timeout_s`, `max_utterance_s`). The words are sent as if typed: to the open chat, to a new one when
  none is open, or steered or queued while a reply runs. What was already in the
  message box stays there. The reply is spoken, whatever **Speak replies** says.
- The page asks the browser to take out everything the computer plays, and refuses an input that is the
  computer's own sound (a monitor or loopback device).
- Jarvis starts no speech while the person talks to the page (added 2026-12-10): the browser's echo removal is
  not relied on for Jarvis's own voice. A reply that became ready meanwhile is dropped when words were heard and
  spoken when none were.
- While the page listens, every reply plays through Web Audio. Measured in Firefox 162, its echo removal took a
  reply played that way down by 59 dB and one played by a media element not at all.
- The page's security policy allows WebAssembly (`'wasm-unsafe-eval'`), which still allows no other code.

## Consequences

- **Good:** words appear 0.8 to 1 s after they are first said, and the final text about 0.3 s after the person
  stops, with the speech model of that day ([measurements with today's](../web-chat.md#speak)).
- **Good:** the browser's wake word is the voice service's: over 1,118 steps of 12 recorded wakes the scores
  differed by less than 0.000001.
- **Bad:** a page hears only while it is open. A phone mutes a page that is hidden or locked.
- **Bad:** a hands-free request is sent without a look at its words, so a misheard name is sent too.
- **Bad:** where the browser can't remove the computer's own sound (Linux offers only part of it), a video that
  says the wake word can wake the page.
- **Bad:** the desktop Jarvis and a listening page in one room both answer.
- The engine adds 3.8 MB to the repository for each version of ONNX Runtime the page ships.

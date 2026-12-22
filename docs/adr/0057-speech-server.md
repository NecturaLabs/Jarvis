# ADR: Speech to text may run on another machine of the owner's

**Status:** accepted; amended 2026-12-10 (below): `large-v3` with beam search, long recordings in parts; amended
2026-12-22 (below): no fallback to Voxtype on this PC
**Date:** 2026-12-10
**Amends:** [ADR 0005](0005-local-only.md), [ADR 0020](0020-model-on-another-machine.md)

## Context and problem statement

Whisper and the local model want the same graphics card. The model fills it, and Whisper needs about 2 GiB more
for each run, so the kernel moves the model off the card and back. Since 2026-12-10 a run without room goes to
the processor, where the model keeps the part of itself that does not fit on the card. Either way the model
pays. The owner decided that nothing Jarvis does may interrupt or slow the model, and that such work moves to a
second machine of theirs.

Measured 2026-12-10 on the reference PC (RX 7900 XT, Ryzen 7 9800X3D, Qwen4-35B-A3B at Q6), a 250-token reply
while each job ran beside it without a break:

| Beside the model | Tokens a second, median | First token, median (worst) | Longest pause in the reply |
|---|---|---|---|
| nothing | 79 | 0.63 s (0.63) | 0.05 s |
| Whisper on this PC's card | 60, 25 at worst | 0.88 s (2.43) | 1.44 s |
| Whisper on this PC's processor | 55 | 0.79 s (0.84) | 0.11 s |
| Whisper on the second machine | 77 | 0.63 s (0.68) | 0.05 s |

Six runs each, in mixed order, with other work on the PC at the time. The kernel had the model off the card for
13.5 s over the six runs with Whisper on it.

Until now ADR 0005 kept speech-to-text on this PC, and ADR 0020 let only the model move.

## Considered options

1. whisper.cpp's own server on another machine of the owner's, asked first, with Voxtype here as the fallback.
2. Voxtype only, on the processor whenever the card is full (as it was).
3. A Whisper server on this PC that keeps its model on the card: it holds 1.9 GB that the local model then
   never gets.
4. A rented machine with a graphics card: sends the owner's voice to a third party and costs money every month,
   against ADR 0005.

## Decision outcome

Chosen option: 1, because it is the only one that takes nothing from the model, and it is quicker and hears as
well ([measurements](../speech-server.md#measured)).

- `audio.speech_server` names it; empty, the default, changes nothing. `audio/speechserver.py` is its client.
  Everything Jarvis transcribes goes through it: spoken requests, PC audio (ADR 0015), the web chat's
  microphone and a video's sound.
- It must be an address, not a name, so no lookup can send the owner's voice elsewhere: this PC's, or one in
  Tailscale's range, which the client sends to only through Tailscale's own link. Some internet providers use
  the same range, so without that a Tailscale that is down would let the voice out unencrypted. The link is
  tied to a connection just after it opens, so such a host may see an empty connection, never a recording. HTTPS is not
  offered, as no authority signs a private address. The client follows no redirect and ignores proxy settings.
- whisper-server has no password. The unit in `deploy/speech/` has the kernel drop every packet that is not the
  Jarvis PC's, and gives the process nothing but the graphics card.
- A transcript is as trusted as Voxtype's: it goes through the same checks on language and hint, and the same
  provenance. Whoever controls the server can put words in the owner's mouth, so it must be a machine the owner
  controls.
- When it fails in any way, Voxtype transcribes on this PC and the server is left alone for 30 s. `jarvis
  doctor` reports a server that is off, and `jarvis update` goes on without it.
- The wake word and voice stay on this PC. A hosted service stays ruled out.

## Consequences

- **Good:** transcribing no longer touches the model's card or processor, and a request is transcribed in
  about 0.3 s instead of 0.8 to 1.5 s.
- **Bad:** a second machine to keep running. While it is off, requests cost the model what they did before.
- **Bad:** the owner's voice crosses their private network, encrypted by Tailscale.
- **Bad:** one recording at a time: a request can wait up to about two seconds behind a minute of a video's sound.

## Amendment (2026-12-10): `large-v3` with beam search, and long recordings in parts

The server ran `large-v3-turbo`, the model Voxtype uses here, without beam search. It now runs `large-v3`
compressed to `q5_0` with `--beam-size 5`, and Jarvis sends a recording of more than half a minute in parts. The
[measurements](../speech-server.md#which-model) are in the server's document.

- **The model.** Over 770 synthetic requests for 385 artists it got 475 names right against turbo's 444 (both with
  beam search; 95 % interval of the difference 14 to 49). On ordinary speech the two are level. It holds
  0.2 GiB more graphics memory, and a short request takes 0.2 s longer, most of it while the request's end is
  still waited for.
- **The parts.** `whisper-server` without timestamps loses the words at the end of each 30-second window: 14 %
  of the words of one-minute recordings (10 % with turbo). Sent in parts, 3.3 % of the words are wrong instead of
  17.1 %, and a spoken request waits behind one part, up to about two seconds, not a whole minute.
- **Not chosen.** Turbo with beam search is quicker and hears names worse. faster-whisper hears as well as
  whisper.cpp with beam search and is no faster, and it has no server: Jarvis would have to write, secure and
  maintain one, with NVIDIA's CUDA libraries beside it. The uncompressed model and `q8_0` are no better and take
  memory from a media server on the same card. Timestamps instead of parts make Whisper repeat itself.
- **What it costs.** While someone dictates in the web chat the words are renewed every 0.87 s instead of 0.65 s. With
  the hint a spoken request carries, noise with nothing said becomes words more often than with turbo (23 of 40
  recordings against 7). A short request is transcribed in about 0.4 s, not the 0.3 s above.

Voxtype on this PC keeps turbo as the fallback.

## Amendment (2026-12-22): the server alone hears

The owner decided that this PC is not the fallback: with `audio.speech_server` set, only the server turns speech
into text. It replaces the fallback to Voxtype in option 1, in the decision's point on a failing server and in the
amendment above, and the consequence that requests cost the model what they did before while the server is off.
Voxtype is not started to transcribe, its settings file is not written and its model file is not read, pinned or
looked for. With the setting empty nothing changes: Voxtype hears on this PC.

A server that fails now costs the words, so the client tries harder:

- There is no rest after a failure in which recordings are refused unasked: each is sent. Only the calls another
  soon replaces, live words and the wake word's ping, are tried once and left out for 5 s after a failure.
- A recording whose connection fails or breaks off, or that gets a 5xx, is sent once more after half a second. An
  answer that takes too long is not asked for again.
- The wait for an answer is 20 s, not 5 s: a late answer beats none, and a busy server hears one recording at a
  time. A stopped request gives up the wait at once.

When that fails too, Jarvis says that it can't reach what turns speech into text, Jarvis Web says speech is
unavailable, and a video goes on without its sound. `jarvisctl doctor` reports a server that is off as a failed
check, and `jarvisctl update` still goes on without it.

- **Good:** no transcription runs on the model's card or processor, whatever happens to the server.
- **Bad:** while the second machine is off, Jarvis hears nothing that needs words. The wake word still wakes it,
  and typing still works.

## Related

- [ADR 0005](0005-local-only.md): still no hosted backend; "this PC" becomes "the owner's own machines" for
  speech-to-text
- [ADR 0020](0020-model-on-another-machine.md): the model on another machine, with the same rule on addresses
- `packages/jarvis-host/src/jarvis_host/audio/speechserver.py`, `packages/jarvis-host/src/jarvis_host/audio/cardroom.py`, `deploy/speech/jarvis-speech.service`,
  [speech-server.md](../speech-server.md), `AGENTS.md`

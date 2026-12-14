# ADR: Turn noise down before transcribing, and make voices only with a maintainer's tool

**Status:** accepted; amended 2026-12-11 (web chat); amended 2026-12-13 (owner-configured local BlueTTS voices)
**Date:** 2026-12-10

## Context and problem statement

Two needs meet in one model. Speech said in a noisy room is transcribed worse, and a voice made from noisy
recordings carries the noise. The owner asked for a reusable cleaner, in front of speech to text if it makes
fewer mistakes there, and for the voice cloning built on it to be part of Jarvis as tools and modules that no
user meets yet.

Cleaning can also do harm: it may take a faint word with the noise. And a cloned voice can be used against the
person it copies.

## Considered options

1. MossFormer2, exported to ONNX, half of its answer mixed with half of the original before transcribing;
   cloning as a package that only a maintainer's script runs.
2. MossFormer2's answer alone before transcribing.
3. DeepFilterNet3, smaller and faster.
4. Sidon, which speaks the recording anew without the noise.
5. Cleaning nothing, and leaving both tools outside the repository.

## Decision outcome

Chosen option: 1, on these measurements (Whisper `large-v3` on the speech server, 2026-12-10; the full table is in
[models.md](../models.md#turning-noise-down-first)):

- With the noise of a real room, half and half cut wrong words from 7.7 % to 6.2 %, and from 16.4 % to 12.9 % where
  the noise was louder than the speech. Quiet reading, recorded conversations in many accents, machine-made hum and
  hiss, and sentences full of names changed by amounts that can be chance (from -0.3 to +0.4 points).
- The cleaned sound alone was no better than the original in any condition beyond chance.
- DeepFilterNet3 made more mistakes than no cleaning (13.1 % against 7.4 %, on `large-v3-turbo`).
- Sidon does not keep the voice: a clone made through it was much less like the person (0.58 against 0.76).

What changes:

- `audio/clean.py` turns noise down on the CPU with ONNX Runtime and NumPy, so Jarvis gains no dependency.
  `audio.clean_speech` (on) puts it before the speech server and Voxtype alike. Without its model file nothing
  is cleaned and nothing else changes. What the voice library keeps is the recording as it was heard.
- `cloning/` makes a BlueTTS voice from recordings. Only `tools/voice_clone.py` uses it: no operation, setting,
  command or page reaches it, so no request, web page or tester can. A made voice is in no list of voices.
- `tools/get_speech_tools.py` fetches the models, when the maintainer runs it. PyTorch is needed once, to
  turn two checkpoints into ONNX files, and lives in an environment of that script's own.

A voice is cloned only from a person who agreed to it, which the tool's help and BlueTTS's vocoder licence
(OpenRAIL-M) both say. Nothing can check that, so offering cloning to anyone but the maintainer needs a new record.

## Consequences

- **Good:** fewer misheard words in a noisy room; a clone closer to the person than the encoder alone makes it,
  by the mark of a speaker model that takes no part in the search.
- **Bad:** about 0.1 s more per second of speech before its words are known, on four processor threads, and about
  0.4 GB of memory while Jarvis runs.
- The room noise of the measurement was found with this same cleaner, as what it took from real recordings, which
  may favour it, and it was added afterwards to speech read aloud.
- No listener has judged a cloned voice beside the person's own; the likeness marks come from models.

## Amended 2026-12-11: the web chat

The web chat turned noise down twice over at first: the page asked the browser to, and an uploaded recording was cleaned
again, while words heard live were not cleaned at all. Now the page turns the browser's noise removal off and keeps
its echo removal, and the service cleans each piece of speech once, for the words that stay. In a real room's noise that
gave 11.1 % wrong words instead of 14.1 %, and the page's wake word was heard at least as often
([models.md](../models.md#turning-noise-down-first)). Cleaning the browser's output again gained nothing.

- A request after the wake word is cleaned at its first pause, while its end is still waited for.
- A dictation is cleaned when it ends, and each piece as it is settled, so a long one does not wait for all of it.
- **Bad:** a dictation's final text comes about 0.9 s later and a request's 0.2 s later (medians).
- **Bad:** where the model file is missing or `clean_speech` is off, the web chat's speech has no noise removal.

## Amended 2026-12-13: owner-configured local BlueTTS voices

`[audio.bluetts.voices.<name>]` lets the owner register local BlueTTS voice style JSON files in `config.toml`
(mirroring `[audio.rvc.voices.<name>]`), with optional `espeak_voice` (such as `en-gb-x-rp`), `gain_db`, `accent`,
`gender` and `about`. Those voices appear in `jarvis voice`, `set_voice` and the web chat's voice catalogue, and
run on the same CPU ONNX BlueTTS engine with live `/api/voice-preview` support. `jarvis.cloning` and
`tools/voice_clone.py` remain isolated from Jarvis's runtime: nothing in Jarvis creates or discovers voice files
automatically, and no custom voice file is bundled.

## Related

- [ADR 0057](0057-speech-server.md): the server the cleaned recording goes to
- [ADR 0044](0044-voice-library.md): the recordings `--mic` and `--pc` read
- [ADR 0006](0006-gpl-licence.md): the licences of the models
- `packages/jarvis-host/src/jarvis_host/audio/clean.py`, `packages/jarvis-host/src/jarvis_host/audio/fbank.py`, `packages/jarvis-host/src/jarvis_host/cloning/`, `tools/voice_clone.py`,
  `tools/get_speech_tools.py`, `tools/export_speech_models.py`, [models.md](../models.md#cloning-a-voice)

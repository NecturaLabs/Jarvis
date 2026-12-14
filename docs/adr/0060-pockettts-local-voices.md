# ADR: Add Pocket TTS as a local CPU voice engine for smooth English clones

**Status:** proposed
**Date:** 2026-12-13

## Context and problem statement

BlueTTS v3 runs on CPU at 44.1 kHz (~30× real-time) and covers Hebrew and English, but even after
fixing English RP espeak-ng IPA mismatches (diphthong guard on word-final happy-vowel mapping,
`ɐ → ə`, and splitting `-ts` affricates) and adding 6 ms raised-cosine chunk fades, its vocoder
retains slight breathy grain (~8.1 dB median HNR) and English accent quality stays tied to espeak-ng
phonemes.

Jarvis stays local, free and CPU-first for speech so the GPU stays free for Strata and games
([ADR 0005](0005-local-only.md)), and every model weight must be compatible with GPL-3.0-or-later
([ADR 0006](0006-gpl-licence.md)). Adding PyTorch or native `sentencepiece` bindings to Jarvis's
runtime environment is undesirable because of install size and maintenance cost.

Measurements taken on 2026-12-13 on the reference machine (Ryzen 7 9800X3D CPU, ONNX Runtime, 6
unseen English sentences, 74 words):

- **BlueTTS v3 (smoothed RP clone)**: UTMOS `4.274` (min `4.17`), DNSMOS `3.474`, HNR `8.08 dB`,
  `163 ms/sentence` (`30.6× RT`), 1/74 STT word diff ("last"/"lost").
- **Pocket TTS ONNX (`english_2026-04`, mixed precision, `temperature=0.50`, `lsd_steps=6`)**:
  - Cold bundle load `165 ms`, voice KV prefill `117 ms` (112 frames).
  - Studio reference: UTMOS `4.193` (min `4.11`), DNSMOS `3.000`, HNR `10.41 dB`, `529 ms/sentence`
    (`6.6× RT`), `0/74` wrong words (vs `lsd_steps=4`: UTMOS `4.136`, min `3.79`, `501 ms/sentence`).
  - Smooth British voice prompt: UTMOS `4.392` (min `4.33`), DNSMOS `3.388`, HNR `10.04 dB`,
    `732 ms/sentence` (`6.9× RT`), `0/74` wrong words.

## Considered options

1. Run Kyutai's Pocket TTS (`english_2026-04`, CC-BY-4.0, ONNX export `KevinAHM/pocket-tts-onnx`)
   directly on `onnxruntime`, `numpy` and Python's standard library (a pure-Python SentencePiece
   Unigram Viterbi tokenizer), with owner-configured `.npz` voice embeddings under
   `[audio.pockettts.voices.<name>]` and automatic fallback to BlueTTS for Hebrew.
2. Keep BlueTTS v3 alone and accept its vocoder grain and espeak-ng phoneme ceiling.
3. Run a GPU speech-LM (such as Qwen3-TTS or Chatterbox) locally or over the LAN.
4. Depend on the upstream `pocket-tts`, `torch` and `sentencepiece` Python packages.

## Decision outcome

Chosen option: 1. It delivers noticeably smoother harmonic timbre and zero-shot accent/prosody
transfer directly from audio on CPU with zero VRAM and zero new Python dependencies.

What changes:

- `packages/jarvis-host/src/jarvis_host/pockettts.py` implements `PocketTTS`, `_UnigramTokenizer`, `save_voice_npz` and
  `load_voice_npz`. Mixed precision (`flow_lm_main_int8.onnx` + FP32 `flow_lm_flow.onnx` and
  `mimi_decoder.onnx`) is the default; `temperature=0.50` and `lsd_steps=6` are the defaults; voice
  prompts are prefilled once into the Flow-LM KV cache on load.
- `packages/jarvis/src/jarvis/config.py` adds `[audio.pockettts.voices.<name>]` (`PocketTtsVoiceConfig`,
  `PocketTtsConfig`) pointing at an absolute `.npz` voice file with optional `about`, `gender`,
  `accent`, `gain_db`, `temperature`, `lsd_steps` and `precision`.
- `pockettts:<name>` is wired through `packages/jarvis-host/src/jarvis_host/voices.py`, `packages/jarvis-host/src/jarvis_host/audio/speaker.py`,
  `packages/jarvis-host/src/jarvis_host/voicefallback.py` (English only; Hebrew falls back to gender-matched BlueTTS or the
  configured fallback voice), the CLI (`doctor`, `voice`, `run`, `--agent`), and the web chat
  (catalogue, profile selection, synthesis and live `/api/voice-preview`).
- `packages/jarvis-host/src/jarvis_host/models.py` pins the five ONNX files' sizes, sha256 digests and CC-BY-4.0 licence so
  `jarvis doctor` verifies them; `tools/get_speech_tools.py --only pockettts` fetches all eight
  pinned bundle files (`213 MB` total, including `mimi_encoder.onnx`).
- `packages/jarvis-host/src/jarvis_host/cloning/pocket.py` and `tools/voice_clone.py --engine pockettts` encode clean
  recordings into compact `float16` `.npz` files (mode `0600`) under `<data_dir>/voices/cloned/`.

What stays as it was and what Jarvis will not do:

- Kokoro remains the default speaking voice; BlueTTS v3 remains the Hebrew and multilingual voice
  engine.
- `jarvis.cloning` and `tools/voice_clone.py` stay isolated from Jarvis's runtime ([ADR 0059](0059-clean-speech-and-clone-voices.md)):
  nothing in Jarvis creates or auto-discovers `.npz` voice files, and Jarvis ships no voice files or
  model weights.
- Jarvis never downloads model files at runtime; `tools/get_speech_tools.py` fetches them only when
  run explicitly.

## Consequences

- **Good:** smoother harmonic quality (`10–16 dB` HNR vs `~8 dB` on BlueTTS), zero-shot English
  accent and cadence copying without espeak-ng, `0/74` WER on the benchmark suite, fast cold start
  (`~282 ms` load + KV prefill), CC-BY-4.0 weights, zero VRAM usage and zero new Python packages.
- **Bad:** 24 kHz sample rate (vs 44.1 kHz on BlueTTS), roughly `3–4×` slower per sentence than
  BlueTTS (`~500–730 ms` vs `~163 ms`, though still `~6.6–7.0×` real-time on CPU), English-only
  (Hebrew relies on `voicefallback`), `~213 MB` disk footprint for the ONNX bundle, and
  `audio.speech_speed` is accepted for interface compatibility without time-stretching Pocket TTS's
  prompt-driven speaking pace.

## Related

- [ADR 0005](0005-local-only.md): local, free execution with no hosted API
- [ADR 0006](0006-gpl-licence.md): licence compatibility with GPL-3.0-or-later
- [ADR 0059](0059-clean-speech-and-clone-voices.md): maintainer-only voice cloning and custom local voices
- `packages/jarvis-host/src/jarvis_host/pockettts.py`, `packages/jarvis-host/src/jarvis_host/cloning/pocket.py`, `packages/jarvis/src/jarvis/config.py`,
  `packages/jarvis-host/src/jarvis_host/models.py`, `packages/jarvis-host/src/jarvis_host/voices.py`, `packages/jarvis-host/src/jarvis_host/voicefallback.py`,
  `packages/jarvis-host/src/jarvis_host/audio/speaker.py`, `packages/jarvis-host/src/jarvis_host/webchat/`, `tools/voice_clone.py`,
  `tools/get_speech_tools.py`, [models.md](../models.md#pocket-tts-pocketttsname),
  [configuration.md](../configuration.md#custom-pocket-tts-voices)

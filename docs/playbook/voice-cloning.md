# Voice cloning playbook

How Jarvis builds, optimizes, benchmarks and serves local BlueTTS v3 and Pocket TTS voices ([ADR 0059](../adr/0059-clean-speech-and-clone-voices.md)). Only clone a voice whose speaker agreed: BlueTTS's vocoder licence (BigScience OpenRAIL-M) forbids impersonation without consent.

## BlueTTS pipeline overview

```mermaid
flowchart LR
    A["Raw 16-bit WAVs"] --> B["Clean (MossFormer2 48 kHz)"]
    B --> V["Optional Silero speech detection (--speech-only)"]
    V --> C["Split on pauses (--split), keep natural cadence"]
    C --> D["Consensus speaker filter (Encoder + CAM++ + ResNet34)"]
    D --> E["Curated ranking (quality, speaker centrality, duration)"]
    E --> F["Reference encoding (144 frames = 10.03 s, -20 dBFS, 15 ms fades)"]
    F --> G["Stage 1: 45D orthonormal manifold CMA-ES (style_ttl)"]
    G --> H["Stage 2: 50-token gain + 8D style_dp cadence CMA-ES"]
    H --> I["Referee gate (ECAPA512 + held-out clips + optional WER)"]
    I --> J["Loudness trim (gain_db -> -22.04 dBFS) + JSON"]
```

### Why each stage matters

1. **Preserve natural pauses and full `style_dp` window (`144` frames / `10.03 s`)**:
   BlueV3's `reference_encoder.onnx` reads `129` compressed frames (`8.99 s`) for `style_ttl` and `144` frames (`10.03 s`) for `style_dp`. Stripping internal pauses with hard energy cuts introduces splice clicks and distorts `style_dp` pacing. Keeping natural pauses inside utterance clips, adding `15 ms` raised-cosine fades at clip seams, and levelling to `-20 dBFS` RMS matches the encoder's training distribution.
2. **Consensus speaker filtering and curated ranking**:
   Filtering with `reference_encoder` alone (`>= 0.61`) can let noisy or off-speaker clips through. Requiring agreement from `CAM++` (`>= 0.72`) and `ResNet34` (`>= 0.68`) removes non-speech and outlier clips cleanly. Ranking weights speech quality, background cleanliness, overall DNSMOS, UTMOS, speaker centrality and clip duration so long, clean, on-speaker clips lead instead of noisy high-treble clips.
3. **Orthonormal acoustic-tangent manifold basis (decoupled `style_ttl` vs `style_dp`)**:
   Instead of coupling `style_ttl` (`12,800` floats) and `style_dp` (`128` floats) in one small redundant SVD, `manifold_directions` builds an orthonormalized `style_ttl`-only basis from:
   - The speaker-offset axis (`own_mean - stock_mean`),
   - Top PCA directions of clean target mixes plus **on-manifold acoustic perturbations** (pitch shifts, formant shifts, 5-band spectral EQ tilts, loudness tangents) passed through `reference_encoder.onnx`,
   - Orthogonalized residual PCA directions from BlueTTS's stock voices.
   Every basis vector stays on the reference encoder's valid manifold and gives the optimizer direct levers for pitch, vocal resonance, warmth and clarity without corrupting `style_dp`.
4. **Two-stage batched CMA-ES with multi-objective loss (zero referee leakage)**:
   - **Stage 1** runs Hansen's canonical CMA-ES (mirrored sampling, rank-1 + rank-$\mu$ covariance adaptation, CSA step-size control) over a rotating 12-sentence training bank, using batched ONNX BlueTTS (`BatchedSpeaker`) and thread-parallel `ParallelJudges` (~2× faster per generation).
   - **Stage 2** refines multiplicative per-token gains across all 50 `style_ttl` tokens (suppressing recording-artifact tokens while reinforcing speaker-timbre tokens), top manifold shifts, and a clean 8D `style_dp` cadence subspace.
   - **Objective** balances `CAM++` and `ResNet34` (centroid + per-utterance mean + `min(CAM++, ResNet34)` so neither model can be gamed), `UTMOS` mean and worst-take floor, `DNSMOS` overall clarity, `F0` pitch match, `F0 IQR` intonation expressiveness, `HNR` harmonic clarity, LTAS spectral match across shared bands up to `14 kHz` (catching >8 kHz buzz or dullness invisible to 16 kHz judges), and manifold L2 regularization.
   - **Validation.** After filtering and ranking, Jarvis keeps all clips from a WAV on the same side of the split. Candidate selection uses the training clips and development sentences. The stronger of the two fitting stages faces a final check against the original voice using reserved clips and `ECAPA-TDNN-512`. These are build checks. For an independent score, set aside separate source recordings before step 1.
5. **Inference-time flow and phonology refinements (`packages/jarvis-host/src/jarvis_host/bluetts.py`)**:
   - **Rising CFG schedule (`cfg_schedule`, e.g. `[2.0, 3.6]`)**: Lower guidance on noisy early flow steps prevents trajectory distortion; higher guidance on late steps locks in speaker timbre cleanly without oversaturation.
   - **Sway sampling (`sway`, e.g. `-0.2`)**: Concentrates slightly more step resolution early in the ODE trajectory at zero extra latency.
   - **Flow steps (`total_step`, `8` or `10`) and cadence (`speed_scale`, e.g. `{"en": 0.96}`)**: `10` steps with gentle rising CFG gives cleaner worst-take naturalness and zero-error pronunciation at ~160–180 ms/sentence on CPU (~22× real-time); `8` steps runs at ~130 ms/sentence (~28× real-time).
   - **English espeak-ng IPA cleanup & chunk smoothing**: Strips spurious trailing palatalization `ʲ`, maps unstressed word-final happy-vowel `ɪ → i` (guarding `/aɪ eɪ ɔɪ/` diphthongs) and RP `ɐ → ə` when `espeak_voice = "en-gb-x-rp"`, splits English `-ts` affricates, automatically prefers FP32 `vector_estimator.onnx` if present, and applies 6 ms raised-cosine edge fades per chunk.

## Standard workflow

The tools use the same `jarvis-host` config and data directory as `jarvisctl`. Check the source recordings before using `--mic` or `--pc`. Both options search the live and sandbox voice libraries. The speaker filter finds a common voice and cannot establish consent.

Fetch the speech-cleaning and cloning models once.

```sh
uv run tools/get_speech_tools.py
```

### 1. Inspect and rank source recordings

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py rank /path/to/recordings --split
```

Clips need at least 1.5 seconds of active audio. With `--split`, pauses separate utterances and continuous passages longer than eight seconds are divided into shorter pieces. Selection requires at least 12 eligible clips and a source in the better half of the ranking that fits within the validation quota (a quarter of the clips, capped at 24). Otherwise the tool warns and skips selection and fitting.

Aim for clean, wide-band (`44.1` or `48 kHz`) speech with minimal reverb, music or sound effects. At least 15–30 clean utterances (60–300 s of speech) give strong results; longer continuous utterances (5–10 s) outperform chopped 2 s fragments.

### 2. Build and fit a voice

A voice that is there is never written over: `build` stops when the name is taken. Give each try a name of its own,
or move the old file away.

Recommended high-accuracy recipe (British RP example; omit `--accent` for US English):

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py build myvoice /path/to/recordings \
    --split --best --fit --rounds 60 --stages 2 --check-words \
    --accent gb --steps 10 --cfg-schedule 2.0,3.6 --sway -0.2 --speed-scale 0.96
```

For lowest CPU latency (~130 ms/sentence instead of ~170 ms), pass `--steps 8`.

### 3. Evaluate on strictly held-out clips and unseen sentences

Never judge a voice only on clips or sentences used during `build`. Keep a separate folder of clean reference clips aside and run:

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py eval myvoice /path/to/heldout_clips
```

The eight evaluation lines are separate from the build sentences. They include questions, contrasts and changes of mood. Add `--runs 3` to score all 24 takes across three seeds. The tool applies the saved gain before scoring. `additional_gain_db` gives the remaining correction to the target level.

New voice files store SHA-256 fingerprints of the input WAVs. The tool refuses byte-identical copies during evaluation, even under different names. It cannot detect edited excerpts, re-encoded copies or overlap with older voices. Keep a separate recording session for evaluation when possible.

Word checks in `eval`, `say` and `build --fit --check-words` send generated speech to the configured speech server when one is set. Use `--unchecked` for offline `eval` and `say` without transcription.

Read the scores together.

- `referee` (`ECAPA512` centroid) and `utt` (per-utterance mean) measure speaker likeness. Check the weakest utterance too. CAM++ and ResNet34 are the two models used during selection.
- `natural` and `min`: UTMOS mean and worst-take floor (aim for `> 4.0` mean, `> 3.5` min).
- `F0` and `IQR`: median pitch and pitch expressiveness range in semitones against the reference speaker.
- `DNSMOS` estimates overall speech quality. `HNR` measures harmonic clarity. A high value alone can favour an overly smooth voice.
- `WPM` counts words per minute of generated audio, including pauses. Full-scale samples flag possible clipping.
- `LTAS`: spectral distance in dB across up to 24 complete bands from 80 Hz to 14 kHz, limited by the lower sample rate.
- `wrong words`: intelligibility via Jarvis's speech-to-text (remember STT may format spelled numbers as digits).
- `ms/sent` and `RT`: CPU synthesis speed.

### 4. Register in `config.toml` (optional)

See [configuration.md](../configuration.md#custom-bluetts-voices) for `[audio.bluetts.voices.<name>]`. The voice JSON itself carries `espeak_voice`, `gain_db`, `total_step`, `cfg_scale`, `cfg_schedule`, `sway` and `speed_scale`; `BlueTTS` validates and applies all of them automatically at runtime.

## Pocket TTS zero-shot voices (`--engine pockettts`)

To replay a known prompt, use one prepared 16-bit WAV of at most 30 seconds. This bypasses cleaning, speaker selection, cutting and splice fades. The encoder still resamples to 24 kHz and controls level. Use it only for a verified single speaker.

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py build replay prepared.wav --engine pockettts --exact-prompt
```

If the recording includes alerts or music between phrases, try `build --speech-only`. It needs the host's Silero model (`vad/silero_vad.onnx`, installed by `tools/get_models.py`). The detector runs after denoising and before splitting. It mutes sounds outside speech, keeps 120 ms of context on each side with a short fade, and trims silent edges. Pauses between phrases keep their duration unless you request `--strip-pauses` or `--split`. With `--no-clean` only detection runs. The detector can miss soft words, retain sounds that overlap speech and accept other speakers. Compare a sample with the original before choosing a voice. Prepared prompts bypass both steps.

For long utterances, the splitter looks for a quiet break near each cut. Pocket also looks for a break near the end of its prompt budget. Both can still cut through a word in continuous speech. Levelling leaves peak headroom even if a loud transient prevents reaching the target level.

For a normal build, compare the same source with full cleaning (default), `--clean-keep 0.5` (half original signal) and `--no-clean` (bypass). Use a distinct output name for each build. Listen for lost consonants, music, chimes and changes in timbre. With several clean WAVs, `--best` scores distinct prompts at the precision saved to disk, using two seeds per development sentence. It compares pitch range with the source so a flat take and an exaggerated one can both lose.

Prefer original recordings. A prompt built from another engine’s output can carry over its pronunciation errors. When comparing prompts, render the same unseen sentences with each voice and check the weakest take as well as the average.

The full install above includes the [Pocket TTS bundle](../adr/0060-pockettts-local-voices.md), the cleaner and the judges. To fetch only the Pocket engine on a host that already has the cleaner and judges, run the following command.

```sh
uv run tools/get_speech_tools.py --only pockettts
```

Use a prompt of at least two seconds. Only BlueTTS supports `--fit` and `--check-words`. Build a compact `float16` `.npz` voice from clean recordings (`--best` picks the strongest prompt window on `heard` clips and evaluates once on `held` clips + `ECAPA512`):

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py build myvoice-pocket /path/to/recordings \
    --engine pockettts --split --best --prompt-seconds 10 --temperature 0.50 --lsd-steps 6
```

`eval` and `say` auto-detect `.npz` vs `.json` voices (or take `--engine pockettts`). Register `.npz` voices under `[audio.pockettts.voices.<name>]` in `config.toml` (see [configuration.md](../configuration.md#custom-pocket-tts-voices)). Pocket TTS runs at `~6.6–7.0×` real-time on CPU (`24 kHz`, English-only; Hebrew replies fall back to BlueTTS automatically).

### Match tone and shorten long pauses

If a Pocket clone sounds muffled, compare it with clean speech from the person who made the recording. Use at least three distinct, single-speaker 16-bit WAVs at 24 kHz or above. Keep the original sample rate. Use training clips for tuning and keep evaluation recordings separate.

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py tune myvoice-pocket myvoice-clear /path/to/clean-training --pause-ms 240
```

This writes a new Pocket archive. It leaves the source archive and the selected voice alone. The tool compares median energy across 13 bands in the reference clips and four generated lines. It stores a smoothed correction of up to 5 dB per band and adds the reference hashes to the evaluation exclusions. Tuning again replaces the previous curve. The correction preserves RMS level before the playback peak limit. It cannot recover missing frequencies or recreate the speaker's pitch contour.

Omit `--pause-ms` to keep all pauses. A limit of 160 to 1000 ms shortens longer quiet intervals inside a render with a 10 ms crossfade. Listen for clipped breaths and rushed transitions. Compare the same lines, seeds and level before registering the new voice.

### Check the saved voice

To check the saved voice without playback or transcription, run the following command. The host narration command `jarvisctl say` accepts Kokoro voices only.

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py say myvoice-pocket "The train is on time." --unchecked --out sample.wav
```

## Choosing between BlueTTS v3 and Pocket TTS

- **Use BlueTTS v3 (`bluetts:<name>`)** for lowest CPU latency (`~160 ms/sentence`, `~30× RT`), `44.1 kHz` output, or bilingual Hebrew + English speech in the same voice.
- **Use Pocket TTS (`pockettts:<name>`)** for smoothest English timbre (`~10+ dB` HNR), natural conversational prosody, and zero-shot accent fidelity without espeak-ng phonemes, with automatic BlueTTS fallback when Hebrew is spoken.

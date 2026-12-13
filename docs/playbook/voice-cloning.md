# Voice cloning playbook

How Jarvis builds, optimizes, benchmarks and serves local cloned BlueTTS v3 voices ([ADR 0059](../adr/0059-clean-speech-and-clone-voices.md)). Only clone a voice whose speaker agreed: BlueTTS's vocoder licence (BigScience OpenRAIL-M) forbids impersonation without consent.

## Pipeline overview

```mermaid
flowchart LR
    A["Raw 16-bit WAVs"] --> B["Clean (MossFormer2 48 kHz)"]
    B --> C["Split on pauses (--split), keep natural cadence"]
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
   - **Objective** balances `CAM++` and `ResNet34` (centroid + per-utterance mean + `min(CAM++, ResNet34)` so neither model can be gamed), `UTMOS` mean and worst-take floor, `DNSMOS` overall clarity, `F0` pitch match, `F0 IQR` intonation expressiveness, `HNR` harmonic clarity, full-band `80 Hz–14 kHz` LTAS spectral match (catching >8 kHz buzz or dullness invisible to 16 kHz judges), and manifold L2 regularization.
   - **Referee isolation**: `ECAPA-TDNN-512` (`ecapa512.onnx`) and held-out recordings never participate in filtering, curation, or fitting; they only decide whether the fitted voice genuinely generalized.
5. **Inference-time flow and phonology refinements (`src/jarvis/bluetts.py`)**:
   - **Rising CFG schedule (`cfg_schedule`, e.g. `[2.0, 3.6]`)**: Lower guidance on noisy early flow steps prevents trajectory distortion; higher guidance on late steps locks in speaker timbre cleanly without oversaturation.
   - **Sway sampling (`sway`, e.g. `-0.2`)**: Concentrates slightly more step resolution early in the ODE trajectory at zero extra latency.
   - **Flow steps (`total_step`, `8` or `10`) and cadence (`speed_scale`, e.g. `{"en": 0.96}`)**: `10` steps with gentle rising CFG gives cleaner worst-take naturalness and zero-error pronunciation at ~160–180 ms/sentence on CPU (~22× real-time); `8` steps runs at ~130 ms/sentence (~28× real-time).
   - **English espeak-ng IPA cleanup**: Strips spurious trailing palatalization `ʲ` (absent from BlueV3's training G2P) and maps conservative word-final `ɪ` to modern RP `i` when `espeak_voice = "en-gb-x-rp"`.

## Standard workflow

Fetch the speech-cleaning and cloning models once:

```sh
uv run tools/get_speech_tools.py
```

### 1. Inspect and rank source recordings

```sh
PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent \
  uv run python tools/voice_clone.py rank /path/to/recordings --split
```

Aim for clean, wide-band (`44.1` or `48 kHz`) speech with minimal reverb, music or sound effects. At least 15–30 clean utterances (60–300 s of speech) give strong results; longer continuous utterances (5–10 s) outperform chopped 2 s fragments.

### 2. Build and fit a voice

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

Read these together:
- `referee` (`ECAPA512` centroid) and `utt` (per-utterance mean): independent speaker likeness.
- `natural` and `min`: UTMOS mean and worst-take floor (aim for `> 4.0` mean, `> 3.5` min).
- `F0` and `IQR`: median pitch and pitch expressiveness range in semitones against the reference speaker.
- `LTAS`: 24-band `80 Hz–14 kHz` spectral distance in dB (catches high-frequency muffling or buzz).
- `wrong words`: intelligibility via Jarvis's speech-to-text (remember STT may format spelled numbers as digits).
- `ms/sent` and `RT`: CPU synthesis speed.

### 4. Register in `config.toml` (optional)

See [configuration.md](../configuration.md#custom-bluetts-voices) for `[audio.bluetts.voices.<name>]`. The voice JSON itself carries `espeak_voice`, `gain_db`, `total_step`, `cfg_scale`, `cfg_schedule`, `sway` and `speed_scale`; `BlueTTS` validates and applies all of them automatically at runtime.

## Future enhancement notes (alternative engines)

BlueTTS v3 stays Jarvis's default local cloning backend because it runs on CPU at 44.1 kHz (~22–30× real-time), uses zero VRAM (leaving the GPU free for Strata and games), needs no network hop, and supports English plus Hebrew/DE/ES/IT.

If a future voice requires stronger dynamic emotional expressiveness or zero-shot accent transfer directly from audio without relying on espeak-ng phonemes:
- **CPU-first flow/streaming candidates**: Pocket TTS (~100M, ~6× RT on CPU, ~200 ms TTFA) and LuxTTS / ZipVoice (48 kHz flow-matching, fast on CPU).
- **LAN/GPU speech-LM candidates** (e.g. a dedicated local speech host with 6+ GB VRAM alongside Whisper): Qwen3-TTS or Chatterbox Turbo (higher dynamic expressiveness and native accent copying, at the cost of GPU VRAM and network/server dependency).
Any new runtime engine requires an ADR, licence verification against GPL-3.0-or-later, and head-to-head benchmarking on the same locked held-out speaker/unseen-sentence suite.

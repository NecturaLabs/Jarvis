# ADR: Event-driven Stage-2 bidirectional wake verifier behind a shadow-first switch

**Status:** proposed
**Date:** 2026-12-07

## Context and problem statement

Jarvis listens continuously with LiveKit v2 causal streaming Conformer wake models (`hey_jarvis`,
`yo_jarvis`) at 0.50 ms per 80 ms frame (0.62% of one CPU core per phrase, 0 GPU/VRAM, measured
2026-12-07 on this PC). A single causal 1.8M-parameter streaming model carries both high recall on
quiet, muttered, barge-in, and accented speech and near-zero false wakes on singing, vocal music,
and TV audio. Lowering `audio.wake_threshold` recovers missed owner attempts (real near-misses
measured at 0.50–0.57 on 2026-12-07) and narrows the 20–29 percentage-point recall drop measured on
Hebrew-accented pronunciation, but exposes the detector to singing and background speech spikes.

Because Jarvis runs locally on CPU while idle beside games ([ADR 0005](0005-local-only.md)), any
second-stage verification must add 0% idle CPU, 0 GPU/VRAM, zero new runtime dependencies (staying
GPL-3.0-or-later compatible per [ADR 0006](0006-gpl-licence.md)), and negligible latency on clear
wakes.

## Considered options

1. Event-driven Stage-2 non-streaming bidirectional ONNX verifier (`S2-A`, 2.0 s window, INT8 ONNX
   via existing `onnxruntime` + `numpy`) triggered only on Stage-1 gray-zone hits between
   `wake_threshold` and `wake_verifier_instant`, rolled out behind `audio.wake_verifier = "off" | "shadow" | "on"`.
2. Zero-shot phonetic or ASR verifier (`sherpa-onnx` Zipformer KWS or Moonshine-Tiny) on every
   candidate trigger.
3. Single-stage streaming Stage-1 only (retraining and threshold tuning without a second pass).

## Decision outcome

Chosen option: 1, gated on passing the offline Stage-1 + Stage-2 cascade benchmark (joint 24 h
media FPPH <= 0.05/h, singing FPPH <= 0.10/h, accented & real-speaker recall >= 96%, Stage-2 p95
CPU latency <= 60 ms) before enabling `"shadow"` or `"on"`.

- **ONNX contract (`jarvis-wake-verifier-v1`).** Input `audio` (`float32`, shape `[1, 32000]`, 2.0 s
  at 16 kHz in `[-1, 1]`), output `probs` (`float32`, shape `[1, 3]` = `[P(hey_jarvis),
  P(yo_jarvis), P(singing_or_music)]` post-sigmoid), custom metadata `format=jarvis-wake-verifier-v1`,
  `phrases=hey_jarvis,yo_jarvis`, `sample_rate=16000`. Runs on `CPUExecutionProvider` with
  `quiet_session_options()` (1 thread, 0 GPU/VRAM, 0% idle CPU). Prototype benchmarked on 2026-12-07
  at 1.64 MB INT8 ONNX and 2.08 ms p95 CPU latency.
- **Settings (`config.AudioConfig`).**
  - `audio.wake_verifier`: `"off"` (default), `"shadow"`, or `"on"`.
  - `audio.wake_verifier_model`: model stem under `<data_dir>/wake/` (default `"wake_verifier_int8"`).
  - `audio.wake_verifier_threshold`: probability needed to accept a gray-zone hit (default `0.5`).
  - `audio.wake_verifier_instant`: Stage-1 score at or above which Stage-2 is bypassed for 0 ms added
    lag on clear wakes (default `0.85`).
- **Fail-open rule.** If `wake_verifier` is `"shadow"` or `"on"` and the verifier file is missing,
  invalid, throws at runtime, or sees a phrase outside `hey_jarvis`/`yo_jarvis`, `WakeWord` logs a
  warning and accepts the Stage-1 detection so a bad or absent verifier never leaves Jarvis deaf.
- **Shadow mode and audit.** In `"shadow"` mode Stage-2 scores gray-zone hits without suppressing
  them. Every gray-zone rejection (or would-reject in shadow mode) writes a `wake_stage2_rejected`
  audit event with numbers and model name only (`model`, `stage1_score`, `verifier_score`,
  `singing_score`, `latency_ms`, `shadow`) and is hidden from the chat activity feed (`NOT_SHOWN`).
- **Bounded rejection clips.** When `audio.keep_wake_clips` is true ([ADR 0038](0038-keep-wake-clips.md)),
  Stage-2 rejections save their 2.0 s audio and numeric JSON sidecar (`kind: "stage2_rejected"`) to
  `~/.local/state/jarvis/wake-clips/rejected-<ns>.wav` (mode 0600, newest 100 kept, pruned apart from
  `wake-` and `near-` clips) to feed local retraining.
- **What Jarvis will not do.** Jarvis adds no new runtime dependency, runs no GPU inference for wake
  verification, adds no extra wake phrases beyond `hey_jarvis` and `yo_jarvis`, and never uses
  Stage-2 when `audio.wake_verifier = "off"`.

## Consequences

- **Good:** lets Stage-1 operate at a higher-recall threshold while suppressing singing, vocal music,
  and TV false triggers in ~2–40 ms on gray-zone hits only, with 0 ms added lag on clear wakes and
  0% idle CPU.
- **Good:** `"shadow"` mode validates rejection accuracy on real room audio through numeric audit
  counts before enforcement.
- **Bad:** holding the last 2.0 s of 16 kHz PCM frames in `WakeWord` adds ~64 KiB of RAM while the
  verifier is active, and gray-zone rejections in `"on"` mode can suppress a real quiet wake if
  Stage-2 is miscalibrated.
- **Unmeasured:** live false-reject rate on the owner's desk audio until Phase 3/5 shadow week
  completes.

## Measured on 2026-12-07

- The first verifier, trained by `tools/wake_l4_train.py` on Stage-1's hard-negative windows from
  solo singing, Jarvis's replies and read speech plus augmented wake phrases and confusables, is
  1.66 MB as INT8 ONNX and takes 1.53 ms (median) and 1.77 ms (95th percentile) on one CPU thread.
  On its held-out windows it is right 97.3 % of the time for each phrase and 98.9 % for singing.
- The cascade fails the gate. Run behind the deployed Stage-1 models (gray zone from 0.30, Stage-1
  alone from 0.85, verifier threshold 0.5), it does cut media false wakes. But it rejects too many
  real wakes. At its own threshold, real-speaker recall falls from 90.1 % to 65.4 % ("hey jarvis") and
  from 99.2 % to 59.6 % ("yo jarvis"). Clean recall falls from 95.3 % to 86.7 %. At the deployed
  models' false-wake rate (0.2 an hour on half of the media), clean recall falls to 47 % and 37 %.
  The verifier is right on its own held-out windows but misses the benchmark's voices. So the
  runtime wiring is not merged and the setting stays `"off"`, until a verifier trained on more
  varied positives passes the gate.

## Related

- [ADR 0005](0005-local-only.md): local-only execution and idle resource rules
- [ADR 0006](0006-gpl-licence.md): GPL-3.0-or-later licence compatibility
- [ADR 0012](0012-lower-wake-score-while-speaking.md): lower wake threshold during Jarvis speech
- [ADR 0038](0038-keep-wake-clips.md): `audio.keep_wake_clips` bounded private clip retention
- `src/jarvis/audio/wake.py`, `src/jarvis/config.py`, `src/jarvis/wakeclips.py`,
  `src/jarvis/cli/run.py`, `src/jarvis/activity.py`, `tools/wake_colab_stage2.py`

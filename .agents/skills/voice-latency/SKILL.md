---
name: voice-latency
description: How to read how long a spoken request takes - the `voice_timing` audit event, `tools/audit_stats.py --latency`, what each field means and the targets for it. Use when a latency complaint, a change to the voice pipeline (capture, transcription, the model, the speaker) or a design question needs real numbers, and before claiming a spoken request got faster or slower.
---

# Read the voice's latency

Each spoken request records one `voice_timing` event in the audit log, with numbers only and no text. Read it with
the tool, never by hand (`audit-log-review` lists what else the log holds and why raw lines stay out of reports):

```sh
uv run python tools/audit_stats.py --latency --via voice --last 500
uv run python tools/audit_stats.py --latency --via voice --json
```

It prints, per field, how many requests recorded it and the median, 90th and 99th percentile and largest value,
over the newest `--last` requests, with the dates they cover. A field a request did not record is left out of that
field's count, so read the counts too. A log with no `voice_timing` events (written before the voice service recorded them, or by a
build without them) reports "no voice_timing events": say that instead of inferring a figure from other events.

## The fields

All times are seconds, except `wake_to_cue_ms`. The exact start and end of each is in the code that records the
event (`src/jarvis/voice/`); check there before comparing numbers across a change to it.

| Field | What it is |
|---|---|
| `wake_to_cue_ms` | From the wake word heard to the listening cue playing, in milliseconds: what starting a player costs. |
| `capture_s` | The request's audio capture. |
| `stt_s` | Speech to text: `voxtype transcribe` on the captured audio, a model load included. |
| `agent_s` | The agent's work on the request: the model's calls and the tools. |
| `first_words_s` | The first words of the reply, written and handed to the speaker. |
| `first_audio_s` | The first samples of the reply reaching the player. |
| `spoken_s` | The reply spoken to its end. |

`first_audio_s` is the number the owner feels. The others say where it went: a long `stt_s` is the transcription
model loading, a long `agent_s` is the prompt read (see `tools/prompt_size.py`) or the tools, and a gap between
`first_words_s` and `first_audio_s` is the voice synthesis and the player.

## Targets

From the practices audit of 2026-12-01 (`docs/playbook/practices-audit.md`), the voice's feel and what changed it:

- Every spoken request is acknowledged within 0.3 s of the last word (the heard cue). The
  [optional wake feedback check](../../../docs/playbook/owner-runs.md#wake-feedback) describes what to listen for.
- No stretch over 3 s without a sound while a request runs (the working lines, `audio.working_line_s`).
- Transcription: 90th percentile of `stt_s` under 1.2 s. Before the event existed the service log gave a median of
  0.79 s and a 90th percentile of 3.86 s over 421 requests, with 17% over 2 s.
- End of speech: a turn-completion model must cut the median wait (`capture_s` beyond the speaking itself) by at
  least 0.3 s without clipping more requests, or it stays off.
- End of capture to the first words: the service log before the event gave a median of 5.2 s and a 90th
  percentile of 17 s over 394 requests (76% waited over 2 s); judge a change against the same measure, `first_words_s`
  where it starts at the end of capture.

## Reporting

Say how many requests and which dates the numbers cover, and from which build (the event is recent: older logs have none).
Compare like with like: the same `--via`, a similar `--last`, and a model cache that is warm or cold in both
(`prompt_primed` and a first `model_call` with `reused_tokens` of 0 mark a cold read). Report counts and
percentiles only: nothing the owner said or Jarvis answered.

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
event (`packages/jarvis-host/src/jarvis_host/voice/`); check there before comparing numbers across a change to it.

| Field | What it is |
|---|---|
| `wake_to_cue_ms` | From the wake word heard to the listening cue playing, in milliseconds: what starting a player costs. |
| `capture_s` | The request's audio capture. |
| `stt_s` | Speech to text: `voxtype transcribe` on the captured audio, a model load included. |
| `agent_s` | The agent's work on the request: the model's calls and the tools. |
| `first_words_s` | The first words of the reply, written and handed to the speaker. |
| `first_audio_s` | The first sound of the request handed to the player: the reply's, or a working line said before it (a spoken acknowledgement played apart is not counted). |
| `spoken_s` | The reply spoken to its end. |
| `stt_early` | True when the transcript was made at the request's last pause, before the end of speech. |
| `audio_s` | The request's audio, in seconds: transcription time grows with it. |
| `stt_runs` | Voxtype runs made for the request: early ones (stopped ones too) and its own. |
| `model_cached` | Whether the speech model's file was in memory as the capture ended; left out when unknown. |
| `primed` | Whether the model read the request's start ahead at the wake word (`conversation_primed`); left out when it had nothing new to read or none ran (PC audio, over speech). |
| `first_read_tokens` | The tokens the request's first model call read anew (its prompt less what the server reused). |

`first_audio_s` is the number the owner feels. The others say where it went: a long `stt_s` is the transcription
model loading, a long `agent_s` is the prompt read (see `tools/prompt_size.py`) or the tools, and a gap between
`first_words_s` and `first_audio_s` is the voice synthesis and the player.

Splitting the slow ones (#91): `stt_s` by `stt_early`, `stt_runs` and `audio_s` (and `model_cached`, which the
2026-12-03 split found not to be the cause); `agent_s` by `first_read_tokens`. Before the read-ahead, every
owner request's first call reused only the pinned prompt and tools and read the whole remembered conversation
anew (600 to 7,200 tokens). To judge the read-ahead, compare `first_read_tokens` and the first `model_call`'s
`seconds` for requests with `primed` true against the rest, and against the log before it (median 1,029
tokens anew at a warm start, 2026-12-01 to 2026-12-02). Strata's own log line per call (`prompt N tokens = R
reused + X read in T ms`) gives the same split server-side.

## From the model to the speaker

The gap between `first_words_s` and `first_audio_s` is the voice's own work, and the log cannot split it. Time
it without a model server with `uv run tools/voice_first_audio.py` (start it silent, as `run-silent` says): a
paced scripted model (`--tokens-per-s`, default 60, the owner's median decode rate; `--first-token-s`), the
real agent, voice loop, voice and own-voice check, and a stand-in player that notes its first byte. It prints
the median, 95th percentile and largest time from the model's first token to the first sample, for short,
long and after-a-tool replies; `--acknowledge spoken` includes the line for a request taken. What that time
is made of, in order: the text up to the end of the first piece (a sentence, or a first clause of 24
characters or more at a comma, semicolon, colon or clause dash), a line or cue still playing, the first
piece's synthesis (Kokoro on the CPU: about 0.11 s plus 5 ms a phoneme), the own-voice wake check (25 to 100
ms by length) and the player's start, which overlaps the synthesis once the voice's rate is known. Other
processes using the CPU slow the synthesis: run the before and after of a change interleaved, not one after
the other, and say how loaded the machine was.

## Targets

From the practices audit of 2026-12-01 (`docs/playbook/practices-audit.md`), the voice's feel and what changed it:

- Every spoken request is acknowledged within 0.3 s of the last word (the heard cue). The
  [optional wake feedback check](../../../docs/playbook/owner-runs.md#wake-feedback) describes what to listen for.
- No stretch over 3 s without a sound while a request runs (the working lines, `audio.working_line_s`).
- Transcription: 90th percentile of `stt_s` under 1.2 s. Before the event existed the service log gave a median of
  0.79 s and a 90th percentile of 3.86 s over 421 requests, with 17% over 2 s.
- End of speech: a turn-completion model must cut the median wait (`capture_s` beyond the speaking itself) by at
  least 0.3 s without clipping more requests, or it stays off.
- The model's first token to the first sample, from `tools/voice_first_audio.py` (2026-12-03, 60 tokens a
  second, acknowledgements spoken): medians of 0.83 s for a short reply,
  1.17 s for a long one and 0.87 s after a tool, 95th percentiles 1.01, 1.90 and 1.07 s, on a loaded CPU
  (ADR 0008's amendment has the table). A change that makes these slower needs a reason.
- End of capture to the first words: the service log before the event gave a median of 5.2 s and a 90th
  percentile of 17 s over 394 requests (76% waited over 2 s); judge a change against the same measure, `first_words_s`
  where it starts at the end of capture.

## Reporting

Say how many requests and which dates the numbers cover, and from which build (the event is recent: older logs have none).
Compare like with like: the same `--via`, a similar `--last`, and a model cache that is warm or cold in both
(`prompt_primed` and a first `model_call` with `reused_tokens` of 0 mark a cold read; `conversation_primed`
before a request marks a read-ahead). Report counts and
percentiles only: nothing the owner said or Jarvis answered.

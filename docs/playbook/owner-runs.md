# Owner runs

The checks only the owner can make, because they need this PC's microphone, speakers, services or an account.
Tests and agents cannot stand in for them, and a feature is not finished until its run is recorded (a fix for
something the owner found is done when the owner confirms it).

**The rule** ([CONTRIBUTING.md](../../CONTRIBUTING.md#pull-requests)): work on a new feature area starts after
the previous area's run below is recorded or waived. A waiver is a dated line in the table saying why.

Each run takes about ten minutes. Run them in this order: the first four are what a person notices first, and
the rest are the hardware checks the roadmap still lists as open. Say what happened, not only pass or fail:
the numbers and what was heard go in the "Result" column, with the date (UTC).

| # | Run | Issue or document | Result |
|---|---|---|---|
| 1 | [Voice latency](#1-voice-latency) | #12, [README.md](README.md#owner-run-for-speaking-while-writing-12) | not run |
| 2 | [Wake feedback](#2-wake-feedback) | [configuration.md](../configuration.md#audio-microphone-wake-word-speech-and-voice) | not run |
| 3 | [Interruption](#3-interruption-and-hold-to-listen) | [ADR 0008](../adr/0008-speak-while-writing-and-barge-in.md), #13 | not run |
| 4 | [No questions](#4-no-questions) | [ADR 0041](../adr/0041-nothing-asks-before-an-action.md) | not run |
| 6 | [Wake word misses and false wakes](#6-wake-word-misses-and-false-wakes) | #3, [wake-training.md](wake-training.md) | not run |
| 7 | [Model service under desktop load](#7-model-service-under-desktop-load) | #2, [README.md](README.md#owner-runs-for-the-service-units-33) | not run |
| 8 | [Clean install and update](#8-clean-install-and-update) | #16, #21 | not run |
| 9 | [Spotify by voice](#9-spotify-by-voice) | #7 | not run |
| 10 | [Lock, suspend, microphone and model drive](session-transitions.md) | [session-transitions.md](session-transitions.md) | not run |
| 11 | [Follow-up listening and the bar module](#11-follow-up-listening-and-the-bar-module) | #11, #14 | not run |
| 12 | [Research, spoken check](#12-research-spoken-check) | #10, #20 | not run |

Two measurements `docs/plan.md` calls for are not recorded either: the 200-request model eval with its gate
(phase 1, the `tools/router_bench.py` run) and the wake test of 8 hours and 100 wakes (run 6).

## 1. Voice latency

The first thing a person feels: how long Jarvis takes to start answering. Jarvis runs normally, the model
loaded (`jarvis status`).

1. Ask ten spoken requests in your own words: five that need no tool (a fact, a sum, small talk) and five
   that need one (the time, music, a search).
2. For each, note the seconds from your last word to Jarvis's first word, with a stopwatch or by counting.
3. Read the same requests' timings from the audit log with the `audit-log-review` skill (counts and times only).

Record the median and the slowest of each group, and whether the answer started within 1 s for the plain ones.
For comparison, the 2026-12-01 audit found a median of 5.2 s and a 90th percentile of 17 s over 394 requests.

## 2. Wake feedback

1. Say the wake word, then nothing. With `audio.acknowledge = "spoken"` (the default), expect a short line
   that names you at once ("Yes, …?"), then the low note once nothing came. With `"sounds"`, expect the chime
   at once and, after `audio.wake_greeting_s` (1.5 s), a short spoken greeting, then your request taken
   without the wake word.
2. Say the wake word, wait for the line, then ask something that takes a few seconds. Expect a short "Sure,
   on it." line before the answer, and none for a quick answer. With `"sounds"`, expect the chime, then, as
   soon as you stop speaking, the soft falling "heard" cue before any answer.
3. Ask something slow (a search). Expect one spoken progress line after `audio.working_line_s` (3 s), and none
   once words are on their way.
4. Ask for a deep look at something people argue about ("dig into what people say about standing desks"). Expect
   two or three short lines in Jarvis's own words and your chosen style while it searches and reads (what it is
   checking, what it is finding), each different, none over the answer, and a longer look than a quick question
   gets (#120). Then ask a quick question and expect no more than one such line.
5. Say the wake word ten times from your usual seat. Count misses.

Record what each sound was, the delay of the heard cue, and the misses out of ten.

## 3. Interruption and hold-to-listen

1. Ask for a long answer (a story or an explanation). While Jarvis speaks, say the wake word and a new
   request. Expect the reply to stop at once and the new request to be answered.
2. Say only the wake word over a reply, then nothing. Expect the reply to go on from the sentence it cut after
   about 2 s.
3. Ask a question that needs a yes, and speak over the question: that counts as no.
4. On speakers, let a long reply play for two minutes without speaking. Jarvis's own voice must not stop it.

Record which of these held, and the wake word's reliability over speech on your setup (headphones or speakers).

## 4. No questions

1. Ask for something that changes things (pause the music, write a file in your workspace folder). It runs
   with no question.
2. Switch a tool off (`jarvis tools`), ask for it: it is refused, and nothing asks. Switch it back on.

Record anything Jarvis asked before acting: since ADR 0041 it should ask nothing.

## 6. Wake word misses and false wakes

[wake-training.md](wake-training.md) has the benchmark. The owner's part: eight hours of the usual desk audio
(music, calls, a video) with Jarvis running and the wake word on, counting false wakes from the log; then 100
spoken wakes in normal voice, counting misses. Record both counts and the threshold in use.

## 7. Model service under desktop load

The checks listed under [owner runs for the service units](README.md#owner-runs-for-the-service-units-33), and the
plan's measurements for phase 1: cold and warm load time, time to first token, tokens a second, peak memory
and VRAM, and a game running beside the loaded model with its frame time.

## 8. Clean install and update

On a clean user or a spare account: the one-line installer, `jarvis doctor`, then `jarvis update` to a newer
commit and back through a failed update (the rollback). Record what the installer asked and any step that
needed more than the docs say.

## 9. Spotify by voice

With your own developer app: log in, then play a song, an album, a playlist and liked songs by voice, pause,
skip, change the volume, queue a song and ask what is playing. Record any request that played the wrong thing.

## 11. Follow-up listening and the bar module

Follow-up (`audio.follow_up_s`, 6 s): after an answer, speak the next request without the wake word; then stay
quiet and check the window closes, and play a video and check no window opens. Bar module: add it to the bar as
[configuration.md](../configuration.md#the-omarchy-bar-module-14) says and watch it change through a request.

## 12. Research, spoken check

Ask for a sourced answer (a recent fact, a page's summary). Open the sources it names and check them against what
Jarvis said. Record any claim the source did not support.

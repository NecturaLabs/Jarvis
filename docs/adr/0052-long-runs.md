# ADR: Long runs: time is the ceiling, the run compacts and goes on, and the model is shared per call

**Status:** proposed. Amended 2026-12-14 (below) for Web restart checks.
**Date:** 2026-12-09
**Amends:** [ADR 0017](0017-coding-mode.md), [ADR 0045](0045-model-narrates-its-research.md), [ADR 0046](0046-browser-chat-profiles.md)

## Context and problem statement

The owner asked on 2026-12-09 that Jarvis may work on one request for an hour or more, that research gets the
same room, that other users' requests run between a long run's steps on the one model, and that a run goes on
by itself after its context is compacted. They also asked that the web chat's waiting line be clear and that
its context meter move while work goes on.

Before this, a request ended at its step, call, look-up or time limit: in the web chat 18 calls, 36 tool
calls and 170 s in coding mode and 90 s otherwise, hardcoded in the worker; on the desktop `[coding.chat]`
gave 60 steps, 120 calls and 30 minutes; a thorough look-up 15 look-ups and 300 s. Inside a request only old
tool results were shortened, so an hour of work overflowed the window. A web request held the one model slot
from its first call to its last, so another user waited for a whole run. A closed tab ended the run, and a
backend restart threw it away.

## Considered options

1. Time as the only ceiling for long runs, a no-progress guard, compaction inside the request, the model
   held per call, and web runs that outlive the connection and a restart.
2. Raise the existing caps and keep the rest.
3. Hand long work to a separate background job with its own agent.

## Decision outcome

Option 1. Raised caps still end a long run at an arbitrary step, and a separate job would be a second agent,
which the product rules forbid.

- **Budgets.** Coding mode (`[coding.chat]`) and a thorough written research request (`[chat]`
  `thorough_seconds`, `thorough_lookups = 0`) run up to 4 hours by default, settable to 24. Their step and
  call ceilings are set so high that time ends a run first. Both are the model's own call (`switch_model`,
  a search's `depth`), never a phrase (ADR 0013). Quick requests and every spoken request keep their short
  limits. Every web profile gets the same budget.
- **No-progress guard.** `no_progress_calls` (12) model calls in a row with no new successful call and no
  change to the todo list end the request the way a step limit does, with what is done and what is left
  (audit `no_progress`, counts only). Compaction calls do not count; the repeat check stays.
- **Compaction inside a request** (`agent/longrun.py`). Old call arguments are first cut like old tool
  results. When that is not enough, the model summarises the work so far, keeping the owner's words and
  steers, the todo list, files touched, sources and the newest exchanges, and the request carries on at once
  from the summary, any number of times. A failed summary is retried once, then the oldest exchanges are
  dropped; compaction never ends a run. Provenance is kept: the request's outside-text marks stay, and a
  summary of work that read outside text is outside text itself (ADR 0033, ADR 0042).
- **Hooks for front ends.** `Hooks.context` (how full the context is, after each call and tool result),
  `Hooks.compacted`, `Hooks.model_turn` (around every model call) and `Hooks.checkpoint` (every compaction
  and every 8 calls); `Agent.handle(resume=…)` continues a request from a checkpoint with its marks and todos.
- **The model, per call** (`webchat/turns.py`). A web request is admitted once per profile and then holds
  the model only for each call: the worker asks, the server grants turns first come, first served across all
  profiles. Another user's request waits for the call in progress, not for the whole run.
- **No prefix pin.** The first draft pinned a running run's prompt prefix in Strata's cache. Strata never
  evicts a pinned prefix and never parks a turn that branches from one (measured 2026-12-08), so a pin would
  make the run re-read its history on every call and hold a cache slot until Strata restarts. The web chat
  keeps `pin_prefix=False`; Strata's least-recently-used parking keeps the run's context between its calls.
- **Runs outlive the page** (`webchat/runs.py`). A web request is a run the server owns, its events numbered
  and kept in memory and in a file outside the profile's mount. A closed tab or a sleeping phone does not end
  it; the page follows it again from the last event it saw (`POST /api/run/follow`). Only Stop, sign-out or
  a revoked profile end it. On SIGTERM the server sets running runs aside with their latest checkpoint and
  resumes them by itself at the next start.
- **Limits from config.** The web worker runs under `[chat]` and `[coding.chat]`, its process timeout follows
  the run's ceiling with a heartbeat, and one shell command may run 180 s (`--command-seconds`). A long run's
  step log is bounded by size, not cut at 96 steps.
- **The page** says what is waited for ("Waiting for the model…", never "behind N requests"), keeps the
  composer's own queue in other words ("Your next messages… Sends when Jarvis finishes"), names the chat
  where Jarvis is working from another chat of the same profile, shows the todo list, folds long step logs,
  and moves the context meter with each report and with streamed output.

## Consequences

- **Good:** an hour of programming or research finishes in one request; other users are answered between
  its calls; a closed tab or a deploy no longer loses the work.
- **Bad:** hours of GPU use beside a game; a compaction can drop something the model later needs (the files
  stay readable); another user's request waits for the call in progress, up to a whole long answer.
- **Unmeasured:** compaction quality with the real model; what an interleaved request costs a long run in
  re-read context; how often the guard ends a run that was still making progress. The parts were tested with
  a fake model and fake workers.

## Related

- [ADR 0017](0017-coding-mode.md), [ADR 0045](0045-model-narrates-its-research.md),
  [ADR 0046](0046-browser-chat-profiles.md), [ADR 0051](0051-webchat-switches-coding-mode-itself.md),
  [ADR 0033](0033-serious-actions-and-coding-commands.md), [ADR 0042](0042-outside-text-steers-no-side-effect.md)
- `packages/jarvis/src/jarvis/agent/longrun.py`, `packages/jarvis/src/jarvis/agent/hooks.py`, `packages/jarvis-host/src/jarvis_host/webchat/runs.py`,
  `packages/jarvis-host/src/jarvis_host/webchat/turns.py`, `packages/jarvis-host/src/jarvis_host/webchat/wire.py`, `packages/jarvis-host/src/jarvis_host/webchat/engine.py`,
  `webchat-ui/src/lib/runFollow.ts`, `docs/web-chat.md`, `docs/configuration.md`

## Amendment (2026-12-14): bind Web restarts to the last recorded action

Following a stream reads its existing events. Restarting a worker can repeat a write if its
last checkpoint predates that write. A profile worker therefore saves a private receipt before
acting and binds its next checkpoint to the current record. It checkpoints after each step.
A resumed worker compares the request, receipt and checkpoint before asking the model to
continue. If it cannot establish what happened it reports the interruption and stops. This
can interrupt a harmless read too. Repeating a possibly completed action would cost more.

The Web worker retains its budgets and the origins of outside text. It restores neither
browser handles nor file read permissions. A later edit needs another read and a rendered
check needs a current preview. Other channels retain their usual checkpoint interval.

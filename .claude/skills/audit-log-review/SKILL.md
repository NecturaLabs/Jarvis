---
name: audit-log-review
description: How an agent reads Jarvis's audit log (`~/.local/state/jarvis/audit.jsonl`) for evidence - request latency, cold prompt reads, tool failures, refusals and memory events - as counts and timings only, never quoting what the owner said or what came back. Use when a bug report, a latency complaint or a design question needs numbers from real use, and before claiming how Jarvis behaves in practice.
---

# Review the audit log

The audit log is the owner's private record: one JSON object per line, written by `jarvis.audit.AuditLog`. It
holds what was said and answered, so an agent reads it locally and reports **counts and timings only**: never
paste a request, a reply, a tool result or a name from it into a commit, an issue, a test, a doc or anything sent
off the machine (`AGENTS.md`, Open source). The service's journal (`journalctl --user -u jarvis --no-pager`)
holds transcripts too: the same rule applies.

## Reading it

- For tool health and voice latency, run `uv run python tools/audit_stats.py` (`--latency` for the voice's
  timings, `--last N`, `--via`, `--op`, `--json`). It prints numbers only; use a script of your own only for
  a question it does not answer.
- Load it with a short Python script in the scratchpad (`json.loads` per line) that keeps only numeric and
  name fields (`ts`, `event`, `via`, `origin`, `op`, `seconds`, `prompt_tokens`, `reused_tokens`, `verdict`)
  and prints only counts and timings. Never print, `head` or `grep` raw lines, or the `text`, `reply`,
  `request`, `result`, `note`, `args` or `reason` fields: whatever is printed enters a hosted model's context.
- Group by request: a `request` event starts one; the `model_call`, `tool_call` and `tool_result` events after
  it with the same `via` belong to it, and `reply` ends it (`seconds` is the whole request).
- `via` tells the channel (`voice`, `web`, `ask`; older logs also `chat` and `acp`); `origin` tells who spoke (`owner_speech`,
  `pc_audio`, ...). Keep the owner's requests apart from PC audio and scheduled ones.

## Common questions

- **Latency:** per request, the first `model_call`'s `seconds` (reading the prompt) and the `reply`'s
  `seconds`; report the median and the 90th percentile, and the number of model calls per request.
- **Cold prompt reads:** a first `model_call` whose `reused_tokens` is 0 or far below `prompt_tokens` read the
  prompt again; list what came just before it (`set_persona`, `set_voice`, `remember`, `service_started`,
  `memory_*`, `reply_cut`), since a change at the head of the prompt costs the next request the whole read.
  A `reused_tokens` equal to the pinned prompt and tools on every request, with the rest growing with the
  conversation, is the conversation read again each time (#91); a `conversation_primed` event (`seconds`,
  `messages`) just before the request is the wake word's read-ahead that prevents it, and the request's
  `voice_timing` holds `primed` and `first_read_tokens`.
- **Tool health:** count `tool_call` by `op` and `verdict`, and `tool_failed`, `tool_rejected` and
  `tool_repeated` by `op`; a tool that fails often needs a clearer schema or result, not a retry.
- `engine_lost` counts the requests in the middle of which the program that answers ended. A copy of a call is
  `tool_repeated`, and a request that outgrows the window is `request_compacted`. Logs from before Python's agent went
  (2026-12-24) also have `tool_duplicates_dropped`, `result_cleared` and `reply_repeated`.
- **Start time:** `service_ready` holds the seconds of each start phase and their `total` (a start over 2 s is slow).
- **Refusals and safety:** `tool_denied` and `tool_rejected` with their `reason` (a switched-off tool, PC audio,
  a serious call made just after it or from a scheduled job), and the `serious`
  mark on `tool_call`. Nothing asks before an action (ADR 0041), so there are no `confirmation` events after
  2026-12-02; older ones in the log are from before. Words said over a running request are `steered` (with
  their `origin`) or `steer_refused` (PC audio over the owner's request, `reason` `owner_request`, or refused by
  the agent), `taken_over` marks a request PC audio began that the owner's words made theirs, and
  `answer_set_aside` counts answers they stopped (ADR 0008, 2026-12-03) `echo_dropped` is a request that the PC itself played,
  while `jarvis --pc-audio` ran (ADR 0078).
- **Memory:** `memory_summarized`, `memory_trimmed`, `memory_cleared`, `conversation_read`,
  `conversation_merged`, `request_too_long`.

Say how many requests and which dates the numbers cover, and what the log cannot show (time from the end of
speech to the request event lives in the journal at debug level, not here).

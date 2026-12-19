# ADR: The model narrates its research in a look-up's own argument, and asks for depth the same way

**Status:** accepted 2026-12-08 as built; amended by [ADR 0052](0052-long-runs.md) (a thorough written look-up runs by time)
**Date:** 2026-12-03

## Context and problem statement

On 2026-12-03 the owner asked for research that runs as long as a request needs instead of ending
within about 10 s, a spoken "still thinking" about 3 s in, and updates at logical checkpoints ("searching
the web", "going over some Reddit posts", "so people seem to say X") that are smart, varied and in the
persona's style, not fixed phrases (#120).

What Jarvis had: the waiting ladder's fixed lines (`audio.working_line_s`, 3 s, then 20 s and 40 s
later, three at most; practices audit V-02), the fixed line a slow look-up says as it starts, and the
spoken acknowledgements of #119 with `VoiceAcknowledge.say_progress`, a seam for spoken progress. A
spoken request stops after 5 web look-ups (`agent.max_lookups`, practices audit V-07) and 90 s, and the
web research skill said three look-ups at most.

Two facts shaped the choice. Every request's first model call requires a tool call, and Strata then
writes the opening of the call into the prompt (`forced_call` in Strata's `serve/frontend.py`), so the
model cannot write any text before its first call: the step that says "searching the web" has no room
for words beside it. On later steps, text before a call is spoken as if it were the reply
(`ReplyStream`, audited `spoken_before_tool_call`), which stops the working lines. The product rules
hold: one agent, no hardcoded spoken phrasings, boundaries in code, and no GPU or CPU use while idle.

## Considered options

1. An optional `progress` argument on the voice's web and Reddit look-ups, taken out by the agent and
   said before the calls run; an optional `depth` on the two searches that raises ceilings kept in code.
2. The model's text before its calls as the line: impossible on the first call, and on later calls
   it cannot be told from the start of the reply until the message ends.
3. A separate tool that only speaks, called beside the look-ups: one more schema in every call, and a
   message holding only that call costs a whole step.
4. A second, cheap model call that writes the line from what was found: more model time and GPU per
   step, for a line the working model can write in the call it makes anyway.
5. For depth, `think_harder`, or a higher look-up cap for every request: thinking makes answers slower
   but no deeper, and a higher cap for all keeps quick answers waiting.

## Decision outcome

Chosen option: 1, because the line comes free with a call the model already writes, works on the forced
first call, and is told from the reply by its place, not by guessing.

- **Where the line comes from.** `Operation.narrated` offers `progress` (at most 120 characters,
  `MAX_PROGRESS`) and `Operation.deepens` offers `depth` (`quick` or `thorough`). The voice channel's
  `WebOps(spoken=True)` sets them: `progress` on `web_search`, `web_read`, `reddit_search` and
  `reddit_read`, `depth` on the two searches. The chat has neither. Both are the agent's arguments:
  `validate_args` takes them out, so the operation, its action hash, the repeat check, the policy and the
  audit's `args` never see them; calls that differ only in them are copies (`AgentGate._unique`), and the
  look-ups a turn remembers leave them out (`asked_args`).
- **When it is said.** `AgentSteps._act` takes the first usable line of a message (`narration_of`) and
  hands it to `Hooks.narrate` before the message's calls run, so it is heard while they do and always
  before the answer. The voice says it through `say_progress`: only for the owner's own request (never
  one heard in PC audio, a scheduled one or one Jarvis began itself), never once the answer's words
  started, after a request for quiet or a hush, and after any cue or line still playing. It takes a fixed
  working line's place: the next fixed line waits the gap after it that follows its own, and the line for
  a request taken is not said after it. A step whose line was said gets no fixed slow-look-up line; a
  step without one gets that line at most once. The 3 s line, the 0.5 s line and the later fixed lines
  stay as the fallback when the model writes none.
- **Outside text.** A line written after a page or a thread was read is the model's paraphrase of outside
  text, said aloud. In code: it is cut to whole sentences within 120 characters, dropped when it holds an
  address, a tag, brackets or a call written as text, or claims more deeds than the request's actions
  that succeeded (`narration_dropped`, with the reason); it is only spoken, never run as a call, never
  read as the owner's words and never matched as a plain command. The audit's `narrated` event keeps it
  with `outside` set to the origin of the outside text the request held. The prompt asks for findings in
  the model's own words, never a page's.
- **Depth.** A search with `depth: thorough` that ran gives the rest of the request `agent.thorough_lookups`
  look-ups (15; 0: no cap) and `agent.thorough_seconds` (300 s), never fewer than a quick request's, and
  as many more steps and tool calls as it gets look-ups (`Limits.deeper`), audited as
  `research_deepened`. A request heard in PC audio keeps the quick ceilings. The owner can still stop it
  by voice.
- **Cost.** The voice's first call grows by 250 estimated tokens, 17,544 to 17,794
  (`tools/prompt_size.py`, 2026-12-03): the two arguments' schemas and one rule in `prompts/voice.md`.
  No model call, thread or timer is added, and nothing runs between requests.

Jarvis will not keep a list of narration phrases, call the model again for a line, narrate in the chat,
or read a page's text aloud.

The prompt (`prompts/voice.md`, the web research skill) holds the model to the request: look up only
what it asks for, a line only when it takes several look-ups anyway, and `depth` thorough only when the
owner asks for a deeper look. A first wording that asked for research "as deep as the request needs" and
named phrasings of a deep look made the model add calls to simple requests in the router benchmark
(2026-12-03: voice right 79.2% against 80.1% on dev, 18 planted calls against 17, mostly `extra`); it
was replaced before landing.

## Consequences

- **Good:** the updates are the model's own words in the persona's style, at the points the model
  chooses; a deep question can be researched for minutes, and a quick one stays quick.
- **Bad:** it depends on a small model filling an optional argument well; how often it does, and whether
  tool choice or the reply register moved, is unmeasured until the router benchmark and the eval gate run
  and the owner hears it. A thorough request can keep the model busy for up to 5 minutes. A page that
  plants a phrase can get up to 120 characters of it said aloud, as it could get it into a reply; no
  action follows from it.

## Related

- [ADR 0008](0008-speak-while-writing-and-barge-in.md): replies spoken while written; text before a call
- [ADR 0009](0009-lookups-without-a-yes-and-searxng-idle.md): look-ups run without a yes
- [ADR 0013](0013-free-speech-no-new-shortcuts.md): no fixed phrasings
- [ADR 0014](0014-model-raises-its-own-thinking.md): the model's other way to ask for more
- [ADR 0034](0034-configurable-persona.md): the style the lines follow
- `operations.py`, `agent/narration.py`, `agent/steps.py`, `agent/calls.py`, `agent/gate.py`,
  `agent/limits.py`, `voice/acknowledge.py`, `voice/speech.py`, `web/ops.py`, `prompts/voice.md`

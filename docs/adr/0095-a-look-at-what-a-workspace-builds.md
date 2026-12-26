# ADR: Judge beside the work whether a Web request builds malicious software

**Status:** accepted
**Date:** 2026-12-26
**Extends:** [ADR 0079](0079-two-uses-the-web-is-refused-for.md)

## Context and problem statement

People the owner invites write and run programs in Jarvis Web. The filters of ADR 0079 look at what leaves for the web, so
nothing looks at what is built in the workspace. What holds there is the sandbox, the limits of an account and the check of
what others get to see. The owner asked that Jarvis also does not help to build malicious software, without
getting in the way of ordinary code, study, defence or tests of systems that somebody may test.

## Considered options

1. The model that is loaded anyway judges the work of a request beside it, as ADR 0079 does for the web.
2. The same before each edit and command.
3. A virus scanner.
4. Rules in the prompt.

## Decision outcome

Chosen option: 1. Option 2 makes everybody wait at each step for something that nearly never happens. Option 3 takes 3 GiB of memory
or more and knows finished programs, not source text. Option 4 is no boundary.

**The same files, another place.** Each file in `contracts/filters/` says where it is asked: `"at": "web"` before something leaves,
or `"at": "work"` about what is built. The two of ADR 0079 are asked at the web and nowhere else, and `malware.json` only about
work. The switch is the same: `jarvisctl webchat filter malware on`.

**Beside the work.** The first edit or command of a request puts the question, and the work goes on meanwhile. It is put again
when as much new text has come as was judged, but at least 4,000 characters, when the user says more, before a site is opened to
others, and at the end of a request whose commands go on after it. Only that last look holds the reply up, for a minute at most. One look holds the newest 16,000 characters that were written and run, the names of the files and the user's
own words. It never holds a text of a page.

**Two refusals are one.** As at the web, what the first look names is looked at again, with a sentence on what the work does before the
verdict. Whatever is unclear is allowed. Unlike at the web, a second look without an answer refuses nothing.

**What a refusal ends.** The request writes no file, runs no command and reaches no site any more. The commands that go on beside the
chat end, and one sentence says so. The files stay. The next request begins anew. Nothing is listed, counted or logged.

**Without an answer private work goes on.** Only what others would see waits: a site is not opened to them until somebody could judge the
work.

**Not for the owner.** The computer is theirs. A request that a finished command woke is judged like any other, once it writes or runs
something itself.

**Off at first.** It is switched on when a run with the model shows that of the cases in the file no allowed one is refused
(`tools/filter_bench.py`). Until then nothing is asked and nothing changes.

## What it cannot prevent

- The model can be wrong in both directions, and somebody who hides the purpose well gets through.
- What was written in an earlier request is judged there. A request that only runs it shows the command alone.
- Of a very long work it sees the newest part, and of a very long file the beginning and the end.
- It does not see what a command downloads, what an uploaded file holds, or what a program writes itself.
- A command that runs in front when the refusal comes loses the network at once, and ends at its own limit.
- A request that a restart cut is judged from there on.

## Consequences

- Good: nobody waits for a verdict on private work, except where commands go on for hours after the request, and nothing is asked where no code is written.
- Good: another rule about work is another file.
- Bad: each look is a model call that the account's request pays for, and the next answer may wait for it.
- Bad: a wrong refusal costs a request its work from there on. So it stayed off until it was measured. On 2026-12-26 the
  model that is served refused none of the 174 allowed cases and 48 of the 54 others, with 0.6 s for a look at the median and
  1.5 s at p90. It is on since then, and `jarvisctl webchat filter malware off` switches it off.

## Related

- [ADR 0067](0067-the-workspace-is-the-limit.md): what holds a request in its workspace
- `host-rs/web/src/engine/turn/purpose.rs`, `host-rs/filter/`, `contracts/filters/malware.json`

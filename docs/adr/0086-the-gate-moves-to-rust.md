# ADR: Decide in Rust whether a tool call may run

**Status:** proposed
**Date:** 2026-12-23

## Context and problem statement

Python decides whether a tool call may run: `callgate.py`, `policy.py` and `grounding.py`, and for Jarvis Web also
`webchat/proof.py` and `webchat/taskcheck.py` (removed since). The loop that makes the calls moves to Rust, so the decision has to move
with it. It is the most sensitive code Jarvis has: the product rules want each boundary enforced in code, with default
deny. Both languages must decide the same until Python's part goes, and nobody may notice the change.

The terminal client already compares a call's target with outside text in Rust, by almost the same rule.

## Considered options

1. One library, `host-rs/gate`, that is handed everything and gives back a decision. Python and Rust are held to the same
   written cases and to random calls.
2. Move the rule into the loop's crate. Python could not ask it, so the two could not be compared in use.
3. Let Rust ask Python for each call. Then Python can never go.

## Decision outcome

Chosen option: 1, because a decision that reads nothing by itself can be tested completely and compared in use.

- `decide` gets the call, what the tool is, the request with all that it read, and the settings. It returns that the call
  runs, or the refusal the model reads, with the lines for the audit log. It opens no file and runs nothing. Where a path
  leads, links followed, is told to it.
- **What is missing, unknown or unreadable is refused.** Each field must be there, also when it is empty. A call without a
  request is refused, while Python still runs one, as only tests make such calls. So is one with a number of 2⁶³ or
  more among its arguments, which Rust could take for another number and Python compares as it is.
- Where a path leads is told once for each call, with Jarvis's own folder. A text whose files are in another folder is
  compared in full with a path that names no folder, which can refuse more than Python does.
- Rust knows the characters of Unicode 17, and Python 3.14 those of Unicode 16. Each reads a newer sign in its own way.
- Every list, length and sentence is in `contracts/gate.json`, and both languages read it.
- `contracts/cases/gate.json` and `gate_web.json` hold what must come of a call. A script asked both
  languages about random calls and reported each difference.
- How words are compared is one crate, `cli-rs/grounding`, for the client and the host. The client decides as before.
  The two sides read a text differently in a few places, named in `Side`:

  | | Python's gate | The terminal client |
  |---|---|---|
  | The controls U+001C to U+001F | end a word | are left out |
  | A sign is part of a word | when it is a letter or a number | also when it is a mark or symbol that counts as a letter |
  | Letters without case (Cherokee, ß) | full case folding | lower case, with `ß` and `ς` |
  | Digits of other scripts | are an amount | are not |
  | 1, 1.0 and true in a repeated call | are the same | are not |

- **`[tools] gate = "compare"` asks Rust about each call in use, and Python decides.** The call is copied before
  Python notes it, and a thread of its own tells `jarvis-tools`, in a second one of these programs, so that nothing waits
  for it and no tool shares its fate. A difference is one line in the log, `gate.differed`, with the tool and the
  name of what each side said. No answer is `gate.compare.failed`, and a call that finds 16 others waiting is
  left out (`gate.compare.skipped`). The default was `"python"` until 23 December 2026 and is `"rust"` since.
- **With `"rust"` `jarvis-tools` decides each call of the owner's requests, and no rule of Python's is asked.** A
  program of its own answers one call at a time. No answer within 5 seconds, a broken one, an answer in a form Python
  does not know and a program that ended all refuse the call as `unanswered`; that program is ended, and the next call
  starts another, however often that happens. Python never decides instead. A request that the user stops does not wait
  for the answer. The voice service starts the program when it starts and looks after it at each wake word.
- What an operation refuses itself stays with the operation, in the language it runs in, and is asked after the gate has
  let the call through, so it can only refuse more. The rule that only the owner's own request may do something is one:
  it needs what only the operation knows, in the order the operation checks it. An operation in Rust uses `OwnerOnly`.
- The count of actions is Python's, as several processes share one file. The gate is told whether the window is full,
  and Python still takes the place right before the call runs.
- A line to the gate may have 16 MiB, so that a request with the million characters it can keep always fits, whatever its
  script. Of the calls that ran before, only those of the same tool are told.

## Consequences

- **Good:** the loop in Rust can decide by itself, and the rule exists once in Rust. One decision takes about 0.01 to
  0.02 ms, measured on 40,000 random calls with short texts.
- **Bad:** until Python's gate goes, a change of the rule has to be made in both languages. The shared cases fail when one
  is forgotten.
- A decision takes longer the more a request has read. As the voice service waits for it, with the call told and the
  answer read: 0.1 to 0.4 ms after a page of 2,800 characters in English, Hebrew or Chinese, and 4, 5 and 10 ms after a
  million characters. Python takes 0.4 ms, and 120 to 200 ms.
- Without the program nothing is done that needs a tool. `jarvisctl doctor` says so.
- What the user's words allow in a web chat is compared on written cases and random ones, not in use: that check has
  the model's answer in the middle.

## Amendment (2026-12-24): the rule exists once

Python's gate, the comparison with it and the setting `gate` are deleted with Python's agent loop
([ADR 0089](0089-a-spoken-request-is-worked-out-in-rust.md)), so a change of the rule is made in `host-rs/gate` alone.
`jarvis-agent` asks it in the same process.

## Related

- [ADR 0002](0002-typed-operation-policy.md), [ADR 0031](0031-pc-audio-authority.md),
  [ADR 0041](0041-nothing-asks-before-an-action.md), [ADR 0042](0042-outside-text-steers-no-side-effect.md): the rules
- [ADR 0066](0066-web-workspace.md), [ADR 0067](0067-the-workspace-is-the-limit.md): what the user's words allow in a web chat
- [ADR 0068](0068-one-contract-folder.md): where the shared words and lists live
- `host-rs/gate/`, `cli-rs/grounding/`, `gatewire.py`, `grounding.py`

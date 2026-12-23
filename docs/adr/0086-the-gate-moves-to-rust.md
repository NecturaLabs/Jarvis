# ADR: Decide in Rust whether a tool call may run

**Status:** proposed
**Date:** 2026-12-23

## Context and problem statement

Python decides whether a tool call may run: `callgate.py`, `policy.py` and `grounding.py`, and for Jarvis Web also
`webchat/proof.py` and `webchat/taskcheck.py`. The loop that makes the calls moves to Rust, so the decision has to move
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
  request is refused, while Python still runs one, as only tests make such calls.
- Every list, length and sentence is in `contracts/gate.json`, and both languages read it.
- `contracts/cases/gate.json` and `gate_web.json` hold what must come of a call. `tests/rust_gate.py` asks both languages
  about random calls and reports each difference.
- How words are compared is one crate, `cli-rs/grounding`, for the client and the host. The client decides as before.
  The two sides read a text differently in a few places, named in `Side`:

  | | Python's gate | The terminal client |
  |---|---|---|
  | The controls U+001C to U+001F | end a word | are left out |
  | A sign is part of a word | when it is a letter or a number | also when it is a mark or symbol that counts as a letter |
  | Letters without case (Cherokee, ß) | full case folding | lower case, with `ß` and `ς` |
  | Digits of other scripts | are an amount | are not |
  | 1, 1.0 and true in a repeated call | are the same | are not |

## Consequences

- **Good:** the loop in Rust can decide by itself, and the rule exists once in Rust. One decision takes about 0.01 to
  0.02 ms, measured on 40,000 random calls with short texts.
- **Bad:** until Python's gate goes, a change of the rule has to be made in both languages. The shared cases fail when one
  is forgotten.
- Comparing a call with the longest text a request keeps takes longer. That is not measured in Rust yet.

## Related

- [ADR 0002](0002-typed-operation-policy.md), [ADR 0031](0031-pc-audio-authority.md),
  [ADR 0041](0041-nothing-asks-before-an-action.md), [ADR 0042](0042-outside-text-steers-no-side-effect.md): the rules
- [ADR 0066](0066-web-workspace.md), [ADR 0067](0067-the-workspace-is-the-limit.md): what the user's words allow in a web chat
- [ADR 0068](0068-one-contract-folder.md): where the shared words and lists live
- `host-rs/gate/`, `cli-rs/grounding/`, `gatewire.py`, `callgate.py`, `grounding.py`

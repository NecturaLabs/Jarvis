# ADR: Bound every action with typed operations and default deny

**Status:** accepted; amended by [ADR 0033](0033-serious-actions-and-coding-commands.md) (2026-11-29): an operation may mark calls serious, always asked; amended by [ADR 0041](0041-nothing-asks-before-an-action.md) (2026-12-02): nothing asks before an action
**Date:** 2026-11-20

## Context and problem statement

Jarvis acts on the owner's PC and accounts on voice commands interpreted by a local model, and it reads
untrusted text (web pages, files, Spotify metadata). A misheard command, a model error or text injected
by a web page must not become a harmful action. The owner chose "ask for risky" as the default boundary.

## Considered options

1. A generic shell tool guarded by allow and deny lists of command names.
2. Typed operations with validated arguments, each with a class (`safe`, `confirm`, `strong`, `deny`),
   unknown operations refused; generic shell only as an opt-in `strong` operation.

## Decision outcome

Chosen option: "typed operations, default deny", because command-name lists cannot constrain shells,
interpreters, scripts or wrapper commands, so any list-guarded shell is bypassable, while a typed
operation states exactly what can happen and can be checked before it runs. Every message part carries
its provenance; text from outside the owner's speech cannot raise an operation's class, and while such
text is in the session every side-effecting operation needs at least spoken confirmation. A
confirmation is bound to the hash of one operation and its arguments, starts only after Jarvis has
finished speaking, and the `strong` class is confirmed by keybinding, never by voice.

### Consequences

- **Good:** each capability is reviewed and tested as a unit; the policy decision table is plain data
  that tests cover row by row; prompt injection cannot raise its own permissions.
- **Bad:** each new capability needs an operation, a schema and a class; requests outside the set are
  refused until one is added or the owner enables the `strong` shell.

## Status update (2026-11-22)

The keybinding is built: `jarvis confirm`, which the owner binds to a key, reaches the voice service
through its control socket (confirmkey.py, removed by ADR 0041, and `packages/jarvis-host/src/jarvis_host/control.py`). It allows the one
action Jarvis asked about, bound to that action's hash, once, and only after the question was heard. A
press from a program Jarvis started is refused, and a press with nothing waiting holds the key off for
30 s; a press after a timeout, `hush` or `pause` finds nothing waiting. Refusing programs Jarvis
started is a best effort: any program running as the owner can run `jarvis confirm`, so the key stops
the model acting alone, not malware on the owner's account, and an operation that starts programs
(#19) must not hand the model a way around it. The chat window and `jarvis ask` have no key, so they
refuse `strong` actions. The consent bypass
(`boundaries.bypass_consent`, added later) skips spoken questions only: it never skips the key (#34,
decision 3). Superseded in part by ADR 0033 (2026-11-29): the bypass also skips the key for a `strong`
call of an operation that judges its calls serious and found this one not serious; a serious call
keeps the key, so it is refused where there is none (the chat, `jarvis ask`).

## Related

- `docs/plan.md` — Boundaries, Speaking, barge-in, confirmation
- `docs/adr/0001-own-agent-loop-on-strata.md`

## Amendment (2026-12-02): a lost answer is asked for once more

The owner reported that with PC audio talking, a yes never counted, and that a question came back when the
answer was given late.

- **Asked once more.** A spoken answer that is lost is not a no: none heard, too little speech, one that
  could not be made out, or PC audio speaking while it was awaited (whatever the words then were, since
  that speech may be in them). Jarvis says which, asks the whole question again and hears the answer under
  the same rules. The second answer stands. A plain no, a question that was not heard out, a sleep and a
  lost microphone are not asked about again (`VoiceLoop._ask`, `ASKED_AGAIN`). The first, lost answer is
  audited as `confirmation_asked_again` with its reason.
- **`remember` is bound to the notes it takes away.** Its question names the text of each note a call
  removes or pushes out at the limit, the text is part of the confirmed action (`NotesStore._prepare`), and
  the call refuses to run when other notes would go by the time it runs.
- **Not done: a yes one request late.** Approving the last question by a plain yes said as the next
  request was built and taken out again before it merged: two reviews found ways the approval could reach
  the wrong request (PC audio supplying the words after the owner's wake word, a cleared or expired
  conversation, a queued request, a request in between that could not be transcribed). A yes counts only
  inside the answer window, as before.

## Amendment (2026-12-02): nothing asks before an action

The classes are now `safe` and `deny` only: `confirm` and `strong`, and the confirmation bound to one exact action, are gone (ADR 0041). Typed operations, default deny for an unknown operation, provenance on every message part and the audit log stay.

# ADR: The web chat shows each step of a reply in full: its call, its result and the thinking

**Status:** accepted (2026-12-08)
**Date:** 2026-12-07

## Context and problem statement

Until now the web chat's Activity showed one fixed label per operation (such as "Reading a web
page"), a file name or web host at most, and the outcome. `packages/jarvis-host/src/jarvis_host/webchat/steps.py` built
these rows from the audit log, which keeps some arguments (a command, written file content) only
as digests and never keeps a result's text. The docs said Activity "does not show raw commands or
tool output" and that Thinking "does not show the model's private reasoning"
(`docs/web-chat.md`, 2026-12-07). `Thinking` in `packages/jarvis/src/jarvis/model.py` said the thinking is "never
spoken or shown".

On 2026-12-07 the owner found the steps not detailed enough. They asked for them to look like a
coding agent's terminal log, approved a mockup of that, and asked for it to ship: each step one
line with the tool's name and what it was called with, a result line under it, the thinking with
how long it took, and every step opening to its full arguments and result, scrolling inside its
own box when long.

The web chat already runs each profile's tools in its own sandbox
([ADR 0046](0046-browser-chat-profiles.md)): the arguments and results are that profile's own
request and its own workspace, shown only to that profile.

## Considered options

1. A front-end hook that hands the web chat each call's arguments as the model wrote them and the
   text its result gave back, and each answer's thinking, bounded and masked in the worker and
   checked again at the sandbox boundary.
2. Put the result text into the audit events the web chat already reads.
3. Keep the labels and add more fixed wording per operation.

## Decision outcome

Chosen option: 1, because the audit log's job is a private, bounded record on the PC
(`redact`, digests of `hashed` arguments, a 300-character cut), and putting whole results into it
would change that for every front end; and fixed wording cannot show what a call actually did.

- `Hooks.call_shown` (`packages/jarvis/src/jarvis/agent/hooks.py`) is told each call as it is decided, before its
  `tool_call` audit event, and again once it ran, with its result text and whether it worked
  (`CallShown`). `Hooks.thought` is told each answer's thinking. Both are None by default: the
  voice, the desktop chat and `jarvis acp` do not set them, and the audit log is unchanged.
- `OperationSteps` (`packages/jarvis-host/src/jarvis_host/webchat/steps.py`) numbers the calls and thoughts and gives each
  call a short name ("Search", "Fetch", "Bash"…), the argument it is about, every argument, a
  result line, the result text and the seconds it took. Every string passes `redact` and is cut:
  the call line at 240 characters, the arguments at 4,000, a result at 12,000 and a thought at
  8,000, each with a note saying how much was left out. A URL is masked before its scheme is
  dropped, so a password in it never shows.
- `clean_operation_step` checks each field again at the sandbox boundary, by kind, type and
  length, and drops anything else. Progress ticks get their own budget there, so a long request's
  ticks no longer crowd out its steps.
- The steps are saved with the reply, at most 160,000 characters of JSON; the longest results are
  halved until they fit. Older saved replies open as before.
- The page draws the steps as one log (`StepLog` in `webchat-ui/src/components/StepLog.tsx`),
  in the place of the Thinking and Activity disclosures.

Jarvis still does not show the audit log, another profile's steps, or anything of the owner's
own PC: the web chat's tools see only the profile's workspace. What would tell someone how the
service is set up is masked in every step, in the worker and again on the server
(`mask` in `packages/jarvis-host/src/jarvis_host/webchat/steps.py`): token-shaped secrets, home folders and the account name
in them, Jarvis's own sandbox mounts (`/profile`, `/jarvis/...`), this machine's state, config and
data folders and its model server's key, the search and model servers' addresses, and private,
link-local and tailnet addresses. The workspace and the public internet stay as they are. When the
model cannot answer, the web chat says Jarvis is temporarily under maintenance instead of the
voice's reasons, which name the machine ("Is its drive mounted?").

## Consequences

- **Good:** a person can see exactly what Jarvis did for them and why, and copy any of it.
- **Bad:** a reply's saved history grows by up to 160,000 characters. Results reach the browser
  as text; `redact` masks only token shapes with a low false-positive rate, so a secret of another
  shape in a file the person asked Jarvis to read is shown to them, as the file itself would be.
  The thinking is shown as the model wrote it, unchecked like a reply is.

## Related

- [ADR 0046](0046-browser-chat-profiles.md): the profiles and sandbox the steps come from
- [ADR 0048](0048-webchat-transport-and-egress.md): the web chat's transport
- `packages/jarvis/src/jarvis/agent/hooks.py`, `packages/jarvis/src/jarvis/agent/gate.py`, `packages/jarvis-host/src/jarvis_host/webchat/steps.py`,
  `packages/jarvis-host/src/jarvis_host/webchat/sandbox.py`, `packages/jarvis-host/src/jarvis_host/webchat/engine_turn.py`, `docs/web-chat.md`

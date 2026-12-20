# ADR: The web chat has no Coding switch; Jarvis moves each chat into coding mode and back itself

**Status:** proposed Amended by [ADR 0066](0066-web-workspace.md).
**Date:** 2026-12-09
**Amends:** [ADR 0017](0017-coding-mode.md)

## Context and problem statement

The web chat ([ADR 0046](0046-browser-chat-profiles.md)) had a per-chat **Coding** switch: a header button,
a switch in the phone's Chat options sheet and `/coding`. The page kept the choice in the browser and sent it
with every message. The worker then built a coding-mode agent with the workspace shell (`run_command`) and no
Spotify, and offered no `switch_model`, so the model could not switch by itself there. The desktop chat
already switches itself ([ADR 0017](0017-coding-mode.md), `[coding.chat] auto`).

The owner asked on 2026-12-09 for the switch to go: Jarvis should turn coding mode on and off during a
conversation by itself, from what is asked and the context. Product rule: the model decides what a request
means, with no keyword list ([ADR 0013](0013-free-speech-no-new-shortcuts.md)).

In the web chat a switch loads no model. Each request runs in a fresh worker on the model Strata already
serves; coding mode there changes only the prompt, the limits and the tools. The desktop's 30-minute idle
return exists to free the coding model's memory, and nothing like that is held in the web chat.

## Considered options

1. The mode belongs to the chat and the model switches it with the existing `switch_model`; it leaves coding
   mode by context, since nothing loads.
2. Keep the switch and add `switch_model` beside it.
3. One mode per profile, like the desktop's shared `mode.json`.

## Decision outcome

Option 1. Two ways of setting the same thing would disagree, and one mode per profile would carry a programming
conversation's mode into an unrelated chat.

- **The mode is the chat's.** A new chat starts normal. The store keeps it (`chat_mode` in
  `webchat/store.py`), the server sends it with the chat when the page opens one, and each request starts in
  it.
- **The switch** is `switch_model`, with the agent's existing switch path and its guards unchanged: the call
  stands alone in its reply, before any action of the request was tried, once per request, never for a
  scheduled request or one heard in PC audio. The request is answered again in the new mode.
  `agentmodes.ConversationModes` holds the mode in the worker: `switch` sets it and loads nothing. The worker
  reports each switch (`{"mode": …}`) and the mode the request ended in; the server passes it to the page and saves it
  with the turn.
- **Leaving by context.** Where a switch loads no model, `switch_model`'s back description says to leave when
  the request is no longer programming work and the conversation has moved off it, or when the owner says the
  work is over; not for a quick side question in the middle of the work. Where a switch loads a model (the
  desktop), the wording and the idle return stay as they were. The choice follows whether a model loads,
  never the words used.
- **Tools.** The isolated workspace Bash tool is available in both modes. Switching modes
  still changes the coding prompt and limits, not the authority to run Bash. A directly requested
  script may produce workspace output without granting independent file edits. Explicitly
  read-only requests cannot write. Spotify is offered in both.
- **The page** has no Coding button, no sheet switch and no `/coding`; it removes the old saved choices once.
  While the open chat is in coding mode the header shows a small read-only **Coding** mark, and the phone's
  Chat options sheet a line saying so. An old page that still sends `coding` changes nothing.
- `[coding.chat] auto = false` keeps the web chat in normal mode, as it does the desktop chat.
- The worker's own time limits stay 90 s in normal mode and 170 s in coding mode; since a request can start
  in one and move to the other, the server gives the worker 280 s (`sandbox.WORKER_S`).

Jarvis will not switch a chat by matching words, and will not keep a mode across chats.

## Consequences

- **Good:** a programming request gets the shell and the room without the user finding a switch; a chat that
  moved on to other talk leaves coding mode by itself.
- **Bad:** the shell is offered because the model judged the request to be programming work, not because the
  user clicked. The boundary is unchanged: the workspace sandbox (its own namespaces, a seccomp filter, an
  egress proxy that refuses private addresses, 30 s per command).
- **Bad:** each switch answers the request again under another system prompt, so the prompt cache misses
  once. Not measured.
- **Unmeasured:** how often the model switches in or out when it should not; the tool benchmark has no web
  chat cases for it yet.

## Related

- [ADR 0017](0017-coding-mode.md): the coding mode and `switch_model`, amended here for the web chat
- [ADR 0046](0046-browser-chat-profiles.md): the browser chat profiles and their workspace shell
- [ADR 0013](0013-free-speech-no-new-shortcuts.md): no phrase decides a switch
- `packages/jarvis-host/src/jarvis_host/agentmodes.py` (`ConversationModes`), `packages/jarvis-host/src/jarvis_host/app.py` (`switch_operation`, `build`),
  `packages/jarvis-host/src/jarvis_host/webchat/worker.py`,
  `packages/jarvis-host/src/jarvis_host/webchat/sandbox.py`, `packages/jarvis-host/src/jarvis_host/webchat/store.py`, `packages/jarvis-host/src/jarvis_host/webchat/chat.py`,
  `webchat-ui/src/components/Header.tsx`, `docs/web-chat.md`

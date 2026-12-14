# ADR: The web chat's queue is the server's, kept per chat beside the run it waits on

**Status:** accepted
**Date:** 2026-12-09
**Amends:** [ADR 0052](0052-long-runs.md)

## Context and problem statement

ADR 0052 made a request a run the server owns: it outlives the page, which follows it again after a
reload, a closed tab or a sleeping phone. The messages typed to wait for that run stayed in the page's own
memory. A live test on the owner's account on 2026-12-09 showed the cost. A message queued during a run, in a
chat the owner then left, still waited under **Send now** after the reply ended and was never sent. A reload
or a closed tab loses the queue, and a message queued in a new chat before its first event dropped out of
view once the chat got its ID. The page sent the next message only when the run ended while its chat was
on screen.

Claude Code is the reference the owner named on 2026-12-09 for steer, queue and stop.
Claude Code v2.1.340 (its docs and changelog, read 2026-12-09) sends messages typed during a
turn at the next tool-call boundary, never cutting text the model is writing. It sends the ones left when
the turn ends in order without another key press. After an interrupt (Esc) it keeps the queue and sends it
right away. Codex CLI (`main`, 2026-12-09) puts queued messages back in the composer after an interrupt
instead.

## Considered options

1. The server keeps each profile's queue per chat and sends the next message itself when a run ends.
2. Keep the queue in the page and save it to the browser's storage, so a reload finds it.
3. Keep the queue in the page and send queued messages from whichever page sees the run end.

## Decision outcome

Chosen option: 1. Only the server sees every run end, whichever page follows it or none. Browser storage is
per device, so another device or tab still would not see the queue, and two pages that both send would send a
message twice.

- **Where.** `jarvis.webchat.queue` keeps a profile's queued messages per chat, in order, in the
  service's state folder (`queues/<profile>.json`, mode 0600), outside the profile's workspace and its
  `runs/` files. Each holds the words and how its reply is made (speech, its format, the thinking effort,
  whether the sender is the owner). The browser session that queued it is kept in memory only, so signing
  out ends a run it started and drops the messages it queued. After a restart nobody knows which browser
  queued a message, so a sign-out of any browser of the profile drops those too. Revoking a profile drops
  its whole queue and deletes the file. A session that only expires, or is replaced by signing in again,
  is not a sign-out: its messages stay queued and are sent for the same profile.
- **Bounds.** At most 20 messages per chat and 40 per profile, each at most `MAX_INPUT` characters, the
  owner's own words like `/api/send`. A queue belongs to its profile: another profile can neither read nor
  change it. Deleting a chat deletes its queue.
- **Routes.** `POST /api/queue/add` (by `chat`, or by the running `request`; a new chat gets an ID),
  `/api/queue/edit`, `/api/queue/remove` and `/api/queue/send`. Send now steers the message into the chat's
  running request, or starts it when nothing runs. `GET /api/chat` returns the chat's queue. While a run goes
  on, each change also reaches every page following it as a `queue` event.
- **When it sends.** When a run ends with `done`, or with `stopped` because the person pressed Stop, the
  server starts the chat's next message as a new run of that chat, as Claude Code does after Esc. When the
  chat's queue is empty it starts the oldest message waiting in another chat. After `error` the chat's queue
  is held, with the message whose reply failed first again, and the page says so with **Send now**. Nothing
  starts after a run ended by a sign-out, a revoked profile or a restart. A steer the request never read, or
  one it refused, goes to the front of its chat's queue, unless a sign-out or a revoked profile ended the
  run, or its chat was deleted.
- **Following.** A page that follows a chat whose queue is about to send waits a moment for that run
  (`POST /api/run/follow`), so it follows the next reply as it did the last.
- **What stays in the page.** Slash commands are not words for the model: they run at once, even while a
  reply runs. Hearing a queued message's reply after the reply before it stays the page's.

## Consequences

- **Good:** a queued message is sent whoever is watching, after a reload, on another device, or with the
  page closed. Every page shows the same queue.
- **Bad:** a Stop no longer pauses the queue, so a message queued for a reply that was going wrong is sent
  after it. A message removed in time does not start: the next one starts as soon as the reply stops. A queued
  message's reply after a restart runs with no browser session bound to it, and a sign-out of any
  browser of the profile drops that message.

## Related

- [ADR 0052](0052-long-runs.md): the run the queue waits on, and how a page follows it.
- [ADR 0046](0046-browser-chat-profiles.md): what belongs to a profile.
- `packages/jarvis-host/src/jarvis_host/webchat/chat.py` (`ChatService`), `packages/jarvis-host/src/jarvis_host/webchat/server.py`,
  `webchat-ui/src/App.tsx`, `docs/web-chat.md`

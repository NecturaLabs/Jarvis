# ADR: Any public web address may be read or opened, not only one a search returned or the owner wrote

**Status:** accepted (2026-12-09, the owner's decision); amended 2026-12-09 (below): `watch_video` too
**Date:** 2026-12-09
**Amends:** [ADR 0007](0007-outside-services-for-answers.md), [ADR 0016](0016-headless-browser.md)

## Context and problem statement

Since ADR 0007 (and #45, 2026-11-25) `web_read`, `browser_open`, `see_pictures` and `open_url` opened an
address only when a search in the conversation had returned it or the owner had written it, exactly, in
their own words of the request (`WebOps.admit`). `reddit_read` read only a thread a Reddit search had
returned. The aim was to stop outside text (a page, a file, PC audio) from steering the model into an
address that carries the conversation off in its query.

In use the rule refused ordinary research. On 2026-12-09 a web chat request read a page a search had
listed, then asked for a sibling page on the same site; the model built its address from what it knew
of the site and was refused ("that address came from neither a search in this conversation nor the
owner"), so the answer lacked what it went to read. The owner's decision: "that should never happen, get
rid of that safeguard".

## Considered options

1. Read any public web address the model names.
2. Keep the rule and widen it (any address on a site a search returned).
3. Keep the rule as it was.

## Decision outcome

Chosen option: 1, the owner's decision. `WebOps.admit` no longer refuses: it gives back the spelling a
search listed when the address is another spelling of it (`canonical`), else the address as asked, and
remembers it. `web_read`, `browser_open`, `see_pictures` and `open_url` open any address; `reddit_read`
reads any post id of the right form (`[a-z0-9]{1,12}`); a Reddit thread's address is read from the archive
by its post id whatever search came before. A result number still names only what a search listed, and the
numbers are still forgotten with the conversation.

What stays: every connection still reaches only public addresses on ports 80 and 443, checked at each
connection and redirect (`web/guard.py`, the browser's `EgressProxy`); page text is still outside text
(`Origin.WEB`) and still refuses a side effect it steered (ADR 0042); a picture id must still be one a
search or a read page listed, since an id names nothing outside the conversation; `media_download` still
takes only an address the owner wrote, since it saves a file to the owner's disk.

## Consequences

- **Good:** research reads the pages it needs, including addresses the model builds from a site's layout,
  without a refusal and a search to work around it.
- **Bad:** outside text can now steer a read to an address of its choosing, so up to an address's length of
  the conversation can reach whoever runs that site. The public-address check stops it reaching this PC or
  its network. The owner accepts this for research that works.

## Amendment (2026-12-09): `watch_video` too

`watch_video` admits a link through the same `WebOps.admit`, so it too takes any public address,
for the owner's own request only as before; its download still reaches public addresses only,
through `media_download`'s sandbox and proxy.

## Related

- [ADR 0007](0007-outside-services-for-answers.md), [ADR 0016](0016-headless-browser.md): the rule this
  removes
- [ADR 0042](0042-outside-text-steers-no-side-effect.md): side effects steered by outside text stay refused
- `packages/jarvis-host/src/jarvis_host/web/ops.py` (`WebOps.admit`, `reddit_read`), `packages/jarvis-host/src/jarvis_host/web/browserops.py`,
  `packages/jarvis-host/src/jarvis_host/web/seeing.py`, `packages/jarvis-host/src/jarvis_host/pc/apps.py`, `packages/jarvis-host/src/jarvis_host/webchat/web_state.py`

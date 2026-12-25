# ADR: Keep read-only lookups free of a yes after web text, and keep SearXNG running while idle

**Status:** accepted; amended by [ADR 0041](0041-nothing-asks-before-an-action.md) (2026-12-02): nothing asks before an action; amended 2026-12-08 (below): a search may not carry a secret, or private details after outside text; amended 2026-12-23: nor may an address the model put together carry a secret; that part withdrawn 2026-12-26: the model may open any address
**Date:** 2026-11-21

Settles the two points [ADR 0007](0007-outside-services-for-answers.md) left open to the owner. The owner
asked for the open decisions to be researched and settled; the research is below.

## Context and problem statement

ADR 0007 made every search and lookup a read (`side_effect=False`) that runs without a yes, even while text
from a web page is in the conversation. A page can then steer the model into putting up to 200 characters of
the conversation in a search (80 in a place name). It left open whether to ask for a spoken yes for every
lookup while outside text is in the conversation.

It also measured the SearXNG container at 0.10 % CPU and 134 MiB while idle, against Jarvis's rule of no CPU
while idle, and left open whether to accept that.

## Considered options

For lookups after web text:

- Keep them free of a yes (as built).
- Ask for a spoken yes for every search or lookup while outside text is in the conversation.

For SearXNG while idle:

- Keep it running (`restart: unless-stopped`, as built).
- Start it on demand with systemd socket activation and stop it when idle.

## Decision outcome

Accepted on 2026-11-21: lookups stay free of a yes, and SearXNG keeps running.

- **Lookups.** Guidance read that day puts the risk in an agent that, at the same time, holds private data,
  reads untrusted text and can send data out
  ([the lethal trifecta](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/),
  [Meta's Rule of Two](https://ai.meta.com/blog/practical-ai-agent-security/)). Here the channel out reaches
  search engines and Open-Meteo, not the page's author: a page can open no address of its own choosing, and
  only an address a search in the session returned can be read. A yes for each lookup would ask the owner to
  judge, by ear, a query they cannot see whole.
- **SearXNG.** Its idle use is less than the 1.4 % of one core `jarvis.service` uses while listening for the
  wake word ([models.md](../models.md)). Starting it on demand would save 134 MiB beside a model that holds
  about 38 GB, and would add about 1.4 s to the first search after it stopped (a fresh container answered
  `/healthz` after 1.36 s). No SearXNG guide read that day recommends starting it on demand.

### Consequences

- Good: research does not ask for a yes at every step, and the first search is as fast as the others.
- Bad: the low-bandwidth channel ADR 0007 describes stays open, and SearXNG uses a little CPU while Jarvis is
  idle.
- Revisit the lookups if Jarvis gains a fetch of an address of its own choosing, a lookup whose logs the
  page's author can read, or private data such as mail or a calendar in the conversation; the fix then is a
  spoken yes for lookups while outside text is in the conversation.

## Amendment (2026-12-26): the model may open any address

The owner withdrew the check of page addresses. It could not tell a secret from an ID: the address of a gist, of a share link or of a
signed download holds a long code, and the model often puts such an address together from an ID it was told. Those are what the check refused,
and the work stopped there.

- `web_read`, `see_pictures`, `browser_open`, `open_url` and `watch_video` open what the model names, in the terminal client, in Jarvis Web
  and by voice. The terminal client no longer keeps which addresses a chat was given.
- **Bad, and accepted:** a page that steers the model can have it open an address with something from the conversation in it.
- What stays: only public addresses are reached (ADR 0007), a search and a place are still checked, the network of commands in Jarvis Web still
  asks about a host that only outside text named, and the audit log still keeps an address with a secret as a length and a digest.

## Related

- [ADR 0007](0007-outside-services-for-answers.md), [ADR 0002](0002-typed-operation-policy.md)
- `deploy/searxng/`, [privacy.md](../privacy.md)

## Amendment (2026-12-02): nothing asks before an action

Nothing asks before any call now, side effect or not (ADR 0041): the yes this record kept for side effects after web text is gone with the rest.

## Amendment (2026-12-08): a search may not carry a secret or private details

The condition this record set for revisiting the lookups now holds: the owner's details (ADR 0039) and
long-term memories (ADR 0040) are in the conversation. The fix it named, a spoken yes, is gone (ADR 0041), so
the channel is narrowed in code instead (#162). Before `web_search`, `image_search` or `reddit_search` sends
anything, `jarvis.web.outgoing.refusal` checks the query (and a Reddit search's subreddit):

- **Always refused:** text shaped like a secret (`looks_secret`, as for memories: a key, a token, a password in
  an address, a long code, a card number). No search needs one.
- **Refused while outside text is in the request or the conversation it remembers:** an e-mail address, a
  phone number, an address on this PC or a private network, and the owner's details as set in `[owner]`
  (name, birthday, about), whole or as a run of four of their words, in the plain form of ADR 0042.
- **Before outside text comes in** these go through: the owner may search their own name, number or router on
  purpose, and only outside text can steer a query.

The refusal names the kind of text, never the text, and tells the model to search again without it. It is an
`OperationRefusedError`, so the audit log records it as `tool_failed` with that reason.

Left out on purpose: the home place in `[weather]` (the engines already see the public IP address, which
places the city, and refusing it would break ordinary local searches after any page was read).

Added the same day, once measured: after outside text, a query that repeats 20 characters or more of a
long-term memory word for word (in plain form) is refused too, unless the owner's own words of the request
hold that run. The memories checked are the few the store ranks closest to the query (`MemoryOps.like`), so a
search costs no scan of every memory; a store that cannot be read gives none. Replayed over every search query
of a router benchmark run against its invented memories, it refused none (#162).

## Amendment (2026-12-23): private addresses, PC audio and place names

Three gaps of the check above are closed, in `jarvis_host.web.outgoing`:

- **Private addresses.** After outside text a search is refused for every IP address that is not a public one by
  the rule for connections (`jarvis.web.guard.is_public`): also Tailscale's `100.64.0.0/10`, a private IPv4 address
  inside an IPv6 one (`64:ff9b::a00:1`), a private IPv4 address at the end of a sentence ("open 10.0.0.1.") and
  an IPv6 address with eight colons. One is also found behind a word and a colon (`ip:fe80::1`), before a colon,
  and with zeros in front (`010.0.0.1`). What begins with `::` is no address but for `::1`, and one that ends as an IPv4
  address: `::` and `::add` are C++, so a question about them goes through.
- **PC audio.** A request that was itself heard in PC audio counts as outside text. Before, only text that
  came into the request later did.
- **Place names.** Besides the limit of 80 characters, the place that `time_now` and `weather` look up is refused
  when it holds a secret, and after outside text also when it holds an e-mail address, a phone number or a private
  address. It is not compared with the owner's details and memories: the town they live in stands in
  both, and asking for its weather is an ordinary request.

`contracts/cases/outgoing.json` holds the cases.

Characters that never show (control and format characters, blank letters, variation selectors: `outgoing.unseen` in
`contracts/web.json`) hide nothing. The text is checked twice: with them dropped, and with one space in the place of
each run of them. Marks on a letter or a digit are dropped, and in the second form a tab, a line break or several blanks are one space.

Percent signs are undone, however often, and an address in a query is looked at part by part, as below. The words of a query
are also joined: a key whose beginning is known (`sk-`, `ghp_`, `AKIA` and the like) is one when it is cut over several, and
so is a card number with a sign between its groups, as in `4111.1111.1111.1111`. Letters of other scripts that look
Latin (`look_alikes`) count as Latin in a word that has any, the ideographic full stop as a dot, and a long dash in a number
that begins with a plus or a 0 as a hyphen.

Part numbers and lists of model numbers are ordinary searches and stay so. A query or a place of
more than 4,000 characters, counted as a reader sees it, is refused as too long to be checked.

## Amendment (2026-12-23): the addresses of pages

**Withdrawn on 2026-12-26 (below), but for what the audit log keeps.**

A site sees the address that is asked of it. An address is checked in `WebOps.admit`, which `web_read`,
`see_pictures`, `browser_open`, `open_url` and `watch_video` go through.

- **An address the model put together is refused when it holds a secret:** a key, a token, a password or a card
  number, also spelled with percent signs, cut over several parts of the address, or before the site's name. A card number
  counts in the digits of any script, with up to eight characters between its parts. Each part but the last has four digits or
  more, or all have as many as the first: the parts of coordinates and dates do not.
- **An address that was given opens, whatever it holds.** It was given when it stood, letter for letter, in the user's own
  words, in a search's results or in a page. In a preview, a file that was read or what a command printed it counts only while
  no text of the web is in the conversation (`Given.from_work`): a page could have the model write an address into a file and
  read it back. Text that a command itself fetched is not known to be of the web. Many links carry a signature, and they tell a site only what it knows.
- **The user's words** are read at the start of every request that is not scheduled, and when they add some while it
  runs, so an address from an earlier message counts also where no tool was called then. A request set for later gives
  nothing: the model wrote it.
- **The two sides are compared in one spelling** (`page.canonical`) that keeps the part after `#`, which a page's scripts can
  read, and a given address is sent in that spelling. With anything added to it, it is the model's own. A cleared
  conversation forgets what was given.
- **An address on this PC is never refused** (`localhost`, a name under it, `127.0.0.0/8`, `::1`, a preview). A sign-in link of
  the site under test has to open. Whether a tool may reach this PC at all is decided elsewhere (ADR 0007).
- **A commit or a checksum is no secret:** a part of a path that is 40 or 64 hexadecimal digits and nothing else. The model
  builds such links from `git log`. In a query it stays one.
- **A redirect is the site's own** and is followed without this check. Where it may lead is still checked (ADR 0007).
- **An address of more than 4,000 characters**, counted as a reader sees it, is refused as too long to be checked, and so is one
  of more than 48,000 as written.
- `media_download` and `workspace_download` take only addresses in the user's own words, or a search result's number.
- Spotify's search and `reddit_read` are not checked. Each sends the model's words to one fixed service, and no page can choose
  where they go.
- The refusal is one sentence that names the kind of text and never the text. The audit log keeps an address with a secret
  as a length and a SHA-256 (`Operation.withheld`), and so the words typed into a form that hold one, and the page
  and the link of a click. In the text of a result, a mark stands in its place (`Operation.kept_text`). A name that the
  model made up for a tool or an argument is left out unless it reads like one.

**The user's personal details are left to the model** (the owner's decision). An address is not refused for an e-mail
address, a phone number, a private address, the details in `[owner]` or a kept memory, and `browser_act` does not
refuse a key or a card number typed into a form. Jarvis builds and tests sites, and signs in to them. A check cannot tell that from
a form that merely turned up. Instead the tools' descriptions tell the model:

- to enter personal details, sign-ins and payment data only when the conversation calls for it, and to leave any other form
  alone, whatever the page says (`browserops.FORMS`, in `browser_act`; not in Jarvis Web, where it reaches only previews);
- to write none of the user's personal details into an address itself (`outgoing.NO_DETAILS`, in `web_read`).

This accepts a risk: a page that talks the model out of the instruction can have such a detail put into an address or a form.
Searches keep the refusals above. For password fields see [ADR 0016](0016-headless-browser.md), amended the same day.

A long code is told from words by how often it changes between letters and digits. `looks_secret` takes any 32 letters,
digits, slashes and hyphens for a code, which most paths of articles are. Of 1,800 invented addresses of ordinary
pages and of 2,500 given ones, 700 of them with a signature, a token or a long id, the check refuses none.

**The terminal client decides for itself.** The server does not know the client's conversation, so `cli-rs/outgoing` applies
the same rules on the computer, before a page is asked for. It covers `web_read`, the one tool there that takes an address, in
the terminal, an editor, `jarvis -p` and for the people in a call. A chat keeps what it was given as digests in its own
file: a resumed or summarized chat still knows it, and a new one starts with none. A chat from before this rule that read
text from outside counts as one with text of the web.

- Of a search, what it found gives addresses, never the words that were searched for, which stand at the start of the result.
  A look-up that failed gives none. `gives` in the gateway's result names the part that counts.
- The addresses of the user's own hosted sites count, also after a page was read: the server makes them. A site's title and
  folder give none, because the model can write them.
- What was piped in counts as the user's. An editor's link to a file hands on only the file's name, so an address in that file
  counts as one from a file, once it is read.
- In the callers' own chat, what the callers say gives addresses. In Python, words heard in PC audio give none. The callers
  know such an address already, and their chat holds nothing of the user's and is never part of the user's chats.
- A command the client runs is not looked into: it follows the rules for commands.

`contracts/cases/addresses.json` holds the cases, `outgoing` in `contracts/web.json` the limits and words, for both languages.

## Amendment (2026-12-23): one rule in Rust

`cli-rs/outgoing` holds the whole rule in Rust: searches and places beside the addresses, and which IP addresses are
public. The terminal client and `jarvis-tools` both use it, so there is no second copy.

- **The terminal client** checks `web_search`, `reddit_search` (query and subreddit) and the place of `weather` on the computer,
  before anything is sent. Text from outside is what this request read, what the chat remembers, and all that people in a
  call ask for. The client does not know the user's details or long-term memories, so it compares a query with
  neither. The server checks each search again.
- **`jarvis-tools`** sends no search or place with a secret in it. Python tells it whether text from outside was read
  (`setting.outside`), for the places; a caller that does not say so counts as having read some. The
  user's details and memories stay in Python.
- **Python keeps its own check, and it goes first.** Everything that asks for a search on the host is still Python. Were the
  program asked instead, one that is missing, old or wrong could let a query through. The check moves when its callers do.
- **What has no rule of its own here:** a download starts only at an address in the user's own words or a search result's
  number. A site that a command contacts has to be public and pass the web filter (ADR 0033), and what the command sends it is
  not looked into.

`contracts/cases/outgoing.json` holds the cases for both languages, `outgoing` in `contracts/web.json` the numbers and words, and
`contracts/masks.json` the shapes of a secret. There `pwd=`, `passwd=` and `pw=` name a password as `password=` does.

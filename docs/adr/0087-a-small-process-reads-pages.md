# ADR: Read pages and drive the browser in a small process of Jarvis Web

**Status:** proposed
**Date:** 2026-12-23
**Amends:** [ADR 0070](0070-the-web-server-moves-to-rust.md), on who does a look-up

## Context and problem statement

Jarvis Web moves to Rust until its Python server can go. Two things have no Rust successor there: turning a page into
text (`trafilatura`, [ADR 0072](0072-the-web-tools-move-to-rust.md)) and driving the headless browser
([ADR 0016](0016-headless-browser.md)). Both work on what strangers wrote. Until now the Python web server read pages for
the terminal client in its own process, beside every account's requests.

A page can cost a lot. Of twenty made-up pages of the largest size that is read (2 MB), the worst took 10 s and 260 MiB on a
busy PC (2026-12-23).

## Considered options

1. A process of its own that `jarvis-web` starts when it is needed, with each page in a child without a network.
2. One process for this and for the speech models ([ADR 0069](0069-one-speech-process.md)). A page that breaks something
   would take the voice of the PC with it.
3. A reader started for each request. It costs about half a second and 85 MiB each time.
4. A Rust reader. The closest one gave the same text for too few pages (ADR 0072).

## Decision outcome

Chosen option: 1. The process is `jarvis-reader` (`jarvis_host/reader/`).

**Its life.** `jarvis-web` starts it at the first question, as a child with one end of an unnamed pair of sockets
(`host-rs/reader`). It closes that socket after 60 seconds without use, and the process ends when the socket
closes, however that comes. `jarvis-web` holds the clock, so no question meets a process that is about to end. When the
process dies, its look-ups fail with the words of any look-up that failed, and the next one starts it anew. After
five deaths within a minute it is not started until they are a minute old. One that says nothing for 240 seconds gets
no further question: the next look-up starts another, and the silent one ends once nobody waits for it.

**What it gets.** The first packet has the owner's settings for the web tools and which of them are off. Its environment is
`HOME`, `PATH`, `LANG`, `TZ` and `XDG_RUNTIME_DIR`. It gets no key of the model, no token and no path or handle of an
account's files. It runs as the same user, so this is not a wall against code that runs in it. That is why it parses no
page itself.

**A page.** `reader/apart.py` runs in `bwrap` with the programs' own files and nothing else: no network, no home folder,
no `/proc`, no environment, nothing it can write to, and a seccomp filter that refuses new sockets and access to another
process's memory. It forks a child for each page, which reads the page from a socket, answers there and ends. No page
shares memory with another. That socket is all a child holds, and a second filter refuses it signals, handles and limits
of other processes and memory that would outlive it. So code of a page that runs there reaches neither the next page nor
what starts its reader. A child has 768 MiB of address space, 30 seconds of processor time and 60 seconds in all, and is
killed when nobody waits for it. Its answer is checked again, at most 8 MiB of it is read as JSON, and the text comes
beside that. The sandbox is killed with the reader, and when it hangs. Without `bwrap` no page is read.

**A browser** belongs to one look-up and closes with it. Chrome runs outside that sandbox, with its own. Before it reaches a
site that nobody was asked about, its proxy asks `jarvis-web` and waits, for 70 seconds at most. Sites that are asked for
meanwhile go into one question. `jarvis-web` answers from its judge
([ADR 0079](0079-two-uses-the-web-is-refused-for.md)) without asking the reader anything, and the look-up holds no turn of the model while it waits.
After a question that got no answer in time the look-up asks nothing more, and no further site is reached.
The HTML that Chrome gives back is read in a child, too.

**Who uses it.** The look-ups of the terminal client. They do not use the browser yet, as they never had one
(`ResearchGateway.browses`). The requests of the page read their pages in their own sandboxes until their tools move to
Rust. Those tools, previews and pictures of pages get questions of their own beside `look_up`.

The Python server tells `jarvis-web` how to start the reader, and still answers a request that `jarvis-web` hands on,
such as one with an unusual address. It reads the page of such a look-up in the same sandbox, started for it alone. Both
go with that server.

## Amendment (2026-12-23): the requests of the PC ask it, too

A request of this PC that Rust works out starts a reader of its own, as `jarvis-web` does. Both use one client,
`host-rs/reader`. Beside `look_up` the reader answers four questions (`reader/questions.py`):

| Question | What it does |
|---|---|
| `page` | Makes text of a page whose bytes Rust fetched |
| `fetch` | Reads a page or a picture itself, where the site speaks no TLS that Rust knows. It asks before each redirect |
| `browse` | Reads one page in a browser that is gone after it |
| `browser` | Keeps a browser open for as long as the talk, and does in it what Rust says. It can show a preview of the user's own build |

Rust decides what may be opened, clicked and typed, and what of a page is shown. The fences around the browser stay in
Python (ADR 0016). When the program ends, its socket closes and the reader closes its browsers by itself.

## Consequences

- **Good:** a page that crashes, hangs or fills the memory costs its own look-up, and nothing of the server.
- **Good:** nothing runs while nobody looks something up.
- **Bad:** the first look-up after a minute waits for the start. Asked over the socket, with a page of 200 paragraphs on a
  busy PC (2026-12-23), a first search took about 0.34 s, and a first page 0.57 s against 0.23 s before. Each further page
  took 60 ms against 46 ms.
- **Bad:** 46 MiB more while searches are done and 85 MiB more with pages, until the minute is over.
- **Bad:** Chrome itself asks for `www.google.com` when it starts. That is refused without a question while the page has not
  been asked for (changed 2026-12-24). Should Chrome ask later than that, the judge is asked.

## Related

- [ADR 0016](0016-headless-browser.md): the fences around the browser, which stay
- [ADR 0069](0069-one-speech-process.md): the format of each talk (`speechproc/wire.py`)
- [ADR 0070](0070-the-web-server-moves-to-rust.md): who lets a computer in and judges what it asks
- `jarvis_host/web/online.py`, `jarvis_host/webchat/front_reader.py`, `host-rs/web/src/api/gateway/research.rs`

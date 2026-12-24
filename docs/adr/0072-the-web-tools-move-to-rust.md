# ADR: Move the web tools to Rust behind a program that Python asks

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

Jarvis's tools move from Python to Rust, group by group, so that the engine in `cli-rs/engine/` can run them
itself one day. The first group reaches the open web: search,
pages, Reddit, the weather and the time elsewhere. Text from outside decides which address is opened, so
the check that keeps requests off this PC and the home network must not weaken for a moment, and there must be
a quick way back.

Reading a page also means finding its main text. Python uses `trafilatura` for that, and the model has been
tested on its words.

## Considered options

1. A library crate for the tools, and a small program that Python starts and asks over a private socket.
2. A Python extension built from the crate.
3. Wait for the engine and move the tools with it.
4. One program for the web server and the tools.

## Decision outcome

Chosen option: 1. The engine can use the crate as it is, and until then a crash ends the program and not
Jarvis. An extension would share Jarvis's process and need a build for each Python version. Waiting would
put two large changes in one step. The web server's program faces the internet and gets no tools.

- `host-rs/tools-web` is the library and `host-rs/tools` the program `jarvis-tools`. `[tools] web` is `rust`
  or `python`. The default was `python` until the program had read the same real pages as well as Python
  did (2026-12-22). `hostprogram.py` starts both Rust programs of the host in the same way: with no
  environment and one private socket.
- `time_now` and `weather` run whole in Rust. For search, pages, pictures and Reddit the program makes every
  request and returns what came back. Python keeps what a conversation remembers: result numbers, pages
  read, sites that refused. Each answer holds what that needs, so the memory can move later without a change to
  the crate.
- Python keeps turning HTML into text. The closest Rust reader (`trafilatura` 0.6.1) gave the same bytes on 21 of 967
  pages and the same words on 100, measured on 2026-12-22 with 767 pages of free documentation and 200 made-up ones.
- The program checks every connection: the port, every address the name leads to, and this PC's own networks.
  It connects to an address it checked, never to the name. It asks Python before it follows a redirect.
- **Since 2026-12-23** `[tools] web` and `web_answers` and Python's own web tools are gone. A call the program has no
  answer for has failed: it says so and is made by nobody else. Python keeps the text of pages, the browser, and pages of
  sites whose encryption the program does not know. Where the points below and the amendments say that Python makes or
  repeats a call, that ended on this day. A program that does not start, or crashed five times within a minute, is tried
  again a minute later and not only after a restart, as no tool works without it.
- A refusal is an answer. Python tries nothing again that the program refused. When the program is missing, has
  another protocol or is an old build
  ([ADR 0070](0070-the-web-server-moves-to-rust.md#amendment-2026-12-22-an-old-build-is-not-used)), Python makes the
  call. A call that fails inside the program is handled as after a crash, and so is one whose answer
  cannot be read; the other calls go on. After a crash, a page read goes on from
  the last redirect, with the redirects and time that are left, and asks only the unfinished address again. A
  search, weather or Reddit call starts over if the program had it for at most five seconds, and has failed
  otherwise. The archive's pauses still hold, and a crash counts as the longest wait it may just have asked for
  (3 seconds).
- A program that says nothing in time is ended and replaced. Its call has failed and is not made again.
- After five such ends in a minute, or when the program cannot start, Python answers until Jarvis starts
  again or the program is built again.
- A site whose encryption the program does not know is also read by Python, under Python's own guard.
- The cookies of pages go when a new conversation starts, in both languages. Each
  conversation has connections of its own and no encryption is resumed, so none can tell from an answer's time
  which sites another has read.
- Jarvis Web's sandboxed worker stays on Python, because its sandbox does not hold the program. For requests on the
  Rust engine see the [amendment](#amendment-2026-12-22-the-program-beside-the-engine-of-jarvis-web).

## Consequences

- **Good:** on a local server a search takes 0.08 ms instead of 0.23 ms and a weather call 0.05 ms instead of 0.23 ms.
  Eight pages at once take 1.3 ms instead of 2.8 ms.
- **Good:** both languages are held to the same cases for addresses, redirects, bodies and Reddit's limits.
- **Bad:** reading a page still takes 17 ms, nearly all of it Python finding the text.
- **Bad:** two copies of the client code until Python's is removed. The program holds about 4 MB of memory.
- The program's encryption and HTTP/2 differ from Python's in detail, which some sites look at. Of 50 real
  sites read once with each on 2026-12-22, 45 answered both alike, a few only the program and none only Python. No
  test repeats that.

## Amendment (2026-12-22): the program beside the engine of Jarvis Web

When the Rust engine answers a request in Jarvis Web, the tools that need the network run in a sandbox of their own
(`toolhost.py`, [ADR 0073](0073-jarvis-web-on-the-rust-engine.md)). No command of a user runs there, so nobody can
reach the program's address check. That sandbox holds the program read-only and `[tools] web` applies in it.

- The server checks the program before each such sandbox starts, as before any start of it (ADR 0070). The sandbox
  has no sources to compare it with. With an old build, or none, Python makes the look-ups and the log says why.
- Spotify stays with Python there. The sandbox ends its programs when the request ends, and one that is saving a renewed
  login would lose it. Before Spotify moves, the tools' side has to wait for the program to end.
- The program starts with the first look-up of a request and ends with it, so it remembers nothing between requests.
  The Python worker's pause between two calls to the Reddit archive held for one request only, too.
- The engine's own sandbox has neither the program nor a network.

## Amendment (2026-12-23): the guides the model reads

`jarvis-tools` can also read the guides of `read_skill` and `os_skill` and write their list for the prompt
(`[tools] guides`).

- All of it is one group, since the list and the texts must be of one reading. Python keeps what was read, so a
  program that starts again changes neither.
- The rules of [ADR 0024](0024-owner-skills.md) and [ADR 0027](0027-skill-plugins.md) stay as they are. A plugin's
  code is not read there either.
- The terminal client keeps its own guides. They are built into it and chosen by name, with no folder, owner or
  plugin, so there is nothing for the two to share but the security guide's text.

## Amendment (2026-12-23): the switches of mode and profile

`jarvis-tools` makes every switch that Python asks for: the model's `switch_model` and `switch_profile`, the `/model` of
a chat, the way back to the normal mode when coding mode went unused, and the repair of a switch that was killed.
Without the program nothing is switched.

- The program decides again whose request it is, with the rules of the gate, before it changes anything.
- Only Python knows whether the voice service is in the middle of a request, and it holds the request's own mark. So
  the program asks it during the call, and Python answers from what it holds. The audit log stays with Python.
- A switch the program had begun is never made a second time. When the program ends during one, Python puts the
  files on the saved mode, through the program started anew, and says which mode that is.
- Python says for whom a switch is, never the model. Whether coding mode is still unused, and whether a killed switch
  still has to be repaired, is looked at again with the locks held.
- `tests/fixtures/switching/ends.json` holds what Python's own switch left of 120 made-up homes before it was removed.
  The program is held to it.

## Amendment (2026-12-23): what Jarvis says of itself

`jarvis-tools` can also answer `about_jarvis` and `read_jarvis_file` (`[tools] about`).

- The program is sent folders and the `[files]` boundary, never the path of a file to open: which files there are is
  written in `host-rs/tools-about`. It opens every folder on the way without following a link.
- For Jarvis Web it is sent the name, the version and the context window, which Diagnostics shows. It takes no other
  field, so the model and what serves it cannot reach that answer.
- The value of a key in `config.toml` that no setting has is left out, also in a comment. A misspelt name would
  otherwise show what the right one hides.

## Amendment (2026-12-23): Rust is the default of every group

Each group under `[tools]` now runs in `jarvis-tools` (those whose setting is left, unless it says `"python"`); only who decides whether a call
may run (`gate`) stays with Python ([ADR 0086](0086-the-gate-moves-to-rust.md)). Whole requests of the voice, `jarvisctl
acp` and `jarvisctl -p` were played with both sides: the model was offered the same tools and read the same results, but for the
health of the drives, which only Rust reads. That comparison went with Python's agent.

- **Without the program a call fails and says so** (since the Python halves went, the same day; until then Python did
  again what only reads). A change that the program had is never made twice. An answer in a form that Python does not know counts as none (`jsonutil.answered`): a
  front end that runs for days can meet a program that was built after it.
- **Shell commands, reminders and videos have a program each.** A file or window that hangs ends the program that was asked,
  and a command, a due reminder or a long download must not end with it.
- **Text that others wrote stays marked when nobody knows what came of a call.** The model is then told what the call was,
  and a window's title in that is not Jarvis's own word (`UncertainOutcomeError.origin`).
- **In Jarvis Web** the program takes over artifacts and documents, inside the request's sandbox. While Python serves or
  answers there, it also looks up an account's memories for a request and for the Memories page. The other groups move
  with the server's own turn.
- On one PC on 2026-12-23 the voice service had 59 MB of its own before and 61 MB after when idle, and 61 and 66 MB once most
  tools had run, with two programs. The programs share their file, about 9 MB of which is then in memory. Starting one
  took 6 to 30 ms, and calls took as long as in Python or less, but for some that already took under 2 ms.

## Amendment (2026-12-23): the calls are a library

A Rust program that runs a request in its own process needs the same calls without a second program and a socket.

- `host-rs/toolbox` does every call and holds what outlives one: what a conversation's web and Spotify calls
  remember, commands in the background, the download under way. `host-rs/tools` keeps the socket, its
  messages, its start and end, and the log line of each call. The messages stay as they were.
- **A toolbox has its own two threads**, so that dropping it can wait until its commands, sandboxes, folders and
  threads are gone, wherever it is dropped. The program's own thread does the socket. A dropped toolbox waits
  60 seconds at most, as nothing can end a read that hangs in Linux itself. The program first waits without a limit
  for its commands, its sandboxes and the saving of a renewed login, as before.
- Two toolboxes in one process share no conversation, no command and no turn.
- Whether a call may run stays with whoever makes it: a toolbox runs what it is given.
- A toolbox takes the place its log lines go to from its caller, as the standard error of a command of the user's is
  their terminal. `jarvisctl -p` and `jarvisctl acp` give it Jarvis's log files, in the form of
  [ADR 0074](0074-one-log-format-for-every-program.md), once they use one.

## Amendment (2026-12-23): whole look-ups

`jarvis-tools` can also work out the whole answer of a web search, a page, a picture search and a Reddit thread:
which parts of a long page are given, how it is worded, and which results and pictures a
conversation may name by number. The setting for it, `[tools] web_answers`, went with Python's own look-ups.

- `jarvis_tools_web::answers` is one library for all callers. `Conversation` holds the links of one conversation. The
  trait `World` is what only the caller has: a page's text, the browser, the filters' verdict on an address no call
  named, the user's memories, and a picture made ready. `jarvis-tools` asks Python for these.
- The program holds the links while it runs. Every answer that changed them brings the whole record, and Python's
  `Found` takes it over: the browser's tools and the chat's own record go on reading that. So a crash loses no link and
  gives no number twice. What is lost with the program are the pages it read, cookies and Reddit's pauses.
- When the program has no answer, the call has failed, and Python's record of the links stays. Before the program's next
  call it asks for the record again.
- A call that is stopped gives up the pages it was reading ahead. What Python said with it, such as an address you
  gave, is said again with the next call.
- A question back has a number and is answered beside the others. While one is open, the program's time stands still.
- Every sentence and limit of these answers is in `contracts/web.json`, for both languages.
- `tests/test_web_answers_program.py` sent conversations over a made-up web through both languages and compared the
  words, notes, pictures, links, requests and what the filter was asked. It now holds the program to what they agreed on.

## Amendment (2026-12-24): the tools of Jarvis Web run in Rust

The sandbox beside the engine now starts `jarvis-web tools` (`host-rs/web/src/toolhost/`). It takes the server's calls,
judges each by `jarvis_gate`, runs it with the same groups as the PC's agent (`jarvis_agent`) and keeps the record of what
the request changed and checked. Python's program for this (`webchat/toolhost.py`, `proof.py`, `edits.py`, `site_tools.py`,
`webconfig.py`) and its way of building that sandbox are removed.

- **One program instead of three.** The server gives the sandbox its own program, so no version has to be compared, and
  a call no longer passes through Python to `jarvis-tools` and back.
- **Python is started only for a page** that needs its reader (`jarvis_host.reader`): text out of a page, and the browser
  without a screen.
- **`[tools] gate` and `[tools] spotify` do nothing in Jarvis Web.** They choose what the PC's own agent uses.
- **The wording is Python's,** but for a file that is not there: the tool itself now says so.
- Before Python's program was removed, both were asked the same calls over a made-up web and account. 31 of 32 answers
  were equal, and so were all 47 lines of the audit log. The one other is the wording above.

## Related

- [ADR 0075](0075-spotify-moves-to-rust.md) and [ADR 0076](0076-videos-move-to-rust.md): the next groups, Spotify and
  videos
- [ADR 0068](0068-one-contract-folder.md): where shared facts live
- [ADR 0070](0070-the-web-server-moves-to-rust.md): the workspace, and the program that holds the web server's address
- `host-rs/tools-web/`, `host-rs/tools/`, `host-rs/toolbox/`, `toolprogram.py`, `hostprogram.py`, `web/links.py`

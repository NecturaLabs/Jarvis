# ADR: Move the web server to Rust behind a program that holds the address

**Status:** accepted; amended by [ADR 0077](0077-builds-of-the-rust-programs.md): an update brings the programs before it changes anything, and by
[ADR 0085](0085-artifacts-are-filled-templates.md): only a page that our code builds, or HTML from before, is shown as a page
**Date:** 2026-12-22
**Amends:** [ADR 0048](0048-webchat-transport-and-egress.md)

## Context and problem statement

Jarvis Web's server is about 21,500 lines of Python without its worker: sign-in, accounts,
limits, chats, files, sites and the gateway for the terminal client. It moves to Rust, where it can share code with that client.
Testers sign in through it every day, so it cannot move in one step, and each step needs a quick way back.

## Considered options

1. A Rust program holds the address and hands the Python server what it does not answer yet. The
   Python server starts it.
2. The same, but the Rust program is the service and starts the Python server.
3. Rewrite the whole server, then switch.
4. A ready-made reverse proxy in front of both.

## Decision outcome

Chosen option: 1. The program takes over one group of addresses at a time. The service and its
command stay as they are, and one setting goes back. Option 2
would change the installed service now, and can follow once little Python is left. Option 3 has no way
to compare the two halves in use. Option 4 adds a program to install and configure and moves nothing.

- `host-rs/` is a Cargo workspace of its own for programs of the host. `cli-rs/` stays free of
  host code (ADR 0061), and a change to the server does not build the client on six systems. Both
  may use the crates that hold shared facts.
- `[webchat] server` is `python` or `rust`, with `rust` as the default since the program answers for accounts
  and saved chats. `webchat/front.py` starts
  `jarvis-web` with an empty environment and one private socket pair as its standard
  input. The socket pair has no name, so nothing else can connect to it.
- The Python server opens the listening sockets and passes them over the pair, with what the program
  must know: the site's origins, the page's files and their types, and the policy and `Alt-Svc`
  headers. The program holds no second copy of these. It writes the fixed headers itself, and a test
  compares its replies with the Python server's.
- The program answers a plain `GET` of the page's files and `/api/status` when the request is whole
  and from a host of the site. Over HTTP/1.1 it passes on every other request byte for byte, so the
  Python server's answer to a strange one cannot change. HTTP/2 and HTTP/3 requests become
  HTTP/1.1 with the checks `webchat/transport.py` makes.
- The program answers for accounts: signing people and computers in and out, consent, settings, devices,
  usage, and the owner's access and accounts pages. A `POST` is taken only with a plain JSON body and,
  except for the computers' own `/device/` paths, an exact site origin. When the program meets anything it
  does not read exactly as Python does, a damaged file or a busy database, it hands on the same bytes, as
  long as nothing has changed. If a request fails after a change, its connection ends without an answer, as
  in the Python server.
- The program answers for the chats an account keeps: the list, one chat as the page opens it, the pictures
  in replies, new titles and efforts, and deleting. It masks the kept steps again as it reads them, by the
  patterns in `contracts/masks.json`, and shared cases hold both languages to one result. What runs and what
  waits in a chat it asks the Python server, which alone adds replies.
  It follows no link in a profile, as the Python server
  ([ADR 0046](0046-browser-chat-profiles.md)): folders there are opened with `openat2`, and SQLite
  is told to refuse one.
- The program does all the work on the files of a workspace: lists, previews, changes and downloads. The
  Python server alone mounts the disk they are on and decides whether an account may change them now.
  - A question brings the folder. For a change it comes with a socket: the Python server keeps the
    account's workspace for that change until the socket closes. So a program that crashes in the middle of one
    gives the workspace back.
  - Each file and folder is opened with `openat2` below the workspace's own folder and worked on
    through that descriptor. A request's worker may put a link anywhere in it at any moment, and none is followed.
  - A large download takes one of the places the Python server counts, asked for in the same way, because that
    server sends the ones this program has no thread for.
  - A download is read while it is sent. One that cannot end, because the file changed meanwhile, is cut
    short so that the browser does not take it for whole.
  - Before a folder is sent as a zip, its files are listed, which stops at 16 MiB of names. Four folders are
    listed at once at most, and one of an account.
  - A body larger than any other (64,000 bytes) is read only for an account that may use the site now.
  - Such a body is held whole until its answer begins, and takes room as it comes, not by the size it says. One
    account has room for 72 MiB of files, from the page and its computers together, and all accounts for 216 MiB.
    The owner has another 72 MiB that nobody else can fill. What is left of a body must come at 128 KB a second,
    with 15 seconds to spare, so nobody keeps a place by holding back the end.
    Without room the answer is 429. Model calls have a room of their own, with one large call of an account at a
    time. A second one gets the busy answer it knows, after which its computer tries again.
  - Of such a body only the known fields are read: as values, many small ones would take many times its bytes.
  - Pictures for a message stay with the Python server until messages move.
- The program answers an account's computers, too: what the account used, and the files of its workspace. A computer
  shows its access token, and a cookie counts for nothing there. The program checks the token and then how the
  account stands: approved, with the current terms accepted, let in during maintenance, not paused. A body is read
  only once both are fine. A computer of a revoked account is signed out. The hour's transfer limits are the same
  ones the page counts against. The rest of `/gateway/v1/` still goes to the Python server.
- Model calls of computers go from the program to the model server.
  - One on another machine must be on a private network. The program looks its name up for each new connection,
    refuses it when any of its addresses is public, and connects to the addresses it checked and no others.
  - Over HTTPS it believes the CA or the server certificate in `strata.tls_ca`, else the standard CAs, and reads the file
    again when it changes. `rustls` alone refuses a certificate that a server signed for itself when it says that it may
    sign others, as most do. `trust.rs` takes such a one when it is the very one in the owner's file, its dates hold and it
    names the server, as Python does. A trusted certificate vouches for another only while it is in date and if it says
    that it may sign, which `webpki` asks of no certificate it is told to trust. Both are looked at for each new
    connection, so no TLS session is resumed. One in the file that cannot be read or used is left out, here and for the
    sign-in with Google or Discord. It then vouches for nobody. A file in which none can be used is refused.
  - The Python server keeps the one line for model turns. A call asks for its turn with a socket, as for a
    workspace. The turn is free again when that closes, however the program ends, and before the computer has the
    last of its answer. So its next call never finds its own turn taken.
  - The program gets the owner's key in the first message, as the client secrets, and never logs it.
  - What a call cost is counted before the line that reports it goes on. A call whose computer leaves ends at once,
    also while the model still reads, and is charged by a guess, and so is one that the model server never answers. One that never reached it costs nothing.
    When the cost cannot be kept, the rest of the answer is withheld, as in the Python server.
  - A call is made anew from the fields that `contracts/limits.json` lists. The model server may open a path or an
    address in a message by itself, so a picture is there as its own bytes and nothing unknown goes on. Each field has
    one type. The model server streams for `"stream": 1`, which here would be no stream and cost next to nothing. Both
    servers must answer `contracts/cases/model_calls.json` alike.
  - The terminal client's chat socket (ADR 0064) is a second way to the same calls: each is let in, waits, is
    answered and counted as one over HTTP is. One account has eight sockets and all have 32 (`contracts/limits.json`).
  - A message counts against the room for large calls as it comes and as it is unpacked, so a small compressed one
    cannot take more than it may. A second large one of the account waits for the first to be read. With no room in
    all, the socket closes and the client asks again.
  - A cancel, or a computer that leaves, ends the call at the model server at any time: in the line, while the model
    reads, and between two words. The socket is ready for the next call at once.
  - WebSocket frames are read and written in `socket.rs`, without a library. The ones there are hand over a message
    when all of it has come, and here its bytes must count before that. No extension is offered.
- The program also answers for hosted sites (ADR 0061): `/api/sites`, `/gateway/v1/sites` and the pages below `/sites/`.
  - It makes sites and their releases, too. It reads a page as Python's `html.parser` does, takes the files that
    the page names from the account's own workspace, and puts what a page needs into it. No link is followed, a file
    with a second name or one that changes while it is read is refused, and so are files that hold keys or logins.
  - A build that names more files than a site may have is refused at once, and only so many names are held of it.
  - A release is one transaction. Visitors get the one before it until then, also when the program ends on the way.
    Right before it the program asks once more whether the account may still use the site and is signed in, and a
    computer's account is not paused.
  - One release of an account is built at a time, and four in all. Another one waits up to 5 seconds and then hears
    that the server is busy.
  - What a chat does with a site stays with the Python server until requests are answered in Rust. The tool of a
    request will call the same functions (`api/releases.rs`), with its own stop.
  - Everyone who opens a file at the same time shares one copy of it. A visitor who asks for a large file many times
    and takes nothing costs its bytes once.
- The program also answers the terminal client's voice: dictation, listening for the wake word, and speech. It
  holds the WebSockets, keeps their times, cuts sound into frames and checks the sign-in every second.
  - The speech models stay in Python. The program asks for one dictation, one wake word detector or one spoken text
    with a socket, and talks over it in the format of the speech process (ADR 0069), so that it can later ask
    that process itself.
  - The Python server still gives each account one dictation and one detector, because the page's own go through it.
    They are free again before the client hears that a dictation is over.
  - The sound of a dictation waits in the client's socket while earlier sound is worked on, as before.
  - Each answer of the speech models has a limit (`contracts/limits.json`, `listen.answer_s` and `speech.speaking_s`), and
    so has opening them. While the program waits it also hears the client leave and checks the sign-in, and it checks
    once more before it passes on words, the wake word or a reply. The Python server sees the closed socket and ends the
    work. A model that hangs keeps the account's place for up to 30 seconds more. Its work is then left behind, and until
    it ends the account can begin no other of its kind (dictation, wake word, speech), nor can anyone once four are left.
    A recording whose client is gone is not transcribed any more.
  - A spoken reply is passed on in pieces, within `speech.sending_s`. The account's place to speak is free when the
    last piece is out or the client has left.
- The program also answers what a computer looks up on the web and on Reddit (`api/gateway/research.rs`).
  - It lets the computer in, reads what is asked, has it judged ([ADR 0079](0079-two-uses-the-web-is-refused-for.md)) and
    checks with `cli-rs/outgoing` what a search may carry. After the judgment it checks the sign-in once more.
  - The look-up itself stays in Python. The requests already come from `jarvis-tools`, but how results are numbered and
    worded is one rule with the requests of the page (`web/ops.py`), and Rust would need a second copy. The program asks
    for one look-up over a socket in the format of the speech process. A small process of its own answers
    ([ADR 0087](0087-a-small-process-reads-pages.md)).
  - That process asks back, over the same socket, before a page sends it on to another site. Without an answer it goes nowhere.
  - A computer that leaves ends its look-up, also while it waits for the model or is judged.
  - Eight look-ups run at once (`contracts/limits.json`, `look_up`). What each may
    be given is in `contracts/web.json` (`lookups`), for the client, the program and Python.
  - The log names the address of the gateway, never what was looked up.
- The program also has everything about an account's Spotify but the tools of a chat: the client's
  `/gateway/v1/spotify/*`, and the sign-in at Spotify that the page or the client begins.
  - It does the operations itself with the crate `tools-spotify` (ADR 0075) and starts no `jarvis-tools` for them.
    Both, and Python, renew a saved login under the same lock. The program ends only when a login being renewed is
    saved, or after the time its last answers have.
  - What a computer may ask is in `contracts/spotify.json` (`operations`), which a test holds to Python's operations.
  - Python is asked how names sound, because the phonemizer is there, and to stop what an account runs when it
    disconnects Spotify.
  - An account has at most three calls and sign-ins under way at once, and the client hears of a further one that it was
    not done. Disconnecting has places of its own. A call ends after 180 seconds and sends no command after 90. A renewal
    of the login that began goes on to its end.
  - A call that is not plainly the account's own (`callers` is there and not `false`) is for the Python server, which
    has the short list for the people in a call (ADR 0078).
  - A sign-in that a computer began is refused in a browser that is signed in to another account.
- The program keeps who may see an account's saved artifacts, in the `artifacts.sqlite3` that the Python server
  makes, with that server's rules. A new file starts private even where a shared one had its name. An edited one
  is private again. What is shared is the exact content that was approved, by its SHA-256. The names and
  kinds of artifacts are one module of `cli-rs/contracts`, which the terminal client uses too.
- The program writes the pages of shared artifacts and signs visitors in for them alone. Such a sign-in has its
  own cookie and its own table, opens no account, and is good for seven days. The pages are templates in
  `contracts/pages.json` for both servers, and `contracts/cases/artifact_page.json` holds both to the same HTML
  for a Markdown text. The log names a shared address without its ID.
- An HTML artifact is a document of its own at `/a/<id>/document`, or `/api/artifact/preview` for its account,
  shown in a frame. An artifact is a report that Jarvis fills in from its own template, and anything else is a
  site (owner, 2026-12-22). So the document's header lets only the scripts of those templates run.
  - `contracts/pages.json` lists their SHA-256. A new version is added and the old ones stay, so that older
    reports keep working. An artifact from before that rule is shown with its styles and without its scripts.
  - The document has no origin, loads nothing, sends no form and cannot move the page around it. Links may open
    new tabs, which are ordinary ones, since most sites do not work without an origin.
  - A hash also lets a script from any address run that names it in `integrity`, and the browser asks for that
    address first, which could carry data out. So the header has a second policy that allows only scripts written
    in the document, and a script has to pass both.
  - No policy stops a browser from connecting to a host that a `<link>` names, or from looking up the host of a
    refresh. Such tags, and frames, which could hold them, are sent as comments: the `closed` list in
    `contracts/pages.json`. The templates use none of them.
  - The page around a document reads the file only when it changed after it was shared, and that counts as a
    download, too.
  - Opened outside a frame, no script runs. A browser that does not say what it asks for counts as that.
  - Only the page itself may frame it, and that page may frame nothing else. It loads from an address rather than
    from the page's own text, because such text would run under the page's rules.
  - The preview names the version it wants, and says so when the file has changed since.
- A page that follows a running request gets its events from the program. The Python server still makes them and
  sends them once for each run over a socket of their own, so a page takes no thread there.
  - The program keeps the newest 4 MiB of a run and reads what is older from the run's file. A page that falls
    8 MiB behind is let go, and follows again from the last event it read.
  - It looks at the page's session before it sends anything, and then each second that something is sent.
  - Sound is passed on and never kept, as before.
  - The Python server says when a run is over. If its socket ends without that, the pages' answers are cut off,
    and they follow again.
- During maintenance the program turns the same people away in the same words. It looks for the site's
  `maintenance` file at each request.
- The program asks Google and Discord who someone is itself. It gets their addresses and each app's client
  secret in the first message over the private socket pair, never in its arguments or environment.
- For each request it hands on, the program sends the Python server one end of a new socket pair.
- Many readers of the public status share one answer of the Python server. None gets an answer
  from before it asked.
- The program can ask the Python server for what only its memory holds, and to stop the runs of someone who
  signed out or was revoked. Each question has a number.
- While both halves use a file, neither changes it behind the other's back. The Python server alone makes
  the tables of a SQLite file. Both take its write lock before a read that decides a change.
  For an account's settings file both hold a lock on its folder.
- When either half ends, the other reads the end of the pair. The program then sends the replies
  already written for up to two seconds and ends. The Python server starts a crashed program again
  while new connections wait in the listening socket. After five crashes in a minute it serves the
  address itself. It does the same when the program is missing, speaks another protocol or is an old build (amended
  below).
- Everyone reading a page file at the same time shares one copy of it, and HTTP/3 takes 64
  connections, as many as HTTPS over TCP. So a client that asks for files and takes nothing holds
  little of the program's memory.
- A stop signal does not end the program, because the Python server still tells open pages that it
  is stopping.

SQLite is built in from its C source through `rusqlite`, which adds 2 MB to the program. The Python server
has the same files open, and no Rust database reads and locks them the way SQLite does.

HTTP/3 uses `quinn` and `h3`, joined by the adapter in `quic.rs`. The ready-made one, `h3-quinn`, tells of a
cancelled reply only at the next write. The `h3` crate is at 0.0.9 and says it is experimental. The live
service sits behind a tunnel that speaks HTTP/1.1, so only a direct HTTPS setup uses it.

## Consequences

- **Good:** each later group moves behind the same address with its own way back. A crash of the
  program loses only its open connections: running requests go on and their pages follow them again.
- **Good:** page files no longer cost the Python server a thread each.
- **Bad:** two processes until the move ends, and a relayed request passes through one more. Measured
  on the maintainer's PC, that adds about 5 µs to a round trip on an open connection.
- **Bad:** the program must be built or installed beside the Python environment.
- Over HTTP/2 and HTTP/3, some malformed requests that the Python server answered with 400, or by
  closing the whole connection, now end only their own stream with a protocol error, as the standards ask.

## Amendment (2026-12-22): an old build is not used

This holds for every program Python starts: `jarvis-web`, `jarvis-tools` and later the engine.

A protocol number changes only with the messages. After a `git pull` without a build, a program from before could
still have answered with an old address check. So a program now carries a SHA-256 digest of what it was built from:
the crates, manifests and lock file in `host-rs/`, and the shared contracts. `--version` prints it. Python works out
the same digest from the checkout the program lies in, in under a millisecond, and starts the program only when the
two are equal. Otherwise Python does the work and says why once. A program that lies in no checkout is judged by its
protocol number alone.

- `jarvisctl update --apply` builds the programs with Cargo after the services run again, so a build of some minutes
  stops nothing. The updated version does it, since its code knows what the programs are built from now. The tools'
  program is used from the next call on, the web server's from its next start. An update installs nothing for this
  and does not fail because of it. The audit log has the result as `host-programs`.
- `jarvisctl doctor` checks the programs the settings choose. It notes a missing one, and fails for one that is
  there and cannot be used.
- **Bad:** even an edited comment in a crate needs a new build. Tests, examples, `README.md` files and
  `contracts/cases/` are left out of the digest.

The rule is in `host-rs/program/src/build.rs` and `hostprogram.py`, and `contracts/cases/sources.json` holds both to it.
Both list the crates by name, and `tests/test_hostprogram.py` fails when one is missing.

## Amendment (2026-12-23): the life of a request moves in one piece, its work stays

One lock in `chat.py` decides whether a request may start: the one request of an account, the line for the model,
what waits in a chat, a stop that came early, files that are being changed, and a restart. These move together,
into `host-rs/web/src/runs/`. The work of a request stays in the Python server for now: history, the engine, saving,
speech, titles and compacting. The program asks for it with a socket for each request, and `webchat/turn_worker.py`
does it. `contracts/cases/turn.json` has one such conversation, and a test in each language plays the other side.

**Who may wait for whom.** Both processes now need something from the other while a request runs, so the order is fixed:

1. The program may wait for the Python server: for an answer, and for a request's work. It holds no lock then, neither
   the line's nor the queue's.
2. The Python server waits for the program in two places: for a turn of the model, and until a checkpoint is on disk.
   Each request waits on a thread of its own and holds no lock.
3. The program answers those two from its own line and its own disk. It never asks the Python server first. A turn can
   depend on another request that has the model, and that one's work waits for nothing but the model and its own
   checkpoints.
4. Both sides read whatever else they do. The thread that does the work puts what it says in a list, a second one
   writes it, and a third reads. So a full socket stops neither side.

A wait therefore always ends in the program, or with the end of one of the two processes.

**When one hangs.** Each side says `here` every 5 seconds while a request's socket is open. One that says nothing, or
takes nothing, for 30 seconds is left as if it had ended (`work` in `contracts/limits.json`). This limits silence, not the
work: a long command or a long wait for the model goes on as before. The page then hears that Jarvis is not available,
and the account is free for its next message.

**When one ends.** The program ends with the Python server, as before. When the program ends first, every
request's socket closes. The Python server stops that work and saves nothing of it. The next program asks what is left of
each request. The answer comes only after the old work has ended and says whether its reply was saved in the last moment.
So no request runs twice, and none is lost.

The Python server takes anything that ends the reading as that end: a closed socket, half a line, or a line it cannot
read. Cut work ends within seconds, because its sandbox is ended. If it does not, a new message or command of the account
waits a minute for it and then hears that the account has a request already. One that someone stops or replaces meanwhile
is kept as it would be in the line. What a restart left goes on only once the
old work has ended.

## Amendment (2026-12-23): the Rust program starts, stops and resumes requests

`host-rs/web/src/runs/life.rs` now has all of a request's life but its work: it takes a message in, gives it its place
in the line, keeps its events, starts what waits in the chat, and sets everything aside for a restart. The addresses for
sending, following, stopping, steering, queueing and compacting are answered there alone.

- **One place.** While the program runs, the Python server starts no request. Where it still answers someone itself, it
  asks the program on a socket of its own (`webchat/program_line.py`, `runs/asked.rs`). An account counts as busy while
  the program cannot be asked.
- **After a restart** the program takes a place in the line for each cut request before it answers anybody, so no new
  message comes between. It then asks what is left of each, and asks again while the Python server cannot say. Accounts
  do not wait for each other.
- **Each message is in a file** at any moment. A message that leaves the queue, and words added to a request, stay in the
  queue's file until the request's own file has them. A request that fails gives them back before its file goes. The
  request's file names the message of the queue it came from and the added words it has, so what a crash leaves in both
  files is sent once.
- **What the work said counts**, also when it ends while the program still tells it something: its last words are read.
- **A stop** of a request is noted beside its file (`.stopped`) before the page gets its answer. Either server then
  finishes that stop after a crash. A request that a restart cuts is not told as stopped, because it goes on.
- **What a finished request left** in its folder is deleted at the next start.
- **An account follows** with at most 24 pages at once, so it cannot take all the places that pages have.
- **A stop that came before its message** is also kept as a file beside the runs, for a minute. Both servers read it.
- **The way back** stays: both servers read the same files. After five crashes the Python server waits for the work under
  way to end, and goes on with what is left.

`tests/test_webchat_changeover.py` runs each server after the other, for an update and for a crash.

**What it costs,** as the median of 24 rounds on a busy PC, each server in turn. A round sends 40 short messages one after
another, then follows one that makes 200 events. Model and engine answer at once, so only the servers are measured.

| | Python, 1 page | Rust, 1 page | Python, 20 pages | Rust, 20 pages |
|---|---|---|---|---|
| Sent to the first event | 1.95 ms | 0.58 ms | 2.54 ms | 1.06 ms |
| Sent to the end of the reply | 10.1 ms | 5.4 ms | 13.3 ms | 11.6 ms |
| CPU time for a message, Python + Rust | 9.3 ms | 4.5 + 0.9 ms | 9.0 ms | 4.5 + 1.0 ms |
| Following a run again, to the first event | 3.5 ms | 1.7 ms | 3.8 ms | 0.25 ms |
| An event, from the work to a page | 0.11 ms | 0.17 ms | 0.89 ms | 0.59 ms |
| CPU time for 200 events, Python + Rust | 21 ms | 13 + 10 ms | 150 ms | 14 + 55 ms |
| Python's threads while pages follow | 5 | 6 | 24 | 6 |

An event to a single page takes 0.06 ms longer than before: the work is in Python, so it crosses one socket more. All else is
faster or the same. Before this step, when only the following was in Rust, an event took 0.18 ms to one page and 0.63 ms
to 20, and the 200 events cost 15 ms of Python and 50 ms of Rust with 20 pages.

## Amendment (2026-12-23): what an account sees of itself, and its pictures

The program answers for an account's profile, its memories and instructions, the pictures people attach, and
Diagnostics. The answers are the Python server's, and both servers use the same files.

- **Settings.** The page changes three settings in the `config.toml` of the account, with the reader and writer that
  `jarvisctl` uses (`host-rs/settings`). Comments and all other settings stay. Both servers save under the same lock.
- **Memories** come from the store in `cli-rs/memory`, whatever `[tools] memory` said: that setting chose who does it
  for the model. An instruction or a memory goes only while it is as the page listed it. The audit log has the numbers.
- **Folders.** A worker can write in an account's folder, so the program opens each step without following a link and works
  in the open folder.
- **Pictures** are decoded in the program by the `image` crate, whose decoders hold no C code. Only PNG,
  JPEG, WebP, GIF and BMP are read, by what the bytes are and not by their name. The pixels are counted before any is decoded, at most
  two pictures are decoded at once, and what is kept is a new file with nothing in it but the pixels. The sender's
  session is looked at again once the picture is there. Pixels may differ by a rounding from what Pillow made; size, format and turn do not. Which
  damaged files can still be shown may differ. A decoder has a limit of memory, and one that fails in any way refuses the picture.
- **Diagnostics** shows what it showed. The program asks the search service itself whether it is up, at most every 15 seconds.
- **Asked of the Python server:** whether speech works now and whether the model takes pictures. Its first message has the
  voices of the owner's own and the usual personality, until the program reads those settings itself.
- **A graphics driver that hangs** costs Diagnostics one second and the card's figures, not the whole answer.

**What a request takes,** as the median of 30 rounds on a busy PC, each server in turn (8 rounds for the small picture, 5 for
the photo):

| | Python | Rust |
|---|---|---|
| Show the profile | 2.4 ms | 0.7 ms |
| Change it | 3.3 ms | 0.6 ms |
| List 50 of 300 memories | 2.3 ms | 0.9 ms |
| Search them | 2.1 ms | 1.0 ms |
| Diagnostics | 0.9 ms | 0.6 ms |
| A picture of 800 × 600 | 12 ms | 3 ms |
| A photo of 12 megapixels | 888 ms | 626 ms |

Four pictures of 23.6 megapixels at once took the program to 559 MB, and it was back at 20 MB when they were kept.

## Amendment (2026-12-23): the page's voice

The program answers `/api/listen`, `/api/wake-listen`, `/api/wake`, `/api/vad/model`, `/api/transcribe`, `/api/speak` and
`/api/voice-preview` with the code that already does it for the terminal client. The page has its cookie, its terms and
its origin where a computer has a token.

- **The speech models stay where they are,** in the Python server or in the speech service (ADR 0069), and speech to text
  on the user's own speech server. The program asks for them on a socket for each piece of work. Closing it ends the work.
- **The files stay Python's:** a recording that waits for its request, and a reply that was read aloud, are kept in the
  same folders with the same rights and for as long. A recording whose page has left before its words came is not kept.
- **A reply is read aloud while it is written,** as before. Each event goes on as soon as it is spoken, and no more than
  the page takes. The sign-in is looked at again every second, also while the next event is waited for.
- **An account has at most three** replies and samples at once. One more is told that the server is busy.
- **A page that is slow or silent** has a time for each step: for a recording to arrive, for the models to answer, and for
  each event to be taken.

**What a request takes,** as the median of 40, in two rounds on a busy PC with stand-ins for the models. "Before" is
the program that passes the request on to Python. The program was built without optimisation:

| | Before | Now |
|---|---|---|
| A reply to its first sound | 5.6 and 7.6 ms | 5.2 and 4.8 ms |
| A recording of 2 seconds | 0.8 and 1.1 ms | 1.2 and 1.1 ms |
| Until the page may speak | 1.1 and 0.8 ms | 0.8 and 0.6 ms |
| Until the wake word is listened for | 1.2 and 0.8 ms | 0.7 and 0.6 ms |
| The wake words | 0.6 and 1.1 ms | 0.4 and 0.3 ms |
| The model that finds speech | 1.0 and 1.4 ms | 0.7 and 0.6 ms |

## Amendment (2026-12-23): the engine's part of a reply

`jarvis-web` now starts the engine of a request, answers it and keeps its records (`host-rs/web/src/runs/engine.rs`,
`engine/turn/`). The Python worker still prepares a request, saves its reply, names its chat and reads it aloud, and
still runs the tools beside the engine. It asks for the engine's part on the socket it has, with protocol 19:

- **The model's turns, added words and the stop** come from the program's own line. The worker is only told.
- **Every event goes by the worker,** in the order it came, and so does a checkpoint: what a request did is in its file
  before the state that says so. The engine waits for that only while the worker reads.
- **A site is changed here,** once, after the reply, and only as the request found it.
- **When either side ends,** the engine and its tools end with it, and the next program goes on from the checkpoint, as before.
- **Python answers requests itself** only when the program could not be started.

## Amendment (2026-12-23): `jarvisctl webchat` works on the same files in Rust

`jarvisctl webchat` answers in Rust, but for `serve`: `allow`, `revoke`, `tier`, `usage`, `reset-usage`, `maintenance`
and `filter`. The rules about accounts, tiers and use moved from `jarvis-web` to the library `host-rs/accounts`, which
both programs use.

- `jarvisctl` works on a site that has never run, so Rust makes and completes the tables of `access.sqlite3` and
  `usage.sqlite3`, too. Python and Rust read them from `contracts/accounts.json`. The program that serves still
  makes none; the Python server does that before it starts it.
- A server that runs is not told of a change. It reads the same files, so its next request goes by it.
- The page and the command take back access differently, as before. The page takes back a person, and never an
  owner. The command takes back the one approval it names, an owner's too; what else was approved of that person stays.
- Making the tables, a tier for all profiles of a person and a reset are one transaction each.

## Amendment (2026-12-23): the program asks the speech service itself

The program no longer asks the Python server for speech. It says hello to `speech.sock` as `web`
([ADR 0069](0069-one-speech-process.md)) with the crate `host-rs/speech`, and does what `webchat/front_speech.py` did
(`host-rs/web/src/speech/`). That module is gone.

- **In the first message** of the Python server are the socket's path, the folder of the models and the `[audio]` table.
- **An account's places are the program's:** one spoken reply, recording and dictation each, one wait for the wake word, and
  eight dictations and sixteen waits over all accounts. A place is free when the service says that the work ended. Work
  that does not end within 30 seconds after its client left is left behind as before, four of a kind at most.
- **The files are written by the program:** a recording that waits for its request, and a reply that was read
  aloud. It holds each folder open and follows no link. FFmpeg gets open files, never a name.
- **A reply that is spoken while it is written** is still Python's, as the turn is. The program asks it for that alone
  (`spoken`, `webchat/front_reply.py`), and has the service speak every other one.
- **The page and the terminal client hear the same words** when the service is not there, is busy or fails.

**What a request takes,** as the median of 25, in two rounds with stand-ins for the models. "Before" asks the Python
server, in whose process the stand-ins were. "Now" asks a speech service over its socket. The program was built without
optimisation:

| | Before | Now |
|---|---|---|
| A reply to its first sound | 5.4 and 5.1 ms | 2.1 and 2.0 ms |
| A recording of 2 seconds | 1.3 and 1.0 ms | 0.8 and 0.7 ms |
| Until the page may speak | 1.6 and 1.1 ms | 0.7 and 0.7 ms |
| Until the wake word is listened for | 1.2 and 0.9 ms | 0.7 and 0.8 ms |
| The wake words | 0.5 and 0.4 ms | 0.2 and 0.3 ms |

## Amendment (2026-12-23): `jarvis-web` can be the first of the two programs

With `start = "rust"` under `[webchat]`, `jarvisctl webchat serve` becomes `jarvis-web serve`. That program reads the
options, the settings, the key of the model server and the credentials of Google and Discord, makes the tables of
accounts and the certificate of `--https`, binds the address and says that it serves. It starts the Python server
behind it, over the same socket and with the same messages, for what only that one does yet. The default was
`"python"` at first and is `"rust"` since later the same day.

- **A setting, and not a choice of the script.** The setting can be changed back without a new build, `jarvisctl doctor`
  knows it, and it stands beside `server`, which chooses the program that holds the address.
- **Nothing serves in its place.** With `start = "rust"` and no usable program, `jarvisctl` says why and what mends it, and ends
  with 127, which Jarvis's own units take as a reason not to start it again. A line or settings that are wrong are still Python's to explain.
- **The two live and die together.** When one ends, the other reads the end of the socket and ends, too, and systemd
  starts both again. With Python first, a crashed `jarvis-web` was started again beside it.
- **A stop is the program's.** It sets the running requests aside and tells their pages, for 20 seconds at most, and
  then closes the socket, which ends the Python server. One that still runs 30 seconds later is killed, before systemd
  would end both. A key at the terminal goes to the program alone. While the Python server still starts, a stop ends
  both at once.
- **The program tidies up:** pictures and recordings that nobody sent, old logs, and chats that were quiet for a week.
  It compresses those chats with `ruzstd`, which it reads them with already, at a level that makes them about a tenth to
  twice as large as Python's did. It reads each back before the original is deleted.
- **The program says at the start why its engine cannot be used,** by the same check as `jarvisctl doctor`. The site is
  served all the same and is under maintenance.
- **What is wrong ends the start.** The program makes every table before it serves, and one that cannot be made ends the
  start with a line that names the file. The Python server made some of them at the first request for them and failed
  that request. Files that others could read are for the user alone from then on. The files of `--tls-cert` and
  `--tls-key` are read before anything is made, and the program says that it listens only once it does.
- **The certificate authorities are the system's** (`/etc/ssl/certs/ca-certificates.crt`, as for the other programs), not
  those of Python's `certifi`. They come with the system's updates, and what the user trusts counts here, too. There is
  no setting for the file: a made-up one would vouch for whoever signs people in.
- **`rcgen` makes the certificate of `--https`.** It was in the lock for tests already and brings no other library. The
  certificate has the same names, dates and key as Python's, and each of the two keeps what the other made.
- **The program writes its own log lines,** to a file beside the Python server's of the same day and to the journal, by
  the same settings (`host-rs/logs`). Those of `jarvis-reader` go there through it, under their own name. A journal or a
  disk that takes no line stops nothing.
- **An address of the site** must be written as a browser writes it, in small letters without a name or path. Python took
  a few more spellings, which no browser sends and which so matched no request.
- `tests/test_webchat_serve.py` holds the two starts together: every value that the program knows of a site, and the
  answers, headers, cookies and files of two servers started with the same options.

## Amendment (2026-12-23): only the Rust program has a request answered

The engine's part of a reply was in Python and in Rust. The Python one is removed: two versions of the same checks have to be
changed and tested together, and only the Rust one was in use.

- **Without a usable `jarvis-web`** a Python server that starts first (`start = "python"`) still holds the address, so people can
  sign in and read their chats. A message is told that Jarvis is under maintenance. With `start = "rust"` nothing starts.
- **A request that was cut** waits on disk until the program runs again. Python takes up none of the engine's. A stop is
  noted beside it, so the program does not go on with it.
- **`jarvisctl doctor` fails** without the program, and for `[webchat] server = "python"`, and names the repair.
- **The tools beside the engine stay in Python,** in their own sandbox (`toolhost.py`). They moved a day later
  ([ADR 0072](0072-the-web-tools-move-to-rust.md), last amendment).
- **The shared cases stay** (`contracts/cases/web_engine.json`, `gate_web.json`). Rust is held to all of them, Python to those of
  what it still does.

## Amendment (2026-12-23): no request goes back to Python unanswered

The program used to give a request to the Python server when it could not read it with certainty, when a file of the
account was missing, old or damaged, and for a site without accounts. It now answers all of these. The Python server
answers questions (`link::Question`) and does the work of a request. It gets a whole request in three cases: Spotify while
`spotify = "python"` is set under `[tools]`, and two in which a test stands in for the model or for who signs people in.

- **A request that is not written as RFC 9112 has it is refused.** Python also took one with a folded header, a header
  without a name, line ends of one byte, a whole address in its first line, or an end before its head was whole. No
  browser and no client of this repository sends these, and what stands before the server could read them in another way.
  A head takes 32 KiB and 30 seconds at most. A method other than `GET`, `POST` and `OPTIONS` is 501.
- **JSON is what the standard says.** `NaN`, half a letter and a mark at the start are refused, which Python's parser took, and
  so is a `Content-Type` that is said twice.
- **Nothing is answered from a store that cannot be read.** An account's chats then give 500, and any other store ends the
  connection without an answer, as Python did it. A store that is missing or from an earlier version is made or completed
  when it is first needed, and again when another file has come in its place. A link in its place is refused.
- **A site without accounts is served by the program, too.** Everybody who reaches it is let in, so the program refuses to
  start one that has a page elsewhere, a way to sign in, or a host other than this PC's own names. Requests are held to
  the same host and origin as on every other site, which keeps other pages in the user's browser out.
- **An answer that Python cannot give ends the connection.** Before, the request itself went there instead, for the same
  process to fail at.
- `tests/test_webchat_front.py` names each malformed request whose answer differs, and
  `tests/test_webchat_serve.py` compares a site without accounts over the three ways to start it.

## Amendment (2026-12-24): the Python server holds no address any more

`jarvis-web` is the only one that serves. The settings `server` and `start` are gone, and with them the start in which Python
was first, held the address after five crashes, and answered while the program was missing.

- **An old configuration still loads.** Both settings are ignored, and the log and `jarvisctl doctor` say so.
- **Without a usable program** `jarvisctl webchat serve` names the cause and the repair and ends with 127, also when Python
  does the work of `jarvisctl`. A site that nobody serves is noticed at once, and one that answers no message was not.
- **A crash ends both programs,** and systemd starts them again. Running requests go on from what is on disk.
- **What Python's start answered** is kept in `tests/fixtures/web/serve.json`, and `tests/test_webchat_serve.py` holds the
  program to it.
- **No request goes to Python any more.** `spotify = "python"` under `[tools]` changes nothing in Jarvis Web, and Python answers
  only the program's questions.
- **What Python's server answered** is kept the same way (`tests/fixtures/web/front_*.json`, `tests/frozen.py`). The tests
  start `apart`, a `jarvis-web` that is told what a test puts in the place of a real service.
- **Python's own server is deleted:** its transport, accounts, gateway, workspace pages, artifacts, sites, queue, line and
  tidying up. The program starts `python -m jarvis_host.webchat` behind itself (`webchat/behind.py`), which opens no address.
  That process says whether the model server answers, mounts the workspaces, prepares a request, saves its reply, names and
  sums up chats, and passes a reply that is still being written to the speech service.
- **What a request used** comes back with its end (`cost`), and the program counts it. Tokens of a request whose work breaks
  off without an end are not counted. The log says so when a use cannot be written (`web.uncounted`).
- **A site without accounts starts what waits in its queue,** as Python did it. The program held each such message for a browser
  that signs in.

## Related

- [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md): the client carries no host code
- [ADR 0068](0068-one-contract-folder.md): where shared facts live
- `host-rs/web/`, `webchat/behind.py`, [web chat](../web-chat.md)

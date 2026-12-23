# ADR: Run each Spotify operation whole in Rust, on the login Python also uses

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

Spotify is the second group of tools to move from Python to Rust, after the web tools
([ADR 0072](0072-the-web-tools-move-to-rust.md)). Three things make it different. Its requests change something: a
song that is queued twice is heard twice. The login is a file both languages use, and Spotify may replace
its refresh token at any renewal: whoever loses the new one has lost the login. And which song plays hangs on how
alike two names are, down to small differences in a number.

## Considered options

1. The program runs each operation whole, from the search to the check that the song plays.
2. The program only makes the requests, and Python keeps the operations, as with search and pages.

## Decision outcome

Chosen option: 1. The engine needs whole operations in the end, and with option 2 each of up to twenty requests of one
operation would cross between the processes.

- `host-rs/tools-spotify` is the library and `jarvis-tools` serves it. `[tools] spotify` is `rust` or `python`.
  The default was `python` until the program had read a real account as Python did (2026-12-22). The setting holds
  for the owner and for the accounts of testers on the same server. The sandboxed worker of Jarvis Web stays on
  Python, as with the web tools.
- An operation has two steps, as before: `prepare` finds what a request names, so that it is judged and audited, and
  `run` does exactly that.
- **One login, two languages.** Both read and write the same file (mode 0600, replaced whole) and take the same lock on
  `<file>.lock` before they renew it. Whoever gets the lock reads the file again first. In the program a renewal runs
  to its end even when the call was cancelled. The program ignores the signals that ask it to end. When Python hangs
  up, the program saves a login it is renewing and then ends. Python waits up to 30 seconds for that when it gives a
  program up. When Jarvis itself ends, the service manager's limit counts (15 seconds for the voice service).
- **A command is never sent twice.** One the program had when it crashed or hung may have run: the model is told so, and
  Python does not try it. A search or another read starts over in Python if the program had it for at most five
  seconds, and has failed otherwise. Without a program Python does all of it.
- **A command is never sent late** (2026-12-23). Python waits 180 seconds and then says that the command may have run. It
  sends with each call the time after which the program must send none, 90 seconds on, by a clock that also runs while the
  program is stopped. The program looks at it right before a command or a login's code leaves. A renewal is not
  bound by it, because its new token would be lost.
- **A new login is saved only while it may be** (2026-12-23). Both languages hold the login's lock from before the
  exchange of the code until after the save, so whoever takes the login away meanwhile does it after that. Right before
  the save the program asks Python (`save`) whether the account may still have one: it may use Jarvis, is not paused and
  was not disconnected since the sign-in came back. A folder that was deleted meanwhile is not made again.
- **What holds requests back holds after a crash.** The program tells Python at once when Spotify sets a limit, and
  before it sends a song to the queue. Python passes both on to the next program and goes by them itself.
- Each account has a session of its own with its login, connections and memory. Nothing is shared between two.
- Python keeps three things. It decides whose request may change a playlist, and the program refuses the change as
  well when the setting is off. It works out how names sound, because the phonemizer (espeak) is in its process; the
  program asks for that and keeps the answers. And `jarvisctl spotify-login` kept its page for the browser until the
  next point.
- **`jarvisctl spotify-login` signs in by itself** (2026-12-23). `jarvis-ctl` has the server on 127.0.0.1 that Spotify
  sends the browser back to. It is there for one login and takes the first answer with that login's `state` that a
  program of the same user gives: the system says whose each connection is. The consent page's address, the exchange
  and the save are those of `host-rs/tools-spotify/`, which `jarvis-web` uses for an account. The browser hears that
  Jarvis is connected once the login is saved, and not before. The program trusts the certificate authorities in
  Python's environment, and Python does the command where they cannot be read or belong to more than one Python.
- `caseless` and `unicode-properties` fold and sort characters as Python does. Python 3.14 has Unicode 16 and they have
  17, so a letter that is new in 17 counts in Rust alone.

## Consequences

- **Good:** both languages are held to the same cases for requests, waits, limits, logins and names, and Python's own
  tests of the operations run through the program.
- **Bad:** two copies of the operations until Python's is removed.
- When espeak fails, a request goes on by spelling in Rust. In Python it fails.
- No test asks Spotify itself.

## Related

- [ADR 0068](0068-one-contract-folder.md): where the shared words and limits live (`contracts/spotify.json`)
- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md): the testers' accounts
- `host-rs/tools-spotify/`, `host-rs/tools/`, `spotify/rustspotify.py`, `toolprogram.py`

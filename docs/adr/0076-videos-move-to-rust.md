# ADR: Download and watch videos in Rust, with the sandbox and its proxy

**Status:** accepted
**Date:** 2026-12-22

## Context and problem statement

`media_download` and `watch_video` are the third group of tools to move from Python to Rust, after the web tools
([ADR 0072](0072-the-web-tools-move-to-rust.md)) and Spotify ([ADR 0075](0075-spotify-moves-to-rust.md)). They start
yt-dlp, FFprobe and FFmpeg on files and pages that nobody vouches for. What protects the PC is around those programs:
a systemd scope that caps them, a sandbox without a network, and a proxy that reaches public addresses alone. A
download may run for an hour, and nothing may still run when a job ends, is stopped or loses the process that
started it.

## Considered options

1. The program does both tools whole, with the scope, the sandbox and the proxy.
2. The program only downloads, and Python keeps what it does with FFmpeg.
3. Python keeps the scope and the sandbox, and asks the program for the proxy.

## Decision outcome

Chosen option: 1. The engine needs whole tools in the end, the two share their sandbox and proxy, and with option 3 two
processes would share the task of ending one job.

- `host-rs/tools-media` is the library and `jarvis-tools` serves it. `[tools] media` is `python` or `rust`, with
  `rust` as the default. It holds for the owner and for the videos that Jarvis Web's server watches for its
  accounts. Since 2026-12-23 the setting and Python's copy are gone: a video that gets no answer from the program
  has failed.
- `host-rs/system` runs a program in a scope and opens files without following links. The PC tools will need both.
- **The proxy has no port on this PC.** Python's listens on 127.0.0.1 and a thread passes the sandbox's connections on
  to it. The Rust proxy listens on the Unix socket that the sandbox sees, in a folder of its own. Which addresses it
  reaches is decided by the code that guards the web tools.
- **The part inside the sandbox is `jarvis-tools` itself**, started as `jarvis-tools bridge`. The sandbox gets a copy
  of the running program, so no path of the checkout is seen in there, none of Jarvis's Python runs there, and a build
  that replaces the file meanwhile changes nothing.
- **One thread starts a job and waits for it.** The sandbox dies with the thread that started it, and a thread of the
  runtime may end at any time.
- **Stopping a request ends a watch at the step it is on.** Python tells the program, which kills the scope, waits
  until it is gone and answers. When Python is gone or the program is killed, the sandbox ends by itself.
- **After a crash, Python does again only what costs little.** A download that had started has failed. A video starts
  over in Python if the program had it for at most five seconds, and has failed otherwise.
- Python keeps who may ask and for which address or file, the speech server that turns sound into words, how a frame
  is prepared for the model, and who hears that a download has ended. The program asks for the words and hands over
  each frame while it works.

## Consequences

- **Good:** both languages are held to the same command lines, reasons, times and proxy requests
  (`contracts/cases/media.json`, `web_proxy.json`), and Python's own tests run through the program.
- **Bad:** two copies until Python's is removed. The browser, previews and the web chat's shell still need Python's
  proxy.
- The Rust proxy refuses an address with a control character in it, which Python passes on. It also keeps a `?` with
  nothing after it, which Python drops.
- What a killed program leaves on the disk (a private folder, the folder of a socket) goes when a later job
  uses the same place, once it is older than any job there. A lock on the folder says that it is still in use. The
  sandbox sees only a folder inside of it, so what runs there cannot change its age or its rights.
- Of the facts that yt-dlp gives, Rust shows only text and numbers. Python also shows a list or `true` where a title
  should be.
- The tests that start real sandboxes need a user service manager, so they run on a PC and not in CI.

## Related

- [ADR 0068](0068-one-contract-folder.md): where the shared words and limits live (`contracts/media.json`,
  `files.json`)
- `host-rs/tools-media/`, `host-rs/system/`, `host-rs/tools-web/src/proxy.rs`, `media/`, `toolprogram.py`

# ADR: Isolated profiles for browser chat

**Status:** accepted 2026-12-08 as built; amended by 0048; amended 2026-12-09 (videos) and 2026-12-22 (links); amended by [ADR 0052](0052-long-runs.md) (runs that outlive the page)
**Date:** 2026-12-04
**Amends:** [ADR 0043](0043-sandbox-environment.md)

## Context and problem statement

Jarvis needs a browser chat for approved testers. Each account needs private configuration,
memory, conversations, Spotify authorization and a place for files. The local profiles share
parts of one person's desktop setup.

## Considered options

1. Attach browser chat to the desktop agent. That would share the authority of its desktop user.
2. Write a separate browser-only assistant and tools. That would duplicate Jarvis's policy and drift
   from the written-chat prompts.
3. Run the same written agent in an isolated worker for each request.

## Decision outcome

Use option 3. Bind profile storage to a verified Discord account before starting the worker.
Run Bash in a second, offline namespace with a fixed-size volume. Modeling, desktop tools and
transcripts cannot cross the account boundary. Reuse the current Strata model for both modes.

The local profile selector is now called jarvis profile and defaults to live when its new selector
file is absent.

Requests wait in one first-come line instead of being refused while the model is busy. A
waiting request is told its place. Speech uses the voice's own parts: Voxtype through the
transcribers of jarvis run, and Kokoro with the profile's voice. Neither runs in the worker, and
replies are spoken only from saved text. Every chat keeps one transcript in the profile's state
folder, in the desktop format. Its recordings are kept beside it. A profile must accept the
current terms of use, which say this, before any chat, speech or diagnostics route answers.

## Consequences

The browser worker requires Bubblewrap and a user systemd scope. It can reach the configured
model and search services. The browser's workspace requires a FUSE driver. Access to the
maintainer's desktop and credentials is excluded from the worker.

## Amendment (2026-12-09): the server watches videos for a worker

`watch_video` needs Voxtype, the graphics card and the sandboxes FFmpeg and yt-dlp run in,
none of which the worker has. Leaving the tool out of the web chat was the other option. Instead
the worker relays the call to the server (`webchat/videos.py`), which watches it on the host
with the owner's speech settings, state folder and user scopes. This is the first work the
host does at a worker's request, so the server treats each call as untrusted. It checks the call
against the tool's schema again, and takes only a web address or a file in that profile's own
workspace, opened from `/` without following a link. The call runs in no owner's request. A
profile's reply watches at most three videos and adds at most two hours to its time. A second call
while one runs breaks the relay, and a worker that stops reading its input ends the turn. One
video is watched at a time across the PC. A profile's watch tells the owner's own request to ask
again after it, as any second watch is told, and the owner's `deny` for `watch_video` switches it
off in the web chat too. The worker still has no access to the desktop or its credentials.

## Amendment (2026-12-22): the server follows no link in a profile

The worker had its whole profile mounted writable, and the server works on the same files outside
the sandbox. A worker that was taken over could leave a link there and have the server read, change
or delete another account's files, or the owner's. Now the worker sees only `home/`, `data/`,
`config/` and `state/`, so not its profile's chats, and the folders with its settings, memories,
transcripts and checks are mounts of their own, which cannot be renamed or replaced from inside. The
server refuses a link in every path it opens in a profile, and holds open any other folder there
while it works in it (`webchat/profilefiles.py`).

Opening each folder without following a link and working through the descriptor was considered as
the only measure. SQLite works out a database's real path by itself, so it would not hold there,
and the program that reads the Spotify login is another process with no such descriptor.

## Related

- [Browser chat setup](../web-chat.md)

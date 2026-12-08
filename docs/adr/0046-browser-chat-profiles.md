# ADR: Isolated profiles for browser chat

**Status:** accepted 2026-12-08 as built; amended by 0048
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

## Related

- [Browser chat setup](../web-chat.md)

# ADR: Ship the terminal client as a native application

**Status:** accepted; amended 2026-12-22 (below): the Python client is removed
**Date:** 2026-12-16

## Context and problem statement

Installing the Python client also installs uv and Python when needed.
The client runs the agent locally. A program that only forwards prompts to
the gateway would lose local approvals, tools and conversation recovery.
The host imports Python modules from the client package.

## Considered options

1. Build a native client alongside the Python client.
2. Bundle a Python interpreter and the current client.
3. Keep distributing the wheel alone.

## Decision outcome

Choose option 1 to remove the interpreter from the installation and give
the terminal direct control of input, output and cancellation. Build
`jarvis-rs` separately until comparison against the installed Python client
establishes parity. Keep the existing gateway and the host's Python imports.
The web installer continues to distribute the wheel during this evaluation.

## Consequences

Both clients need to understand the same settings and saved work. Changes
to a shared format need a round trip through the previous client. Test
releases must use isolated profiles. Startup, rendering and memory gains
need measurements on each platform before switching the default.

## Related

- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md)
- [ADR 0063](0063-stage-cli-updates.md)
- [Native client](../../cli-rs/README.md)

## Amendment (2026-12-22): the Python client is removed

The native client is the one the web installer serves, and the owner retired the Python client. Its code,
tests and wheel tools are gone, with the comparison between the two clients. `packages/jarvis` keeps what
the host shares: the agent, memory, settings and the web chat's document tools. It has no command of its own.

- `cli-rs/contracts/catalog.json` and `cli-rs/contracts/help.json` were written from the Python client. They
  are now edited by hand.
  2026-12-22: both files moved to `contracts/` at the top of the repository
  ([ADR 0068](0068-one-contract-folder.md)).
- `tests/test_native_client.py` checks that the client embeds and builds from its own folder only, holds no
  wake model and offers no host command. This replaces the check of the wheel (ADR 0061).
- The gateway's tests use a small client of their own, `tests/gateway_client.py`.
- Sessions, settings and sign-ins that the Python client saved still open in the native client.

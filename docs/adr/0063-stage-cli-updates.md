# ADR: Stage CLI updates before switching launches

**Status:** proposed
**Date:** 2026-12-15

## Context and problem statement

On 2026-12-15 both manual updates and updates at chat exit ran a package installer
against the active environment. Interrupting it between removal and replacement
could leave the next launch without a working CLI. A second chat might still need
to import files from that build.

## Considered options

1. Install in a fresh directory and switch one file after checking the release.
2. Copy the live installation and restore it on failure. Forced termination could
   prevent the restore from running.
3. Install on exit only. A second session can still be using the files.

## Decision outcome

Use option 1. A site wheel contains a base installation and a manifest.
On startup, `jarvis.launch` selects the active directory once. The manual and
automatic paths share `client.gate.install_cli_update`. It takes a local lease,
rejects stale callers, stages the verified wheel and checks the CLI import,
version, build and update origin in an isolated interpreter. It then replaces
one file named `current`. The original launcher stays in place.

## Consequences

- A terminated installer cannot select a partial installation. An existing session
  keeps the code it started with.
- Updates reuse matching dependencies from the base or the running release.
  Later updates remove releases with no active session lease. Releases from
  before session tracking stay in place.
  The initial upgrade from an older updater still uses its original behavior.
  The tests simulate process interruption, not storage hardware failure.

## Related

- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) describes the CLI package.
- [ADR 0065](0065-native-client.md): the native client replaced the wheel this record is about, and the code
  for it was removed on 2026-12-22. `cli-rs/distribution/` stages updates now.

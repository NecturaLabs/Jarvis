# ADR: Serve coding apps from the terminal client alone

**Status:** accepted (2026-12-23)
**Date:** 2026-12-23
**Supersedes:** [ADR 0023](0023-acp-front-end.md)

## Context and problem statement

Two programs of Jarvis served coding apps over the Agent Client Protocol (ACP): the terminal client with `jarvis acp`, and
the host with `jarvisctl acp` ([ADR 0023](0023-acp-front-end.md)). ADR 0023 is from before the client was split from the
host ([ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md)). Each had its own sessions, limits, rules for
consent and tests, and the host's was being written a second time, in Rust.

The host also answers one typed request, `jarvisctl -p`. It speaks no protocol and keeps no session. It is how the agent
of the PC, with its own model, tools and settings, is tried without a microphone or a sound.

## Considered options

1. Remove `jarvisctl acp` with everything that only it used, and keep `jarvisctl -p`.
2. Finish `jarvisctl acp` in Rust beside the client's.
3. Remove both commands.

## Decision outcome

Chosen option: 1, by the owner on 2026-12-23. The terminal client is the only ACP front. `jarvisctl -p` stays as it is: the
typed way to test the agent of the PC, which the client, going through the gateway, does not reach.

- **Gone:** `jarvisctl acp`, the push of announcements into T3 Code with its `t3` command, the `[acp]` settings, the notes
  about T3 Code in `jarvisctl doctor` and `about_jarvis`, and the crate `host-rs/acp`.
- **T3 Code's `t3` is run by nothing** and its folder is read by nothing. `tests/test_product_rules.py` holds that.
- **Old settings do no harm.** A `config.toml` with `[acp]` or `chat.archive_keep` still loads, and says that each key is
  no longer read. The terminal client goes on reading `chat.archive_keep` in its own file.
- **Old sessions go by age.** What `jarvisctl acp` kept in `acp-sessions` is deleted `privacy.keep_days` after it was last
  written, and by `jarvisctl forget --everything`. `jarvisctl archive` still copies it. All three can go in a
  later release.
- **The lines about a long answer**, which `jarvisctl -p` shows on a terminal, were part of the protocol's code. They are
  now in `cli/frontends.py` and `ctl/src/pace.rs`, with their words in `contracts/jarvisctl.json`.

## Consequences

- **Good:** one place for coding apps, with one set of rules for consent and sessions, and no second protocol server to
  move to Rust.
- **Bad:** announcements no longer reach T3 Code. They are spoken, and the bar's panel shows them.
- **Bad:** a coding app on the host's PC goes through the gateway, so the client must be installed and signed in.
- **Bad:** no front of the host has the written chat's tools any more, `run_command` among them. The web chat has its
  own. Their code stays for now.

## Related

- [ADR 0023](0023-acp-front-end.md): the front end this removes
- [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md): the client split from the host
- [ADR 0081](0081-one-definition-of-the-settings.md): where the settings that are no longer read are named
- `contracts/settings.json`, `contracts/kept.json`, `packages/jarvis-host/src/jarvis_host/privacy.py`

# Native Jarvis client

This development build installs alongside the Python CLI. Keep using
`jarvis` for normal work. The [design decision](../docs/adr/0064-native-client.md)
explains what needs verification before the switch.

From this directory, run `cargo test --locked` and `cargo build --release --locked`.
Run `target/release/jarvis-rs --agent server` to inspect the gateway for
the next login. The Windows executable ends in `.exe`.

The client shares settings with Python. Set absolute `XDG_CONFIG_HOME`,
`XDG_STATE_HOME` and `XDG_CACHE_HOME` paths to a disposable profile for testing.
The process tests create their own profiles.

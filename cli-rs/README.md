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

## Contract checks

The native binary embeds the tool descriptions exported from the Python
registry. The exporter runs only during development. From the repository
root compare its output with the committed snapshot using
`uv run python cli-rs/contracts/export.py | cmp - cli-rs/contracts/catalog.json`.
The snapshot represents all optional services. A running client must also
check availability, channel, trust and permission mode before dispatch.

The PR workflow builds standalone archives for Linux, macOS and Windows
on x64 and ARM64. These archives are test artifacts. They do not update
the public installer.

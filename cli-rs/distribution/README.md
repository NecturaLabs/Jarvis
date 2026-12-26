# Native CLI distribution

This is a pull request test build. Nothing here publishes releases, changes the
web installer or installs a service. Tests use disposable signing keys, an
offline directory and an isolated user profile.

## How the client updates

The launcher handles `update`, `rollback`, `migrate` and `uninstall` before
starting the selected client. It forwards other invocations, standard
streams, arguments and exit status. Interactive chat can download a newer
release in the background. Only a verified download that finished before
normal exit can become active. ACP, one-shot requests and sign-in do not
start automatic updates.

## Build and check a disposable distribution

Run these commands in `cli-rs` on the matching runner after refreshing the
workspace lockfile. Set `target` to one of the triples below and `version` to
the client package version. Use a fresh private `work` directory. Git Bash
runs the packaging scripts on Windows. The client machine needs no Bash on
Windows and no Python, uv, npm, Rust toolchain or administrator rights.

```sh
ext=
case "$target" in *-windows-msvc) ext=.exe ;; esac
bin="${CARGO_TARGET_DIR:-target}/$target/release"
tool="$bin/jarvis-package$ext"
cargo build --release --locked --target "$target" -p jarvis-distribution --bin jarvis-package
"$tool" fixture-key "$work/test.der"
export JARVIS_UPDATE_SOURCE=https://example.invalid/native
export JARVIS_BUILD_NUMBER=1
JARVIS_UPDATE_PUBLIC_KEY=$("$tool" public-key <"$work/test.der")
export JARVIS_UPDATE_PUBLIC_KEY
cargo build --release --locked --target "$target" -p jarvis-rs -p jarvis-distribution
bash distribution/package.sh "$target" "$bin" "$work/artifacts"
bash distribution/check-offline.sh "$target" "$bin" "$work/artifacts" "$work/test.der" "$version"
```

The PR workflow uses `fixture-releases.sh` to build two offline test
distributions with the same temporary public key. The workflow uploads the
signed files and discards the private key. Never use a release key in a
pull request. To test the distribution crate without the real client, build
`--bins --example fixture` for this crate only. Supply
`"$bin/examples/fixture$ext"` and this README as the last two arguments to
`package.sh` and use version `0.1.0` for the check.

| Platform | x64 | ARM64 |
| --- | --- | --- |
| Linux | `x86_64-unknown-linux-musl` | `aarch64-unknown-linux-musl` |
| macOS | `x86_64-apple-darwin` | `aarch64-apple-darwin` |
| Windows | `x86_64-pc-windows-msvc` | `aarch64-pc-windows-msvc` |

Since 2026-12-26 CI builds only the two x64 targets for Linux and Windows and `aarch64-apple-darwin`. The other three
are paused until the maintainer says otherwise. For Linux and Windows on ARM64 Jarvis Web still offers the last build
made; for macOS on x64 it offers none.

The Windows runner must build the launcher and client with the static MSVC
runtime. Run `bash check-runtime.sh` from `cli-rs` once per executable, passing its path. The offline
test disables registry changes. On Unix it edits only its temporary home.
The Windows installer reads the host CPU architecture from `Win32_Processor`.
The upgrade check supplies conflicting shell variables to exercise that choice.
On each platform the check truncates a copy of the second archive, verifies
that the first build still runs, then installs the intact second build.

### Check Windows user PATH in a disposable VM

Use a fresh standard account. A remote command can run under its identity
without loading its registry profile. In that case the installer can copy
the executable but cannot update `HKEY_CURRENT_USER\Environment`.

1. Start a process with the account's profile loaded. For example, use
   PowerShell's `Start-Process` with `-Credential`, `-LoadUserProfile` and a
   working directory the account owns. Verify the process runs without
   administrator rights and its SID appears under `HKEY_USERS`.
2. Record `[Environment]::GetEnvironmentVariable('Path', 'User')`. Install
   the first signed build with `install.ps1 -Offline` and the build directory.
   Check that the native bin directory appears in the user PATH exactly once.
   An existing terminal retains its old environment.
3. Run `jarvis-rs migrate`, check the alias and open the shared settings.
   Update to the second offline build, roll back, then roll forward. Run
   `jarvis-rs uninstall --yes` and compare the entire user PATH with the
   original. Check that the shared settings remain.

`-NoModifyPath` tests file installation separately. It cannot verify PATH
registration or restoration.

## Files and trust

Compile the launcher and client with the same public build settings.
`JARVIS_UPDATE_SOURCE` is the HTTPS distribution directory without a trailing
slash, user info, query or fragment. `JARVIS_UPDATE_PUBLIC_KEY` is the raw
32-byte Ed25519 public key in hex. `JARVIS_BUILD_NUMBER` is an integer below
10 billion. The optional `JARVIS_DEFAULT_SERVER_URL` belongs to the client.
An unconfigured source build cannot self-update. No runtime setting changes
the update site or key.

The offline packager accepts `archive TARGET CLIENT LAUNCHER LICENSE README OUT`.
It writes a deterministic `jarvis-TARGET.tar.gz` containing exactly
`bin/jarvis-rs` (or `bin/jarvis-rs.exe`), `LICENSE` and `README.md`, plus a
separate launcher file beside the archive. To assemble the six sets in one
new directory, use the following offline command with a single key shared
across the builds. A target list after `OUT` selects a subset for testing.

```sh
jarvis-package sign VERSION BUILD SOURCE INPUT OUT < key.der
```

The key is an Ed25519 PKCS#8 DER file. The tool reads it from standard input.
`latest.json` contains a UTF-8 JSON string in `signed` and a hex Ed25519
signature over the exact bytes of that string. It names the site, version,
build and target-specific byte counts and SHA-256 digests. Download paths
are derived locally as `sha256/DIGEST/FILENAME`. The updater uses a separate
HTTPS client without redirects, cookies, proxy settings or login headers.

The generated `install.sh` and `install.ps1` are the initial trust anchor.
Obtain them from a trusted source. Each pins the SHA-256 of the native
launcher it starts. The launcher checks the signed manifest and archive
before unpacking. It checks the client hash and runs an isolated probe of
the version, build, target, source, key and default gateway. The scripts in
the source tree contain placeholders and cannot install anything directly.

## Installed commands

- Run the generated script with `sh install.sh` or `.\install.ps1`. For a
  signed local fixture use `sh install.sh --offline DIR` or
  `.\install.ps1 -Offline DIR`. Put `--offline` first on Unix.
- The launcher lives in `~/.jarvis-rs/bin` on Unix and
  `%LOCALAPPDATA%\Jarvis-RS\bin` on Windows. Skip user PATH changes with
  `--no-modify-path` or `-NoModifyPath`. Open a new terminal after installation.
  A linked shell profile needs a manual PATH entry.
- Use `jarvis-rs login --if-needed` for device sign-in, or explicitly request
  it at install with `--login` or `-Login`. The installer leaves existing
  settings and sign-in alone.
- `jarvis-rs migrate` adds a `jarvis` alias in the private bin directory.
  The same choice is available as `--migrate` or `-Migrate`. The Python
  command and uv installation stay in place. Check command precedence if a
  machine PATH entry or a shell alias wins.
- `jarvis-rs update` and `jarvis-rs update --offline DIR` select a newer
  verified release for the next launch. `jarvis-rs rollback` revalidates
  and switches to the previous release. A rollback holds until a newer
  version and build pair arrives or another rollback switches back.
- Close other sessions and run `jarvis-rs uninstall --yes` to remove the
  managed binaries and PATH edit. It never deletes conversations, settings,
  the sign-in or the VAD cache, and says where they are. `--purge-state` of
  earlier releases is refused with exit 2. Use `logout` to sign out.
  Two empty lock files remain so simultaneous installers share one lock.

The launcher pins a release with a shared file lock for the child's
lifetime. Writers serialize updates, reject stale callers and atomically
replace `current` only after validating the complete release. Cleanup keeps
the selected release, its predecessor and all leased releases. The tests
cover interrupted staging and a failed switch, without simulating storage
hardware failure. Updates keep the stable launcher in place. A change to the
trust key, site or default server requires reinstalling the launcher.

The direct Rust dependencies use MIT or Apache-2.0 terms, with ISC and
Apache-2.0 terms for ring. The TLS root data uses CDLA-Permissive-2.0.
Run `cargo test --locked -p jarvis-distribution` and
`cargo clippy --locked -p jarvis-distribution --all-targets -- -D warnings`
after changing this crate.

#!/usr/bin/env bash
# Build the test archives only on the matching hosted runner.
set -euo pipefail
cd "$(dirname "$0")"
target=${1:?supply the runner target triple}
rustup toolchain install 1.100.1 --profile minimal --component clippy,rustfmt --target "${target}"
rustup override set 1.100.1
if [[ ${target} == *-linux-musl ]]; then
  sudo apt-get update
  sudo apt-get install -y musl-tools
fi
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets --target "${target}" -- -D warnings
cargo test --locked --workspace --target "${target}"
cargo build --release --locked --target "${target}"
mkdir -p dist/package/bin
exe=jarvis-rs
if [[ ${target} == *-windows-* ]]; then exe=jarvis-rs.exe; fi
cp "target/${target}/release/${exe}" dist/package/bin/
if [[ ${target} == *-windows-* ]]; then bash check-runtime.sh "dist/package/bin/${exe}"; fi
cp ../LICENSE README.md dist/package/
"dist/package/bin/${exe}" --version
tar -czf "dist/jarvis-${target}.tar.gz" -C dist/package bin LICENSE README.md

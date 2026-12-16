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
cargo test --locked --workspace --no-fail-fast --target "${target}" -- --test-threads=1
cargo check --locked --target "${target}" -p jarvis-rs --no-default-features
bash fixture-releases.sh "${target}" dist

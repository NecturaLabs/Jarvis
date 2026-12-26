#!/usr/bin/env bash
# Build the test archives only on the matching hosted runner.
# verify.sh <target> [lint|client|program|crates|release]: one part, as each job of CI does, or all of them.
set -euo pipefail
cd "$(dirname "$0")"
target=${1:?supply the runner target triple}
part=${2:-all}
case ${part} in
  all | lint | client | program | crates | release) ;;
  *)
    printf 'No such part: %s\n' "${part}" >&2
    exit 2
    ;;
esac
runs() { [[ ${part} == all || ${part} == "$1" ]]; }
rustup toolchain install 1.100.1 --profile minimal --component clippy,rustfmt --target "${target}"
rustup override set 1.100.1
if [[ ${target} == *-linux-musl ]]; then
  sudo apt-get update
  sudo apt-get install -y musl-tools
fi
# macOS gives runners a TMPDIR under /var, a link to /private/var.
# Give fixtures a physical root so profile checks still reject every symlink.
if [[ -n ${TMPDIR:-} && ${target} != *-windows-msvc ]]; then
  TMPDIR=$(cd -P -- "${TMPDIR}" && pwd -P)
  export TMPDIR
fi
if runs lint; then
  cargo fmt --all --check
  cargo clippy --locked --workspace --all-targets --target "${target}" -- -D warnings
  cargo check --locked --target "${target}" -p jarvis-rs --no-default-features
fi
# The client's own tests take as long as those of all other crates. A new crate is among the others.
if runs client; then
  cargo test --locked -p jarvis-rs --bins --no-fail-fast --target "${target}" -- --test-threads=1
fi
# Those in cli-rs/tests, which start the client.
if runs program; then
  cargo test --locked -p jarvis-rs --test '*' --no-fail-fast --target "${target}" -- --test-threads=1
fi
if runs crates; then
  cargo test --locked --workspace --exclude jarvis-rs --no-fail-fast --target "${target}" -- --test-threads=1
fi
if runs release; then
  bash fixture-releases.sh "${target}" dist
fi

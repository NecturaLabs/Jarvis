#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
TARGET=${1:?supply the runner target triple}
if [[ -n ${GITHUB_ACTIONS:-} ]]; then
  : "${JARVIS_WEB_RELEASE_ORIGIN:?Set the public Jarvis Web release origin}"
  if [[ $(git rev-parse --is-shallow-repository) != false ]]; then
    echo "Cannot number a release from a shallow checkout. Fetch the full history." >&2
    exit 1
  fi
  JARVIS_BUILD_NUMBER=$(git rev-list --count HEAD)
  JARVIS_BUILD_DATE=$(date -u +%d/%m/%Y)
  export JARVIS_BUILD_NUMBER JARVIS_BUILD_DATE
fi
rustup toolchain install 1.100.1 --profile minimal --target "${TARGET}"
if [[ ${TARGET} == *-linux-musl ]]; then
  sudo apt-get update
  sudo apt-get install -y musl-tools
fi
cargo +1.100.1 build --release --locked --target "${TARGET}" --bin jarvis-rs
ext=
if [[ ${TARGET} == *-windows-msvc ]]; then ext=.exe; fi
bin="target/${TARGET}/release/jarvis-rs${ext}"
if [[ -n ${ext} ]]; then bash check-runtime.sh "${bin}"; fi
version=$("${bin}" --version)
echo "${version}"
if [[ -n ${GITHUB_ACTIONS:-} && ${version} != "jarvis b${JARVIS_BUILD_NUMBER}" ]]; then
  echo "The CLI version does not match the release commit count." >&2
  exit 1
fi
mkdir -p dist
cp "${bin}" "dist/jarvis-${TARGET}${ext}"

#!/bin/sh
# jarvis-package inserts the HTTPS directory and launcher pins at signing time.
set -eu

install_jarvis_rs() (
  umask 077
  source_url='@SOURCE@'
  os=$(uname -s)
  arch=$(uname -m)
  case "${os}/${arch}" in
    Linux/x86_64 | Linux/amd64)
      target=x86_64-unknown-linux-musl
      hash='@x86_64-unknown-linux-musl@'
      ;;
    Linux/aarch64 | Linux/arm64)
      target=aarch64-unknown-linux-musl
      hash='@aarch64-unknown-linux-musl@'
      ;;
    Darwin/x86_64)
      target=x86_64-apple-darwin
      hash='@x86_64-apple-darwin@'
      ;;
    Darwin/arm64 | Darwin/aarch64)
      target=aarch64-apple-darwin
      hash='@aarch64-apple-darwin@'
      ;;
    *)
      echo 'This Jarvis installer needs Linux or macOS on x64 or ARM64.' >&2
      exit 1
      ;;
  esac
  [ "${#hash}" = 64 ] || {
    echo 'Missing launcher pin for this platform.' >&2
    exit 1
  }
  case "${HOME}" in /*) ;; *)
    echo 'Expected an absolute home directory.' >&2
    exit 1
    ;;
  esac
  tmp=$(mktemp -d "${HOME}/.jarvis-install.XXXXXXXX")
  trap 'rm -rf -- "${tmp}"' EXIT
  trap 'exit 1' HUP INT TERM
  path="sha256/${hash}/jarvis-launcher-${target}"
  file="${tmp}/launcher"
  if [ "${1:-}" = --offline ]; then
    cp -- "${2:?Missing offline directory}/${path}" "${file}"
  else
    curl -q --fail --silent --show-error --proto '=https' --noproxy '*' \
      --connect-timeout 15 --max-time 120 --max-filesize 268435456 \
      --output "${file}" "${source_url}/${path}"
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum <"${file}")
  else
    actual=$(shasum -a 256 <"${file}")
  fi
  [ "${actual%% *}" = "${hash}" ] || {
    echo 'Invalid Jarvis launcher checksum.' >&2
    exit 1
  }
  chmod 700 "${file}"
  "${file}" --install "$@"
)

install_jarvis_rs "$@"

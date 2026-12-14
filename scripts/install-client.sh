#!/bin/sh
# The static site supplies the client wheel and its gateway when it builds.
set -eu

install_jarvis() {
  if ! command -v uv >/dev/null 2>&1; then
    curl -fsSL https://astral.sh/uv/install.sh | sh
    export PATH="${HOME}/.local/bin:${PATH}"
  fi

  source_url='@WHEEL@'
  url=${source_url%#*}
  dir=$(mktemp -d)
  trap 'rm -rf -- "${dir}"' EXIT
  wheel="${dir}/${url##*/}"
  curl -fsSL "${url}" -o "${wheel}"
  if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum "${wheel}")
  else
    actual=$(shasum -a 256 "${wheel}")
  fi
  if [ "${actual%% *}" != "${source_url##*#sha256=}" ]; then
    printf '%s\n' 'Jarvis download failed its checksum. Nothing installed.' >&2
    exit 1
  fi
  uv tool install --python 3.14 --reinstall-package jarvis "${wheel}"
  bin=$(uv tool dir --bin)
  "${bin}/jarvis" login --if-needed --server '@GATEWAY@'
  printf '%s\n' 'Jarvis is ready. Run jarvis in your project or use jarvis acp in your editor.'
  case ":${PATH}:" in
    *":${bin}:"*) ;;
    *) printf 'Add %s to PATH to use jarvis in a new shell.\n' "${bin}" ;;
  esac
}

install_jarvis

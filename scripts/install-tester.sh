#!/bin/sh
# Install or update the Jarvis tester CLI on Linux and macOS (ADR 0061).
# Usage:
#   curl -LsSf https://github.com/NecturaLabs/Jarvis/releases/latest/download/install-tester.sh | sh
set -eu

REPO="${JARVIS_RELEASE_REPO:-NecturaLabs/Jarvis}"
WHEEL_URL="${JARVIS_TESTER_WHEEL_URL:-}"

say() {
  printf '%s\n' "$*"
}

die() {
  printf 'jarvis-tester install error: %s\n' "$*" >&2
  exit 1
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

ensure_uv() {
  if need_cmd uv; then
    return
  fi
  say "Installing uv..."
  if need_cmd curl; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif need_cmd wget; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    die "curl or wget is required to install uv."
  fi
  PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
  export PATH
  need_cmd uv || die "uv was installed but is not on PATH; add ~/.local/bin to PATH and retry."
}

resolve_wheel_url() {
  if [ -n "${WHEEL_URL}" ]; then
    printf '%s\n' "${WHEEL_URL}"
    return
  fi
  api="https://api.github.com/repos/${REPO}/releases/latest"
  if need_cmd curl; then
    body=$(curl -fsSL -H "Accept: application/vnd.github+json" "${api}")
  elif need_cmd wget; then
    body=$(wget -qO- --header="Accept: application/vnd.github+json" "${api}")
  else
    die "curl or wget is required to download the release."
  fi
  url=$(printf '%s\n' "${body}" | sed -n 's/.*"browser_download_url"[[:space:]]*:[[:space:]]*"\([^"]*jarvis_tester-[^"]*\.whl\)".*/\1/p' | head -n 1)
  [ -n "${url}" ] || die "Could not find a jarvis_tester wheel in the latest release of ${REPO}."
  printf '%s\n' "${url}"
}

main() {
  ensure_uv
  wheel=$(resolve_wheel_url)
  say "Installing Jarvis tester CLI from ${wheel}..."
  uv tool install --python 3.14 --force "${wheel}"
  say ""
  say "Jarvis tester CLI installed."
  say "Next steps:"
  say "  jarvis login"
  say "  jarvis"
}

main "$@"

#!/bin/sh
# The static site supplies the client wheel and its gateway when it builds.
set -eu

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

download() {
  curl -fsSL --retry 2 --connect-timeout 15 --max-time 120 "$1" -o "$2" \
    || fail "Could not download $1. Check your connection and retry."
}

install_jarvis() {
  original_path=${PATH}
  for tool in curl mktemp mkdir mv rm; do
    command -v "${tool}" >/dev/null 2>&1 || fail "Install ${tool} and run this command again."
  done
  command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 \
    || fail 'Install sha256sum or shasum to verify Jarvis.'
  source_url='@WHEEL@'
  url=${source_url%#*}
  digest=${source_url##*#sha256=}
  data=${XDG_DATA_HOME:-}
  case ${data} in /*) ;; *) data="${HOME}/.local/share" ;; esac
  dest="${data}/jarvis/installer/${digest}"
  mkdir -p "${dest}"
  dir=$(mktemp -d "${dest}/stage.XXXXXXXX")
  trap 'rm -rf -- "${dir}"' EXIT
  wheel="${dest}/${url##*/}"
  download "${url}" "${dir}/client.whl"
  if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum <"${dir}/client.whl")
  else
    actual=$(shasum -a 256 <"${dir}/client.whl")
  fi
  [ "${actual%% *}" = "${digest}" ] || fail 'Jarvis download failed its checksum. Retry from Jarvis Web.'
  mv -f "${dir}/client.whl" "${wheel}"

  if ! command -v uv >/dev/null 2>&1; then
    download https://astral.sh/uv/install.sh "${dir}/uv.sh"
    sh "${dir}/uv.sh" || fail 'Could not install uv. Install uv manually and retry.'
    export PATH="${HOME}/.local/bin:${PATH}"
  fi
  uv --no-config tool install --no-build --python 3.14 --reinstall-package jarvis "${wheel}" \
    || fail 'Jarvis installation failed. Check your uv version and Python 3.14 platform support, then retry.'
  bin=$(uv --no-config tool dir --bin) || fail 'Could not locate the uv tool directory.'
  exe="${bin}/jarvis"
  [ -x "${exe}" ] || fail "Expected the Jarvis executable at ${exe}."
  printf 'Installed Jarvis at %s\n' "${exe}"
  if [ "$(PATH=${original_path} command -v jarvis || true)" != "${exe}" ]; then
    printf 'Put %s first on PATH and restart your terminal and editor. For ACP use %s with argument acp.\n' "${bin}" "${exe}"
  fi
  "${exe}" login --if-needed --server '@GATEWAY@' \
    || fail "Jarvis is installed. To retry sign-in, run \"${exe}\" login --if-needed --server @GATEWAY@"
  printf '%s\n' 'Jarvis is ready. Run jarvis in your project or use jarvis acp in your editor.'
}

install_jarvis

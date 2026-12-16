#!/usr/bin/env bash
# One profile across two installed builds, no access to the user's PATH or login.
set -euo pipefail
target=${1:?supply the runner target triple}
dist=${2:?supply the fixture distribution directory}
work=$(mktemp -d)
trap 'rm -rf -- "${work}"' EXIT
export HOME="${work}/home"
export XDG_STATE_HOME="${HOME}/state" XDG_CONFIG_HOME="${HOME}/config" XDG_CACHE_HOME="${HOME}/cache"
mkdir -p "${XDG_STATE_HOME}/jarvis/sessions" "${XDG_CACHE_HOME}/jarvis/vad"
printf 'test profile\n' >"${XDG_STATE_HOME}/jarvis/tester-auth.json"
printf 'saved work\n' >"${XDG_STATE_HOME}/jarvis/sessions/fixture"
printf 'cached\n' >"${XDG_CACHE_HOME}/jarvis/vad/fixture"
if [[ ${target} == *-windows-msvc ]]; then
  LOCALAPPDATA=$(cygpath -w "${HOME}")
  export LOCALAPPDATA
  exe="${HOME}/Jarvis-RS/bin/jarvis-rs.exe"
  powershell.exe -NoProfile -NonInteractive -File "${dist}/1/install.ps1" -Offline "${dist}/1" -NoModifyPath
else
  exe="${HOME}/.jarvis-rs/bin/jarvis-rs"
  sh "${dist}/1/install.sh" --offline "${dist}/1" --no-modify-path
fi
"${exe}" --agent update --offline "${dist}/2" | grep -F '"updated":true'
"${exe}" rollback | grep -F 'build 1'
"${exe}" --agent update --offline "${dist}/2" | grep -F '"updated":false'
"${exe}" rollback | grep -F 'build 2'
"${exe}" update --help | grep -F 'update'
"${exe}" uninstall --help | grep -F 'purge-state'
if "${exe}" uninstall --purge-state; then
  echo 'Removal requires confirmation.' >&2
  exit 1
fi
grep -qx 'saved work' "${XDG_STATE_HOME}/jarvis/sessions/fixture"
"${exe}" uninstall --yes --purge-state
[[ ! -e ${exe} && ! -d ${XDG_STATE_HOME}/jarvis/sessions && ! -d ${XDG_CACHE_HOME}/jarvis/vad ]]
grep -qx 'test profile' "${XDG_STATE_HOME}/jarvis/tester-auth.json"

#!/usr/bin/env bash
# One profile across two installed builds, no access to the user's PATH or login.
set -euo pipefail
target=${1:?supply the runner target triple}
dist=${2:?supply the fixture distribution directory}
work=$(mktemp -d)
trap 'rm -rf -- "${work}"' EXIT
if [[ ${target} != *-windows-msvc ]]; then
  work=$(cd -P -- "${work}" && pwd -P)
fi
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
  # An emulated shell can report the wrong CPU. The installer must still
  # find the one native launcher in this signed distribution.
  other=AMD64
  if [[ ${target} == x86_64-* ]]; then other=ARM64; fi
  PROCESSOR_ARCHITECTURE="${other}" PROCESSOR_ARCHITEW6432="${other}" \
    powershell.exe -NoProfile -NonInteractive -File "${dist}/1/install.ps1" -Offline "${dist}/1" -NoModifyPath
else
  exe="${HOME}/.jarvis-rs/bin/jarvis-rs"
  sh "${dist}/1/install.sh" --offline "${dist}/1" --no-modify-path
fi
# A partial download must leave build 1 selected and build 2 eligible.
partial="${work}/partial"
cp -R "${dist}/2" "${partial}"
archives=("${partial}"/sha256/*/"jarvis-${target}.tar.gz")
[[ ${#archives[@]} == 1 && -s ${archives[0]} ]]
head -c 128 "${archives[0]}" >"${work}/prefix"
mv "${work}/prefix" "${archives[0]}"
if "${exe}" --agent update --offline "${partial}" >"${work}/failed"; then
  echo 'Unexpected success with a truncated release.' >&2
  exit 1
fi
grep -F '"ok":false' "${work}/failed"
"${exe}" --agent update --offline "${dist}/1" | grep -F '"build":1'
"${exe}" --version
"${exe}" --agent update --offline "${dist}/2" | grep -F '"updated":true'
"${exe}" rollback | grep -F 'build 1'
"${exe}" --agent update --offline "${dist}/2" | grep -F '"updated":false'
"${exe}" rollback | grep -F 'build 2'
"${exe}" update --help | grep -F 'update'
"${exe}" uninstall --help | grep -F 'uninstall'
# The option of earlier releases removes nothing, the client included.
code=0
"${exe}" uninstall --yes --purge-state || code=$?
[[ ${code} == 2 && -e ${exe} ]]
# Uninstalling keeps what is the user's and says where it is.
"${exe}" --agent uninstall --yes >"${work}/removed"
grep -F '"kept":["' "${work}/removed"
[[ ! -e ${exe} ]]
grep -qx 'saved work' "${XDG_STATE_HOME}/jarvis/sessions/fixture"
grep -qx 'cached' "${XDG_CACHE_HOME}/jarvis/vad/fixture"
grep -qx 'test profile' "${XDG_STATE_HOME}/jarvis/tester-auth.json"

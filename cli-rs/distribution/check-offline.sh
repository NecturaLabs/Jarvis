#!/usr/bin/env bash
# Test either the packaged CLI or the fixture in an isolated home. No registry
# edits, user credentials, network, interactive chat or system installation.
set -euo pipefail
target=${1:?supply the target triple}
bin=${2:?supply the target release directory}
artifacts=${3:?supply the archive and launcher directory}
key=${4:?supply the disposable fixture key file}
version=${5:?supply the client version}
work=$(mktemp -d)
trap 'rm -rf -- "${work}"' EXIT
if [[ ${target} != *-windows-msvc ]]; then
  work=$(cd -P -- "${work}" && pwd -P)
fi
site="${work}/signed site"
home="${work}/isolated home"
mkdir -p "${home}/.local/bin" "${home}/state/jarvis"
printf 'existing login\n' >"${home}/state/jarvis/tester-auth.json"
ext=
if [[ ${target} == *-windows-msvc ]]; then ext=.exe; fi
python="${home}/.local/bin/jarvis${ext}"
printf 'existing command\n' >"${python}"
tool="${bin}/jarvis-package${ext}"
"${tool}" sign "${version}" "${JARVIS_BUILD_NUMBER:?}" "${JARVIS_UPDATE_SOURCE:?}" "${artifacts}" "${site}" "${target}" <"${key}"
export HOME="${home}" PATH="${home}/.local/bin:${PATH}"
export XDG_STATE_HOME="${home}/state" XDG_CONFIG_HOME="${home}/config" XDG_CACHE_HOME="${home}/cache"
if [[ -n ${ext} ]]; then
  LOCALAPPDATA=$(cygpath -w "${home}")
  export LOCALAPPDATA
  native="${home}/Jarvis-RS/bin"
  powershell.exe -NoProfile -NonInteractive -File "${site}/install.ps1" -Offline "${site}" -NoModifyPath -Migrate
else
  native="${home}/.jarvis-rs/bin"
  sh "${site}/install.sh" --offline "${site}" --migrate
fi
launcher="${native}/jarvis-rs${ext}"
expected="b${JARVIS_BUILD_NUMBER}"
"${launcher}" --version | grep -F -- "${expected}"
"${native}/jarvis${ext}" --version | grep -F -- "${expected}"
"${launcher}" --agent update --offline "${site}" | grep -F '"ok":true'
# A global flag must never route removal to the shared profile's uninstall.
if "${launcher}" --agent --read-only uninstall --yes >"${work}/rejected.json"; then
  echo 'Unexpected removal through client flags.' >&2
  exit 1
fi
grep -F '"ok":false' "${work}/rejected.json"
if "${launcher}" rollback; then
  echo 'A first installation must have no rollback target.' >&2
  exit 1
fi
"${launcher}" uninstall --yes
[[ ! -e ${launcher} && ! -e ${native}/jarvis${ext} ]]
grep -qx 'existing command' "${python}"
grep -qx 'existing login' "${home}/state/jarvis/tester-auth.json"

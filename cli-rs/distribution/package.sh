#!/usr/bin/env bash
# Run from a native build runner. Explicit inputs keep the archive free of
# unrelated build products and the signing key outside its staging directory.
set -euo pipefail
target=${1:?supply the target triple}
bin=${2:?supply the target release directory}
out=${3:?supply a fresh artifact directory}
here=$(cd "$(dirname "$0")" && pwd)
ext=
if [[ ${target} == *-windows-msvc ]]; then ext=.exe; fi
client=${4:-${bin}/jarvis-rs${ext}}
readme=${5:-${here}/../README.md}
"${bin}/jarvis-package${ext}" archive "${target}" "${client}" "${bin}/jarvis-launcher${ext}" \
  "${here}/../../LICENSE" "${readme}" "${out}"

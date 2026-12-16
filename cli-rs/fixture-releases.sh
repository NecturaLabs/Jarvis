#!/usr/bin/env bash
# Produce two isolated, signed test releases for native install and rollback.
# The temporary signing key never enters an artifact or a live update site.
set -euo pipefail
target=${1:?supply the runner target triple}
out=${2:?supply a new output folder}
work=$(mktemp -d)
trap 'rm -rf -- "${work}"' EXIT
mkdir "${out}"
bin="${CARGO_TARGET_DIR:-target}/${target}/release"
ext=
if [[ ${target} == *-windows-msvc ]]; then ext=.exe; fi
tool="${bin}/jarvis-package${ext}"
cargo build --release --locked --target "${target}" -p jarvis-distribution --bin jarvis-package
"${tool}" fixture-key "${work}/test.der"
export JARVIS_UPDATE_SOURCE=https://example.invalid/native
JARVIS_UPDATE_PUBLIC_KEY=$("${tool}" public-key <"${work}/test.der")
export JARVIS_UPDATE_PUBLIC_KEY
version=$(awk -F '"' '/^version = / { print $2; exit }' Cargo.toml)
for build in 1 2; do
  export JARVIS_BUILD_NUMBER="${build}"
  cargo build --release --locked --target "${target}" -p jarvis-rs -p jarvis-distribution
  if [[ -n ${ext} ]]; then
    bash check-runtime.sh "${bin}/jarvis-rs.exe"
    bash check-runtime.sh "${bin}/jarvis-launcher.exe"
  fi
  assets="${work}/artifacts-${build}"
  bash distribution/package.sh "${target}" "${bin}" "${assets}"
  bash distribution/check-offline.sh "${target}" "${bin}" "${assets}" "${work}/test.der" "${version}"
  "${tool}" sign "${version}" "${build}" "${JARVIS_UPDATE_SOURCE}" "${assets}" "${out}/${build}" "${target}" <"${work}/test.der"
done
bash distribution/check-upgrade.sh "${target}" "${out}"

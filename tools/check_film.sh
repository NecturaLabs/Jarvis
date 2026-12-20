#!/usr/bin/env bash
# Build a disposable source snapshot, then check its immutable output in a different namespace.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo "usage: check_film.sh SOURCE WEB_NODE_MODULES NEW_OUTPUT" >&2
  exit 2
fi
source_dir=$(realpath "$1")
modules=$(realpath "$2")
tools=$(dirname "$(realpath "$0")")
mkdir -m 700 "$3"
output=$(realpath "$3")
mkdir "${output}/dist"
hash_tree() {
  (cd "$1" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum)
}
if [[ -n $(find "${source_dir}" ! -type d ! -type f -print -quit) ]]; then
  echo "Expected ordinary project files only." >&2
  exit 2
fi
hash_tree "${source_dir}" >"${output}/source.sha256"
base=(bwrap --die-with-parent --unshare-all --new-session --clearenv
  --ro-bind /usr /usr --symlink usr/lib lib --symlink usr/lib lib64 --symlink usr/bin bin
  --ro-bind /etc/ld.so.cache /etc/ld.so.cache --proc /proc --dev /dev
  --tmpfs /tmp --tmpfs /home --dir /home/user --setenv HOME /home/user --setenv TMPDIR /tmp
  --setenv PATH /usr/bin:/tools --setenv PIPEWIRE_REMOTE /nonexistent
  --setenv PULSE_SERVER unix:/nonexistent --ro-bind "$(command -v bun)" /tools/bun)
printf 'export default { css: { postcss: { plugins: [] } }, esbuild: { jsx: "automatic" } }\n' >"${output}/vite.config.mjs"
timeout 90 "${base[@]}" --ro-bind "${output}/vite.config.mjs" /trusted.mjs \
  --ro-bind "${modules}" /node_modules --ro-bind "$(command -v node)" /tools/node \
  --ro-bind "${source_dir}" /work --chdir /work --bind "${output}/dist" /out \
  bun /node_modules/vite/bin/vite.js build --configLoader native --config /trusted.mjs --outDir /out >"${output}/build.log" 2>&1
hash_tree "${source_dir}" | cmp - "${output}/source.sha256"
hash_tree "${output}/dist" >"${output}/build.sha256"
timeout 180 "${base[@]}" --ro-bind /etc/fonts /etc/fonts --ro-bind /etc/passwd /etc/passwd \
  --ro-bind /etc/group /etc/group --setenv XDG_RUNTIME_DIR /home/user \
  --setenv AGENT_BROWSER_EXECUTABLE_PATH /usr/lib/chromium/chromium \
  --setenv AGENT_BROWSER_ARGS '--mute-audio,--disable-dev-shm-usage,--disable-gpu,--disable-background-networking' \
  --ro-bind "$(command -v agent-browser)" /tools/agent-browser \
  --ro-bind "${output}/dist" /dist --ro-bind "${tools}/film/screenings.json" /catalogue.json \
  --ro-bind "${tools}/film_check.mjs" /check.mjs --chdir /home/user \
  bun /check.mjs /dist /catalogue.json >"${output}/report.json"
hash_tree "${output}/dist" | cmp - "${output}/build.sha256"

python3 - "${output}/report.json" <<'PYTHON'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
checks = report["results"]
if not checks or any(value != "verified" for value in checks.values()):
    sys.exit(1)
PYTHON

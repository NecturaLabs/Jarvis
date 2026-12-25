#!/usr/bin/env bash
# Run after bun run build. Uses the shipped CSS and no account or audio devices.
set -euo pipefail
cd "$(dirname "$0")/.."
export PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent
root=$(mktemp -d "${TMPDIR:-/tmp}/site-check.XXXXXXXX")
session="site-check-${root##*.}"
browser() { agent-browser --session "${session}" "$@"; }
cleanup() {
  browser close >/dev/null || true
  rm -r "${root}"
}
trap cleanup EXIT
cp ../packages/jarvis-host/src/jarvis_host/webchat/ui/chat.css "${root}/"
bun build tests/sites.browser.tsx --outfile "${root}/site.js" --target browser --format=iife
cat >"${root}/index.html" <<'HTML'
<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="stylesheet" href="chat.css">
<div id="root" class="flex h-dvh flex-col"></div><script charset="utf-8" src="site.js"></script>
HTML
for view in sites artifacts chat; do
  for theme in light dark; do
    for size in 320x700 375x800 390x844 568x320 768x1024 1280x800; do
      browser set viewport "${size%x*}" "${size#*x}" >/dev/null
      browser open "file://${root}/index.html?${view}-${size}-${theme}" >/dev/null
      echo "${view} ${theme} ${size}"
      browser eval "document.documentElement.dataset.theme='${theme}'; window.exercise()" | grep 'passed'
    done
  done
done
bun build tests/accounts.browser.tsx --outfile "${root}/site.js" --target browser --format=iife
run_cases() {
  for scenario in "$@"; do
    browser set viewport 320 568 >/dev/null
    browser open "file://${root}/index.html?case=${scenario}" >/dev/null
    browser eval 'window.exercise()' | grep 'passed'
  done
}
run_cases consent profile reviewPending device pause usage phoneSettings tooltip
# A plain script has no module address: the page only reads it for the wake-word worker, unused here.
bun build tests/page.browser.tsx --outfile "${root}/site.js" --target browser --format=iife \
  --define import.meta.env="{}" --define import.meta.url='"file:///"'
run_cases windows todos chatFailure readingPlace scrollUp openChat firstReply maintenance terms 'noAccess&access=denied'

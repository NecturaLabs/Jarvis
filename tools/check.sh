#!/usr/bin/env bash
# Everything CI runs (.github/workflows/ci.yml, and the crates of rust-advisories.yml), in one command, before
# calling work done. Audio is cut for every step. The advisories checks need the network, the one for the crates
# also cargo-deny, and the workflow check needs actionlint; a check that cannot run is reported as not run and the
# script exits 3, so a pass is never claimed without it.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
export PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent

failed=()
step() {
  local name=$1
  shift
  printf '\n=== %s\n' "${name}"
  if "$@"; then
    printf 'PASS     %s\n' "${name}"
  else
    printf 'FAIL     %s\n' "${name}"
    failed+=("${name}")
  fi
}

# GHSA-rr9w-vmjp-9cg9 is skipped as in .github/workflows/ci.yml, which says why.
audit() {
  local requirements
  requirements=$(mktemp)
  local status=0
  uv export --frozen --all-groups --no-emit-project --no-emit-workspace --no-hashes -q >"${requirements}" \
    && uv run pip-audit --strict --disable-pip --no-deps --ignore-vuln GHSA-rr9w-vmjp-9cg9 -r "${requirements}" || status=$?
  rm -f "${requirements}"
  return "${status}"
}

# As .github/workflows/rust-advisories.yml does.
audit_crates() {
  local lock status=0
  for lock in *-rs/Cargo.lock; do
    cargo-deny --manifest-path "${lock%.lock}.toml" --locked check advisories || status=$?
  done
  return "${status}"
}

workflows() {
  local shellcheck
  shellcheck=$(command -v shellcheck) || {
    echo "shellcheck is not installed; actionlint would skip the run: steps" >&2
    return 1
  }
  actionlint -shellcheck="${shellcheck}"
}

webchat_ui() {
  bun run --cwd webchat-ui check \
    && (cd webchat-ui && bun test) \
    && bun run --cwd webchat-ui build \
    && fresh_bundle
}

# Compare the build with the index so this check also works before a commit.
fresh_bundle() {
  local stale
  local bundle=packages/jarvis-host/src/jarvis_host/webchat/ui
  git diff --exit-code --stat -- "${bundle}" || return 1
  stale=$(git ls-files --others --exclude-standard -- "${bundle}")
  [[ -z ${stale} ]] || {
    printf '%s\n' "${stale}"
    return 1
  }
}

not_run=0
step "locked environment" uv sync --locked
step "lint and types" uv run .lint/check.sh
if command -v actionlint >/dev/null; then
  step "workflows (actionlint $(actionlint -version | head -n 1))" workflows
else
  printf '\nNOT RUN  workflows (actionlint is not installed; CI pins it in .github/workflows/ci.yml)\n'
  not_run=1
fi
if [[ -f webchat-ui/package.json ]]; then
  if command -v bun >/dev/null; then
    step "webchat UI (bun $(bun --version))" webchat_ui
  else
    printf '\nNOT RUN  webchat UI (bun is not installed; CI pins it in .github/workflows/ci.yml)\n'
    not_run=1
  fi
fi
step "licence information (REUSE)" uv run reuse lint
step "dependency licences and sources" uv run python tools/check_licences.py
step "docs" uv run python tools/check_docs.py
step "no private details" uv run python tools/check_private.py

if getent hosts pypi.org >/dev/null 2>&1; then
  step "known vulnerabilities" audit
else
  printf '\nNOT RUN  known vulnerabilities (pypi.org is unreachable)\n'
  not_run=1
fi

if ! command -v cargo-deny >/dev/null || ! command -v cargo >/dev/null; then
  printf '\nNOT RUN  known vulnerabilities in the crates (cargo-deny or cargo is not installed)\n'
  not_run=1
elif getent hosts github.com index.crates.io >/dev/null 2>&1; then
  step "known vulnerabilities in the crates" audit_crates
else
  printf '\nNOT RUN  known vulnerabilities in the crates (github.com is unreachable)\n'
  not_run=1
fi

step "tests, under coverage" uv run python tools/run_tests.py --coverage --durations=10
step "coverage table" uv run coverage report
step "coverage floor of the security-sensitive files" uv run python tools/check_coverage.py

if ((${#failed[@]})); then
  printf '\n%d failed: %s\n' "${#failed[@]}" "${failed[*]}"
  exit 1
fi
if ((not_run)); then
  exit 3
fi
printf '\nall checks passed\n'

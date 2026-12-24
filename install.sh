#!/usr/bin/env bash

usage() {
  cat <<'HELP'
Usage: install.sh [options]
With curl: curl -fsSL https://raw.githubusercontent.com/NecturaLabs/Jarvis/dev/install.sh | bash -s -- [options]

  --install-dir PATH               JARVIS_INSTALL_DIR; checkout location
  --branch NAME                    JARVIS_BRANCH; release branch (dev by default)
  --run-config PATH                JARVIS_RUN_CONFIG; JSON written by strata launch
  --coding-run-config PATH         JARVIS_CODING_RUN_CONFIG; optional second model
  --strata-home PATH               JARVIS_STRATA_HOME; defaults to STRATA_DATA_DIR if set
  --strata-components-parent PATH  JARVIS_STRATA_COMPONENTS_PARENT; Strata's XDG data home
  --strata-vram-reserve-mib N        JARVIS_STRATA_VRAM_RESERVE_MIB; VRAM to leave free
  --data-dir PATH                  JARVIS_DATA_DIR; Jarvis wake, VAD and voice models
  --mic NAME                       JARVIS_MIC; optional PipeWire input
  --spotify-client-id ID           JARVIS_SPOTIFY_CLIENT_ID; optional Spotify app
  --enable                         JARVIS_ENABLE=1; enable and start both user services
  --programs                       only repair the Rust programs of an installed Jarvis
  --non-interactive                JARVIS_NON_INTERACTIVE=1; never prompt
  --dry-run                        JARVIS_DRY_RUN=1; print commands without running them
  --help                           print this help
HELP
}

die() {
  printf 'jarvis install: %s\n' "$*" >&2
  exit 1
}

need() {
  if ! command -v "$1" >/dev/null; then
    printf 'Missing %s. %s\n' "$1" "$2" >&2
    missing=1
  fi
}

run() {
  if [[ ${dry} == 1 ]]; then
    local word
    printf '+'
    for word in "$@"; do
      printf ' %q' "${word}"
    done
    printf '\n'
  else
    "$@"
  fi
}

absolute() {
  case $1 in
    /*) printf '%s' "$1" ;;
    *) printf '%s/%s' "${original_dir}" "$1" ;;
  esac
}

choose_run_config() {
  local -a found=("${strata_data}"/install/strata-*.json)
  if (("${#found[@]}" == 1)) && [[ -r ${found[0]} ]]; then
    run_config=${found[0]}
    return
  fi
  if [[ ${dry} == 1 ]]; then
    run_config='/path/to/strata-model.json'
    return
  fi
  if [[ ${interactive} == 1 ]] && { exec 3<>/dev/tty; } 2>/dev/null; then
    printf 'Path to the run config written by strata launch: ' >&3
    IFS= read -r run_config <&3 || run_config=
    exec 3>&-
  fi
  [[ -n ${run_config} ]] || die 'run strata launch, then strata launch --stop, and rerun with --run-config PATH (or JARVIS_RUN_CONFIG).'
}

# The Rust programs, got and repaired in shell alone: neither they nor Python may work yet, or any more
# (ADR 0077). It does what `jarvisctl update --apply` does for them, with the facts of the checkout's
# `contracts/`. A build is put in place whole, by renames, once its sums, its sources and, for a
# download, GitHub's attestation are right. Whatever ends it leaves the checkout with the programs it
# had, or with the right ones.

# The words of the list $1 in `contracts/programs.json`, one on each line.
listed() {
  local rest
  rest=$(<"${checkout}/contracts/programs.json") || return 1
  [[ ${rest} =~ \"$1\"[[:space:]]*:[[:space:]]*\[([^]]*)\] ]] || return 1
  rest=${BASH_REMATCH[1]}
  while [[ ${rest} =~ ^[^\"]*\"([^\"]*)\"(.*)$ ]]; do
    rest=${BASH_REMATCH[2]}
    printf '%s\n' "${BASH_REMATCH[1]}"
  done
}

# What `contracts/updates.json` says of the published builds: the text or the number $1.
fact() {
  local whole
  whole=$(<"${checkout}/contracts/updates.json") || return 1
  [[ ${whole} =~ \"programs\"[[:space:]]*:[[:space:]]*\{([^\}]*)\} ]] || return 1
  [[ ${BASH_REMATCH[1]} =~ \"$1\"[[:space:]]*:[[:space:]]*(\"([^\"]*)\"|([0-9]+)) ]] || return 1
  printf '%s' "${BASH_REMATCH[2]}${BASH_REMATCH[3]}"
}

# The digest of what the programs are built from, as `host-rs/program/src/build.rs` works it out.
digest_of_sources() {
  local name
  local -a files=() folders=() skip=()
  cd -- "${checkout}" || return 1
  while IFS= read -r name; do
    [[ /${name}/ != *//* && /${name}/ != */../* ]] || return 1
    if [[ -d ${name} ]]; then folders+=("${name}"); else files+=("${name}"); fi
  done < <(listed sources)
  while IFS= read -r name; do
    skip+=(-o -name "${name}")
  done < <(listed left_out)
  ((${#files[@]} + ${#folders[@]})) || return 1
  # Each file as its name, a tab and its size, and then as its name, its size and what it holds.
  {
    ((${#files[@]} == 0)) || find -L "${files[@]}" -maxdepth 0 -printf '%p\t%s\0' || exit 1
    ((${#folders[@]} == 0)) || find -L "${folders[@]}" -mindepth 1 \
      \( -name '.*' "${skip[@]}" \) -prune -o ! -type d -printf '%p\t%s\0' || exit 1
  } | LC_ALL=C sort -z | while IFS= read -r -d '' name; do
    printf '%s\0%s\0' "${name%$'\t'*}" "${name##*$'\t'}"
    cat -- "${name%$'\t'*}" || exit 1
  done | sha256sum | cut -d ' ' -f 1
}

# Whether only the user can have written what lies at $1 in the checkout, as `jarvisctl` asks.
is_own() {
  local path mode
  path=$(readlink -f -- "$1") || return 1
  while :; do
    mode=$(stat -c %a -- "${path}") || return 1
    [[ -O ${path} ]] && (((8#${mode} & 8#22) == 0)) || return 1
    [[ ${path} != "${checkout}" ]] || return 0
    [[ ${path} == "${checkout}"/* ]] || return 1
    path=${path%/*}
  done
}

# The folders from $1 up to the checkout that others can write to, each as a word for a shell.
open_at() {
  local path mode
  path=$(readlink -f -- "$1") || return 0
  while [[ ${path}/ == "${checkout}"/* ]]; do
    mode=$(stat -c %a -- "${path}") || return 0
    ((8#${mode} & 8#22)) && printf ' %q' "${path}"
    path=${path%/*}
  done
}

# Whether the file $1 is what the sums beside it say of the program $2.
has_its_sum() {
  local found
  found=$(sha256sum <"$1") || return 1
  grep -qxF -- "${found%% *}  $2" "${1%/*}/${sums}"
}

# Whether the program at $1 is of the wanted sources and runs on this PC. It is started for that.
is_wanted() {
  local -a said
  read -r -a said < <(env -i timeout -s KILL 10 "$1" --version </dev/null 2>/dev/null) || :
  [[ ${said[0]-} == "${1##*/}" && ${said[4]-} == sources && ${said[5]-} == "${digest}" ]]
}

# Whether the folder $1 holds a whole build of the wanted sources.
is_build() {
  local name
  for name in "${names[@]}"; do
    [[ -f $1/${name} && ! -L $1/${name} && -x $1/${name} ]] && is_own "$1/${name}" || return 1
    has_its_sum "$1/${name}" "${name}" || return 1
  done
  for name in "${names[@]}"; do
    is_wanted "$1/${name}" || return 1
  done
}

# Whether the checkout runs whole programs of its sources. What Cargo built there has no sums.
is_in_use() {
  local name program
  for name in "${names[@]}"; do
    program=$(readlink -e -- "${release}/${name}") || return 1
    [[ -f ${program} && -x ${program} && ${program##*/} == "${name}" ]] || return 1
    is_own "${program}" || return 1
    [[ ! -e ${program%/*}/${sums} ]] || has_its_sum "${program}" "${name}" || return 1
  done
  for name in "${names[@]}"; do
    is_wanted "$(readlink -e -- "${release}/${name}")" || return 1
  done
}

# Makes $2 a link to $1 in one step, whatever file or link was there.
turn() {
  [[ $(readlink -- "$2" || :) != "$1" ]] || return 0
  ln -s -- "$1" "${work}/link" && mv -fT -- "${work}/link" "$2"
}

# Gives the whole build in the folder $1 its place, and has the checkout run it. The checkout never is
# without a build meanwhile, and no other build is touched: a service may still use it.
put_in_use() {
  local name aside=$1 kept=${builds}/${digest}
  mkdir -p -- "${builds}" "${release}" || return 1
  if [[ ${aside} != "${kept}" ]]; then
    if [[ ${aside%/*} != "${builds}" ]]; then
      # With every byte on the drive first: a power cut must not leave programs that are empty.
      sync -- "${aside}"/* "${aside}" || return 1
      aside=${kept}.${work##*-}
      mv -T -- "$1" "${aside}" || return 1
    fi
    turn "${aside##*/}" "${builds}/current" || return 1
    if [[ -e ${kept} || -L ${kept} ]]; then
      mv -T -- "${kept}" "${work}/before" || return 1
    fi
    cp -al -- "${aside}" "${work}/again" && mv -T -- "${work}/again" "${kept}" || return 1
  fi
  turn "${digest}" "${builds}/current" || return 1
  for name in "${names[@]}"; do
    turn "../programs/current/${name}" "${release}/${name}" || return 1
  done
  sync -- "${builds}" "${release}" || return 1
  # `aside`, or that of a repair that was stopped. The next repair or update tries it again.
  rm -rf -- "${kept}".* || :
}

# Says which files the checkout's links lead to now, so that a change of them can be seen.
in_place() {
  local name
  for name in "${names[@]}"; do
    stat -L -c '%n %d:%i:%s:%Y' -- "${release}/${name}" 2>/dev/null || :
  done
}

# Has another build that is kept here, and is whole, get the wanted one.
from_kept_build() {
  local folder said code=0
  for folder in "${builds}"/*/; do
    folder=${folder%/}
    [[ ! -L ${folder} && ${folder##*/} != "${digest}"* && -x ${folder}/jarvis-ctl ]] || continue
    is_own "${folder}/jarvis-ctl" || continue
    has_its_sum "${folder}/jarvis-ctl" jarvis-ctl || continue
    printf 'The build %.12s, which is whole, gets the programs.\n' "${folder##*/}"
    # It keeps other updates and repairs out itself, and clears away what they left.
    rm -rf -- "${work}" && flock -u "${lock}" || return 1
    said=$("${folder}/jarvis-ctl" repair "${checkout}/.venv" </dev/null 2>&1) || code=$?
    flock -n "${lock}" || busy
    workplace
    if ((code == 0)) && is_in_use; then return 0; fi
    # One from before it could do that ends with 2.
    ((code == 2)) || printf '%s\n' "${said}" >&2
    return 1
  done
  return 1
}

# Downloads the file $1 of the published build, of $2 bytes at most.
download() {
  curl --disable --silent --show-error --fail --location --max-redirs 5 --proto =https \
    --proto-redir =https --connect-timeout 15 --max-time "${published_s}" --retry 2 \
    --retry-max-time "$((published_s / 3))" --max-filesize "$2" --output "${work}/download/$1" \
    "https://github.com/${repository}/releases/download/host-programs-${digest:0:16}/$1"
}

# Gets the published build into `${work}/ready`. Nothing of it is unpacked or run before GitHub's
# attestation says that Jarvis's workflow made it from its branch.
from_published() {
  local tool name said found most_bytes small_bytes published_s repository workflow branch archive
  local got=${work}/download ready=${work}/ready
  if [[ $(uname -m) != "$(fact machine)" ]]; then
    why="none is published for $(uname -m) computers"
    return 1
  fi
  for tool in curl gh tar zstd; do
    if ! command -v "${tool}" >/dev/null; then
      why="it cannot be fetched and checked without ${tool}"
      return 1
    fi
  done
  why='contracts/updates.json does not say where it is'
  repository=$(fact repository) && workflow=$(fact workflow) && branch=$(fact branch) \
    && archive=$(fact archive) && most_bytes=$(fact most_bytes) && small_bytes=$(fact small_bytes) \
    && published_s=$(fact published_s) || return 1
  mkdir -- "${got}" "${ready}" || return 1
  why='it could not be downloaded (one comes some minutes after a change)'
  download "${archive}.sha256" "${small_bytes}" \
    && download "${archive}.sigstore.json" "${small_bytes}" \
    && download "${archive}" "${most_bytes}" || return 1
  why='it did not arrive whole (its SHA-256 is another)'
  read -r said _ <"${got}/${archive}.sha256" || return 1
  found=$(sha256sum <"${got}/${archive}") || return 1
  [[ ${said} == "${found%% *}" ]] || return 1
  why='it was refused, for its attestation did not pass'
  GH_TELEMETRY=false timeout "${published_s}" gh attestation verify "${got}/${archive}" \
    --bundle "${got}/${archive}.sigstore.json" --hostname github.com --repo "${repository}" \
    --cert-identity "https://github.com/${workflow}@${branch}" --source-ref "${branch}" \
    --deny-self-hosted-runners >/dev/null || return 1
  why='it could not be unpacked'
  for name in "${names[@]}" "${sums}"; do
    # Its content alone, so that no link or path in the archive leads anywhere.
    tar --zstd -xOf "${got}/${archive}" -- "${name}" >"${ready}/${name}" || return 1
  done
  (cd -- "${ready}" && chmod 755 -- . "${names[@]}" && chmod 644 -- "${sums}") || return 1
  why='it is not one of these sources, or does not run on this PC'
  is_build "${ready}"
}

# Builds the programs from the checkout's sources into `${work}/ready`, beside what is in use.
from_cargo() {
  local cargo ready=${work}/built name
  if ! cargo=$(command -v cargo); then
    cargo=${HOME}/.cargo/bin/cargo
    if [[ ! -x ${cargo} ]]; then
      why='there is no Cargo to build them with (sudo pacman -S rust)'
      return 1
    fi
  fi
  why='cargo build failed'
  # Without the lock, which a compiler cache that Cargo leaves running would hold on to.
  nice -n 19 "${cargo}" build --release --locked --manifest-path "${checkout}/host-rs/Cargo.toml" \
    --target-dir "${work}/build" {lock}<&- || return 1
  mkdir -- "${ready}" || return 1
  for name in "${names[@]}"; do
    mv -- "${work}/build/release/${name}" "${ready}/${name}" || return 1
  done
  (cd -- "${ready}" && chmod 755 -- . "${names[@]}" && sha256sum -- "${names[@]}" >"${sums}") || return 1
  why='what Cargo built is not of these sources, for they changed meanwhile, or does not run'
  is_build "${ready}"
}

# A new folder beside the builds, so that a rename can move one there. It goes when this ends. What
# a killed update or repair left goes now, for none runs. Git ignores all of `target`.
workplace() {
  rm -rf -- "${target}"/update-* || die "cannot write to ${target}."
  work=$(mktemp -d -- "${target}/update-XXXXXXXXXX") || die "cannot write to ${target}."
}

busy() {
  printf 'jarvis install: another update or repair is in progress.\n' >&2
  exit 75
}

# Puts the Rust programs of `${checkout}` right. $3 is `new` for those of a new install.
repair_programs() {
  local state=$1 dry=$2 how=${3-} target builds release digest sums lock folder name why='' first shared was in_use=0
  local -a names=() left
  umask 022
  [[ -f ${checkout}/contracts/programs.json ]] || die "no Jarvis checkout: ${checkout}"
  checkout=$(cd -P -- "${checkout}" && pwd) || die 'the checkout cannot be read.'
  target=${checkout}/host-rs/target
  builds=${target}/programs release=${target}/release
  mapfile -t names < <(listed programs)
  ((${#names[@]})) || die 'contracts/programs.json names no programs.'
  for name in "${names[@]}"; do
    [[ ${name} =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || die 'contracts/programs.json names a wrong program.'
  done
  sums=$(fact sums) || die 'contracts/updates.json cannot be read.'
  digest=$(digest_of_sources) || die 'the sources of the Rust programs cannot be read.'
  [[ ${digest} =~ ^[0-9a-f]{64}$ ]] || die 'the sources of the Rust programs cannot be read.'
  [[ -d ${target} || ${dry} == 1 ]] || mkdir -- "${target}" || die "cannot write to ${checkout}."
  for folder in "${target}" "${builds}" "${release}"; do
    if [[ ! -e ${folder} ]] || is_own "${folder}"; then continue; fi
    shared=$(open_at "${folder}")
    [[ -n ${shared} ]] || die "${folder} leads out of the checkout, or is not yours. Nothing there is started. Mend that first."
    die "others can write to the folders of the programs, so nothing there is started. Forbid that first: chmod go-w${shared}"
  done
  if [[ ${dry} != 1 ]]; then
    (umask 077 && mkdir -p -- "${state}/jarvis-host") || die "cannot write to ${state}."
    [[ ! -L ${state}/jarvis-host/update.lock ]] || die 'update.lock is a link.'
    (umask 077 && : >>"${state}/jarvis-host/update.lock") || die "cannot write to ${state}."
    exec {lock}<"${state}/jarvis-host/update.lock"
    flock -n "${lock}" || busy
  fi
  if is_in_use; then
    in_use=1
    first=$(readlink -e -- "${release}/${names[0]}")
    if [[ -e ${first%/*}/${sums} ]]; then
      printf 'The Rust programs are whole. There is nothing to repair.\n'
    else
      printf 'The Rust programs run and are of these sources. There are no sums to compare them with, as for what Cargo builds in the checkout.\n'
    fi
    # What a repair that was stopped at its end left is cleared away.
    left=("${target}"/update-* "${builds}/${digest}".*)
    [[ ${dry} != 1 ]] && ((${#left[@]})) || return 0
  elif [[ ${dry} == 1 ]]; then
    printf 'The Rust programs would be repaired: from a build that is kept here, else with the published build host-programs-%s, else with Cargo.\n' "${digest:0:16}"
    return 0
  fi
  workplace
  was=$(in_place)
  for folder in "${builds}/${digest}" "${builds}/${digest}".*; do
    # The right one is here: only a link to it was wrong, or a repair was stopped.
    if [[ -d ${folder} ]] && is_build "${folder}"; then
      put_in_use "${folder}" || die 'the programs could not be put in place.'
      break
    fi
  done
  if ! is_in_use && ! from_kept_build; then
    printf 'Getting the published build of the Rust programs.\n'
    if from_published; then
      put_in_use "${work}/ready" || die 'the programs could not be put in place.'
    else
      printf 'The published build cannot be used: %s. Cargo builds them instead, which can take some minutes.\n' "${why}" >&2
      if ! from_cargo; then
        [[ $(in_place) != "${was}" ]] || die "the Rust programs were not repaired: ${why}. What was there is unchanged."
        die "the Rust programs were not repaired: ${why}. A build that is kept here put others in place, which are not of these sources."
      fi
      put_in_use "${work}/built" || die 'the programs could not be put in place.'
    fi
  fi
  ((in_use == 0)) || return 0
  is_in_use || die 'the programs that were put in place are not the right ones.'
  if [[ ${how} == new ]]; then
    printf 'The Rust programs are ready.\n'
    return 0
  fi
  printf 'The Rust programs are repaired. A service that stopped because of them starts with: %q start\n' "${checkout}/.venv/bin/jarvisctl"
}

# `repair_programs`, which leaves nothing of its own behind whatever ends it.
right_programs() {
  work=
  trap '[[ -z ${work} ]] || rm -rf -- "${work}"' EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  repair_programs "$@"
}

main() {
  set -euo pipefail
  shopt -s nullglob dotglob
  local state=${XDG_STATE_HOME:-"${HOME}/.local/state"} data=${XDG_DATA_HOME:-"${HOME}/.local/share"}
  [[ ${state} == /* ]] || state="${HOME}/.local/state"
  [[ ${data} == /* ]] || data="${HOME}/.local/share"
  local original_dir=${PWD} missing=0
  local repo=https://github.com/NecturaLabs/Jarvis.git
  local checkout=${JARVIS_INSTALL_DIR:-"${state}/jarvis-host/checkout"} branch=${JARVIS_BRANCH:-dev}
  local run_config=${JARVIS_RUN_CONFIG:-} coding=${JARVIS_CODING_RUN_CONFIG:-}
  local strata_home=${JARVIS_STRATA_HOME:-${STRATA_DATA_DIR:-}}
  local components=${JARVIS_STRATA_COMPONENTS_PARENT:-} reserve=${JARVIS_STRATA_VRAM_RESERVE_MIB:-}
  local models=${JARVIS_DATA_DIR:-} mic=${JARVIS_MIC:-} spotify=${JARVIS_SPOTIFY_CLIENT_ID:-}
  local enable=${JARVIS_ENABLE:-0} interactive=1 dry=${JARVIS_DRY_RUN:-0} programs=0
  local chrome_found='from pathlib import Path; from jarvis_host.web import browser; raise SystemExit(not browser.chrome_found(Path.home()))'
  local named=${JARVIS_INSTALL_DIR:+1} own=${BASH_SOURCE[0]:-}
  [[ ${JARVIS_NON_INTERACTIVE:-0} != 1 ]] || interactive=0
  while (($#)); do
    case $1 in
      --help | -h)
        usage
        return
        ;;
      --enable) enable=1 ;;
      --programs) programs=1 ;;
      --non-interactive) interactive=0 ;;
      --dry-run) dry=1 ;;
      --install-dir | --branch | --run-config | --coding-run-config | --strata-home | --strata-components-parent | --strata-vram-reserve-mib | --data-dir | --mic | --spotify-client-id)
        (($# >= 2)) && [[ -n $2 && $2 != --* ]] || die "$1 needs a value."
        case $1 in
          --install-dir) checkout=$2 named=1 ;;
          --branch) branch=$2 ;;
          --run-config) run_config=$2 ;;
          --coding-run-config) coding=$2 ;;
          --strata-home) strata_home=$2 ;;
          --strata-components-parent) components=$2 ;;
          --strata-vram-reserve-mib) reserve=$2 ;;
          --data-dir) models=$2 ;;
          --mic) mic=$2 ;;
          --spotify-client-id) spotify=$2 ;;
          *) die "unknown option $1." ;;
        esac
        shift
        ;;
      *) die "unknown option $1 (see --help)." ;;
    esac
    shift
  done

  local strata_data=${strata_home:-"${data}/strata"}
  strata_data=$(absolute "${strata_data}")
  if [[ ${programs} == 1 && -z ${named} && ${own##*/} == install.sh && -f ${own} ]]; then
    checkout=$(dirname -- "${own}") # the checkout this file lies in
  fi
  checkout=$(absolute "${checkout}")
  if [[ ${programs} == 1 ]]; then
    right_programs "${state}" "${dry}"
    return
  fi
  [[ ${branch} != -* && -n ${branch} ]] || die 'invalid branch name.'
  if ! command -v uv >/dev/null && [[ -x ${HOME}/.local/bin/uv ]]; then
    export PATH="${HOME}/.local/bin:${PATH}"
  fi
  need omarchy-version 'Install Omarchy from https://omarchy.org/, then run this in its desktop session.'
  need git 'Run: sudo pacman -S git'
  need uv 'Run: sudo pacman -S uv (or curl -LsSf https://astral.sh/uv/install.sh | sh)'
  need python3.14 'Run: sudo pacman -Syu python'
  need systemctl 'Run: sudo pacman -S systemd'
  need voxtype 'Run: sudo pacman -S voxtype'
  if [[ ! -x ${strata_data}/terminal/current/bin/strata ]]; then
    need strata 'Install the Strata terminal from https://github.com/niko1221/strata, then run: strata launch'
  fi
  need pw-record 'Run: sudo pacman -S pipewire'
  need pw-play 'Run: sudo pacman -S pipewire'
  need pw-dump 'Run: sudo pacman -S pipewire'
  need wpctl 'Run: sudo pacman -S wireplumber'
  need curl 'Run: sudo pacman -S curl'
  # They check and download Jarvis's Rust programs. Cargo builds them from source without either.
  if ! command -v cargo >/dev/null && [[ ! -x ${HOME}/.cargo/bin/cargo ]]; then
    need gh 'Run: sudo pacman -S github-cli'
  fi
  need agent-browser 'Run: yay -S agent-browser (AUR), or install it as https://github.com/vercel-labs/agent-browser says'
  ((missing == 0)) || [[ ${dry} == 1 ]] || exit 1
  if [[ ${dry} != 1 ]]; then
    git check-ref-format "refs/heads/${branch}" || die 'invalid branch name.'
    systemctl --user show-environment >/dev/null || die 'run this from your Omarchy desktop session so systemd can reach your user manager.'
  else
    run git check-ref-format "refs/heads/${branch}"
    run systemctl --user show-environment
  fi

  local existing=0 jarvis="${checkout}/.venv/bin/jarvisctl" has_config=0
  if [[ -e ${checkout}/.git ]]; then
    existing=1
    if [[ ${dry} != 1 ]]; then
      [[ $(git -C "${checkout}" rev-parse --show-toplevel) == "$(cd -P -- "${checkout}" && pwd)" ]] || die 'the install folder is not the root of a Git checkout.'
      [[ $(git -C "${checkout}" remote get-url origin) == "${repo}" ]] || die 'the install folder does not track the public Jarvis repository on origin.'
      [[ $(git -C "${checkout}" symbolic-ref --quiet --short HEAD) == "${branch}" ]] || die "the install folder is not on ${branch}. Use --branch or choose a different folder."
      local git_status
      git_status=$(git -C "${checkout}" status --porcelain --untracked-files=all) || die 'could not read the checkout status.'
      [[ -z ${git_status} ]] || die 'the Jarvis checkout has local changes. Commit or move them before rerunning.'
      if [[ -x ${jarvis} ]]; then
        # What is behind its checkout, after a `git pull` by hand say, cannot answer for it: first
        # its environment is brought to it and then, if there still is no answer, its programs.
        (cd -- "${checkout}" && UV_PROJECT_ENVIRONMENT="${checkout}/.venv" uv sync --locked)
        local code=0
        "${jarvis}" setup --has-run-config 2>/dev/null || code=$?
        if ((code > 1)); then
          [[ ! -f ${checkout}/contracts/programs.json ]] || (right_programs "${state}" 0 new)
          code=0
          "${jarvis}" setup --has-run-config || code=$?
        fi
        case ${code} in
          0) has_config=1 ;;
          1) ;;
          *) die 'could not read the existing Jarvis config.' ;;
        esac
      fi
    else
      run git -C "${checkout}" rev-parse --show-toplevel
      run git -C "${checkout}" remote get-url origin
      run git -C "${checkout}" symbolic-ref --quiet --short HEAD
      run git -C "${checkout}" status --porcelain --untracked-files=all
      if [[ -x ${jarvis} ]]; then
        run env UV_PROJECT_ENVIRONMENT="${checkout}/.venv" uv sync --locked --project "${checkout}"
        run "${jarvis}" setup --has-run-config
        has_config=1
      fi
    fi
  elif [[ -e ${checkout} || -L ${checkout} ]]; then
    local -a contents=("${checkout}"/*)
    [[ -d ${checkout} && ! -L ${checkout} && ${#contents[@]} == 0 ]] || die "the install folder is not empty and has no Jarvis checkout: ${checkout}"
  fi

  if [[ -z ${run_config} && ${has_config} == 0 ]]; then
    choose_run_config
  fi
  local -a setup=(setup --update-branch "${branch}" --from-installer)
  if [[ -n ${run_config} ]]; then
    run_config=$(absolute "${run_config}")
    [[ ${dry} == 1 || -r ${run_config} ]] || die "cannot read the Strata run config: ${run_config}"
    setup+=(--run-config "${run_config}")
  fi
  [[ -z ${coding} ]] || setup+=(--coding-run-config "$(absolute "${coding}")")
  [[ -z ${strata_home} ]] || setup+=(--strata-home "${strata_data}")
  [[ -z ${components} ]] || setup+=(--strata-components-parent "$(absolute "${components}")")
  [[ -z ${reserve} ]] || setup+=(--strata-vram-reserve-mib "${reserve}")
  [[ -z ${mic} ]] || setup+=(--mic "${mic}")
  [[ -z ${spotify} ]] || setup+=(--spotify-client-id "${spotify}")
  local config_home=${XDG_CONFIG_HOME:-"${HOME}/.config"}
  [[ ${config_home} == /* ]] || config_home="${HOME}/.config"
  if [[ -z ${models} && ! -e ${config_home}/jarvis-host/config.toml ]]; then
    models="${state}/jarvis-host/models"
  fi
  [[ -z ${models} ]] || setup+=(--data-dir "$(absolute "${models}")")

  umask go-w # a program that others can write to is never started
  if ((existing == 0)); then
    run mkdir -p -- "${checkout%/*}"
    run git clone --branch="${branch}" --single-branch -- "${repo}" "${checkout}"
  fi
  if [[ ${dry} == 1 ]]; then
    run cd -- "${checkout}"
  else
    cd -- "${checkout}"
  fi
  run export UV_PROJECT_ENVIRONMENT="${checkout}/.venv"
  if ((has_config)); then
    run "${jarvis}" update --apply
  else
    local python
    python=$(command -v python3.14) || python=python3.14
    run uv sync --locked --python "${python}"
  fi
  # `jarvisctl` is one of the Rust programs, so they come before it is asked for anything.
  if [[ ${dry} == 1 ]]; then
    run bash "${checkout}/install.sh" --programs
  else
    (right_programs "${state}" 0 new)
  fi
  run "${jarvis}" "${setup[@]}"
  run uv run --no-sync tools/get_models.py
  # The headless browser drives a Chrome of its own, downloaded once into the home folder (no sudo).
  if [[ ${dry} == 1 ]] || ! uv run --no-sync python -c "${chrome_found}"; then
    run agent-browser install
  fi
  run "${jarvis}" doctor --no-service --essential
  if [[ ${enable} == 1 ]]; then
    run "${jarvis}" setup --enable
    run "${jarvis}" doctor --wait --essential
  fi
  # `jarvisctl setup --from-installer` links the command into ~/.local/bin, on Omarchy's PATH.
  local command=${jarvis} link="${HOME}/.local/bin/jarvisctl"
  if [[ -L ${link} && ${link} -ef ${jarvis} ]]; then
    command=jarvisctl
  fi
  printf '\nJarvis checkout: %s\n' "${checkout}"
  if [[ ${enable} == 1 ]]; then
    printf 'Say “Hey Jarvis” once it is listening. Check with %q status.\n' "${command}"
  else
    printf 'When ready, run %q setup --enable, then %q doctor.\n' "${command}" "${command}"
  fi
  printf 'Optional: run %q spotify-login after setting a client ID, or %q update --auto on.\n' "${command}" "${command}"
  printf 'To remove Jarvis later: %q uninstall (your config, data and models stay).\n' "${command}"
}

(main "$@")

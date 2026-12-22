#!/usr/bin/env bash
# Run the test that needs a real PipeWire inside a sandbox with one of its own: no sound device, no
# network and nothing of the computer's own sound server. Needs bubblewrap, PipeWire and WirePlumber.
# Usage: private-pipewire.sh <the test program that `cargo test --no-run -p jarvis-voice` names>
set -euo pipefail

if [[ ${1:?name the test program} != --inside ]]; then
  exec env -i PATH=/usr/bin HOME=/run/user bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /run --tmpfs /tmp \
    --ro-bind "$(realpath "$1")" /run/test --ro-bind "$(realpath "$0")" /run/start --unshare-all --die-with-parent \
    --chdir /run timeout 30 bash /run/start --inside
fi

export XDG_RUNTIME_DIR=/run/sound XDG_CONFIG_HOME=/run/user/config XDG_STATE_HOME=/run/user/state
mkdir -p "${XDG_CONFIG_HOME}"/{pipewire/pipewire,wireplumber/wireplumber}.conf.d "${XDG_STATE_HOME}"
mkdir -m 700 "${XDG_RUNTIME_DIR}"
cat >"${XDG_CONFIG_HOME}/pipewire/pipewire.conf.d/sink.conf" <<C
context.objects = [ { factory = adapter args = { factory.name = support.null-audio-sink
  node.name = test-sink node.description = test-sink media.class = Audio/Sink
  audio.position = [ FL FR ] object.linger = true } } ]
C
cat >"${XDG_CONFIG_HOME}/wireplumber/wireplumber.conf.d/devices.conf" <<C
wireplumber.profiles = { main = { hardware.audio = disabled hardware.bluetooth = disabled
  hardware.video-capture = disabled } }
C

wait_for() {
  for _ in {1..100}; do
    "$@" >/dev/null 2>&1 && return
    sleep 0.05
  done
  cat ./*.log >&2
  return 1
}
has_sink() {
  wpctl status | grep test-sink
}
pipewire >pipewire.log 2>&1 &
wait_for test -S "${XDG_RUNTIME_DIR}/pipewire-0"
wireplumber >wireplumber.log 2>&1 &
wait_for has_sink
/run/test --ignored --nocapture in_a_private_pipewire

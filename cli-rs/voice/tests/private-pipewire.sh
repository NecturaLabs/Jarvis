#!/usr/bin/env bash
# Run the test that needs a real PipeWire inside a sandbox with one of its own: no sound device, no
# network and nothing of the computer's own sound server. Needs bubblewrap, PipeWire and WirePlumber.
# Usage: private-pipewire.sh <the test program that `cargo test --no-run -p jarvis-voice` names>
set -euo pipefail
program=$(realpath "${1:?name the test program}")
exec env -i PATH=/usr/bin HOME=/run/user bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /run --tmpfs /tmp \
  --ro-bind "${program}" /run/test --unshare-all --die-with-parent --chdir /run timeout 30 bash -euc '
  until_true() { for _ in {1..100}; do "$@" && return; sleep 0.05; done; cat ./*.log; exit 1; }
  has_sink() { wpctl status 2>&1 | grep -q test-sink; }
  export XDG_RUNTIME_DIR=/run/sound XDG_CONFIG_HOME=/run/user/config XDG_STATE_HOME=/run/user/state
  mkdir -pm 700 "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME"/{pipewire/pipewire,wireplumber/wireplumber}.conf.d "$XDG_STATE_HOME"
  cat > "$XDG_CONFIG_HOME/pipewire/pipewire.conf.d/sink.conf" <<C
context.objects = [ { factory = adapter args = { factory.name = support.null-audio-sink node.name = test-sink node.description = test-sink
  media.class = Audio/Sink audio.position = [ FL FR ] object.linger = true } } ]
C
  cat > "$XDG_CONFIG_HOME/wireplumber/wireplumber.conf.d/devices.conf" <<C
wireplumber.profiles = { main = { hardware.audio = disabled hardware.bluetooth = disabled
  hardware.video-capture = disabled } }
C
  pipewire > pipewire.log 2>&1 &
  until_true test -S "$XDG_RUNTIME_DIR/pipewire-0"
  wireplumber > wireplumber.log 2>&1 &
  until_true has_sink
  /run/test --ignored --nocapture in_a_private_pipewire
'

---
name: run-silent
description: How an agent starts Jarvis, a voice or any audio test without making a sound or opening a window on the maintainer's PC - the environment that cuts audio, hidden windows, recorded PIDs, and which commands touch the owner's services. Use before running `jarvisctl run`, `jarvisctl -p`, `jarvis`, a voice, or a test marked `local`.
---

# Run silently

On the maintainer's PC everything an agent runs is silent and out of sight (`AGENTS.md`, "Working on the
maintainer's PC").

- Prefix any process that could reach audio with `PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent`.
  The test suite does this for every test through `tests/conftest.py`; a script or a manual run must do it itself.
- Safe anywhere: `uv run jarvis --help`, `uv run jarvisctl doctor`, `uv run jarvisctl status`, `wake` and `pc-audio`
  with no argument (they only show the setting), the test suite, `tools/check.sh`. `jarvisctl logs` is safe
  but never ends; read the journal with `journalctl --user -u jarvis -n 100 --no-pager` instead.
- These `jarvisctl` commands affect the owner’s setup.
  - `jarvisctl setup` rewrites the config, the Strata profile, the Strata API key and the user units, and reloads
    systemd, even without `--enable`;
  - `plugins install`, `uninstall` and `update` rewrite the config or download from GitHub into the data folder
    (`plugins` with no argument only reads it);
  - `pc-audio on|off`, `voice NAME` and `speed VALUE` save settings and apply them to the running
    voice service. `wake` with arguments, `pc-audio --apps|--all-output|--authority`, and
    `language add|remove` save settings and restart a running voice service;
  - `start`, `stop`, `restart` and `unload` act on the services and the loaded model; `pause`, `resume` and `hush`
    act on the running Jarvis;
  - `run`, `-p` and `speech-test` run requests or record the microphone; `spotify-login` opens a browser.
  - `forget --everything` deletes the owner's logs, conversations, notes and Spotify login.
  - `uninstall` stops and disables the units and removes them, the installed environment and the `jarvisctl`
    link, with `--remove-*` the config, the state or the models; `uninstall --agent` without `--yes` only
    reads what would go.

  Keep agent runs away from the owner's live setup. To try one, point `XDG_CONFIG_HOME`,
  `XDG_STATE_HOME` and `XDG_DATA_HOME` at a temporary folder and cut the audio; `setup`, `wake`, `pc-audio`,
  `language add|remove` and `uninstall` still call `systemctl --user`, so do not run them even then.
- For the inline client use `jarvis --no-voice` in a detached tmux session on a private socket.
  Isolate the config, state and cache. The client uses the configured gateway for prompts.
  Use the pipe input and fake gateway in `tests/test_split_clients.py` and `tests/test_tester_cli.py`
  to exercise the composer and approvals offline. Exit with `/exit`.
- `jarvis listen`, `jarvis --listen` and `/wake on` capture audio and send speech bursts for server-side
  wake detection. Push-to-talk sends the recorded clip. Use fake audio devices in tests.
- Record the PID of anything you start in the background and stop only that PID. Never stop a process by name.
- Tests marked `local` use real services or hardware. For optional checks on your own setup, see
  [Manual checks](../../../docs/playbook/owner-runs.md). Base issue acceptance on checks contributors can complete.

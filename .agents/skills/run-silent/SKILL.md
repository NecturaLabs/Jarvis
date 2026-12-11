---
name: run-silent
description: How an agent starts Jarvis, a voice or any audio test without making a sound or opening a window on the maintainer's PC - the environment that cuts audio, hidden windows, recorded PIDs, and which commands touch the owner's services. Use before running `jarvis run`, `jarvis ask`, `jarvis chat`, a voice, or a test marked `local`.
---

# Run silently

On the maintainer's PC everything an agent runs is silent and out of sight (`AGENTS.md`, "Working on the
maintainer's PC").

- Prefix any process that could reach audio with `PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent`.
  The test suite does this for every test through `tests/conftest.py`; a script or a manual run must do it itself.
- Safe anywhere: `uv run jarvis --help`, `uv run jarvis doctor`, `uv run jarvis status`, `wake` and `pc-audio`
  with no argument (they only show the setting), the test suite, `tools/check.sh`. `jarvis logs` is safe
  but never ends; read the journal with `journalctl --user -u jarvis -n 100 --no-pager` instead.
- Touch the owner's config, services, microphone, Spotify account or screen:
  - `jarvis setup` rewrites the config, the Strata profile, the Strata API key and the user units, and reloads
    systemd, even without `--enable`;
  - `plugins install`, `uninstall` and `update` rewrite the config or download from GitHub into the data folder
    (`plugins` with no argument only reads it);
  - `pc-audio on|off`, `voice NAME` and `speed VALUE` save settings and apply them to the running
    voice service. `wake` with arguments, `pc-audio --apps|--all-output|--authority`, and
    `language add|remove` save settings and restart a running voice service;
  - `start`, `stop`, `restart` and `unload` act on the services and the loaded model; `pause`, `resume` and `hush`
    act on the running Jarvis;
  - `run`, `ask`, `chat` and `speech-test` run requests or record the microphone; `spotify-login` opens a browser.
  - `forget --everything` deletes the owner's logs, conversations, notes and Spotify login.
  - `uninstall` stops and disables the units and removes them, the installed environment and the `jarvis`
    link, with `--remove-*` the config, the state or the models; `uninstall --agent` without `--yes` only
    reads what would go.

  Keep agent runs away from the owner's live setup. To try one, point `XDG_CONFIG_HOME`,
  `XDG_STATE_HOME` and `XDG_DATA_HOME` at a temporary folder and cut the audio; `setup`, `wake`, `pc-audio`,
  `language add|remove` and `uninstall` still call `systemctl --user`, so do not run them even then.
- A Textual window (`jarvis chat`) runs headless in tests through Textual's `run_test`; never open it on screen.
  To look at it as drawn, build `ChatApp` on a fake session and audit tail (as `tests/test_chat.py` does; never
  requests to Strata) and run that script in a detached tmux session on a socket of its own: `tmux -L <socket>
  new-session -d -s <name> -x 120 -y 40 env PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent
  XDG_CONFIG_HOME=<scratch> XDG_STATE_HOME=<scratch> ...`. Read it with `tmux -L <socket> capture-pane -t <name>
  -e -p` (with its colours) and end it with `tmux -L <socket> kill-session -t <name>`. Textual draws on standard
  error, so leave that alone. Look at a narrow width and at `NO_COLOR=1` too.
- Record the PID of anything you start in the background and stop only that PID. Never stop a process by name.
- Tests marked `local` use real services or hardware. For optional checks on your own setup, see
  [Manual checks](../../../docs/playbook/owner-runs.md). Base issue acceptance on checks contributors can complete.

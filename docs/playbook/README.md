# Playbook

How to work on Jarvis from a cold start. Commands are in `AGENTS.md`; this file holds the procedures and the
traps found along the way. Add a trap the moment it costs time.

## Build and check

1. `uv sync` (uses the system Python 3.14; `uv.lock` pins every package with hashes).
2. `git add` new files, then `tools/check.sh` — everything CI runs; the lint checks tracked files only.
3. `uv run pytest -m local` only on this PC, with the owner when audio is involved. The `run-silent` skill says
   what an agent may start.

## Launch and capture

- `uv run jarvis doctor` and `--help` are safe to run anywhere. `jarvis run`, `ask`, `start`, `stop`, `restart`
  and `spotify-login` touch the owner's services, network or Spotify account: agents start the voice loop silent
  (`PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent`) and hidden, and only the owner runs it with
  real audio.

## Review and hand-off

- Self-review every diff against `docs/plan.md` and the issue before committing; security-sensitive areas
  (`AGENTS.md`, Boundaries) also get the security-audit skill.
- Work goes on a `feature/…` branch, merged into `dev`; `main` is released only when the owner asks.
- Before ending a session: commit and push the branch, update the issue with evidence, and leave the next step
  in the issue.

## Upkeep

- Dependabot proposes package and action updates weekly, a week after each release (`cooldown`). The Python
  interpreter (`.python-version`, `requires-python`) has no Dependabot ecosystem: bump it by hand, with the CI
  run on the new version.
- [session-transitions.md](session-transitions.md): what Jarvis does at a lock, suspend, lost microphone
  or missing model drive, what was seen, and how to check each.
- `tools/idle_check.py --unit jarvis.service --unit jarvis-strata.service` measures the "no CPU or GPU while
  idle" rule on a running install; it only reads `/proc`.
- [shell.md](shell.md): the checks of `pc_shell`'s limits, scrubbed environment and cleanup on a real
  user manager, and the disposable-user check the owner runs.
- [wake-training.md](wake-training.md): training a wake word on a CUDA machine with a LiveKit project's key,
  benchmarking it against the model in use, and deploying it; its traps (speech credit, gated test sets,
  ONNX Runtime threads) are there.

## Owner run for speaking while writing (#12)

The fake-clock tests (`tests/test_first_audio_timing.py`) prove the order and the overlap: the first sentence
reaches the speaker before the model has finished, each sentence once, in order. How many real seconds that is
worth depends on the model's speed, so only the owner measures it, with the model loaded (check `jarvis status`):

- `uv run tools/first_audio.py` (`--runs 5`, `--prompt "..."` to change the questions) sends typed requests to
  the configured model server through the real agent and prints a table per request with `first` (the first
  sentence handed to the speaker), `done` (the whole reply written, which is when speech would start without
  streaming) and `saved` (the difference), then the median, 90th percentile and maximum of each. It refuses
  (exit 2) when the server is down or the model is not loaded, and again if the model is unloaded between two
  requests, sending nothing then. It plays nothing, loads and starts nothing, writes no audit log, and the agent
  has only `no_action`. A request the model failed (an error, the step or time cap, a reply cut at the token
  limit) is shown as failed, left out of the medians, and makes the run exit 3.
- Read the numbers with these limits, which the script also prints:
  - The agent offers only `no_action`, so its prompt is far smaller than Jarvis's real one (about 10,000 tokens
    with every tool, [models.md](../models.md)). The absolute `first` and `done` are therefore lower than in
    real use; only `saved` carries over.
  - "Before" is `done` of the same streamed run, not a separate run without streaming.
  - Only the warm state is measured: the model is already loaded. The cold case (a model that must load first)
    stays open in #12 for the owner.
- The voice's own part, from the model's first token to the first sample played, needs no model server:
  `uv run tools/voice_first_audio.py` times it with a paced scripted model, the real voice and a stand-in player
  (the voice-latency skill says how to read it).
- The request-to-first-audio figure is `first` plus the voice's time for one sentence (Kokoro: a median 0.24 s,
  [models.md](../models.md)) and the player's start; the before figure is `done` plus the same. Record both
  medians and the 90th percentiles in #12, with those limits.

## Owner runs for the service units (#33)

The unit text and its tests are in the repository; these need this PC's hardware, so only the owner runs them
(after `jarvis setup`, which rewrites both units, then `jarvis restart`):

- Hardening: `jarvis doctor` passes (with `audio.wake_engine = "azure"`, the Azure model check too), a real wake
  and a spoken answer work, and Strata loads and answers on the GPU. Check what the units really got with
  `systemctl --user show jarvis.service jarvis-strata.service -p NoNewPrivileges -p UMask -p CPUWeight -p MemoryHigh -p MemoryMax`
  and `systemd-analyze --user security jarvis.service jarvis-strata.service --no-pager`.
- Memory: `MemoryPeak` of both units after a week of use, then choose a `MemoryHigh` for `jarvis.service`
  (it has none today; its `MemoryMax` is 4G).
- CPU: a timed reply while a game runs, before and after `CPUWeight=50`, with the game's own frame time.
- Start limit: force a failure (point the `--native` file of a copy of the run config, set as
  `strata.run_config`, at a file that exists but is not a model, then `jarvis setup`), see five tries in 15 minutes leave the
  unit `failed` in `jarvis status`, then `jarvis start` brings it back.
- VRAM reserve: with Qwen3.8-Flash-Next at `strata.vram_reserve_mib = 12000` (7.95 GiB measured idle), a game
  running: its frame time, and whether a game that grows after the model loaded fails or does not.

Decision on SearXNG, 2026-11-22: `read_only: true` stays off. The container is loopback-only with
`cap_drop: ALL` and `no-new-privileges`, so the gain is small, and the certificate update at start needs
writable paths nobody has listed.

## Traps

- `dev` and `main` refuse a commit that has not passed CI. A merge commit made on `dev` is new, so push it to
  the topic branch first, let CI pass on it there, then push it to `dev`: the check belongs to the commit.
- CI runs only on the branch prefixes `.github/workflows/ci.yml` lists (`feature/`, `bugfix/`, `docs/`,
  `chore/` and the like). A branch named otherwise, such as `fix/`, gets no run, so its commit can never
  reach `dev`: rename it to a listed prefix and push again.

- `.lint/check.sh` on an empty index passes without checking anything. Stage first.
- Ruff's base config ignores `PT009`/`PT027` for unittest scripts; `ruff.toml` re-selects them for pytest.
- A test fixture that wraps its process in `sh -c` must `exec` the real program. Otherwise stopping it kills the
  shell and leaves the child running; one such child spun a CPU core and slowed the whole suite about 8 times
  (commit `fb40b3d`).
- pyright needs `venvPath`/`venv` in `pyrightconfig.json` to see the uv environment.
- SearXNG (`deploy/searxng/`): `engines: remove: [brave]` under `use_default_settings` crashes it with
  `KeyError: 'brave'` (other engines refer to it); disable it in the `engines:` list instead. Brave's results come
  back as `http:///go/v1/…` links that cannot be opened. `cap_drop: ALL` needs `CHOWN`, `SETGID` and `SETUID`
  added back, and a read-only root breaks the image's certificate update at start. Without `default_lang: en`
  the engines answer in the public IP's language.
- Reddit serves no page to Jarvis, so a Reddit link from a web search is read from the Arctic Shift archive
  (`web/ops.py`); the archive's `/api/posts/search` takes one title word, so Reddit search goes through
  SearXNG.
- Trafilatura takes a page's `<h1>` as its title, not `<title>`.
- Agents never run `jarvis ask` or `run` against the owner's live setup (`run-silent`), so the model's choice
  of the new tools is checked by the owner by voice, not by an agent.
- The repository's git uses diff3 conflict markers (`|||||||` base section). A script that resolves
  conflicts by taking both sides must drop the base section too, or the old text comes back.
- Line-number edits (`sed -i '826s/…/'`) after `ruff format` hit the wrong line: the formatter moves
  lines. Edit by matching text.
- Voxtype is driven only through the commands AGENTS.md names; a new one (even read-only, such as
  `voxtype info models`) is the owner's decision, not an audit fix.
- `jarvis run` serves `$XDG_RUNTIME_DIR/jarvis/control.sock`; `jarvis status --json`, `pause`, `resume`
  and `hush` talk to it. Unit tests make their sockets under pytest's temp folder (`conftest.py` refuses
  any other Unix socket).

# Playbook

How to work on Jarvis from a cold start. Commands are in `AGENTS.md`; this file holds the procedures and the
traps found along the way. Add a trap the moment it costs time.

## Build and check

1. `uv sync` (uses the system Python 3.14; `uv.lock` pins every package with hashes).
2. `git add` new files, then `tools/check.sh` — everything CI runs; the lint checks tracked files only.
3. Tests marked `local` use real hardware or services. For optional checks on your own setup, see
   [Manual checks](owner-runs.md). The `run-silent` skill says what an agent may start.

### Reproduce a CI failure

Open the failed job under **CI**. For example, reproduce partition 2 with
`uv run python tools/run_tests.py --partition 2 5 --workers 4 --coverage --durations=10`.
The first number is one-based. Use the same commit because file sizes affect assignment.
A file that takes too long for one worker is shared among several (`PIECES` in `tools/run_tests.py`).
Each partition reports its slowest tests per worker. Only the combined data from all five
partitions can tell you whether the security coverage floor passed. The required
**Lint, types and tests** job fails if a partition, the static checks or the Windows installer check
fails or is skipped.

## Launch and capture

- `uv run jarvisctl doctor` and `--help` are safe to run anywhere. For commands that use live services or audio,
  follow the `run-silent` skill. Agents keep the voice loop isolated, hidden and silent
  (`PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent`).

## Review and hand-off

- Self-review every diff against `docs/plan.md` and the issue before committing; security-sensitive areas
  (`AGENTS.md`, Boundaries) also get the security-audit skill.
- Work goes on a `feature/…` branch, merged into `dev`. Releases are cut from `dev`, only when the owner asks.
- Before ending a session: commit and push the branch, update the issue with evidence, and leave the next step
  in the issue.

## Upkeep

- Dependabot proposes package and action updates weekly, a week after each release (`cooldown`). An update of
  the page's packages fails CI until the page is rebuilt on its branch: `bun install --cwd webchat-ui`, then
  `bun run --cwd webchat-ui build`, and commit what changed. The Python interpreter (`.python-version`,
  `requires-python`) has no Dependabot ecosystem: bump it by hand, with the CI run on the new version.
- [session-transitions.md](session-transitions.md): what Jarvis does at a lock, suspend, lost microphone
  or missing model drive, what was seen, and how to check each.
- `tools/idle_check.py --unit jarvis.service --unit jarvis-strata.service` measures the "no CPU or GPU while
  idle" rule on a running install; it only reads `/proc`.
- [shell.md](shell.md) describes optional checks of `pc_shell`'s limits, environment and cleanup on a real
  user manager, including on a disposable user.
- [wake-training.md](wake-training.md): training a wake word on a CUDA machine with a LiveKit project's key,
  benchmarking it against the model in use, and deploying it; its traps (speech credit, gated test sets,
  ONNX Runtime threads) are there.
- [projection-vector.md](projection-vector.md): making a control vector that stops the local model declining
  everyday requests, how candidates are measured in both thinking modes, and the traps (KL floors, planted
  instructions, soft refusals).
- [voice-cloning.md](voice-cloning.md): building, fitting (two-stage CMA-ES), benchmarking and tuning local
  BlueTTS v3 voices, plus inference settings (`cfg_schedule`, `sway`, `speed_scale`) and future engine notes.
- [testers.md](testers.md): onboarding testers, tiers, transfer limits, artifact sharing, revocation and
  cutting tester CLI releases.

## First-audio timing

The fake-clock tests (`tests/test_first_audio_timing.py`) verify that each sentence reaches the speaker once,
in order, and the first reaches it before the model finishes. For an optional timing check, use a loaded model
(check `jarvisctl status`).

- `uv run tools/first_audio.py` (`--runs 5`, `--prompt "..."` to change the questions) sends typed requests to
  the configured model server through the real agent (its example program, which `JARVIS_AGENT_STAND` names) and prints a table per request with `first` (the first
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
  - The measurement covers a warm model. A model that must load first adds startup time.
- The voice's own part, from the model's first token to the first sample played, needs no model server:
  `uv run tools/voice_first_audio.py` times it with a paced scripted model, the real voice and a stand-in player
  (the voice-latency skill says how to read it).
- The request-to-first-audio figure is `first` plus the voice's time for one sentence (Kokoro: a median 0.24 s,
  [models.md](../models.md)) and the player's start. The before figure is `done` plus those same times.

## Service units

These optional checks use a running install. To try them on your own setup, run `jarvisctl setup` to rewrite
both units, then `jarvisctl restart`.

- Hardening: `jarvisctl doctor` passes (with `audio.wake_engine = "azure"`, the Azure model check too), a real wake
  and a spoken answer work, and Strata loads and answers on the GPU. Check what the units really got with
  `systemctl --user show jarvis.service jarvis-strata.service -p NoNewPrivileges -p UMask -p CPUWeight -p MemoryHigh -p MemoryMax`
  and `systemd-analyze --user security jarvis.service jarvis-strata.service --no-pager`.
- Memory usage over time is available in `MemoryPeak` for both units.
- CPU: a timed reply while a game runs, before and after `CPUWeight=50`, with the game's own frame time.
- Start limit: point `--native` in a copy of the run config at an existing file that is not a model. Set
  `strata.run_config` to the copy and run `jarvisctl setup`. After five failed starts in 15 minutes, look for
  `failed` in `jarvisctl status`. Restore the original run config and rerun `jarvisctl setup` before `jarvisctl start`.
- VRAM reserve can be checked by comparing game frame times with the model loaded and unloaded. Watch for
  games whose VRAM use grows after the model loads.

Decision on SearXNG, 2026-11-22: `read_only: true` stays off. The container is loopback-only with
`cap_drop: ALL` and `no-new-privileges`, so the gain is small, and the certificate update at start needs
writable paths nobody has listed.

## Traps

- `dev` takes a commit before CI has run on it, so a red run there is yours to fix or revert at once. The commit
  hook runs lint and the affected tests, but only where it is installed (`tools/install-hooks.sh`).
- CI runs only on the branch prefixes `.github/workflows/ci.yml` lists (`feature/`, `bugfix/`, `docs/`,
  `chore/` and the like). A branch named otherwise, such as `fix/`, gets no run before it is
  on `dev`: rename it to a listed prefix and push again.

- `.lint/check.sh` on an empty index passes without checking anything. Stage first.
- The pre-commit hook lints and tests the files as they are on disk, not as staged: another uncommitted edit in
  the worktree (a long line, a module over its ceiling) fails a commit it is not part of. Commit or set aside
  the other edits first.
- Never edit the worktree that a test run uses: tests read sources, contracts and the Rust programs' digest while they
  run, so an edit fails tests it has nothing to do with. Run them in another worktree, or wait.
- A test that writes a program and starts it at once can fail with "Text file busy": a child that another thread
  started holds the file open for writing until it executes. Let another process write it
  (`cli-rs/tests/program/mod.rs`).
- The Rust programs refuse to work for a checkout they were not built from. After a change below `host-rs/`,
  `cli-rs/` or `contracts/`, build them again before the Python tests that start them.
- Ruff's base config ignores `PT009`/`PT027` for unittest scripts; `ruff.toml` re-selects them for pytest.
- A test fixture that wraps its process in `sh -c` must `exec` the real program. Otherwise stopping it kills the
  shell and leaves the child running; one such child spun a CPU core and slowed the whole suite about 8 times
  (commit `fb40b3d`).
- Run `uv run .lint/check.sh` to type-check with the project settings in `ty.toml` and the managed
  rules in `.lint/ty/ty.toml`. The project settings point ty to `.venv`.
- SearXNG (`deploy/searxng/`): `engines: remove: [brave]` under `use_default_settings` crashes it with
  `KeyError: 'brave'` (other engines refer to it); disable it in the `engines:` list instead. Brave's results come
  back as `http:///go/v1/…` links that cannot be opened. `cap_drop: ALL` needs `CHOWN`, `SETGID` and `SETUID`
  added back, and a read-only root breaks the image's certificate update at start. Without `default_lang: en`
  the engines answer in the public IP's language. Bing (off since 2026-12-04) answered most searches with
  unrelated pages; test a candidate engine alone with `engines=<name>` on a few queries before turning it on.
- Reddit serves no page to Jarvis, so a Reddit link from a web search is read from the Arctic Shift archive
  (`web/ops.py`); the archive's `/api/posts/search` takes one title word, so Reddit search goes through
  SearXNG.
- Trafilatura takes a page's `<h1>` as its title, not `<title>`.
- For `jarvisctl -p` or `run`, use the isolated setup in the `run-silent` skill.
- The repository's git uses diff3 conflict markers (`|||||||` base section). A script that resolves
  conflicts by taking both sides must drop the base section too, or the old text comes back.
- Line-number edits (`sed -i '826s/…/'`) after `ruff format` hit the wrong line: the formatter moves
  lines. Edit by matching text.
- Voxtype is driven only through the commands AGENTS.md names; a new one (even read-only, such as
  `voxtype info models`) is the owner's decision, not an audit fix.
- `jarvisctl run` serves `$XDG_RUNTIME_DIR/jarvis-host/control.sock`; `jarvisctl status --json`, `pause`, `resume`
  and `hush` talk to it. Unit tests make their sockets under pytest's temp folder (`conftest.py` refuses
  any other Unix socket).

# Jarvis

A local, always-on voice agent for this Omarchy PC: a "Hey Jarvis" wake word, Omarchy's local dictation
(Voxtype) for speech-to-text, a local model served by Strata for reasoning, typed tools within user-set
boundaries, and Kokoro for speech (Piper is the alternative voice). Python 3.14 (system interpreter, managed by
uv), packaged as `jarvis`.
The build plan and its decisions are in `docs/plan.md`; read it before changing architecture.

## Commands

- Install the environment: `uv sync`
- For CI-equivalent checks, `tools/check.sh` runs everything CI runs (lint, tests without `local`,
  `reuse lint`, the licence, docs and advisories checks). Exit 1 is a failure. Exit 3 means a check
  could not run: `actionlint`, `bun` or `cargo-deny` is missing, or PyPI or GitHub is unreachable. Report the
  skipped check.
- Agents run only affected tests plus `uv run .lint/check.sh` (owner, 2026-11-26). Pass the changed
  paths to `uv run python tools/affected_tests.py <paths>`, then run the listed files with
  `uv run pytest -q -m "not local" <test files>`. Skip pytest when the list is empty.
  Lint checks **tracked** files only, so `git add` new files first. `tests/conftest.py` cuts audio,
  network and access to your home folder for each test.
- Single test: `uv run pytest tests/test_cli.py::test_version_prints_package_version -q`
- Opt-in git hooks (lint and affected tests before a commit, the subject format): `tools/install-hooks.sh`
- CLI work targets the Rust client in `cli-rs/` (see `cli-rs/README.md`). Jarvis Web runs in a separate environment
  for each user.
- Tests marked `local` need this PC's hardware or services and never run in CI: `uv run pytest -m local`.

## Product rules (from the owner; they shape the code)

- Jarvis never uses the owner's coding-agent setup: it loads no global agent instructions, skills, plugins
  or MCP servers, and calls none of their tools. Whatever Jarvis needs is written for Jarvis, in this
  repository. The CLI loads Jarvis preferences only from its own config folder’s `AGENTS.md`, the exact
  trusted project’s `.jarvis/AGENTS.md`, and the notes it saved from the user's own words in its state folder (ADR 0062). It ignores other agents’ files and parent folders.
  The host reads four kinds of instructions: its own shipped skills, the owner's own skills in Jarvis's config
  folder (`~/.config/jarvis/skills/`, ADR 0024), the Omarchy OS skills in
  `/usr/share/omarchy/default/agents/skills/`, and the skills (never the code) of plugins the owner enabled
  under `[plugins]`, kept in Jarvis's own folder (ADR 0027).
- One agent does all the work. Never add a subagent, delegation or second-agent tool to Jarvis.
  Handing the owner's own spoken words to the open chat window (ADR 0028) is routing, not delegation:
  the voice request ends there and the chat handles the words as typed.
- Boundaries are enforced in code before any tool runs, never only in the prompt: typed operations,
  default deny, provenance on every message part, confirmation bound to one exact action, an audit log.
- Voxtype is driven only through these commands: `voxtype transcribe` (with `-q`, `-c <Jarvis's own
  file>`, `--model`, `--engine`, `--initial-prompt`), `voxtype status --format json` (also with
  `--follow --extended`, one long-lived reader instead of polling), and, in
  `jarvisctl doctor`, `voxtype info models --json --engine …` (owner's decision, 2026-11-22, #34). The
  daemon's `record start --file …` and `record stop --wait --json` are its contract if that path is ever
  built. A new Voxtype command needs the owner's yes. Never edit `~/.config/voxtype/` and never stop a
  recording Jarvis did not start.
- Jarvis runs T3 Code's own `t3` command only as `t3 thread list --project <folder> --json` and
  `t3 thread send <thread> -`, to deliver its own announcements into a T3 Code thread that runs Jarvis
  (`[acp] push_to_t3`, off by default; ADR 0023). Of T3 Code's `userdata/settings.json` it reads only
  `providerInstances`.
- Strata serves only Jarvis. Its model lives outside the repository, named by Strata's own run config
  (`strata.run_config`); nothing model-specific is hardcoded in Jarvis. Health
  checks never generate tokens. The local model is loaded when `jarvisctl run` starts and stays loaded (the owner's
  choice): it may hold RAM and VRAM, but must use no GPU or CPU while idle, and Jarvis runs beside games.
- Jarvis runs locally and is free to use and maintain. Strata may run on the owner's own machine on
  their network. No hosted model backend or paid API. Voice activation stays on this PC, and speech-to-text on the
  owner's own machines: Voxtype here, or a speech server of theirs (ADR 0057).
- Testers the owner approved may run the tester build of Jarvis on their own computers (ADR 0061). The gateway
  signs each computer in, enforces account limits and forwards model calls to Strata with the owner's key.
  The key stays on the host. The client also uses the gateway for web research, remote files, Spotify and
  speech (ADR 0062). By default it asks before running a shell command. CI checks that the client carries
  no host commands, host modules or private wake models.
- Jarvis speaks its replies and announcements. Announcements (reminders, watch alerts) also go to open
  text front ends: the chat window, and T3 Code through `jarvisctl acp`. No desktop notifications.
- Never hardcode spoken commands: the owner says whatever is on their mind, so the model decides what a
  request means. Add a typed tool with a clear description, never a new shortcut phrasing or keyword list.

## Working on the maintainer's PC

These hold on the maintainer's machine; elsewhere, use your own folders and keep audio silent the same way.

- Everything an agent runs is silent: start Jarvis, a voice or any audio test with
  `PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent` (or the process's own mute). Tests that
  need the real mic or speakers are `local` and are run with the owner.
  Claude Code enforces this and the git rules below by a hook (`tools/hooks/agent-guard.sh`, registered in
  `.claude/settings.json`): it refuses the commands that break them and adds the silent audio environment.
- Open nothing on the owner's screen: run windows and terminals hidden; only if that is impossible, on
  workspace 1. Stop only processes you started, by their recorded PID.
- The installed Jarvis runs from the main checkout's `.venv`: keep that checkout on `dev` and do topic work in a
  git worktree under .claude/worktrees.
- Downloaded tools, voices and model files go where the maintainer's own environment rules say, never
  under `~/.local/share`; Strata's model stays where its run config (`strata.run_config`) points.

## Workflow

- GitHub Issues is the only backlog; labels and issue rules are in `CONTRIBUTING.md`. Link the issue (`Closes #N`).
- A behavioural change gets the `jarvis-reviewer` agent before it merges, and every blocking finding is answered;
  pull request text and changed docs get `jarvis-slop-check`.
- Docs and `CHANGELOG.md` change in the same commit as the behaviour; `docs/README.md` says which docs are kept true.
- Recipes: the `add-operation` skill for anything Jarvis can do, `add-dependency-or-voice` before adding a package,
  model or voice, `run-silent` before the `jarvis` client or any `jarvisctl` command other than `--help`,
  `doctor` or `status` (it lists which ones act on the owner's setup), `jarvis-cli` to read a command's answer
  (`--agent`, one JSON line) or change what one prints, `merge-to-dev` to land a reviewed branch,
  `audit-log-review` to read the audit log for
  numbers, `release` when the owner asks for one, `add-adr` to record a decision, `split-module` to break up a
  large module, `run-benchmarks` before any benchmark run, `safe-model-bench` before any second Strata server.
  Skills live in `.claude/skills/` with a byte-identical copy in `.agents/skills/`, and agents in `.claude/agents/` with a Codex copy in `.codex/agents/`; change both together.

## Git

- `feature/`, `bugfix/`, `docs/`, `chore/` … branches merge into `dev`, which also carries the releases.
  `main` is not used: never merge or push to it. A pull request only when the owner asks for one.
- Here “prod” means the live local checkout on `dev`. When asked to merge to dev and prod, land on
  `dev` and fast-forward that checkout. Tagging or publishing a release needs an explicit request.
- Conventional Commits; push every commit on a non-release branch at once. Commits are signed (the repository's
  local git config holds the SSH signing key).
- Push reviewed work straight to `dev` once the local checks pass: no pull request and no wait for CI (owner,
  2026-12-22). Look at the CI run afterwards, and fix or revert what is red before other work. Only `main` requires
  a pull request and green checks. It becomes production once Jarvis is more mature.

## Open source

Jarvis is public under GPL-3.0-or-later (it imports `piper-tts`, GPL-3.0-or-later). Every commit is published:
no personal data, tokens, recordings or internal hostnames; owner- and machine-specific values live in config, not
code; commit under the public identity the repository is configured with. Keep everything generic: describe what
Jarvis does, asked in any words, never the owner's own phrases, titles, apps, drives or habits;
`tools/check_private.py` (in `check.sh`, CI and the hooks) enforces it, with the owner's terms in
`.git/info/private-terms`. Install the hooks (`tools/install-hooks.sh`) before pushing. Check the licence of every new
dependency, model and voice against GPL-3.0-or-later before adding it, and keep `uv run reuse lint` clean. Outside
contributions follow `CONTRIBUTING.md` (DCO sign-off).

## Boundaries

- **Never** commit secrets, tokens or the Spotify refresh token; tokens live in `~/.local/state/jarvis/`
  (mode 0600). Never commit audio recordings of the owner except fixtures they approved.
- **Never** edit managed lint files by hand. Sync them with `lint.py sync` from lint-standards. Put overrides in
  `ruff.toml` and `ty.toml`.
- **Security-sensitive**: the policy engine, confirmation flow, the Spotify OAuth flow, the PC-operation
  tools and the web tools; `.github/CODEOWNERS` lists their files. Changes there get a security pass by the
  `jarvis-security-reviewer` agent and a review before merging into `dev`.
- **Never** weaken `tests/test_product_rules.py`, `tests/conftest.py` or the `banned-api` table in `ruff.toml`
  to get green: they enforce the product rules above.

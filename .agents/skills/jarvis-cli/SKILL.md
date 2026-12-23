---
name: jarvis-cli
description: How an agent runs the `jarvis` command and reads its answer - `--agent` (or `JARVIS_AGENT_FORMAT=1`) for one line of JSON with `command`, `ok` and `exit`, each command's own keys, the exit codes, the commands that refuse it - and how to keep both formats right when changing a command's output (`jarvis.cliout`). Use before running any `jarvis` command to read its result, and before adding or changing what a command prints.
---

# Jarvis commands for agents

Use `jarvisctl` for the Omarchy host and `jarvis` for the gateway client. Both expose
`--agent`. Client examples include `jarvis --agent server` (server, source, configured,
default), `jarvis --agent spotify status` and `jarvis --agent usage`. Client failures can
carry a single `error` string. Successful commands can include a `warning`. The bare terminal, login, listen and ACP need interactive
or protocol input. They return exit 2 with `--agent`. Use `-p` for one request in a trusted folder.

The CLI uses high effort by default. Web tools call the signed-in gateway. The client reads
personal guidance from its config directory’s `AGENTS.md` and project guidance only from
`.jarvis/AGENTS.md` in the exact trusted folder. Keep other assistants’ instructions separate.

## Client fields

`jarvis acp` uses ACP v1 on stdio. `--coding` is optional. Keep stdin open through the
final response, use an absolute project directory and test with isolated state.
The editor’s `effort` option uses the same values as the CLI’s `--effort`.

| Command | Fields |
|---|---|
| `server` | `server`, `source`, `configured`, `default`. Changing the address affects the next login. |
| `status` | `version`, `signed_in`, `server`, `server_source`, `model`, `model_reachable`, `spotify_linked`, `vad_cached` |
| `-p` | `command` is `print`, with `reply`, `server`, `outcome`, `tool_outcomes` and runner `checks`. Use `--read-only` for review |
| `spotify status` | `configured`, `linked`. Keep the one-use URL from `spotify login` private. |
| `wake status` | `available`, plus `phrases` and `vad` when the server responds |
| `update` | `updated` and `build` report the installed release. A source checkout returns `instruction` instead. |
| `uninstall` | `instruction` holds the shell command. `kept` lists the folders with chats, settings and the voice detection model, which it never deletes. The old `--purge-state` exits 2 and removes nothing. |
| `logout` | `signed_out`, `server`, `revoked` |
| `trust` | `folders`, `removed` |
| `usage` | `server`, `tier`, `paused`, `five_hours`, `week`, `upload`, `download` |

Read `run-silent` first: it says which commands are safe to run and which act on the owner's setup.
This skill is about reading what a command answers.

## Host agent format

Add `--agent` (or `--agent-format`) before or after the command, or set `JARVIS_AGENT_FORMAT=1` once
for every command. The answer is then exactly one line of JSON on stdout, nothing else, even when the
command fails, its arguments are wrong, or it crashes. Never parse the text a person sees: its wording,
alignment and colour change freely.

```sh
uv run jarvisctl doctor --agent --no-service
JARVIS_AGENT_FORMAT=1 uv run jarvisctl tools
```

Every answer has:

| Key | Meaning |
|---|---|
| `command` | the command that ran (`status` when none was named; `null` when argparse could not tell) |
| `ok` | `true` when `exit` is 0 |
| `exit` | the exit code, also the process's: 0 done, 1 failed (a failed check, a crash), 2 refused (bad arguments, an interactive command, a setting that needs a value), 127 (no JSON then: the program is damaged or of other sources, and the error names the repair) |

and then either the command's own keys or, for a command without them, `output` and `errors`: its
stdout and stderr lines, colour removed. A crash puts its traceback in `errors`.

| Command | Own keys |
|---|---|
| `status` | `state`, `paused`, `model`, `running`, `profile`, and `switching_to` while the voice service has not followed a switch (as `jarvisctl status --json`). In local mode `--performance` adds `performance` with the last request’s timings, cache and drafting figures, context and machine memory. Missing metrics are null. |
| `doctor` | `checks` (each `status` `ok` or `fail`, `what`, `fix`), `notes`, `summary` |
| `tools` | `tools` (each `name`, `setting`, `state`, `shipped`, `changed`, `description` in full); after `tools NAME SETTING`, `tool` |
| `migrate-paths` | `dry_run`, `copied`, `skipped`, `host_config_dir`, `host_state_dir`, `host_cache_dir`. Preview with `--dry-run`. |
| `profile` | `profile` (where the voice service runs), `switching_to` (only while it has not followed), `chosen` (the saved choice); `profile sandbox` and `profile live` switch it |
| `speed` | `speech_speed` |
| `voice` | `voice`, `voices` (catalogue entries with `id`, `accent`, `gender`, `grade`, `about`, `current`), including configured RVC voices |
| `archive` | `path`, `transcripts`, `user_recordings`, `jarvis_recordings` |
| `memory` | `count`, `memories` (each `id`, `text`, `topics`, `saved`, `changed`, `used` as UTC times, `outside`); after `memory forget ID... --yes` (without `--yes` it answers `exit` 2), `forgotten` and `count`; after `memory correct ID TEXT` (`--topics WORDS` for new words to find it by), `corrected` |
| `language` | `heard` (each `code`, `name`, `engine_hears` true, false or null when Jarvis cannot tell), `spoken` (each `code`, `name`), `engine` (`engine`, `model`, `languages` or null, `source`); after `language add\|remove CODE`, also `changed`. A refused language answers `exit` 2 with the reason in `errors` |
| `say` | `wav`, `timings` (null without `--timings`), `voice`, `speed`, `duration_s`, `words` |
| `uninstall` | `recorded`, `units`, `remove` (each `path`, `what`), `keep` (each `path`, `why`), `notes`, `done`, `stopped`, `removed`, `failed` (each `what`, `why`); given also when it refuses: without `--yes` it removes nothing and answers `exit` 2, so an agent reads what would go first |
| `plugins` | `marketplaces` (each `source`, `downloaded`, `name`, `commit`, `date`, `refused`, and `plugins` with `name`, `description`, `enabled`, `skills`, `ignored`); after `plugins review`, `reviews` (each `name`, `state` `current`, `held` or `failed`, `installed`, and for a held one `waiting`, `first_seen`, `eligible`, `files`, `skill_files`, `new_sources`, `diff`, `market_diff`, `diff_cut`, `accepted`, and `refused` when `--accept COMMIT` (the id `waiting`, at least its first 32 characters) was not taken; `installed` is empty for a plugin repository not downloaded yet; a failed one `error`) |
`forget`, `logs`, `run`, `-p`, `speech-test`, `webchat` and `spotify-login` wait on a person or follow
a live stream: with `--agent` they do nothing and answer `exit` 2. Read the journal with
`journalctl --user -u jarvis -n 100 --no-pager` instead of `jarvisctl logs`.

## What a person sees

Checks and states are one line each, status first in its own column, then what it is about, then
for a failure the fix after an arrow; `jarvisctl doctor` ends with the count and the names of what failed:

```text
ok   config /home/user/.config/jarvis-host/config.toml
FAIL Strata server (unreachable)  -> jarvisctl start
ok   Spotify login (40 days left)
note Spotify login lacks playlist-read-private: run `jarvisctl spotify-login` once to …
12 checks, 1 failed: Strata server (unreachable)
```

Colour marks the status word only, and only on a terminal: never in a pipe, with `NO_COLOR` set,
with `TERM=dumb`, or in the agent format.

The live log in `jarvisctl` and `jarvisctl logs` shows local timestamps, service and severity tags, and
indented multiline messages. It follows the same terminal colour rules. Routine successful model
checks are hidden from the view and can still be read with `journalctl`.

## Changing what a command prints

- Write check, note and closing lines with `jarvis.cliout` (`check`, `note`, `summary`), never with
  hand-made padding or escape codes, so both formats stay in step.
- The terminal client's answers are in `cli-rs/src/`; test both formats in `cli-rs/tests/cli.rs`.
- A host command whose answer an agent acts on gets its own keys: add a function to `AGENT_FIELDS` in
  `packages/jarvis-host/src/jarvis_host/cli/entry.py` returning them, and keep existing keys stable (add, never rename). A new
  interactive command goes in `INTERACTIVE`.
- Test both formats in `tests/test_cli_agent.py` (agent keys, one line) and `tests/test_cli.py` (the
  lines people read); `tests/test_cliout.py` covers the module itself.
- Update the command table in `README.md` and this skill's tables, then run the affected tests, `uv run .lint/check.sh` and `uv run python tools/check_docs.py`.

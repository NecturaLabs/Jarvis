# ADR: How Jarvis installs and updates from a release branch

**Status:** accepted (2026-11-26); amended 2026-12-03 (below): uninstall removes what install and setup recorded; amended 2026-12-22 (below): updates follow `dev`, and uninstall deletes no settings, data or models; amended by [ADR 0077](0077-builds-of-the-rust-programs.md): an update brings checked builds of the Rust programs
**Date:** 2026-11-26

## Context and problem statement

Jarvis needs native audio tools, a local Strata model and several downloadable voice assets.
The voice service runs from a Git checkout's `.venv`. Replacing that environment while Jarvis
is answering can interrupt a request. A checkout may also contain a user's changes.

## Decision outcome

Ship a Bash installer with the release branch. The installer checks prerequisites, uses system
Python with the uv lockfile, verifies the model assets it downloads by size and SHA-256, and asks
for a Strata run config only if it cannot reuse or find one. Omarchy packages, Strata and Voxtype
models follow their own setup procedures; since [ADR 0032](0032-jarvis-keeps-strata-current.md),
`jarvis doctor` and `jarvis update` keep a local Strata current. Starting user services requires an explicit flag.

The headless browser is part of Jarvis, not an option (the owner's decision): the installer stops
without agent-browser, printing how to get it, and has it download its own Chrome into the home
folder (`agent-browser install`, never `--with-deps`, which needs root). While the browser is
switched on, `jarvis doctor` fails a missing agent-browser or Chrome, so an update to a release that
needs it rolls back on a PC without it.

Follow `main` by default. A checkout on a different release branch can select it in `[update]`.
Fetch only that branch from the checkout's configured upstream and require a clean fast-forward.
The daily user timer is opt-in. A process lock serializes update attempts. An apply holds the
mode and request locks while it changes code, dependencies and generated service files. An
active voice request, including capture or playback, defers the update. A running Strata service
keeps its model loaded when its settings stay the same.

Amendment (2026-12-23): an update never starts what was stopped, the model above all. The voice unit
wants the model server, so with the server off the voice service and its speech process are started
together with `--job-mode=ignore-requirements`: systemd then keeps their order and leaves the server
off. The update waits only for the services that ran before, and a rollback follows the same rule. The speech
process is the one exception: the voice service needs it, so it runs after an update of a running voice service
also when it was off before.
A restart of the voice service for a changed setting does the same (`services.voice_job`). `jarvisctl
start` and `jarvisctl restart` do start the model server: that is what they are asked for.

The opposite holds as well: what ran before runs again, or the update fails. What ran is noted once, before the
first step that stops a service, because a model server that does not come back after Strata's own update looks
like one the user turned off. The step for Jarvis tries it again on the new version, and with nothing new for
Jarvis it is tried once more on its own. If it still does not answer, the update names it and exits 1, never 0 or
the 75 of an update that was put off. Each service is tried by itself: a model server that cannot start, or a speech
process that cannot restart, does not keep the voice service down. A service that ran after Strata's step, whether Strata installed something or not, and
that somebody stops before the next step, stays off: getting the Rust programs ready can take an hour. One that
Strata's step could not bring back is tried again, and a stop of it in that time cannot be told apart. One that it did
bring back and that somebody stops while the update still waits for its answer stays off. The same holds while
Jarvis's own step runs, which leaves the model server running: a server that is `inactive` then was stopped by somebody
and stays off, also when the update goes back. A `failed` one is started again.

The last try takes the lock of the mode. While another command holds that lock nothing is started, and the update still
names what is off.

SIGTERM, which systemd sends to the timer's job when it is stopped, does what Ctrl+C does: what was stopped is
started again, or the update is undone. An interrupt during that undo still brings back what ran. The job has 30
minutes for it (`TimeoutStopSec`): the limit that a system sets for all units can be two seconds, and what it ends stays
off. Each `jarvisctl update --apply` renews a job that an older version wrote. A stop on purpose does not leave the job
failed.

Rollback restores the old commit with `git reset --keep`, synchronizes its locked environment,
and restores generated service files and prior running services. A failed sync of the old
environment does not stop that: each service that ran is still started, and the result and the audit
record both failures. This covers a failed sync,
essential local checks and failed service startup. Concurrent checkout edits can prevent rollback of the checkout, but not of the services: an update that stopped
before it moved HEAD or wrote a generated file (a merge an edit blocked) only brings the stopped services back.
A power loss or forced kill can leave an incomplete update. `jarvis doctor` reports the most
recent recorded result, and the old commit remains in the local Git history.

## Release trust

The installer trusts the HTTPS origin of the downloaded script and its public clone. The updater
trusts the configured Git remote and the user's Git transport configuration. Git checks object
integrity and Jarvis checks ancestry. `uv sync --locked` requires the tracked lockfile and uses its
artifact hashes. Jarvis checks the release pins of the model files it fetches itself. Its update
health check does a read-only Strata probe and checks the running voice service's control socket
when those services are expected to be up. It does not generate test tokens or play test audio.

Jarvis does not yet require valid SSH commit signatures. An allowed-signers file read from the
incoming commit could be replaced by that same commit. A key policy taken from the currently
trusted install could authenticate later updates, but the initial bootstrap, which keys can sign
a release, key rotation and the policy for merge commits need an owner decision. Fast-forward
checks alone do not protect against an authorized writer or a compromised upstream.

## Alternatives

A wheel or single binary would simplify downloads but would need a separate release and rollback
process, and still needs Strata, Voxtype and the user units. Unattended system packages or third-party
model selection would put hardware and privilege choices in the installer. Default-on updates
would let a new installation change code and restart without a separate choice.

## Owner decisions

- Confirm `main` as the default release branch.
- Confirm automatic updates start off.
- Confirm whether the release needs a maintained SSH signer policy and how users bootstrap it.
- Confirm `${XDG_STATE_HOME:-$HOME/.local/state}/jarvis/checkout` for the checkout and adjacent
  `jarvis/models` for new installations.

## Amendment (2026-12-03): uninstall removes what install and setup recorded

The owner asked for installing and removing Jarvis to be as easy as can be (#118). `jarvis uninstall`
stops and disables Jarvis's user units, then removes their files, the `.venv` the installer synced and
the `jarvis` link it made in `~/.local/bin` (the installer now makes that link, where no file of the name
is, so a fresh install needs no path). What goes is what an install record lists: `jarvis setup` records
the units it writes and a model folder it had to make, `jarvis update --auto on` the timer, and the
installer (through `jarvis setup --from-installer`) its environment and link. The record is a private
file in the state folder; one that is not the owner's own private file is not trusted. Units are named
there, never matched by pattern, and only Jarvis's own unit names are acted on. An install from before
the record goes by those unit names and the installer's default checkout, each printed before it goes,
and keeps a `jarvis` link nothing recorded.

The owner's data stays by default, because removing it cannot be undone: the config, the state
(memory, transcripts, the audit log, keys) and the model files each go only with their own flag, and a
model folder that is not Jarvis's own loses only Jarvis's folders in it. The source checkout, the
workspace, Strata and its model, the speech, RVC and Azure models the config names by path and
Voxtype's settings are never touched. It prints everything first and asks for a typed `yes` at a
terminal, or takes `--yes`; this is a command-line question to the owner, not a confirmation inside
Jarvis's tools, so [ADR 0041](0041-nothing-asks-before-an-action.md) does not apply. A unit that does not
stop leaves everything in place, and a second run changes nothing.

Alternatives: removing by the known names only would also remove a unit or link someone else made under
the same name; a package manager would need the separate release process this record rejected.

## Amendment (2026-12-23): an update that is cut short is finished by the next

An update can end without a chance to undo itself, by a power cut or a kill. Before it stops the first service it
writes a note to the state folder with all that undoing takes, and it deletes the note at the end. The next
`jarvisctl update --apply`, the timer's too, finds the note and makes the same update again, or goes back if it
fails. It needs no network for that. The program of the old version does this, for the checkout may be of the new
one while the Python environment is not. A checkout that somebody moved meanwhile is left at its commit, and the
environment, the programs and the services are brought to that.

What the update had stopped starts again, unless `jarvisctl stop` was run or the PC started since. Files that Git had
half written are put back when they are part of the other version, and any other edit stops the update as before.
Git's own lock files are deleted only when they are older than the PC's last start.

`jarvisctl uninstall` does nothing while an update runs, which would make again what goes.

## Amendment (2026-12-23): a unit is Jarvis's by what it says of itself

Somebody may have a service of their own with one of Jarvis's names. Every version of Jarvis wrote the same
`Description=` line into a unit, so the file of an older version is known by it as well. `jarvisctl setup` and `jarvisctl
update --auto on` or `off` name a file without that line and change nothing: the user moves it away first. An
update leaves a job without it as it is and goes on. `jarvisctl uninstall` without an install record leaves such a unit
alone and says so. With a record it goes by the record.

An edited `Description=` makes a unit of Jarvis count as somebody's own. A drop-in changes a unit without that.

## Amendment (2026-12-22): updates follow `dev`

Releases are cut from `dev`, and `main` is not used (the owner's decision), so `update.branch` and the
installer default to `dev`. A config file that sets `update.branch` keeps its value. An install that chose
`main` saved no value, since it was the default then, so it has to name it again. A checkout on another
branch is refused as before: `jarvisctl update` says which branch is configured and leaves the switch to you.

## Amendment (2026-12-22): uninstall deletes no settings, data or models

The owner decided that `uninstall` never deletes their settings, data or models. `jarvisctl forget` stays the
command that deletes what Jarvis keeps about its user, when they ask for it. The options
`--remove-config`, `--remove-data` and `--remove-models` are gone, with the code behind them. `jarvisctl
uninstall` removes the units, the environment and the command link, and its last lines say where the
settings, the data and the models are, for a person to delete by hand. Somebody who still gives one of the
options is told so in a sentence, with exit 2, and nothing is removed: a script written for an earlier release
must not half succeed.

The terminal client follows the same rule: `jarvis uninstall` has no `--purge-state` any more. The launcher
refuses it itself, since the client it starts may be an older build that still deletes.

Alternative: deleting only files that Jarvis downloaded or wrote, by name. A list of names can be wrong or old,
and what it deletes cannot be had back.

The environment is no exception (2026-12-23). It was deleted as a folder, with any file of the user's in it. Now
uninstall looks through all of it first. A file is Jarvis's when a package lists it in its `RECORD`, when Python compiled
it (`.pyc`) or when it is one of the few that `uv` makes itself. With any other file or link, or with something that cannot
be read, the environment stays and so does the install record, for a second run. Only the files that were
recognised are deleted, one by one, and then the folders that are empty.

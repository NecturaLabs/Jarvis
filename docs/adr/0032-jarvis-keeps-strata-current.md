# ADR: Jarvis keeps the local Strata current

**Status:** accepted (2026-11-29); amended 2026-12-23 (below): a version with a model of the user in it stays
**Date:** 2026-11-29
**Amends:** [ADR 0019](0019-install-and-update.md)

## Context and problem statement

ADR 0019 left Strata to its own setup procedure, so a local Strata stayed on whatever version was
installed. Fixes Jarvis relies on then never arrived: Strata before 0.2.22 decoded a request that
names no sampling greedily when its engine drafts with MTP. Strata keeps every engine it has
installed and the Control before the one in use, so old versions also pile up on disk, several
gigabytes each.

## Decision outcome

`jarvis doctor` asks Strata whether its engine or Control is behind (`strata update --check
--json`, which reads only Strata's signed update feed) and warns with the versions when it is. The doctor on a backend-only machine asks too; a remote client has no local Strata to ask about.

`jarvis update --apply`, and so the daily timer once the owner turns it on, runs `strata update --yes
--json` before Jarvis's own update, then removes the old versions. `jarvis update` without `--apply`
only says whether Strata is behind. The update:

- runs only while no request is being answered (the mode and request locks, as for Jarvis's own
  update); a busy Jarvis defers it;
- checks the model of the test start against the free memory first (ADR 0029): before anything stops,
  and again once the services are down, right before Strata starts. A model that does not fit
  (`strata.allow_low_ram` off) holds the update off: it is audited (`ram_refused` from `strata update`, and
  `strata-update` as `waiting`), said once on stderr, and noted by `jarvis doctor`; Jarvis's own update goes
  ahead. The check cannot run between Strata's download and its test start, which are one command;
- stops the voice and Strata services while Strata installs, and starts again only those that
  were running, each on its own (a failed Strata start does not skip the voice start). The update counts
  only once the model server answers (the same `ready` check Jarvis's own update ends with), because a start
  the unit's memory check skips still exits 0; if it does not answer, the old versions stay and the
  failure is audited as `strata-update` `not running`;
- lets Strata test-start the new engine with a copy of Jarvis's served profile, so the test keeps
  Jarvis's VRAM reserve beside a running game; the copy writes no learned expert profile;
- rewrites the served profile afterwards, because Strata's run configs name versioned folders.
  Jarvis maps a path into a version that is gone to the version in use, and never edits Strata's
  own run configs.

Removal goes through `strata components remove`, which refuses the engine in use, a running engine
and a pinned choice; Jarvis also keeps the newest engine of each family. An engine Strata installed
without a full test start keeps the engine before it, which Strata falls back to if the new one
fails; Jarvis remembers such an engine (`strata-unproven.json` in its state folder) across applies until
a later apply finds it running. Old Control folders are deleted when no process runs from them. Before
it removes any engine or Control folder, Jarvis reads the run configs of both modes
(`strata.run_config` and `strata.coding_run_config`): a folder that one still names a file in, which the
Control or engine in use does not have, stays, and Jarvis says so. A failed Strata update is
reported and audited (`strata-update`) and leaves Jarvis's own update in place.

Nothing runs for a Strata on another machine (`strata.mode = "remote"`) or a PC without a Strata
install.

## Amendment (2026-12-23): a version with a model of the user in it stays

An old engine or Control folder that holds a model file (`.gguf`, `.safetensors`, `.onnx`, `.bin` and the like)
stays, whether a run config names the file or not, and Jarvis says so. Control comes with a few small files of
those kinds, so a file that the Control in use has at the same place does not count. A folder that cannot be
read to the end stays, too. The cost is an old version left on disk when Strata stops shipping such a file.

## Amendment (2026-12-23): with the model server off, a newer Strata waits

`strata update` loads the model to test the new engine. An update starts nothing that was stopped, so with
the model server off it installs no newer Strata, says so (audited as `strata-update` `server off`)
and leaves it to a later apply. `jarvisctl update` without `--apply` says that it waits, and so does `jarvisctl
doctor` while the server is off.
The cost is that a Strata whose server is always off stays old. A server that ran and does not come back after
Strata's update is tried again, and fails the whole update when it stays away ([ADR 0019](0019-install-and-update.md)).

## Trust

Jarvis trusts Strata's own update channel: its feed is signed and Strata verifies the packages it
downloads. `jarvis doctor` and `jarvis update` contact that feed on GitHub releases; they send
nothing of Jarvis's.

## Alternatives

Leaving updates to the owner kept known bugs in place. A separate Strata timer would download and
restart on a schedule the owner did not choose; `jarvis update --auto` already is that choice.
Deleting old engines by hand-written rules would bypass Strata's own check of what is still in use.

# ADR: Refuse to start or load the model when the memory available would be left below a margin

**Status:** accepted (2026-11-26)
**Date:** 2026-11-26

## Context and problem statement

Strata reads the model's experts into RAM when it loads (about 39 GB for the model on the reference
machine, locked in part for the GPU while `strata.keep_in_ram` is on). Nothing in Jarvis checked that the
load fits beside what already runs. With a game running and 13 to 20 GB of RAM available, the model server
was started, the kernel failed page allocations, and the game's process died. Jarvis runs beside games by
design (AGENTS.md), so a load that takes a running program's memory is a defect in Jarvis, not in the game.

Several paths start or load the model: `jarvis start`, `jarvis restart`, the voice service pulling the unit
in, a switch of modes that restarts the server, `jarvis update`, the load at `jarvis run`, and the wake word
or a request loading it again after an unload. Which of them are guarded, and how?

## Considered options

1. Check only in the commands (`start`, `restart`).
2. Check only in the systemd unit (`ExecCondition=`).
3. Check in both, and in the client that asks the server to load.
4. Cap the unit's memory harder (`MemoryMax`) and let the kernel kill the server instead.

## Decision outcome

Chosen option 3.

- **The number.** The need is the size of the model file the profile serves (`--native`); Strata's log
  says "about 39 GB". The file size is an estimate, not Strata's figure: on the reference
  machine the loaded server's cgroup holds 35.6 GiB of anonymous memory against a 36.5 GiB file, and the
  second part of a split model (`--ple-gguf`) is not counted. A planned RAM figure from Strata would replace it; a long context,
  `strata.kv_resident` or the picture reader can outgrow it. What is available is `MemAvailable` from `/proc/meminfo`: free memory plus
  the page cache the kernel can reclaim, as the kernel counts it. A load is refused when
  `available - need < strata.min_free_ram_mib`. A file size or meminfo that cannot be read blocks nothing.
- **A restart gives memory back.** A running server holds its loaded model, which `MemAvailable` leaves out.
  Where Jarvis stops the server first (`restart`, a mode switch, `doctor`), the anonymous memory of the
  unit's cgroup (`memory.stat`, `anon`) is added to what is available. The unit's own check runs after the
  stop, so it needs no credit.
- **The margin is 4 GiB** (`strata.min_free_ram_mib`). It covers what the file size does not: the context,
  the picture reader and pinned context RAM, the desktop and a game's growth during the load, and it keeps the
  load out of the kernel's emergency reserve, where page allocations fail. It is a setting because the right
  figure depends on the engine and the PC. The defect's case (13 to 20 GB available against a 36.5 GiB file)
  is refused at any margin.
- **The override is a config key**, `strata.allow_low_ram`, not a command-line flag: the unit's check reads the
  config when it runs, and a flag on `jarvis start` could not reach it. The owner sets it, starts, and turns it
  off again.
- **What counts as already loaded.**
  - The client guard and `doctor` add what the server's cgroup holds, as the restart paths do.
  - The client asks nothing while a load of its own waits for its answer or the server lists the model as
    loaded: the model's memory is then already out of `MemAvailable`, and refusing would be wrong.
  - The credit is added also for a running server that lists the model as unloaded: Strata lists a load that
    another process began as unloaded too, so that load's growing memory cannot be told apart from an idle
    server's. An idle server's anonymous memory was not measured; a few hundred MiB is an estimate, and the
    margin is meant to absorb it.
- **Where it is guarded.** `jarvis start` and `jarvis restart` (and the backend's) print the reason, change
  nothing and exit 1. The unit has `ExecCondition=python -I -m jarvis.ramguard --config … --profile …`, which reads
  the config and the profile at run time (the profile is what the mode in force serves) and exits 75, so every
  other way of starting the unit is covered too: the start is skipped, not failed. Because `systemctl start`
  then says 0 with the server stopped, `jarvis start` and `jarvis restart` look again afterwards and, when
  the unit is not running and the load still would not fit, print the reason and exit 1. A switch of modes leaves the running server alone and says
  why. The client (`StrataModel.load`, `warm`, and a request that must load the model) refuses before
  asking the server, which covers the load at `jarvis run`, the wake word after an unload, and a request that
  would let the server load lazily, and one that finds the server down beside too little memory (its unit's
  check refused the start) answers with the reason and says to run `jarvis start`.
- **`jarvis update`** makes the check before it restarts the server: a refusal keeps the server running what
  it loaded, skips only that restart and prints the reason; the rest of the update goes ahead, and
  `jarvis restart` reloads when there is room.
- **`jarvis doctor`** shows the check; the update's health check only notes it.
- **Audit.** A refusal in the commands, the unit, the switch, the client and the update is audited as
  `ram_refused` with where, the need, what was available (with the credit a stopping server gives back,
  `credit`), the margin and the model file. A start the unit skipped after the command's own check passed is
  audited twice, once by each.
- **The unit's check.** It runs as `python -I -m jarvis.ramguard` (isolated: no current-directory or
  environment path; checked against the venv's editable install, which it still finds), and it is an
  `ExecCondition=`, not an `ExecStartPre=`. Tested with transient user units: an `ExecStartPre=` that exits
  75 under `Restart=on-failure` is retried five times into `start-limit-hit` and leaves the unit `failed`
  (`RestartPreventExitStatus=75` does not stop that, as it applies to the main process), while an
  `ExecCondition=` that exits 75 skips the start: `systemctl start` exits 0, there are no restarts, the unit
  stays `inactive` and the journal says "Skipped due to 'exec-condition'" with the check's reason. So a
  refused start is not retried, and the reason is in the journal. An `ExecCondition=` that exits 1 to 254
  skips the start, so a check that crashes (a Python traceback exits 1, a venv that moved exits 203) would
  also skip it quietly and leave the server stopped. The check therefore **fails open**, twice. `main` catches
  every exception and `SystemExit` (a config that is a folder or not UTF-8, a profile with `"args": 5`, bad
  arguments), says on stderr that the memory check could not run and exits 0. And the command is wrapped:
  `/bin/sh -c '"$@"; [ $? -eq 75 ] && exit 75; exit 0' sh python -I -m jarvis.ramguard …`, so that only the
  check's own 75 skips the start and anything else, a missing interpreter (203) included, lets the server
  start. Tested through systemd with a stand-in check: 75 skipped
  the start; 0, 1, 2, 255 and a program that is not there started it.
- **`jarvis start` and `jarvis restart` never report a stopped server as started.** After a `systemctl` that
  says 0, a model server that is not running is a failure: "the model server did not start; see jarvis
  doctor and journalctl", with the memory reason when the load would not fit. That covers a skipped unit
  whatever the cause (the memory check, a model file that is not there), on a backend too.
- **A refused switch writes nothing.** The switch makes the check before it writes the server's files, so a
  refusal leaves their times alone and nothing later sees them as newer than the server.
- **Option 4 rejected:** `MemoryMax` ends a server that already took the memory, after the other program
  lacked it.

## Consequences

- With a game that holds more than about 19 GiB beside the 36.5 GiB model on a 64 GB PC, the model does not
  load until the game is closed or `allow_low_ram` is set. That is the intended trade.
- A refused unit start is skipped: there are no retries and the unit is not `failed`, so it counts nothing
  against the start limit. Nothing starts it again when memory frees: the owner runs `jarvis start`.
  Something that asks systemd to start the unit without the CLI (the voice service's `Wants=`, `jarvis
  update`) gets success and a stopped server; the voice client then says why and to run `jarvis start`.
- `MemAvailable` is an estimate, and the file size is not the engine's whole footprint; the margin absorbs
  the difference, and a model whose engine uses much more than its file needs a larger one.
- An update that rolls back puts the old unit text back, which has no memory check (the check belongs to the
  new version), and restarts the server to read the old files: a model the server held before the update, so
  it is not checked again.
- Strata's own load is not touched: a load started outside Jarvis (`strata` run by hand) is not guarded.
- Amended 2026-11-29: with `strata.resident_experts` Strata runs in its resident mode and keeps in RAM only the
  experts that fit with `min_free_ram_mib` left free (`--ram-keep-gib`), reading the rest from the file. The
  file size is then not the need: the check refuses only when the margin itself is not free, and the game
  case above loads, slower, instead of waiting.

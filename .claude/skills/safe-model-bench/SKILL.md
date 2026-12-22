---
name: safe-model-bench
description: How an agent benchmarks a model on a second Strata server beside the owner's loaded one without getting the owner's session killed - a room check first, its own systemd slice and scope with MemoryMax, its own data folder and port, the model files' page cache dropped before the load, a pressure watchdog, one GPU job at a time and a recorded unit to stop. Use before starting any Strata that is not the owner's jarvis-strata unit, for router, register or latency benchmarks of another model or quantisation.
---

# Benchmark safely on a second Strata

Loading a large model page-locks tens of GiB. Started in the wrong place it got the owner's terminal killed by
systemd-oomd more than once, and a run config written under a memory cap sized the model for a tiny machine
(`docs/models.md`, "To set it up"; `docs/configuration.md`, "What the two units set"). The owner's own
`jarvis-strata` unit and loaded model are never touched.

1. **Is there room at all?** Read `MemAvailable` (`grep MemAvailable /proc/meminfo`) and `jarvisctl status`. The
   second model's files plus `strata.min_free_ram_mib` (4096) must fit in what is free, with the owner's model still
   loaded, and the GPU must have its VRAM free. If not, stop and report: freeing the owner's model is their call.
2. **One GPU job at a time.** Take the machine's lock for GPU work (the maintainer's PC has a `heavy-job`
   wrapper: `JOB_SLOTS=1 heavy-job.sh --name gpu -- <command>`; elsewhere `flock` on one agreed lock file). If
   another job holds it, wait or report; never run two.
3. **Its own place.** A scratch folder per run, and in it a Strata data folder: run every `strata` command with
   `STRATA_DATA_DIR=<scratch>/strata XDG_DATA_HOME=<scratch>` (model files may be read in place with
   `--gguf-dir`), so nothing lands under `~/.local/share` or in the owner's Strata folder. Install with
   `strata install -- --family F --model M --vision cpu --yes --no-start` *outside* any memory limit, since
   Strata reads the limit as the machine's RAM. A port that is not `strata.port`, bound to `127.0.0.1`, and an API
   key in a file of mode 0600 in the scratch folder.
4. **Drop the file cache, then start in its own slice.** Before the load, ask the kernel to forget the model
   files' pages (`os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)` on each file, no sudo). Start the server
   as a transient unit in a slice of its own, never `app.slice`, with a memory cap and a name you record:

   ```sh
   systemd-run --user --slice=jarvis-bench.slice --unit=jarvis-bench-<id> \
     -p MemoryMax=<the files' size + 6G> -p MemorySwapMax=0 -p CPUWeight=50 \
     --setenv=STRATA_DATA_DIR=<scratch>/strata --setenv=XDG_DATA_HOME=<scratch> \
     strata launch --family F --model M
   ```

   The slice keeps the load's reclaim out of the memory pressure oomd watches for the apps; `MemoryMax` bounds
   the server. A `MemoryMax` alone does not stop a pressure kill, which is why the slice matters.
5. **Watch while it loads.** Run a watchdog beside it that reads the pressure of the apps' slice
   (`/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service/app.slice/memory.pressure`, the `some avg10`
   figure) every second and runs `systemctl --user stop jarvis-bench-<id>` when it passes 25. Record the watchdog's
   PID when you start it.
6. **Run the benchmark** (`tools/router_bench.py`, `tools/register_bench.py` or `tools/first_audio.py`) at the
   scratch port with `--key-file`; they start and load nothing themselves. Keep Jarvis silent
   (`PIPEWIRE_REMOTE=/nonexistent PULSE_SERVER=unix:/nonexistent`).
7. **Stop what you started, by the recorded name.** `systemctl --user stop jarvis-bench-<id>` ends the server and
   every process it started (its `strata_control.runtime` host included); stop the watchdog by its PID; never
   `pkill` or stop anything by name or pattern. Check the owner's `jarvis-strata` is still active and its model
   loaded, `MemAvailable` is back where it was, and remove the scratch folder you made.

Done when the numbers are written to `docs/models.md` (or the report) with the machine, versions and date; the
bench unit and watchdog are gone; the owner's unit and model are as they were; and the report says which memory
and pressure figures the run saw.

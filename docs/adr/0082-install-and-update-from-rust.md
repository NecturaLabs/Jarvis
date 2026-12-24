# ADR: Install, update and remove Jarvis from Rust, and never start what was stopped

**Status:** proposed
**Date:** 2026-12-23
**Amends:** [ADR 0019](0019-install-and-update.md), [ADR 0032](0032-jarvis-keeps-strata-current.md)

## Context and problem statement

`jarvisctl` moves to Rust ([ADR 0081](0081-one-definition-of-the-settings.md) began with the settings). What it does
to a computer is the part where a mistake costs most: it writes systemd units, restarts a model of tens of
gigabytes, moves a checkout forward and deletes an environment. Python did this in one process that replaces its own
code while it runs.

Two faults showed on the way. An update loaded a model that was off, because the voice unit wants the model server.
And an uninstall deleted files that a user had put into the Python environment.

## Considered options

1. One library, `host-rs/services`, held to Python by recorded cases until Python's side goes.
2. A new design of the commands, without a comparison.
3. Python keeps these commands, and only the others move.

## Decision outcome

Chosen option: 1. With option 2 nobody could say what had changed on a user's computer. With option 3 Python stays
installed for the commands that are needed least often and matter most when they are.

- **What was stopped stays stopped.** An update, one that is undone and one of Strata start only what ran before, the model
  above all. With the server off the voice service starts with `--job-mode=ignore-requirements`, and a newer Strata
  waits, because its test loads the model. A changed setting restarts the voice
  service by the same rule. `jarvisctl start` and `restart` do start the model: that is what they are asked for.
- **What ran comes back, or is named.** What runs is noted before a step stops anything, and what a step started is waited
  for. What does not answer is tried once more at the end, whatever ended the update. If it still does not, the
  update says which service it is and ends with 1. A service that somebody stopped between the steps stays
  off, and so does a model server that somebody stops while Jarvis itself is updated.
- **The words, units and limits are shared** in `contracts/services.json` and `contracts/updates.json`. The cases in
  `contracts/cases/` hold both languages to the same calls, words, exit codes and files. Those of an update run Git for
  real on a made-up checkout.
- **An update runs from the build in use**, which stays until the new version has proved itself. The new version checks
  itself: its own program is asked for its health, never the old one.
- **A stop puts things back.** Ctrl+C, a closed terminal and a stop of the timer's job end the program that runs, and
  the update goes back and ends with 130, which is no failure of the job. What puts things back is not ended by a
  second Ctrl+C. A signal that was ignored at the start, as with `nohup`, stays so.
- **A program is told to end before it is killed.** Git takes its locks away then. Killed, it leaves them, and the checkout
  could not go back.
- **An uninstall deletes only what came with Jarvis.** It never deletes settings, data or models.
- **A user's own service is not touched.** A unit is Jarvis's when it has the `Description=` line that every version of
  Jarvis wrote. `setup` and the switch of the daily update refuse, and name, a file of that name without it.

## Consequences

- **Good:** the comparison found faults in Python, too, which are fixed there as well.
- **Bad:** two copies until Python's is removed (it is, see the last amendment). A Strata whose server is always off stays old.
- An edit of the checkout during an update still keeps it from going back, as before, and the voice service then stays
  off until the user has looked at it.

## Amendment (2026-12-23): the program answers every line

Until now `jarvis-ctl` handed a line to Python whenever it was not certain to answer as Python would. That kept both
alike while the commands moved, but it needs all of Python's `jarvisctl` for good.

- **The program answers every line of `jarvisctl`**, or says why it cannot and does not end with 0. Its process becomes
  Python's only for what is written in Python: the voice (`run`, `speech`, `say`, `speech-test`), `-p`, and
  `webchat serve` with `start = "python"`.
- **A program of other sources than the checkout's does not guess.** It names the command that repairs it and ends with 127.
  `doctor` and `update` run all the same, because they are how one gets out of that, and Python still starts the services.
- **Refused settings stop no way out.** `uninstall` goes on without them, `stop` stops both services and says that the
  settings are refused, and an update is recorded as refused. `restart` ends with 2 before it stops anything: the voice
  service does not start with such settings, so one that runs would stay off.
- **Where Python stopped with a traceback, the program says a sentence**: a broken log line, a model file that cannot be
  read, a home folder that is missing.

**Good:** a command no longer depends on whether two languages agree. **Bad:** after a `git pull` by hand most
commands wait for `install.sh --programs`. Python's `jarvisctl` is still there for a PC without a program that runs;
removing it is the next step.

## Amendment (2026-12-24): the new version finishes its update in Rust

The version that makes an update asks the new one to write the files of the services, to wait until they answer, and to
see that the Rust programs are there. Until now it started the new Python for that.

- **`jarvis-ctl finish <Python environment> <phase>` does it.** The programs are in place before the new version is asked for
  anything, so the program is there. Python only shows that the services which are still Python load.
- **The old way in stays for one release after 1.0.** An installed Jarvis has the line that it runs in the new Python in
  its own contract. `finish_update` in `jarvis_host.cli` starts the program with the same words, ends it when it is
  told to end, and does nothing else. An update that goes back to such a version reads that version's contract and asks its Python.
- **Up to date means the environment, too.** With no newer commit, `update --apply` asks `uv sync --locked --check`. After a
  pull by hand the answer may be no, and then the update runs from the commit to itself: the same steps, the same note
  for one that is cut short, and what ran runs again. There is no older version to go back to, so a failure says to try again.
- **`health` looks at files, programs and devices**, as before. It asks nothing that runs, and nothing on another computer.
- **The script `jarvisctl` starts nothing in place of its program.** Without one that runs it started Python, and for a damaged
  one Python did `update` and `restart`. Now it says for each cause what mends it, and ends with 127. `install.sh --programs`
  is the way back for all of them but one: a program that others could have written is never started, and the script
  names the `chmod` that ends that. `health` fails for such a checkout, so an update goes back while the old way still works.

## Amendment (2026-12-24): Python reads no command line

`jarvis-ctl` had read a line and then gave it to Python, which read it again with a parser of its own, from the same
contract. Both had to agree on every shortened option and every number.

- **Python gets what was read, not the line.** `python -P -m jarvis_host.cli` takes five forms: `run`, `speech`, `-p` with
  the request, `webchat serve` with its options in full, and `say` or `speech-test` with every argument by its name, as one
  JSON object. Any other line is refused, with what to run instead.
- **`run`, `speech` and `webchat serve` look as they did**, so a program that is behind its checkout still starts the services.
- **`say` and `speech-test` need the program of their checkout**, as every other command does: the names of the arguments
  belong to one version. Until now an older program started them all the same.

## Amendment (2026-12-24): Python's `jarvisctl` is gone

The program answers every line, so nothing asked the commands in Python any more, except their own tests.

- **The commands in Python are deleted**, with what only they used: `setup`, `doctor`, `update`, `uninstall`, the settings,
  the switches, the logs, memory and the plugins' Git. What Python still does for `jarvisctl` stays: the voice, `-p` and
  `webchat serve`. So does `finish_update`, for one release after 1.0.
- **What their tests held is held by the program's tests**: the cases in `contracts/cases/`, which `cargo test` puts to the
  library, and `tests/test_ctl_*.py`, which compare the program with answers recorded from Python before it went
  (`tests/fixtures/jarvisctl/`). A changed answer is recorded anew, and the change of the file is read like code.
- **The services still read what they need in Python**: the settings, the run config of the model server, the state of the
  units and the memory check that the unit of the model server runs before it starts.

**Good:** there is one `jarvisctl`. **Bad:** a comparison no longer finds a mistake that the recorded answers have.

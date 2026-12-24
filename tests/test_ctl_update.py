"""`jarvisctl update` does and says what Python's did, as a whole command.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. The cases of
`own-updates.json` and `stopped-updates.json`, which `test_own_update_cases.py` puts to Python, are
laid out by the same code, with the program in the place of Python's command.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import own_update_cases
import pytest
import services_cases
from ctl_cases import NAMED, pytestmark, without_a_library
from recorded_answers import recorded

from jarvis_host import update
from jarvis_host.cli import entry

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    from recorded_answers import Recorded
    from services_cases import Case

    type Side = Callable[[Path, list[str]], subprocess.CompletedProcess[str]]

__all__ = ["pytestmark", "recorded"]

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "contracts" / "cases"
RECORDED: dict[str, Any] = {
    name: json.loads((CASES / f"{name}.json").read_text(encoding="utf-8"))
    for name in ("own-updates", "stopped-updates")
}
# The doctor's lines are another command. How much memory is free, and that a wait of two minutes
# for the mode is given up early, no user can tell the program: those are the library's tests.
WHOLE = [
    (name, at)
    for name, recorded in RECORDED.items()
    for at, case in enumerate(recorded["cases"])
    if "doctor" not in case["asked"]
    and not any(
        what in json.dumps(case | {"does": {}}) for what in ("free_kib", "meminfo", "/mode.lock")
    )
]
# A shell has a job it puts behind it ignore Ctrl+C, and the suite may be such a job.
HEARS = ("/usr/bin/env", "--default-signal=INT")
# How many threads read for the model server, by the processors of the computer.
THREADS = re.compile(r'(?<=threads\\": )\d+')


def _of_the_checkout(root: Path) -> list[Path]:
    """Give a checkout what the program knows it by, unseen by Git; return what was added.

    `host-rs` is a folder of its own, so that nothing an update does there reaches this checkout.
    """
    sources = [ROOT / "contracts", ROOT / "cli-rs"]
    sources += [path for path in (ROOT / "host-rs").iterdir() if path.name != "target"]
    added = [root / path.relative_to(ROOT) for path in sources]
    for link, source in zip(added, sources, strict=True):
        link.symlink_to(source)
    if (root / ".git/info").is_dir():  # one case has no checkout
        with (root / ".git/info/exclude").open("a", encoding="utf-8") as unseen:
            unseen.write("/contracts\n/cli-rs\n/host-rs\n")
    return added


_lay_sources = _of_the_checkout


def _program(
    home: Path, words: list[str], program: str | Path = NAMED
) -> subprocess.CompletedProcess[str]:
    """Run the program in a home that is laid out, and take away what only it needs."""
    checkout = home / "jarvis"
    added = _lay_sources(checkout)
    try:
        done = subprocess.run(
            [*HEARS, program, "command", checkout / ".venv", *words],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        for link in added:
            shutil.rmtree(link) if link.is_dir() and not link.is_symlink() else link.unlink()
    built = {path.name for path in (checkout / "host-rs").rglob("*")}
    assert built == {"target", "release", "jarvis-ctl"}  # the stand-in for the updated Jarvis
    assert "panicked" not in done.stderr
    return done


def _words(args: argparse.Namespace) -> list[str]:
    words = ["update", *(["--apply"] if args.apply else [])]
    words += [f"--auto={args.auto}"] if args.auto else []
    return words + (["--quiet"] if args.quiet else [])


@pytest.mark.parametrize(("name", "at"), WHOLE)
def test_an_update_does_and_says_what_python_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    at: int,
) -> None:
    case: Case = RECORDED[name]["cases"][at]

    def runs(args: argparse.Namespace, _launch: update.Launch) -> int:
        done = _program(tmp_path, _words(args))
        print(done.stdout, end="")
        print(done.stderr, end="", file=sys.stderr)
        return done.returncode

    monkeypatch.setattr(update, "command", runs)
    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, case, RECORDED[name]["runs"])

    found = {name: does[name] for name in case["does"]}
    found, recorded = (THREADS.sub("0", json.dumps(side)) for side in (found, case["does"]))
    assert json.loads(found) == json.loads(recorded), case["about"]


@pytest.mark.parametrize(("name", "at"), WHOLE[::12])
def test_an_agent_is_told_the_same_in_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    at: int,
) -> None:
    case: Case = RECORDED[name]["cases"][at]
    told: list[str] = []

    def runs(args: argparse.Namespace, _launch: update.Launch) -> int:
        done = _program(tmp_path, ["--agent", *_words(args)])
        assert not done.stderr
        told.append(done.stdout.replace(str(tmp_path), services_cases.HOME))
        return done.returncode

    monkeypatch.setattr(update, "command", runs)
    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, case, RECORDED[name]["runs"])

    recorded = case["does"]
    code = recorded["code"]
    answer = {"command": "update", "ok": code == 0, "exit": code}
    answer |= {
        name: entry.printed_lines(recorded[of])
        for name, of in (("output", "out"), ("errors", "err"))
    }
    assert (told[0].count("\n"), json.loads(told[0])) == (1, answer)
    assert (does["calls"], does["audited"]) == (recorded["calls"], recorded["audited"])


@pytest.mark.parametrize("by", ["0", ""])
def test_only_the_timers_job_is_held_to_what_the_timer_may(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    by: str,
) -> None:
    """The daily update is off here, and the job's `uv` is not there: neither is the user's."""
    monkeypatch.setenv(update.TIMER_ENV, by)
    monkeypatch.setenv(update.UV_ENV, "/nonexistent/uv")

    def runs(args: argparse.Namespace, _launch: update.Launch) -> int:
        done = _program(tmp_path, _words(args))
        print(done.stdout, end="")
        print(done.stderr, end="", file=sys.stderr)
        return done.returncode

    monkeypatch.setattr(update, "command", runs)
    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, BOTH_RAN, {})
    assert {name: does[name] for name in BOTH_RAN["does"]} == BOTH_RAN["does"]


BOTH_RAN: Case = next(c for c in RECORDED["own-updates"]["cases"] if c["about"] == "both ran")


def test_a_program_that_is_replaced_while_it_runs_ends_its_own_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The new version brings other sources and another program, and the old build is gone."""
    program = tmp_path / "builds/old/jarvis-ctl"
    program.parent.mkdir(parents=True)
    shutil.copy(NAMED, program)
    replaces = f"rm -r '{program.parent}' contracts\nmkdir '{program.parent}'\n: >contracts\n"
    replaces += f"echo not a program >'{program}'\n"
    case = BOTH_RAN | {"at": {"uv sync --locked.1": replaces}}

    def runs(args: argparse.Namespace, _launch: update.Launch) -> int:
        done = _program(tmp_path, _words(args), program)
        print(done.stdout, end="")
        print(done.stderr, end="", file=sys.stderr)
        return done.returncode

    monkeypatch.setattr(update, "command", runs)
    does = own_update_cases.answer(tmp_path, monkeypatch, capsys, case, {})

    assert program.read_text(encoding="utf-8") == "not a program\n"
    assert {name: does[name] for name in case["does"]} == case["does"]


REAL = Path(sys.executable).resolve()
# Python as a process of its own, which can be killed. It has to be of the made-up checkout.
PYTHON = """
import sys
from pathlib import Path
home = Path(sys.argv.pop(1))
assert Path(sys.prefix) == home / "jarvis/.venv", sys.prefix
sys.executable = str(home / "jarvis/.venv/bin/python")
from jarvis_host.cli import start
raise SystemExit(start.main(sys.argv[1:]))
"""


def _python(home: Path, words: list[str]) -> subprocess.CompletedProcess[str]:
    environment = home / "jarvis/.venv"
    python = environment / "bin/real"
    python.symlink_to(REAL)
    (environment / "pyvenv.cfg").write_text(f"home = {REAL.parent}\n", encoding="utf-8")
    try:
        return subprocess.run(
            [*HEARS, python, "-P", "-c", PYTHON, home, *words],
            env=dict(os.environ) | {"PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        python.unlink()
        (environment / "pyvenv.cfg").unlink()


NOTE = "state/jarvis-host/update-unfinished.json"
KILLS = "kill -9 $PPID; exit 9"
# Git tells it of each step that the branch takes.
AT_THE_BRANCH = """#!/bin/sh
PATH=/usr/bin:/bin
grep -q ' refs/heads/main$' && [ "$1" = {phase} ] || exit 0
echo >>"{home}/moves"
[ "$(wc -l <"{home}/moves")" = {time} ] || exit 0
read -r _ _ _ program _ </proc/$PPID/stat
kill -9 "$program"
"""
FAILS = {"jarvis-ctl health.1": "exit 1"}
STRATA: Case = next(c for c in RECORDED["own-updates"]["cases"] if c["about"] == "Strata is behind")
KILLED: dict[str, dict[str, Any]] = {
    "the stop of the voice": {"verb": "stop"},
    "the move, before it": {"branch": ("prepared", 1)},
    "the move, after it": {"branch": ("committed", 1)},
    "the environment": {"at": {"uv sync --locked.1": KILLS}},
    "the health": {"at": {"jarvis-ctl health.1": KILLS}},
    "the start of the voice": {"verb": "start"},
    "the services answer": {"at": {"jarvis-ctl ready strata voice.1": KILLS}},
    "the programs": {"at": {"jarvis-ctl programs.1": KILLS}, "done": True},
    "the way back": {"at": FAILS, "branch": ("committed", 2)},
    "the environment on the way back": {"at": FAILS | {"uv sync --locked.2": KILLS}},
    "the start on the way back": {"at": FAILS, "verb": "start"},
    "the answer on the way back": {"at": FAILS | {"jarvis-ctl ready strata voice.1": KILLS}},
    "the stop for Strata": {"verb": "stop", "strata": True},
    "the update of Strata": {"at": {"strata update --yes.1": KILLS}, "strata": True},
    "the start after Strata": {"verb": "start", "strata": True},
}


class _Killed:
    """A home where an update by one of the two languages was killed at a step."""

    def __init__(
        self, home: Path, patch: pytest.MonkeyPatch, side: Side, at: dict[str, Any]
    ) -> None:
        super().__init__()
        self.home, self.side = home, side
        base = STRATA | {"units": BOTH_RAN["units"]} if at.get("strata") else BOTH_RAN
        case = base | {"at": base.get("at", {}) | at.get("at", {})}
        own_update_cases.lay_out(home, case, RECORDED["own-updates"]["runs"])
        services_cases.stand_in(home, patch, case)
        patch.setenv("HOME", str(home))
        uv = home / "bin/uv"  # it notes which version the environment is of
        ends = '[ "$1" = ready ] ||'
        notes = '[ "$3" = --check ] || cp marker .venv/synced'
        says = uv.read_text(encoding="utf-8").replace(ends, f"{notes}\n{ends}")
        uv.write_text(says, encoding="utf-8")
        if "verb" in at:
            does = home / f"units/{at['verb']}.does"
            does.write_text(f': >"{does}"\nkill -9 $PPID\nexit 9\n', encoding="utf-8")
        if "branch" in at:
            phase, which = at["branch"]
            hook = home / "jarvis/.git/hooks/reference-transaction"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(AT_THE_BRANCH.format(phase=phase, home=home, time=which), "utf-8")
            hook.chmod(0o755)
        killed = side(home, ["update", "--apply"])
        assert killed.returncode == -signal.SIGKILL, killed
        until = time.monotonic() + 10  # Git goes on to its end
        while any((home / "jarvis/.git").rglob("*.lock")) and time.monotonic() < until:
            time.sleep(0.02)

    def runs(self, *words: str) -> Case:
        done = self.side(self.home, list(words))
        err = without_a_library(done.stderr)
        return {"code": done.returncode, "out": done.stdout, "err": err}

    def found(self) -> Case:
        synced = self.home / "jarvis/.venv/synced"
        is_of = synced.read_text(encoding="utf-8") if synced.exists() else "old\n"
        note = (self.home / NOTE).exists()
        return own_update_cases.found(self.home) | {"environment": is_of, "note": note}


def _both_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    at: dict[str, Any],
    then: Callable[[_Killed], list[Case]],
) -> list[Case]:
    """What `then` finds after the kill, which is what it found after Python's."""

    def finds(side: Side, name: str) -> list[Case]:
        home = tmp_path / name
        home.mkdir()
        with monkeypatch.context() as patch:
            text = json.dumps(then(_Killed(home, patch, side, at)))
        return json.loads(THREADS.sub("0", text).replace(str(home), services_cases.HOME))

    left = finds(_program, "home")
    recorded.same(left, lambda: finds(_python, "python"))
    return left


@pytest.mark.parametrize("step", KILLED)
def test_an_update_that_is_killed_is_finished_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, step: str
) -> None:
    at = KILLED[step]

    def then(killed: _Killed) -> list[Case]:
        found = [killed.runs("update"), killed.found()]  # a look, which changes nothing
        found += [killed.runs("update", "--apply"), killed.found()]
        return [*found, killed.runs("update", "--apply")]

    look, before, again, after, last = _both_killed(tmp_path, monkeypatch, recorded, at, then)

    assert before["note"] is not at.get("done", False)
    assert ("was cut short" in look["err"]) == before["note"]
    assert ("was cut short" in again["out"]) == before["note"]
    assert (again["code"], after["note"]) == (0, False), again
    # All of it is of the new version, and what ran before runs. Strata's is a step of its own.
    assert after["marker"] == "new\n"
    assert after["environment"] == ("old\n" if at.get("strata") else "new\n")
    for unit, state in BOTH_RAN["units"].items():
        assert after["left"][unit] == state
    assert "jarvis: up to date at" in last["out"]
    assert "cut short" not in last["out"]


CUT = KILLED["the environment"]


def test_one_that_cannot_be_finished_goes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """The files of the services go back too, which the update that was killed had written."""
    unit = "config/systemd/user/jarvis.service"
    at = {"at": {"jarvis-ctl health.1": f'echo newer >"${{here}}/{unit}"; {KILLS}'}}

    def then(killed: _Killed) -> list[Case]:
        written = (killed.home / unit).read_text(encoding="utf-8")
        services_cases.write(killed.home, "at/jarvis-ctl_health.2", "exit 1")
        done = killed.runs("update", "--apply")
        return [{"written": written}, done, killed.found()]

    written, done, after = _both_killed(tmp_path, monkeypatch, recorded, at, then)

    assert written["written"] == "newer\n"
    assert (done["code"], after["note"]) == (1, False)
    assert "jarvis: restored " in done["err"]
    assert (after["marker"], after["environment"]) == ("old\n", "old\n")
    assert after["left"][unit].endswith(" [Unit]\n")
    assert after["left"]["jarvis.service"] == "active"


def test_one_that_fails_before_the_checkout_moves_is_still_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """The checkout is the old one again by then, and the environment is of the new version."""

    def then(killed: _Killed) -> list[Case]:
        lock = killed.home / "jarvis/.git/index.lock"
        lock.touch()  # of a Git that runs
        done, found = killed.runs("update", "--apply"), killed.found()
        lock.unlink()
        # Each version of Git has its own words for it.
        said = re.compile(r"^\S+: Unable to create .*?(?=^jarvis: )", re.DOTALL | re.MULTILINE)
        assert said.search(done["err"]), done["err"]
        done["err"] = said.sub("(what Git says)\n", done["err"])
        return [done, found, killed.runs("update", "--apply"), killed.found()]

    at = KILLED["the environment on the way back"]
    done, found, again, after = _both_killed(tmp_path, monkeypatch, recorded, at, then)

    assert (done["code"], found["marker"], found["environment"]) == (1, "old\n", "new\n")
    assert found["note"]
    assert "jarvis: restored" not in done["err"]
    assert (again["code"], after["note"]) == (0, False)
    assert (after["marker"], after["environment"]) == ("new\n", "new\n")


def test_what_the_user_turned_off_since_stays_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    def then(killed: _Killed) -> list[Case]:
        stop = killed.runs("stop")
        return [stop, killed.runs("update", "--apply"), killed.found()]

    stop, done, after = _both_killed(tmp_path, monkeypatch, recorded, CUT, then)

    assert (stop["code"], done["code"], after["note"]) == (0, 0, False)
    assert after["environment"] == "new\n"
    assert {after["left"][unit] for unit in BOTH_RAN["units"]} == {"inactive"}


def test_what_is_off_since_the_computer_started_again_stays_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    def then(killed: _Killed) -> list[Case]:
        file = killed.home / NOTE
        note = json.loads(file.read_text(encoding="utf-8"))
        assert note["ran"] == ["strata", "voice"]
        file.write_text(json.dumps(note | {"boot": "another"}), encoding="utf-8")
        return [killed.runs("update", "--apply"), killed.found()]

    done, after = _both_killed(tmp_path, monkeypatch, recorded, CUT, then)

    assert (done["code"], after["environment"]) == (0, "new\n")
    assert after["left"]["jarvis.service"] == "inactive"


@pytest.mark.parametrize("damaged", [False, True])
def test_a_checkout_that_somebody_moved_since_gets_its_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, damaged: bool
) -> None:
    """With a note that cannot be read, no more is known than that something is unfinished."""

    def then(killed: _Killed) -> list[Case]:
        if damaged:
            (killed.home / NOTE).write_text("{", encoding="utf-8")
        else:
            named = {
                f"GIT_{who}_{what}": value
                for who in ("AUTHOR", "COMMITTER")
                for what, value in {
                    "NAME": "a",
                    "EMAIL": "a@example.com",
                    "DATE": "2026-12-23T00:00:00Z",
                }.items()
            }
            for folder, words in (
                (
                    "remote",
                    ["-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "third"],
                ),
                ("jarvis", ["pull", "-q"]),
            ):
                git = [own_update_cases.GIT, *words]
                subprocess.run(
                    git, cwd=killed.home / folder, env=dict(os.environ) | named, check=True
                )
        done = killed.runs("update", "--apply")
        done["err"] = re.sub(r"\(.*?\), so", "(), so", done["err"])  # each in words of its own
        return [done, killed.found()]

    done, after = _both_killed(tmp_path, monkeypatch, recorded, CUT, then)

    assert (done["code"], after["note"], after["environment"]) == (0, False, "new\n")
    assert "jarvis: finished the update to " in done["out"]
    assert ("cannot be read" in done["err"]) == damaged


def test_the_old_program_finishes_what_it_began(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new version's sources are there by then, and Python may not start in the environment."""

    def of_the_new_version(root: Path) -> list[Path]:
        added = _of_the_checkout(root)
        (root / "contracts").unlink()
        shutil.copytree(ROOT / "contracts", root / "contracts")
        (root / "contracts/new.json").write_text("{}", encoding="utf-8")
        return added

    killed = _Killed(tmp_path, monkeypatch, _program, CUT)
    monkeypatch.setitem(globals(), "_lay_sources", of_the_new_version)
    for words in (["update"], ["update", "--apply"]):
        said = killed.runs(*words)
        assert said["code"] == 0, said
        assert "cut short" in said["out"] + said["err"]
    calls = tmp_path / "calls"
    assert "-m jarvis_host.cli" not in calls.read_text(encoding="utf-8")
    assert killed.found()["environment"] == "new\n"
    assert killed.runs("update")["code"] == 0
    assert "-m jarvis_host.cli" not in calls.read_text(encoding="utf-8")


def test_the_plugins_come_first_and_never_stop_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Their folder is a file here, so nothing is asked of anybody."""
    settings = 'data_dir = "{home}/models"\n[plugins]\nmarketplaces = ["a/b"]\nenabled = ["c@b"]\n'
    case = BOTH_RAN | {"files": {"models/plugins": "a file"}}

    def ends(side: Side, name: str) -> Case:
        home = tmp_path / name
        home.mkdir()
        with monkeypatch.context() as patch:
            own_update_cases.lay_out(home, case, {})
            branch = '[update]\nbranch = "main"\n'
            services_cases.write(home, "config/jarvis-host/config.toml", settings + branch)
            services_cases.stand_in(home, patch, case)
            patch.setenv("HOME", str(home))
            done = side(home, ["update", "--apply"])
            found = own_update_cases.found(home)
            err = without_a_library(done.stderr)
            found |= {"code": done.returncode, "out": done.stdout, "err": err}
        end = json.loads(json.dumps(found).replace(str(home), services_cases.HOME))
        [plugin, applied] = end.pop("audited")
        assert [plugin["event"], plugin["result"]] == ["plugin", "failed"]
        assert [applied["event"], applied["result"]] == ["update", "applied"]
        # Why that is no folder, each side says in words of its own.
        assert end.pop("err").startswith("jarvis: plugin a/b: failed (")
        return end

    ended = ends(_program, "home")
    recorded.same(ended, lambda: ends(_python, "python"))
    assert ended["code"] == 0

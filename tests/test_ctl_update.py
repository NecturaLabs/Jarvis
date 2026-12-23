"""`jarvisctl update` in Rust does and says what Python does, as a whole command.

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
from pathlib import Path
from typing import TYPE_CHECKING, Any

import own_update_cases
import pytest
import services_cases
from ctl_cases import NAMED, pytestmark

from jarvis_host import update
from jarvis_host.cli import entry

if TYPE_CHECKING:
    import argparse

    from services_cases import Case

__all__ = ["pytestmark"]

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
REFUSED = {"settings that cannot be read", "settings with no name of a branch"}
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
    (root / "host-rs").mkdir()
    for link, source in zip(added, sources, strict=True):
        link.symlink_to(source)
    if (root / ".git/info").is_dir():  # one case has no checkout
        with (root / ".git/info/exclude").open("a", encoding="utf-8") as unseen:
            unseen.write("/contracts\n/cli-rs\n/host-rs\n")
    return added


def _program(
    home: Path, words: list[str], program: str | Path = NAMED
) -> subprocess.CompletedProcess[str]:
    """Run the program in a home that is laid out, and take away what only it needs."""
    checkout = home / "jarvis"
    added = _of_the_checkout(checkout)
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
            link.unlink()
    assert list((checkout / "host-rs").rglob("*")) == []
    (checkout / "host-rs").rmdir()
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
    of_python = update.command

    def runs(args: argparse.Namespace, launch: update.Launch) -> int:
        done = _program(tmp_path, _words(args))
        calls = (tmp_path / "calls").read_text(encoding="utf-8")
        if "-m jarvis_host.cli" in calls:  # nothing was done yet
            assert case["about"] in {
                "settings that cannot be read",
                "settings with no name of a branch",
            }
            assert (done.returncode, len(calls.splitlines())) == (9, 1), done
            assert not (tmp_path / "state/jarvis-host/audit.jsonl").exists()
            services_cases.write(tmp_path, "calls", "")
            return of_python(args, launch)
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


STEPS = {
    "the stop of the voice": "stop",
    "the start of the voice": "start",
    "the environment": "uv sync --locked",
    "the health": "python health",
    "the services answer": "python ready strata voice",
    "the programs": "python programs",
}


@pytest.mark.parametrize("step", STEPS)
def test_one_that_is_killed_leaves_the_same_and_so_does_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    left: list[list[Case]] = []
    name = STEPS[step]
    kills = {"units": BOTH_RAN["units"] | {f"{name}.does": "kill -9 $PPID"}}
    if " " in name:
        kills = {"at": {f"{name}.1": "kill -9 $PPID"}}
    for side in (_python, _program):
        home = tmp_path / side.__name__
        home.mkdir()
        with monkeypatch.context() as patch:
            own_update_cases.lay_out(home, BOTH_RAN | kills, {})
            services_cases.stand_in(home, patch, BOTH_RAN)
            patch.setenv("HOME", str(home))
            killed = side(home, ["update", "--apply"])
            assert killed.returncode == -signal.SIGKILL, killed
            found = [own_update_cases.found(home)]
            (home / f"units/{name}.does").unlink(missing_ok=True)
            again = side(home, ["update", "--apply"])
            told = {"code": again.returncode, "out": again.stdout, "err": again.stderr}
            found += [own_update_cases.found(home), told]
        text = json.dumps(found).replace(str(home), services_cases.HOME)
        left.append(json.loads(text))
    assert left[1] == left[0]


def test_the_plugins_come_first_and_never_stop_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their folder is a file here, so nothing is asked of anybody."""
    settings = 'data_dir = "{home}/models"\n[plugins]\nmarketplaces = ["a/b"]\nenabled = ["c@b"]\n'
    case = BOTH_RAN | {"files": {"models/plugins": "a file"}}
    ended: list[Case] = []
    for side in (_python, _program):
        home = tmp_path / side.__name__
        home.mkdir()
        with monkeypatch.context() as patch:
            own_update_cases.lay_out(home, case, {})
            branch = '[update]\nbranch = "main"\n'
            services_cases.write(home, "config/jarvis-host/config.toml", settings + branch)
            services_cases.stand_in(home, patch, case)
            patch.setenv("HOME", str(home))
            done = side(home, ["update", "--apply"])
            found = own_update_cases.found(home)
            found |= {"code": done.returncode, "out": done.stdout, "err": done.stderr}
        ended.append(json.loads(json.dumps(found).replace(str(home), services_cases.HOME)))
    for end in ended:
        [plugin, applied] = end.pop("audited")
        assert [plugin["event"], plugin["result"]] == ["plugin", "failed"]
        assert [applied["event"], applied["result"]] == ["update", "applied"]
        # Why that is no folder, each side says in words of its own.
        assert end.pop("err").startswith("jarvis: plugin a/b: failed (")
    assert ended[1] == ended[0]
    assert ended[1]["code"] == 0

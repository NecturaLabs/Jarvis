"""`jarvisctl model` and `profile` in Rust: they switch as Python does, whole or not at all.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. Nothing here
reaches a real systemd, model server or home: see `switching_setups.py`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import replace
from typing import TYPE_CHECKING, NamedTuple, Never, cast

import pytest
from ctl_cases import NAMED, STATUS, ask_program, environment, pytestmark, state, voice_service
from rust_relay import Nowhere, Relay
from switching_setups import (
    RUNS,
    Machine,
    Setup,
    in_step,
    made_up,
    run_as_systemctl,
)
from test_ctl_settings import made_up_file

from jarvis import config, config_migrate, contract, paths, profiles
from jarvis.audit import AuditLog
from jarvis_host import modes, services, switching
from jarvis_host.cli import start
from jarvis_host.switching import Switched, Switcher

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

__all__ = ["environment", "pytestmark", "state"]

SEED = int(os.environ.get("JARVIS_SWITCHING_SEED", "1"))
CASES = int(os.environ.get("JARVIS_SWITCHING_CASES", "60"))
USED = 5  # when coding mode was used, in the homes a test begins from
CODING = json.dumps({"version": 1, "mode": "coding", "by": "owner", "used": USED, "load_s": {}})
# What Python's log says at a terminal beside the command's own words: its client of the server
# misses a tokenizer that the program does not need. Of a file it cannot use each has its own words.
LOGGED = (
    "no bias against stock openers",
    "the file holding the saved mode",
    "A state file could not be used, so it was kept",  # said by `jarvis-tools`
    "WARNING jarvis: A state file could not be ",
)
MEASURED = {71.2, 33, 1e300}
OFF_LINE = "The model server is off and stays off."


class Left(NamedTuple):
    """What a switch says and leaves."""

    code: int
    out: str
    err: str
    files: dict[str, object]
    changes: list[str]
    state: str
    serves: object
    requests: list[str]


class Both:
    """Switches through each side from the same start."""

    def __init__(self, environment: Path, folder: Path, stub: Callable[..., Path]) -> None:
        super().__init__()
        self.environment = environment
        self.folder = folder
        self.machine = Machine(folder / "systemd")
        script = self.machine.script()
        stub("systemctl", script=script)
        self.stand_in = stub("stand-in-for-systemctl", script=script)
        self.kept = folder / "before"
        self.homes = {
            "config": paths.config_dir(),
            "state": paths.state_dir(),
            "units": services.unit_dir(),
            "systemd": self.machine.folder,
        }

    def make(self, setup: Setup) -> None:
        """Begin from this home."""
        for folder in self.homes.values():
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
        self.machine.script()
        (self.folder / "home").mkdir(exist_ok=True)
        setup.make(self.folder / "home", self.machine)
        self.taken()

    def taken(self) -> None:
        """Take what there is now as the start."""
        shutil.rmtree(self.kept, ignore_errors=True)
        for name, folder in self.homes.items():
            shutil.copytree(folder, self.kept / name, symlinks=True)

    def again(self) -> None:
        """Go back to the start. A lock stays the same file, for a test may hold it."""
        locks = shutil.ignore_patterns("*.lock")
        for name, folder in self.homes.items():
            for path in folder.iterdir():
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.suffix != ".lock":
                    path.unlink()
            shutil.copytree(
                self.kept / name, folder, symlinks=True, ignore=locks, dirs_exist_ok=True
            )
        self.machine.requests.clear()

    def left(self, code: int, out: str, err: str) -> Left:
        """Look at what there is now."""
        files: dict[str, object] = {}
        for kind in ("config", "state", "units"):
            for path in sorted(self.homes[kind].rglob("*")):
                if path.is_dir() or path.suffix == ".lock":
                    continue
                name = re.sub(r"\.bad-.*", ".bad", f"{kind}/{path.relative_to(self.homes[kind])}")
                files[name] = (_shown(path), path.stat().st_mode & 0o777)
        machine = self.machine
        err = "".join(line for line in err.splitlines(keepends=True) if not line.startswith(LOGGED))
        if out.startswith("{"):  # for an agent: one line, with the warnings in it
            told = json.loads(out)
            for name in ("warnings", "errors", "notes", "stderr"):
                if name in told:
                    told[name] = [line for line in told[name] if not line.startswith(LOGGED)]
            out = json.dumps({name: is_ for name, is_ in told.items() if is_ != []})
        out = re.sub(
            r"(cannot read the Strata run config \S+: ).*", r"\1why", out
        )  # JSON's own words
        out = re.sub(r"\d+(\.\d+)? (GiB|MiB|s\b)", "N", out)
        said = (machine.read("state"), machine.serves(), [*machine.requests])
        return Left(code, out, err, files, machine.changes(), *said)

    def program(self, *words: str) -> Left:
        """Ask the program, which must not leave it to Python."""
        self.again()
        done = ask_program(self.environment, *words)
        assert done.returncode != 7, (words, done)
        return self.left(done.returncode, done.stdout, done.stderr)

    @contextlib.contextmanager
    def relayed(self) -> Generator[None]:
        """Have Python's own switches made by `jarvis-tools`, begun with this home's folders."""
        folder = self.folder / "relay"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        relay = Relay[Never](Nowhere(), folder)
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(switching, "_program", lambda _tools: relay.program)
                yield
        finally:
            relay.close()

    def python(self, capfd: pytest.CaptureFixture[str], *words: str) -> Left:
        """Ask Python in this process."""
        self.again()
        capfd.readouterr()
        with pytest.MonkeyPatch.context() as patch, self.relayed():
            patch.setattr(subprocess, "run", run_as_systemctl(self.stand_in))
            patch.setattr(config_migrate, "_WARNED", set[str]())
            patch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())
            code = start.main(words)
        said = capfd.readouterr()
        return self.left(code, said.out, said.err)

    @contextlib.contextmanager
    def running(
        self, *words: str, start_new_session: bool = False
    ) -> Generator[subprocess.Popen[str]]:
        """Start the program and leave it running."""
        command = [NAMED, "command", str(self.environment), *words]
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=start_new_session,
        ) as run:
            try:
                yield run
            finally:
                if run.poll() is None:
                    run.kill()


def differs(rust: Left, python: Left) -> list[object]:
    """Return what the two left differently, and nothing of what is alike."""
    found: list[object] = [
        (name, is_, was)
        for name, is_, was in zip(Left._fields, rust, python, strict=True)
        if is_ != was and name != "files"
    ]
    for name in sorted(rust.files.keys() | python.files.keys()):
        is_, was = rust.files.get(name), python.files.get(name)
        if is_ != was:
            found.append((name, *_apart(is_, was)))
    return found


def _apart(is_: object, was: object) -> tuple[object, object]:
    """Return only the lines that differ of two texts."""
    match is_, was:
        case ((str(new), kept), (str(old), other)) if kept == other:
            mine, theirs = new.splitlines(), old.splitlines()
            return [x for x in mine if x not in theirs], [x for x in theirs if x not in mine]
        case _:
            return is_, was


def _shown(path: Path) -> object:
    """Return a file without the times of the call and the figures of this PC's memory."""
    text = path.read_text(encoding="utf-8")
    if path.name == "audit.jsonl":
        events = [json.loads(line) for line in text.splitlines()]
        for event in events:
            del event["ts"]
            for name in ("seconds", "available", "credit"):
                event.pop(name, None)
        return events
    if path.name == "mode.json":
        try:
            told = json.loads(text)
        except ValueError:
            return text
        if isinstance(told, dict) and told.get("used", USED) != USED:
            told["used"] = "now"
            told["load_s"] = {
                name: took if took in MEASURED else "measured"
                for name, took in told["load_s"].items()
            }
        return told
    return text


@pytest.fixture
def both(
    environment: Path,
    state: Path,
    tmp_path: Path,
    stub_program: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Both]:
    assert state
    # The unit names the Python it was written for: here the one of the made-up checkout.
    monkeypatch.setattr(sys, "executable", str(environment / "bin" / "python"))
    made = Both(environment, tmp_path, stub_program)
    yield made
    made.machine.close()


def _same(both: Both, capfd: pytest.CaptureFixture[str], *words: str) -> Left:
    rust = both.program(*words)
    assert not differs(rust, both.python(capfd, *words)), words
    return rust


def test_made_up_homes_end_as_in_python(both: Both, capfd: pytest.CaptureFixture[str]) -> None:
    seen: dict[str, int] = {}
    for number in range(CASES):
        chance = random.Random(f"{SEED}-{number}")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes, the same each time
        setup, to = made_up(chance)
        both.make(setup)
        words = ["model", to, *chance.choice([[], [], ["--agent"]])]
        if chance.random() < 0.15:
            both.machine.keep("fails", str(chance.choice([1, 2])))
        if chance.random() < 0.1:
            both.machine.keep("refused", "")
        both.taken()
        refuses = chance.choice([0] * 6 + [1, 2])
        both.machine.refuses_loads = refuses
        rust = both.program(*words)
        both.machine.refuses_loads = refuses
        python = both.python(capfd, *words)
        assert not differs(rust, python), (number, setup, words)
        _holds(setup, rust)
        kind = re.sub(r"[^a-zA-Z ]", "", rust.out.splitlines()[-1] if rust.out else rust.err)[:24]
        seen[kind] = seen.get(kind, 0) + 1
    print(seen)


def _holds(setup: Setup, left: Left) -> None:
    """What is true of every switch, whatever Python does."""
    if setup.state not in RUNS and setup.state:
        assert left.state == setup.state  # it starts nothing that is off
        assert left.requests == []
    assert set(left.requests) <= {"/v1/load"}  # nothing generates a token


def _stands(both: Both) -> str:
    """Say how a home stands: whole in one mode, or with the note of a switch that was not ended."""
    state = modes.read_state()
    if state.pending is None:
        assert in_step(both.machine), (state, both.machine.serves())
        return state.mode
    return "noted"


def _in_order(both: Both, was: str) -> None:
    """Have the next one who looks put it in order, as the voice service or the next switch does."""
    if was == "noted":
        done = ask_program(both.environment, "model", modes.current())
        assert done.returncode == 0, done
    assert _stands(both) in modes.MODES


STARTS = {
    "normal": Setup(),
    "coding": Setup(profile="coding", unit="coding", mode=CODING),
    "asleep": Setup(model="unloaded"),
    "off": Setup(state="inactive"),
}


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("start_from", STARTS)
def test_a_switch_that_is_killed_is_whole_or_noted(both: Both, start_from: str, when: str) -> None:
    setup = STARTS[start_from]
    to = "normal" if start_from == "coding" else "coding"
    both.make(setup)
    seen: list[str] = []
    for call in range(1, 40):
        both.again()
        both.machine.keep("kill", str(call))
        both.machine.keep("signal", f"KILL {when}")
        done = ask_program(both.environment, "model", to)
        both.machine.settled()
        both.machine.keep("kill", "0")
        if done.returncode != -signal.SIGKILL:
            assert done.returncode == 0, done
            break
        assert both.machine.read("state") in {setup.state, "active"}
        was = _stands(both)
        seen.append(was)
        _in_order(both, was)
        assert both.machine.read("state") == setup.state
    else:
        pytest.fail("the switch never ended by itself")
    assert _stands(both) == to
    assert "noted" in seen


@pytest.mark.parametrize("name", ["INT", "TERM", "HUP"])
@pytest.mark.parametrize("start_from", ["normal", "coding", "off"])
def test_a_switch_that_is_told_to_stop_is_made_whole_or_not_begun(
    both: Both, start_from: str, name: str
) -> None:
    setup = STARTS[start_from]
    was, to = ("coding", "normal") if start_from == "coding" else ("normal", "coding")
    both.make(setup)
    codes: list[int] = []
    for call in range(1, 40):
        both.again()
        both.machine.keep("kill", str(call))
        both.machine.keep("signal", f"{name} before")
        done = ask_program(both.environment, "model", to)
        both.machine.settled()
        reached = both.machine.read("kill") == "0"
        both.machine.keep("kill", "0")
        assert done.returncode in {0, 130}, done
        assert _stands(both) == (to if done.returncode == 0 else was)
        assert both.machine.read("state") == setup.state
        codes.append(done.returncode)
        if not reached:
            break
    assert codes[-1] == 0


def test_ctrl_c_does_not_reach_what_restarts_the_server(both: Both) -> None:
    both.make(STARTS["normal"])
    begun, go_on = (both.machine.folder / name for name in ("begun", "go-on"))
    both.machine.keep("try-restart.does", 'echo >"$here/begun"\nread -r _ <"$here/go-on"')
    os.mkfifo(go_on)
    with both.running("model", "coding", start_new_session=True) as run:
        until = time.monotonic() + 10
        while not begun.exists():
            assert time.monotonic() < until
            time.sleep(0.01)
        os.killpg(run.pid, signal.SIGINT)  # as a terminal does, to all that it runs
        time.sleep(0.1)
        go_on.write_text("\n", encoding="utf-8")
        assert run.wait(10) == 0
    assert _stands(both) == "coding"


def test_a_kill_at_any_moment_leaves_a_whole_switch_or_a_note(both: Both) -> None:
    both.make(STARTS["normal"])
    began = time.monotonic()
    assert ask_program(both.environment, "model", "coding").returncode == 0
    whole = time.monotonic() - began
    chance = random.Random(SEED)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes, the same each time
    seen: set[str] = set()
    for number in range(CASES // 2):
        both.again()
        with both.running("model", "coding") as run:
            time.sleep(chance.random() * whole)
            run.kill()
            run.wait(10)
        both.machine.settled()
        was = _stands(both)
        seen.add(was)
        if was == "noted" and number % 2:
            _service_mends(both)
        _in_order(both, _stands(both))
    print(seen)
    assert len(seen) > 1


def _service_mends(both: Both) -> None:
    """Do what the voice service does each minute."""
    with both.relayed():
        done = Switcher(config.load(), AuditLog(None)).mend()
    assert done is not None
    assert not done.error


def test_a_kill_during_the_load_leaves_the_new_mode(both: Both) -> None:
    both.make(STARTS["normal"])
    both.again()
    both.machine.load_takes = 1
    asked = threading.Event()
    both.machine.on_load = asked.set
    with both.running("model", "coding") as run:
        assert asked.wait(10)
        run.kill()
        run.wait(10)

    assert _stands(both) == "coding"


@pytest.mark.parametrize("agent", [[], ["--agent"]])
@pytest.mark.parametrize("server", ["loaded", "unloaded", "loading"])
@pytest.mark.parametrize("start_from", STARTS)
def test_the_modes_are_shown_as_in_python(
    both: Both, capfd: pytest.CaptureFixture[str], start_from: str, server: str, agent: list[str]
) -> None:
    both.make(replace(STARTS[start_from], model=server, own_model=server != "loading"))

    left = _same(both, capfd, "model", *agent)

    assert (left.code, left.changes, left.requests) == (0, [], [])


@pytest.mark.parametrize("words", [["model", "coding"], ["model", "coding", "--agent"]])
def test_no_switch_cuts_off_a_request(
    both: Both, capfd: pytest.CaptureFixture[str], words: list[str]
) -> None:
    both.make(STARTS["normal"])
    with (paths.state_dir() / "mode-answering.lock").open("w") as answering:
        # Another process of Jarvis answers.
        fcntl.flock(answering, fcntl.LOCK_SH)
        left = _same(both, capfd, *words)
    assert contract.SERVICES["said"]["switch_answering"] in left.out
    assert left.changes == []

    with voice_service(json.dumps(STATUS | {"state": "thinking"}).encode() + b"\n"):
        left = _same(both, capfd, *words)
    assert contract.SERVICES["said"]["switch_answering"] in left.out
    assert _stands(both) == "normal"


OFF_AT = {
    "is-active": "the first look",
    "daemon-reload": "the reload of the units",
    "try-restart": "the restart",
    "show": "the wait for an answer",
}


@pytest.mark.parametrize("verb", OFF_AT)
def test_a_server_turned_off_in_the_middle_stays_off(
    both: Both, capfd: pytest.CaptureFixture[str], verb: str
) -> None:
    both.make(STARTS["normal"])
    both.machine.keep(f"{verb}.does", 'echo inactive >"$here/state"')
    if verb == "show":  # it answers late, so that it is asked for
        both.machine.keep("try-restart.does", 'echo activating >"$here/state"\nexit 0')
    both.taken()

    left = _same(both, capfd, "model", "coding")

    assert (left.code, left.state, left.requests) == (0, "inactive", [])
    assert OFF_LINE in left.out
    assert modes.current() == "coding"


def test_a_server_turned_off_while_it_loads_stays_off(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.make(STARTS["normal"])
    both.machine.on_load = lambda: both.machine.keep("state", "inactive")

    left = _same(both, capfd, "model", "coding")

    assert (left.code, left.state) == (0, "inactive")
    assert OFF_LINE in left.out


@pytest.mark.parametrize("ends", [("inactive", "success"), ("failed", "timeout")])
def test_a_server_that_takes_long_to_stop_is_not_started_again(
    both: Both, capfd: pytest.CaptureFixture[str], ends: tuple[str, str]
) -> None:
    """One that somebody stops while it loads stops for up to 45 s, or is killed after them."""
    both.make(STARTS["normal"])
    stops: list[threading.Timer] = []

    def ended() -> None:
        both.machine.keep("result", ends[1])
        both.machine.keep("state", ends[0])

    def stopped() -> None:
        both.machine.keep("state", "deactivating")
        stops.append(threading.Timer(1, ended))
        stops[-1].start()

    both.machine.on_load = stopped

    left = _same(both, capfd, "model", "coding")

    for stop in stops:
        stop.join(5)
    assert (left.code, left.state, left.requests) == (0, ends[0], ["/v1/load"])
    assert OFF_LINE in left.out
    assert modes.current() == "coding"


def test_a_server_that_systemd_says_nothing_of_is_not_started(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.make(STARTS["normal"])
    both.machine.keep("daemon-reload.does", 'echo >"$here/mute"\necho inactive >"$here/state"')
    # Until it was asked to restart it.
    for verb in ("restart", "try-restart"):
        both.machine.keep(f"{verb}.does", 'echo >"$here/spoke"')
    for verb in ("is-active", "show"):
        both.machine.keep(f"{verb}.does", '[ -f "$here/mute" ] && [ ! -f "$here/spoke" ] && exit 1')
    both.taken()

    left = _same(both, capfd, "model", "coding")

    assert (left.code, left.state) == (0, "inactive")
    assert OFF_LINE in left.out


def test_a_server_that_goes_with_the_load_is_back_on_its_old_model(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.make(STARTS["asleep"])
    both.machine.leaves = True

    left = _same(both, capfd, "model", "coding")

    assert (left.code, left.state) == (1, "active")
    assert _stands(both) == "normal"


@pytest.mark.parametrize("damaged", ["{", '{"version": 9, "mode": "coding"}', "linked", "open"])
def test_a_damaged_mode_file_is_kept_and_the_log_says_so(both: Both, damaged: str) -> None:
    both.make(STARTS["asleep"])
    file, elsewhere = paths.state_dir() / "mode.json", both.folder / "elsewhere"
    if damaged == "linked":
        elsewhere.write_text(CODING, encoding="utf-8")
        file.unlink()
        file.symlink_to(elsewhere)
    elif damaged == "open":
        file.write_text(CODING, encoding="utf-8")
        file.chmod(0o644)
    else:
        file.write_text(damaged, encoding="utf-8")

    done = ask_program(both.environment, "model", "coding")

    assert done.returncode == 0, done
    said = [line for line in done.stderr.splitlines() if "file=mode.json" in line]
    assert said
    assert all(line.startswith("WARNING jarvis: A state file could not be ") for line in said)
    (kept,) = paths.state_dir().glob("mode.json.bad-*")
    if damaged == "linked":
        assert (kept.is_symlink(), elsewhere.read_text(encoding="utf-8")) == (True, CODING)
    assert _stands(both) == "coding"


@pytest.mark.parametrize("when", ["before", "at the restart"])
@pytest.mark.parametrize("kind", ["config", "state", "units"])
@pytest.mark.parametrize("side", ["rust", "python"])
def test_a_folder_that_takes_no_file_leaves_one_mode_or_a_note(
    both: Both, capfd: pytest.CaptureFixture[str], side: str, kind: str, when: str
) -> None:
    """As with a full disk: no new file can be written there."""
    both.make(STARTS["normal"])
    folder = both.homes[kind]
    if kind == "state":  # the locks' files are there already, as after any request
        for name in ("mode.lock", "mode-answering.lock", "audit.jsonl", "strata.log"):
            (folder / name).touch(mode=0o600)
    chmod = shutil.which("chmod", path="/usr/bin:/bin")
    if when == "at the restart":
        both.machine.keep("try-restart.does", f"{chmod} 0500 '{folder}'")
    both.taken()
    try:
        if when == "before":
            folder.chmod(0o500)
            both.again = lambda: None  # it cannot go back to the start either
        left = (
            both.program("model", "coding")
            if side == "rust"
            else both.python(capfd, "model", "coding")
        )
    finally:
        folder.chmod(0o700)
        (both.machine.folder / "try-restart.does").unlink(missing_ok=True)

    assert left.state == "active"
    if when == "before":
        assert (left.code, left.changes) == (1, [])
        assert _stands(both) == "normal"
    else:
        assert left.code == (1 if kind == "state" else 0), left
        _in_order(both, _stands(both))


def test_two_switches_at_once_end_in_one_mode(both: Both) -> None:
    both.make(STARTS["normal"])
    for number in range(8):
        both.again()
        both.machine.load_takes = 0.05 * (number % 3)
        with (
            both.running("model", "coding") as one,
            both.running("model", "normal") as other,
            both.running("model", "coding") as third,
        ):
            codes = [run.wait(30) for run in (one, other, third)]
        assert codes == [0, 0, 0]
        assert _stands(both) in modes.MODES


def test_a_switch_waits_for_one_of_the_voice_service_and_then_sees_it(both: Both) -> None:
    both.make(STARTS["normal"])
    both.again()
    both.machine.load_takes = 0.5
    asked = threading.Event()
    both.machine.on_load = asked.set
    told: list[Switched] = []

    def service() -> None:
        with both.relayed():
            told.append(Switcher(config.load(), AuditLog(None)).switch("coding", "owner"))

    switches = threading.Thread(target=service)
    switches.start()
    assert asked.wait(10)
    done = ask_program(both.environment, "model", "coding")
    switches.join(10)

    assert done.stdout.startswith("Already in coding mode")
    assert (told[0].changed, told[0].error) == (True, "")
    assert both.machine.requests == ["/v1/load"]


def test_one_that_waits_for_another_switch_can_be_stopped(both: Both) -> None:
    both.make(STARTS["normal"])
    with (paths.state_dir() / "mode.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with both.running("model", "coding") as run:
            with pytest.raises(subprocess.TimeoutExpired):
                run.wait(0.7)
            run.send_signal(signal.SIGINT)
            assert run.wait(10) == 130
    assert _stands(both) == "normal"


def test_a_line_for_a_server_that_is_off(both: Both) -> None:
    both.make(STARTS["off"])
    left = both.program("model", "coding")
    assert left.out.splitlines() == [
        f"Now in coding mode: flash-coder. {contract.SERVICES['said']['switch_off']}"
    ]
    assert (left.changes, left.state) == ([], "inactive")


VOICES: dict[str, dict[str, object] | None] = {
    "stopped": None,
    "live": {"profile": "live"},
    "sandbox": {"profile": "sandbox"},
    "unsaid": {"profile": None},
    "failing": {"ok": False},
}


@pytest.mark.parametrize("voice", VOICES)
@pytest.mark.parametrize("chosen", ["", "live", "sandbox", "other"])
def test_a_profile_is_shown_and_switched_as_in_python(
    both: Both, capfd: pytest.CaptureFixture[str], chosen: str, voice: str
) -> None:
    both.make(STARTS["normal"])
    if chosen:
        paths.profile_file().write_text(f"{chosen}\n", encoding="utf-8")
    told = VOICES[voice]
    both.machine.keep("voice", "inactive" if told is None else "active")
    both.taken()
    reply = json.dumps(STATUS | (told or {})).encode() + b"\n"
    with contextlib.nullcontext() if told is None else voice_service(reply):
        for words in ([], ["live"], ["sandbox"], ["sandbox", "--agent"], ["--agent"]):
            left = _same(both, capfd, "profile", *words)
            assert left.code == 0, left
            if words and words[0] in paths.PROFILES:
                assert profiles.chosen() == words[0]
            assert left.requests == []
            assert not any(services.STRATA_UNIT in call for call in left.changes)


def test_a_profile_waits_for_the_request_that_is_answered(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.make(STARTS["normal"])
    both.machine.keep("voice", "active")
    lock = paths.state_dir() / "voice-request.lock"
    lock.touch(mode=0o600)
    both.taken()
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rust = both.program("profile", "sandbox")
        assert paths.restart_pending_file().read_text(encoding="utf-8")
        python = both.python(capfd, "profile", "sandbox")
    assert not differs(rust, python)
    assert "Jarvis restarts once it is idle" in rust.out
    assert rust.changes == []


def test_a_profile_with_a_link_among_its_folders_is_not_switched_to(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.make(STARTS["normal"])
    (paths.state_dir() / "sandbox").symlink_to(both.folder)
    both.taken()
    left = _same(both, capfd, "profile", "sandbox")
    assert left.code == 1
    assert profiles.chosen() == "live"


@pytest.mark.parametrize("seed", range(int(os.environ.get("JARVIS_CTL_SEEDS", "30"))))
def test_a_new_sandbox_takes_what_is_the_computer_s_as_in_python(
    both: Both, capfd: pytest.CaptureFixture[str], seed: int
) -> None:
    both.make(STARTS["normal"])
    text, _ = made_up_file(random.Random(seed))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up files, the same each time
    paths.config_file().write_bytes(text.encode())
    both.taken()
    new = "config/sandbox/config.toml"

    sides = both.program("profile", "sandbox"), both.python(capfd, "profile", "sandbox")

    said: list[object] = []
    for side in sides:
        if new in side.files:
            written, kept_by = cast("tuple[str, int]", side.files.pop(new))
            assert (kept_by, "#" in written) == (0o600, False)
            said.append(tomllib.loads(written))
    assert not differs(*sides), text
    assert said in ([], said[:1] * 2)


def test_a_kill_on_the_way_to_the_sandbox_leaves_one_that_can_run(both: Both) -> None:
    both.make(STARTS["normal"])
    chance = random.Random(SEED)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up moments
    began = time.monotonic()
    assert both.program("profile", "sandbox").code == 0
    whole = time.monotonic() - began
    for _ in range(CASES // 2):
        both.again()
        with both.running("profile", "sandbox") as run:
            time.sleep(chance.random() * whole)
            run.kill()
            run.wait(10)
        if profiles.chosen() == "sandbox":
            assert (paths.sandbox_config_dir() / "config.toml").exists()
            assert (paths.sandbox_state_dir() / "strata.env").exists()
        assert ask_program(both.environment, "profile", "sandbox").returncode == 0
        assert profiles.chosen() == "sandbox"

"""`jarvisctl setup` and `uninstall` in Rust do and say what Python does, as whole commands.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. The cases of
`contracts/cases/setup.json` and `uninstall.json` are laid out once for each side by the same code,
which puts the program in the place of Python's command.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import services_cases
import setup_cases
import uninstall_cases
from ctl_cases import NAMED, PYTHON, environment, pytestmark
from test_ctl_lifecycle import COUNT, SEED, Both, Left, both, case_of

from jarvis import contract
from jarvis_host import services, update
from jarvis_host.cli import setup, uninstall

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    from services_cases import Case

__all__ = ["both", "environment", "pytestmark"]

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "contracts" / "cases"
SETUPS = json.loads((CASES / "setup.json").read_text(encoding="utf-8"))
GONE = json.loads((CASES / "uninstall.json").read_text(encoding="utf-8"))
SOURCES = ("contracts", "host-rs", "cli-rs")
OURS = contract.SERVICES["units"]
INSTALLED = "state/jarvis-host/checkout/.venv"  # where the installer puts it
SETSID = shutil.which("setsid") or "setsid"  # it gives a command a terminal, and becomes it
QUESTION = 'Type "yes" to uninstall: '
ON_ITS_OWN = 7  # how the stand-in for Python ends


def _of_the_checkout(venv: Path) -> list[Path]:
    """Give an environment what the program knows its checkout by; return what was added."""
    python = venv / "bin" / "python"
    added = [venv.parent / name for name in SOURCES]
    for link in added:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(ROOT / link.name)
    if not (python.exists() or python.is_symlink()):  # a link may lead nowhere here
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text(PYTHON, encoding="utf-8")
        python.chmod(0o700)
        added.append(python)
    return added


def _words(command: str, asked: dict[str, Any]) -> list[str]:
    words = [command]
    for name, value in asked.items():
        option = f"--{name.replace('_', '-')}"
        words += [option] if value is True else [f"{option}={value}"] if value is not False else []
    return words


def _runs(
    home: Path, venv: Path, words: list[str], typed: str, at_the_question: Case | None = None
) -> tuple[int, str, str]:
    """Run the program in a home that is laid out, and take away what only it needs.

    With `at_the_question`, it is at a terminal, and these files come before the answer is typed.
    """
    shutil.copy(CASES / "systemctl.sh", home / "bin/systemctl")
    added = _of_the_checkout(venv)
    line = [NAMED, "command", str(venv), *words]
    keyboard, terminal = os.openpty()
    at_one = at_the_question is not None
    try:
        with subprocess.Popen(
            [SETSID, "--ctty", *line] if at_one else line,
            stdin=terminal if at_one else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as started:
            said = b""
            if at_one:
                said = _until_asked(started)
                for file, holds in at_the_question.items():
                    (home / file).unlink(missing_ok=True)
                    services_cases.write(home, file, holds)
                os.write(keyboard, (typed.strip("\n") + "\n" if typed else "\x04").encode())
            out, err = started.communicate(None if at_one else typed.encode(), timeout=30)
    finally:
        os.close(keyboard)
        os.close(terminal)
        for path in added:
            path.unlink(missing_ok=True)
        (home / "bin/systemctl").unlink()
        with contextlib.suppress(OSError):
            os.removedirs(venv / "bin")
    assert b"panicked" not in err
    return started.returncode, (said + out).decode(), err.decode()


def _until_asked(started: subprocess.Popen[bytes]) -> bytes:
    """What is said until the question; all of it when none is asked."""
    assert started.stdout is not None
    said = b""
    while not said.endswith(QUESTION.encode()):
        if not select.select([started.stdout], [], [], 20)[0]:
            started.kill()  # it waits for an answer, and did not ask where it should
        more = os.read(started.stdout.fileno(), 4096)
        if not more:
            break
        said += more
    return said


def _told(done: tuple[int, str, str]) -> int:
    print(done[1], end="")
    print(done[2], end="", file=sys.stderr)
    return done[0]


def _both_sides(
    home: Path, monkeypatch: pytest.MonkeyPatch, ask: Callable[[Path, pytest.MonkeyPatch], Case]
) -> tuple[Case, Case]:
    """What Python's command answers in a home, and what the program does in the same."""
    found: list[Case] = []
    for side in (home / "python", home / "rust"):
        side.mkdir()
        with monkeypatch.context() as patch:
            patch.setattr(services_cases, "PROCESSORS", os.cpu_count())
            found.append(ask(side, patch))
    return found[0], found[1]


SETTING_GONE = "config: audio.speech_process is no longer read; remove it\n"
# A name is looked up by the system, which no test may do. Who waits for whom is the library's test.
ASKED = [case for case in SETUPS["cases"] if not {"names", "locked"} & case.keys()]


@pytest.mark.parametrize("at", range(len(ASKED)))
def test_a_setup_does_and_says_what_python_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], at: int
) -> None:
    case, left = ASKED[at], [False]

    def ask(home: Path, patch: pytest.MonkeyPatch) -> Case:
        if home.name == "rust":
            of_python = setup.cmd_setup
            asked = json.loads(json.dumps(case["asked"]).replace(services_cases.HOME, str(home)))

            def runs(args: argparse.Namespace) -> int:
                words, stdin = _words("setup", asked), case.get("stdin", "")
                before = setup_cases.left(home, [])
                done = _runs(home, home / "jarvis/.venv", words, stdin)
                if done[0] == ON_ITS_OWN and "-m jarvis_host.cli" in done[1]:
                    left[0] = True
                    assert setup_cases.left(home, []) == before
                    assert not (home / "calls").exists()
                    return of_python(args)
                return _told(done)

            patch.setattr(setup, "cmd_setup", runs)
        given = {"runs": SETUPS["runs"], "texts": []}
        answer = setup_cases.answer(home, patch, capfd, case, given)
        if home.name == "rust" and "speech_process" in case.get("settings", ""):
            # Python says so as it reads the settings, which it did before the part asked here.
            assert answer["err"].startswith(SETTING_GONE), case["about"]
            answer["err"] = answer["err"].removeprefix(SETTING_GONE)
        texts = given["texts"]
        for name, entry in answer["left"].items():
            if not name.endswith("/") and entry[0] != "link":
                entry[1] = texts[entry[1]]
        return answer

    python, rust = _both_sides(tmp_path, monkeypatch, ask)

    assert rust == python, case["about"]
    if left[0]:  # Python says what is wrong with a value, and with settings it cannot read
        assert (python["code"], python["calls"]) == (2, []), case["about"]


@pytest.mark.parametrize("at", range(len(GONE["cases"])))
def test_an_uninstall_does_and_says_what_python_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], at: int
) -> None:
    case = GONE["cases"][at]
    is_there = any(name.startswith(f"{INSTALLED}/") for name in case.get("files", {}))
    if not is_there or "0" in map(
        case.get("rights", {}).get, (INSTALLED, INSTALLED.removesuffix("/.venv"))
    ):
        # A program cannot run from an environment that is gone or shut, so both run from another.
        case = {"runs_from": "jarvis/.venv"} | case

    def ask(home: Path, patch: pytest.MonkeyPatch) -> Case:
        told: list[Case] = []
        if home.name == "rust":
            of_python = uninstall.cmd_uninstall
            venv = home / case.get("runs_from", INSTALLED)

            def runs(args: argparse.Namespace) -> int:
                flags = dict.fromkeys(case.get("flags", []), True)
                words, typed = _words("uninstall", flags), case.get("typed")
                meanwhile = None if typed is None else case.get("meanwhile", {})
                done = _runs(home, venv, words, typed or "", meanwhile)
                if done[0] == ON_ITS_OWN and "-m jarvis_host.cli" in done[1]:
                    assert not (home / "calls").exists()
                    return of_python(args)
                if "agent" in flags:
                    told.append(json.loads(done[1]))
                    return done[0]
                return _told(done)

            patch.setattr(uninstall, "cmd_uninstall", runs)
        answer = uninstall_cases.answer(home, patch, capfd, case, GONE.get("runs", {}))
        fields = answer.pop("answer")
        if told:
            said = json.loads(json.dumps(told[0]).replace(str(home), services_cases.HOME))
            errors = "".join(f"{line}\n" for line in said.pop("errors", []))
            assert (said.pop("command"), said.pop("ok")) == ("uninstall", answer["code"] == 0)
            assert said.pop("exit") == answer["code"]
            return answer | {"out": "", "err": errors, "answer": said}
        if "agent" in case.get("flags", []):
            return answer | {"out": "", "answer": fields or {}}
        return answer

    # What is wrong with a record that is no JSON, each side says in words of its own.
    python, rust = (
        re.sub(r"is not JSON: .*?; the known", "is not JSON; the known", json.dumps(side))
        for side in _both_sides(tmp_path, monkeypatch, ask)
    )

    assert rust == python, case["about"]


UNIT = "config/systemd/user/jarvis.service"


class _Asked:
    """An uninstall at a terminal, which waits at its question."""

    def __init__(self, both: Both) -> None:
        super().__init__()
        self.both = both
        both.lay_out(
            {"files": {UNIT: services.jarvis_unit()}, "units": {"jarvis.service": "active"}}
        )
        self.keyboard, terminal = os.openpty()
        # Each becomes the next, so the program has the terminal and hears its Ctrl+C.
        words = [SETSID, "--ctty", NAMED, "command", str(both.environment), "uninstall"]
        self.started = subprocess.Popen(
            words, env=both.env(), stdin=terminal, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        os.close(terminal)
        said = _until_asked(self.started)
        assert said.endswith(QUESTION.encode()), said

    def ends(self, typed: bytes) -> tuple[int, str]:
        os.write(self.keyboard, typed)
        rest, _ = self.started.communicate(timeout=20)
        os.close(self.keyboard)
        return self.started.returncode, rest.decode()

    @property
    def changes(self) -> list[str]:
        """What systemd was told to do, and not only asked."""
        calls = (self.both.home / "stand-in/calls").read_text(encoding="utf-8").splitlines()
        return [call for call in calls if "is-active" not in call]

    @property
    def is_there(self) -> bool:
        return (self.both.home / UNIT).exists()


@pytest.mark.parametrize("typed", [b"yes\n", b" YES \n", b"y\n", b"\n", b"\x04", b"\x03"])
def test_only_a_typed_yes_uninstalls(both: Both, typed: bytes) -> None:
    asked = _Asked(both)
    assert asked.changes == []

    code, said = asked.ends(typed)

    if typed.strip().lower() == b"yes":
        assert (code, asked.is_there) == (0, False)
        assert "Jarvis is uninstalled." in said
        return
    assert (code, asked.is_there) == (-signal.SIGINT if typed == b"\x03" else 1, True)
    assert asked.changes == []
    if typed != b"\x03":
        assert said == "Nothing was removed.\n"


def test_an_uninstall_waits_for_no_update_that_runs(both: Both) -> None:
    """The update would make again what goes, and start it."""
    case: Case = {"files": {UNIT: services.jarvis_unit()}, "units": {"jarvis.service": "active"}}
    with both.ready(case):
        state = both.home / "state/jarvis-host"
        state.mkdir(parents=True, exist_ok=True)
        words = [NAMED, "command", str(both.environment), "uninstall", "--yes"]
        with (state / "update.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ended = subprocess.run(
                words, env=both.env(), capture_output=True, text=True, check=False
            )
        assert (ended.returncode, (both.home / UNIT).exists()) == (update.BUSY, True)
        assert "another update is in progress" in ended.stderr
        calls = (both.home / "stand-in/calls").read_text(encoding="utf-8")
        assert "stop" not in calls
        assert "disable" not in calls
        ended = subprocess.run(words, env=both.env(), capture_output=True, check=False)
        assert (ended.returncode, (both.home / UNIT).exists()) == (0, False)


def test_a_unit_that_somebody_puts_there_at_the_question_stays(both: Both) -> None:
    """Without a record only its text says whose it is."""
    asked = _Asked(both)
    (both.home / UNIT).write_text("[Unit]\nDescription=my own\n", encoding="utf-8")

    code, said = asked.ends(b"yes\n")

    assert (code, asked.is_there, asked.changes) == (1, True, [])
    assert "is not a unit Jarvis wrote: left alone" in said


@pytest.mark.parametrize("command", ["uninstall", "stop"])
def test_the_note_of_an_update_that_was_cut_short_goes(both: Both, command: str) -> None:
    """Jarvis stays off after both, whatever that update had stopped."""
    note = "state/jarvis-host/update-unfinished.json"
    holds = json.dumps({"version": 1, "boot": "a", "ran": ["voice"], "moves": None})
    case: Case = {
        "files": {UNIT: services.jarvis_unit(), note: holds},
        "units": {"jarvis.service": "active"},
    }
    with both.ready(case):
        (both.home / note).chmod(0o600)
        words = [command, *(["--yes"] if command == "uninstall" else [])]
        line = [NAMED, "command", str(both.environment), *words]
        ended = subprocess.run(line, env=both.env(), capture_output=True, text=True, check=False)
        assert ended.returncode == 0, ended
        assert not (both.home / note).exists()
        assert ("cut short" in ended.stdout) == (command == "uninstall")


def test_an_agent_at_a_terminal_is_not_asked_for_the_key(both: Both) -> None:
    both.lay_out(case_of("setup"))
    keyboard, terminal = os.openpty()
    words = [SETSID, "--ctty", NAMED, "command", str(both.environment), "--agent", "setup"]
    try:
        ended = subprocess.run(
            [*words, "--remote", "http://127.0.0.1:1"],
            env=both.env(),
            stdin=terminal,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert not select.select([keyboard], [], [], 0)[0]  # nothing was shown there
    finally:
        os.close(keyboard)
        os.close(terminal)
    told = json.loads(ended.stdout)
    assert (ended.returncode, told["ok"]) == (2, False)
    assert "supply it on stdin" in told["errors"][0]


def _files(left: Left) -> dict[str, object]:
    """What is left, with any new key taken for the same one."""
    key = re.compile(r"(?<=STRATA_API_KEY=)[\w-]+")
    return {name: key.sub("a key", str(of)) for name, of in left.files.items()}


def test_an_uninstall_that_is_killed_is_finished_by_the_next(both: Both) -> None:
    case: Case = {"files": {UNIT: services.jarvis_unit()}, "units": {"jarvis.service": "active"}}
    whole = both.program(case, "uninstall", "--yes")
    assert (whole.code, UNIT in whole.files) == (0, False)
    for verb in sorted({call.split()[1] for call in whole.calls} - {"is-active"}):
        kills = {f"{verb}.does": f': > "{both.home}/stand-in/units/{verb}.does"; kill -9 $PPID\n'}
        with both.ready(case | {"units": case["units"] | kills}):
            words = [NAMED, "command", str(both.environment), "uninstall", "--yes"]
            ended = subprocess.run(words, env=both.env(), capture_output=True, check=False)
            assert ended.returncode == -signal.SIGKILL, verb
            again = subprocess.run(words, env=both.env(), capture_output=True, check=False)
            assert (again.returncode, (both.home / UNIT).exists()) == (0, False), verb
        found = {name for name in both.home.rglob("*") if "stand-in" not in name.parts}
        assert not [name for name in found if name.name.endswith(".service")], verb


def test_a_setup_that_is_killed_is_finished_by_the_next(both: Both) -> None:
    """It may have written some of its files, each of them whole."""
    case, words = case_of("setup"), ["setup", "--enable"]
    whole = both.program(case, *words)
    assert whole.code == 0, whole
    for verb in sorted({call.split()[1] for call in whole.calls} - {"is-active"}):
        kills = {f"{verb}.does": f': > "{both.home}/stand-in/units/{verb}.does"; kill -9 $PPID\n'}
        with both.ready(case | {"units": kills}):
            line = [NAMED, "command", str(both.environment), *words]
            ended = subprocess.run(line, env=both.env(), capture_output=True, check=False)
            assert ended.returncode == -signal.SIGKILL, verb
            again = subprocess.run(line, env=both.env(), capture_output=True, check=False)
            assert again.returncode == 0, (verb, again.stderr)
            left = both.left(0, "", "")
        assert _files(left) == _files(whole), verb


def test_a_record_that_cannot_be_read_stays_when_nothing_is_added(
    both: Both, capfd: pytest.CaptureFixture[str]
) -> None:
    both.settle = lambda left: left._replace(files=_files(left))
    record, later = "state/jarvis-host/installed.json", '{"version": 2, "units": ["a.service"]}'
    left = both.same(capfd, {"files": {record: later}, "settings": ""}, "setup")
    assert left.files[record] == (later, "600")


def test_two_setups_at_once_leave_one_whole_setup(both: Both) -> None:
    case, words = case_of("setup"), ["setup", "--enable"]
    whole = _files(both.program(case, *words))
    line = [NAMED, "command", str(both.environment), *words]
    for _ in range(4):
        with both.ready(case):
            started = [
                subprocess.Popen(line, env=both.env(), stdout=subprocess.DEVNULL) for _ in range(3)
            ]
            assert [one.wait(30) for one in started] == [0, 0, 0]
            assert _files(both.left(0, "", "")) == whole


def test_a_setup_waits_for_another_that_changes_the_mode(both: Both) -> None:
    lock = both.home / "state/jarvis-host/mode.lock"
    with both.ready(case_of("setup", files={"state/jarvis-host/mode.lock": ""})):
        line = [NAMED, "command", str(both.environment), "setup"]
        with lock.open(encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with subprocess.Popen(line, env=both.env(), stdout=subprocess.DEVNULL) as started:
                time.sleep(0.5)
                assert started.poll() is None
                assert not (both.home / UNIT).exists()
                fcntl.flock(held, fcntl.LOCK_UN)
                assert started.wait(20) == 0
        assert (both.home / UNIT).exists()


def test_without_systemd_both_say_so(both: Both, capfd: pytest.CaptureFixture[str]) -> None:
    both.has_systemctl = False
    both.settle = lambda left: left._replace(files=_files(left))
    installed: Case = {"files": {UNIT: services.jarvis_unit()}, "settings": ""}
    for agent in ([], ["--agent"]):
        both.same(capfd, installed, "uninstall", "--yes", *agent)
        both.same(capfd, case_of("setup"), "setup", "--enable", *agent)


@pytest.mark.parametrize("agent", [[], ["--agent"]])
def test_the_sandbox_is_not_uninstalled_by_itself(
    both: Both, capfd: pytest.CaptureFixture[str], agent: list[str]
) -> None:
    case: Case = {"files": {UNIT: services.jarvis_unit()}, "settings": "", "sandbox": True}
    both.same(capfd, case, "uninstall", "--yes", *agent)
    left = both.same(capfd, case, "setup", *agent)
    assert left.code == 2
    assert not left.calls


@pytest.mark.parametrize("folder", ["config/jarvis-host", "config/systemd/user", "state"])
def test_what_cannot_be_written_or_removed_is_said(
    both: Both, capfd: pytest.CaptureFixture[str], folder: str
) -> None:
    """The folder takes nothing new and lets nothing go."""
    both.settle = lambda left: left._replace(files=_files(left))
    lay_out, shut = both.lay_out, both.home / folder

    def with_it_shut(case: Case) -> None:
        if shut.exists():
            shut.chmod(0o700)
        lay_out(case)
        shut.mkdir(parents=True, exist_ok=True)
        shut.chmod(0o500)

    both.lay_out = with_it_shut
    case = case_of("setup", files={UNIT: services.jarvis_unit()})
    try:
        for words in (["setup"], ["uninstall", "--yes"], ["uninstall", "--yes", "--agent"]):
            both.same(capfd, case, *words)
    finally:
        shut.chmod(0o700)


VALUES = {
    "--remote": ["http://127.0.0.1:18080", "http://10.0.0.9:9", "https://127.0.0.1:1", "ftp://a"],
    "--listen": ["127.0.0.1", "0.0.0.0", "192.168.7.7", "8.8.8.8", "::1"],  # ruff: ignore[hardcoded-bind-all-interfaces] - a value
    "--ssh-target": ["me@box", "box", "-oProxy=x"],
    "--spotify-client-id": ["0123456789abcdef0123456789abcdef", "short"],
    "--data-dir": ["{home}/data/models", "models", "~/m"],
    "--run-config": ["{home}/install/run.json", "{home}/install/none.json", ""],
    "--coding-run-config": ["{home}/install/run.json", "none.json"],
    "--strata-home": ["{home}/strata-home", "relative"],
    "--strata-components-parent": ["{home}/components"],
    "--name": ["Ada", "", "a\nb"],
    "--personality": ["Dry, brief.", " "],
    "--address": ["friend"],
    "--mic": ["a_source.monitor", ""],
    "--strata-vram-reserve-mib": ["2048", "-1", "+5", "1_0", "99999999999999999999"],
    "--update-branch": ["dev", "../x", ""],
}
FLAGS = ("--backend", "--local", "--enable", "--has-run-config", "--allow-plain-http")


def _units(chance: random.Random) -> Case:
    """Return the units a home has, how each is, and which calls of `systemctl` go wrong."""
    case: Case = {"files": {}, "links": {}, "units": {}}
    for unit in (services.JARVIS_UNIT, services.STRATA_UNIT, services.SPEECH_UNIT):
        place = f"config/systemd/user/{unit}"
        about = next(line for line in OURS[unit] if line.startswith("Description="))
        if chance.random() < 0.6:
            case["files"][place] = f"[Unit]\n{about if chance.random() < 0.9 else ''}\n"
        elif chance.random() < 0.1:
            case["links"][place] = f"{services_cases.HOME}/elsewhere"
        case["units"][unit] = chance.choice(["active", "inactive", "failed"])
        if chance.random() < 0.08:
            case["units"][f"{unit}.fails"] = ""
    verbs = ("stop", "daemon-reload", "reset-failed", "enable", "disable", "restart")
    case["units"] |= {f"{verb}.fails": "" for verb in verbs if chance.random() < 0.05}
    return case


def _home(chance: random.Random) -> Case:
    case: Case = _units(chance) | {"settings": "", "sandbox": chance.random() < 0.1}
    if chance.random() < 0.8:
        served = case_of("setup")
        case |= {"files": served.get("files", {}) | case["files"]}
        case |= {name: served[name] for name in ("settings", "run")}
    if chance.random() < 0.1:
        wrong = ["[strata\n", "schema_version = 1\n", "[strata]\nport = 1\n"]
        case["settings"] = chance.choice(wrong)
    if chance.random() < 0.2:
        version = chance.choice([1, 1, 1, 2])
        record = {"version": version, "units": chance.sample(sorted(OURS), 2), "folders": []}
        case["files"]["state/jarvis-host/installed.json"] = json.dumps(record)
    return case


def _command(chance: random.Random, home: Path) -> list[str]:
    if chance.random() < 0.35:
        words = ["uninstall", *(["--yes"] if chance.random() < 0.8 else [])]
        words += [flag for flag in ("--remove-config", "--remove-data") if chance.random() < 0.05]
    else:
        words = ["setup", *(flag for flag in FLAGS if chance.random() < 0.2)]
        for option in chance.sample(sorted(VALUES), chance.choice([0, 0, 1, 1, 2, 3])):
            value = chance.choice(VALUES[option]).replace(services_cases.HOME, str(home))
            words += [f"{option}={value}"] if chance.random() < 0.5 else [option, value]
    if chance.random() < 0.4:
        words.insert(chance.randrange(2), "--agent")
    return words


def test_homes_nobody_thought_of(both: Both, capfd: pytest.CaptureFixture[str]) -> None:
    both.settle = lambda left: left._replace(files=_files(left))
    for at in range(COUNT):
        chance = random.Random(f"{SEED}-{at}")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes
        case, words = _home(chance), _command(chance, both.home)
        both.has_systemctl = chance.random() < 0.95
        both.stdin = chance.choice(["", "a-key-that-is-long-enough\n", "two words\n"])
        both.same(capfd, case, *words)


def test_a_key_typed_at_a_terminal_is_not_shown(both: Both) -> None:
    both.lay_out({})
    keyboard, terminal = os.openpty()
    line = [NAMED, "command", str(both.environment), "setup", "--remote=http://127.0.0.1:18080"]
    with subprocess.Popen(
        [SETSID, "--ctty", *line],
        env=both.env(),
        stdin=terminal,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as started:
        shown = b""
        while b"Strata API key: " not in shown:
            shown += os.read(keyboard, 4096)
        until = time.monotonic() + 10
        while termios.tcgetattr(terminal)[3] & termios.ECHO and time.monotonic() < until:
            time.sleep(0.01)
        os.write(keyboard, b"a-key-of-" + b"x" * 40 + b"\n")
        said, _ = started.communicate(timeout=20)
        os.set_blocking(keyboard, False)
        with contextlib.suppress(OSError):
            shown += os.read(keyboard, 4096)
        assert started.returncode == 0, said
    os.close(terminal)
    os.close(keyboard)
    assert b"a-key-of-" not in shown + said
    kept = list((both.home / "state").rglob("strata-remote.json"))
    assert [path.stat().st_mode & 0o777 for path in kept] == [0o600]
    assert "a-key-of-" in kept[0].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "words",
    [
        ["setup", "--agent"],
        ["setup", "--agent", "--listen", "10.0.0.1"],
        ["setup", "--agent", "--enable", "--has-run-config"],
        ["setup", "--backend", "--agent", "--listen=0.0.0.0"],
        ["setup", "--strata-vram-reserve-mib", "nine"],
        ["setup", "--name", "x" * 200],
    ],
    ids=" ".join,
)
def test_an_agent_is_told_the_same(
    both: Both, capfd: pytest.CaptureFixture[str], words: list[str]
) -> None:
    both.settle = lambda left: left._replace(files=_files(left))
    both.same(capfd, {}, *words)

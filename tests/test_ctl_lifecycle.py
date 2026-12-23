"""`jarvisctl start`, `stop`, `restart` and `migrate-paths` in Rust do and say what Python does.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. Every
`systemctl` is `contracts/cases/systemctl.sh`, in made-up homes. `JARVIS_LIFECYCLE_SEED` and
`JARVIS_LIFECYCLE_CASES` say which homes are made up, and how many.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import logging
import os
import random
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast, override

import pytest
from ctl_cases import NAMED, OLD_SETTINGS, environment, pytestmark
from services_cases import HOME, write

from jarvis import config, config_migrate, contract, paths
from jarvis_host import modes, ramguard, services
from jarvis_host import paths as host_paths
from jarvis_host.cli import start

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from services_cases import Case

__all__ = ["environment", "pytestmark"]

ROOT = Path(__file__).resolve().parent.parent
STAND_IN = ROOT / "contracts" / "cases" / "systemctl.sh"
CASES = json.loads((ROOT / "contracts/cases/lifecycle.json").read_text(encoding="utf-8"))
SEED = int(os.environ.get("JARVIS_LIFECYCLE_SEED", "1"))
COUNT = int(os.environ.get("JARVIS_LIFECYCLE_CASES", "24"))
UNITS = (services.JARVIS_UNIT, services.STRATA_UNIT, services.SPEECH_UNIT)
SINCE = ("Tue 2020-12-22 20:19:31.123456 UTC", "Fri 2090-12-22 20:19:31.123456 UTC")
FOLDERS = ("config", "state", "data", "cache")
_FREE = re.compile(r"[0-9.]+ GiB available")
_NEW = re.compile(r"\.([a-z-]+\.[a-z]+)\.\w+\.tmp")  # a file on its way to its name


class Left(NamedTuple):
    """What a command says and leaves."""

    code: int
    out: str
    err: str
    calls: list[str]
    files: dict[str, object]


def _files(home: Path) -> dict[str, object]:
    """Return what is in the user's folders, with rights; of the audit log all but when."""
    found: dict[str, object] = {}
    for top in FOLDERS:
        for path in sorted((home / top).rglob("*")):
            name, seen = str(path.relative_to(home)), path.lstat()
            rights = f"{stat.S_IMODE(seen.st_mode):o}"
            if path.is_symlink():
                found[name] = ("link", str(path.readlink()))
            elif path.is_dir():
                found[name] = ("folder", rights)
            elif path.name == "audit.jsonl" and path.read_text("utf-8").startswith("{"):
                lines = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
                # `credit` is what the server's unit holds just now, which goes up and down.
                kept = [
                    {
                        k: v > 0 if k == "credit" else v
                        for k, v in line.items()
                        if k not in {"ts", "available"}
                    }
                    for line in lines
                ]
                found[name] = (kept, rights)
            elif path.is_file():
                found[name] = (path.read_text("utf-8"), rights)
            else:
                found[name] = "something else"
    return found


def _is_read(settings: str) -> bool:
    """Whether the settings are right. Python says what is wrong with others."""
    try:
        config.parse(settings.replace(HOME, "/home"), Path("config.toml"))
    except config.ConfigError:
        return False
    return True


class Both:
    """Runs a command through each side from the same start, and looks at what each leaves."""

    def __init__(self, environment: Path, home: Path) -> None:
        super().__init__()
        self.environment = environment
        self.home = home
        self.bin = home / "stand-in" / "bin"
        self.has_systemctl = True
        # What each side may leave in a way of its own, such as a new key, made the same.
        self.settle: Callable[[Left], Left] = lambda left: left
        self.stdin = ""

    def lay_out(self, case: Case) -> None:
        for name in (*FOLDERS, "install", "models", "packs", "components", "stand-in"):
            shutil.rmtree(self.home / name, ignore_errors=True)
        for name in FOLDERS:
            (self.home / name).mkdir()
        self.bin.mkdir(parents=True)
        (self.home / "stand-in/units").mkdir()
        if self.has_systemctl:
            shutil.copy(STAND_IN, self.bin / "systemctl")
        if name := case.get("run"):
            self._serve(CASES["runs"][name], case.get("missing", []))
        for file, holds in case.get("files", {}).items():
            write(self.home, file, holds)
        for link, target in case.get("links", {}).items():
            (self.home / link).parent.mkdir(parents=True, exist_ok=True)
            (self.home / link).symlink_to(target.replace(HOME, str(self.home)))
        write(self.home, "config/jarvis-host/config.toml", case.get("settings", ""))
        for unit, state in case.get("units", {}).items():
            write(self.home, f"stand-in/units/{unit}", f"{state}\n")
        if case.get("sandbox"):
            write(self.home, "state/jarvis-host/profile", "sandbox\n")

    def _serve(self, run: Case, missing: list[str]) -> None:
        """Write a run config and the files it names, but for those that are missing."""
        write(self.home, "install/run.json", run["data"])
        for file in run["files"]:
            if file not in missing:
                write(self.home, file, "")

    @contextlib.contextmanager
    def ready(self, case: Case) -> Generator[None]:
        self.lay_out(case)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys, "executable", str(self.environment / "bin/python"))
            if case.get("served"):  # what an earlier `setup` or `restart` wrote
                text = case["settings"].replace(HOME, str(self.home))
                cfg = modes.effective(config.parse(text, Path("config.toml")), modes.current())
                services.write_strata_profile(cfg)
                services.write_strata_unit(cfg, services.key_file(cfg))
        lock = self.home / "state/jarvis-host/mode-answering.lock"
        with contextlib.ExitStack() as held:
            if case.get("answering"):
                write(self.home, "state/jarvis-host/mode-answering.lock", "")
                fcntl.flock(held.enter_context(lock.open(encoding="utf-8")), fcntl.LOCK_SH)
            yield

    def left(self, code: int, out: str, err: str) -> Left:
        calls = self.home / "stand-in/calls"
        said = calls.read_text("utf-8").splitlines() if calls.exists() else []
        same = [_FREE.sub("so much available", text) for text in (out, err)]
        same = [_NEW.sub(r"\1", text) for text in same]
        return Left(code, same[0], same[1], said, _files(self.home))

    def env(self) -> dict[str, str]:
        return dict(os.environ) | {"PATH": f"{self.bin}:{os.environ['PATH']}"}

    def program(self, case: Case, *words: str) -> Left:
        with self.ready(case):
            done = subprocess.run(
                [NAMED, "command", self.environment, *words],
                input=self.stdin,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=self.env(),
            )
            assert "panicked" not in done.stderr
            return self.left(done.returncode, done.stdout, done.stderr)

    def python(self, capfd: pytest.CaptureFixture[str], case: Case, *words: str) -> Left:
        real = subprocess.run

        def run(args: list[str], **how: Any) -> subprocess.CompletedProcess[Any]:  # ruff: ignore[any-type] - as `subprocess.run`
            if args[0] != "systemctl":
                pytest.fail(f"a command that no case has: {args}")
            if not self.has_systemctl:
                raise FileNotFoundError(2, "No such file or directory", "systemctl")
            # The tests let nothing start a program of that name.
            stand_in = self.bin / "stand-in"
            if not stand_in.exists():
                stand_in.symlink_to("systemctl")
            return real([str(stand_in), *args[1:]], **how)

        with self.ready(case), pytest.MonkeyPatch.context() as patch:
            patch.setattr(subprocess, "run", run)
            patch.setattr(sys, "executable", str(self.environment / "bin/python"))
            patch.setattr(sys, "prefix", str(self.environment))
            patch.setattr(sys, "stdin", io.StringIO(self.stdin))
            patch.setattr(ramguard, "MEMINFO", Path("/proc/meminfo"))
            # As in a process of its own: it said nothing before, and no one but it has the log.
            patch.setattr(config_migrate, "_WARNED", set[str]())
            patch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())
            patch.setattr(paths, "_app", [paths.USER_APP])
            patch.setattr(paths, "_selected", [paths.LIVE])
            capfd.readouterr()
            try:
                code = start.main(words)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
            said = capfd.readouterr()
            return self.left(code, said.out, said.err)

    def same(self, capfd: pytest.CaptureFixture[str], case: Case, *words: str) -> Left:
        rust = self.program(case, *words)
        python = self.python(capfd, case, *words)
        if rust.code == 7 and "-m jarvis_host.cli" in rust.out:
            assert not rust.calls, "Python was asked after something was done"
            assert "setup" in words or not _is_read(case["settings"]), (case, words)
            return python
        assert self.settle(rust) == self.settle(python), (case, words)
        return rust


@pytest.fixture
def both(environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Both:
    home = tmp_path / "a home"
    home.mkdir()
    for name in FOLDERS:
        monkeypatch.setenv(f"XDG_{name.upper()}_HOME", str(home / name))
    return Both(environment, home)


# Without how much memory is free and who waits for whom, which `test_lifecycle_cases.py` and its
# Rust sister have. A program for users can be told neither.
WHOLE = [case for case in CASES["cases"] if not {"free_kib", "held", "locked"} & case.keys()]


@pytest.mark.parametrize("case", WHOLE, ids=lambda case: f"{case['command']}: {case['about']}")
def test_every_case_is_the_same_as_a_whole_command(
    both: Both, capfd: pytest.CaptureFixture[str], case: Case
) -> None:
    for words in ([case["command"]], [case["command"], "--agent"]):
        left = both.same(capfd, case, *words)
        assert left.code == case["does"]["code"]


@pytest.mark.parametrize("command", ["start", "stop", "restart"])
@pytest.mark.parametrize("agent", [[], ["--agent"]])
def test_what_is_known_before_is_the_same(
    both: Both, capfd: pytest.CaptureFixture[str], command: str, agent: list[str]
) -> None:
    """Notes on old settings, a refusal for want of memory, a start that fails, a sandbox."""
    old = case_of(command, settings=OLD_SETTINGS)
    assert "no longer" in "".join(both.same(capfd, old, command, *agent)[1:3])
    short = case_of(command)
    short["settings"] = short["settings"].replace(
        "[strata]", "[strata]\nmin_free_ram_mib = 1048576"
    )
    left = both.same(capfd, short, command, *agent)
    assert ("state/jarvis-host/audit.jsonl" in left.files) == (command != "stop")
    fails = case_of(command, units={f"{services.STRATA_UNIT}.breaks": "once"})
    left = both.same(capfd, fails, command, *agent)
    assert ("Job for" in left.out + left.err) == (command != "stop")
    wrong = {"config/jarvis-host/sandbox/config.toml": "[strata\n"}
    left = both.same(capfd, case_of(command, sandbox=True, files=wrong), command, *agent)
    assert left.code == (2 if command == "start" else 0)


def _settings(chance: random.Random) -> str:
    model = 'home = "{home}/strata-home"\ncomponents_parent = "{home}/components"\n'
    if chance.random() < 0.8:
        model += 'run_config = "{home}/install/run.json"\n'
    if chance.random() < 0.2:
        model += "min_free_ram_mib = 1048576\n"
        model += "allow_low_ram = true\n" if chance.random() < 0.3 else ""
    roles = {
        "local": f"[strata]\n{model}",
        "backend": f'[strata]\nmode = "backend"\n{model}',
        "remote": '[strata]\nmode = "remote"\nurl = "http://127.0.0.1:18080"\n',
    }
    lines = roles[chance.choices(["local", "backend", "remote"], [6, 2, 2])[0]]
    if chance.random() < 0.7:
        return lines
    return chance.choice([lines, "schema_version = 1\n" + lines, "[strata\n", OLD_SETTINGS])


def _units(chance: random.Random) -> dict[str, str]:
    """Return how each unit is, and which calls of `systemctl` go wrong."""
    units: dict[str, str] = {}
    for unit in UNITS:
        states = ["active", "inactive", "failed", "activating", "deactivating"]
        units[unit] = chance.choices(states, [5, 4, 2, 1, 1])[0]
        wrong = [f"{unit}.{how}" for how in ("skips", "fails") if chance.random() < 0.08]
        units |= dict.fromkeys(wrong, "")
    if chance.random() < 0.9:  # the server began long before its files were written, or long after
        units[f"{services.STRATA_UNIT}.since"] = chance.choice([*SINCE, "n/a"])
    verbs = ("stop", "daemon-reload", "reset-failed", "try-restart")
    return units | {f"{verb}.fails": "" for verb in verbs if chance.random() < 0.05}


def _own_files(chance: random.Random) -> dict[str, str]:
    files: dict[str, str] = {}
    if chance.random() < 0.4:
        files[f"config/systemd/user/{services.SPEECH_UNIT}"] = "[Service]\n"
    if chance.random() < 0.4:
        wants = f"Wants={services.STRATA_UNIT}\n" if chance.random() < 0.6 else ""
        files[f"config/systemd/user/{services.JARVIS_UNIT}"] = f"[Unit]\n{wants}"
    if chance.random() < 0.3:
        mode = chance.choice(["coding", "normal"])
        files["state/jarvis-host/mode.json"] = json.dumps({"version": 1, "mode": mode})
    return files


def _made_up(chance: random.Random) -> tuple[Case, list[str]]:
    """Return a home nobody thought of, and a command for it."""
    settings = _settings(chance)
    missing = ["models/q4.gguf"] if chance.random() < 0.1 else []
    can_serve = "[strata]\nhome" in settings and "run_config" in settings and not missing
    answering = chance.random() < 0.15
    linked = not answering and chance.random() < 0.05
    case: Case = {
        "settings": settings,
        "run": "engine",
        "units": _units(chance),
        "files": _own_files(chance),
        "links": {"state/jarvis-host/mode.lock": "{home}/elsewhere"} if linked else {},
        "sandbox": chance.random() < 0.12,
        "answering": answering,
        "served": can_serve and chance.random() < 0.6,
        "missing": missing,
    }
    words = [chance.choice(["start", "stop", "restart"])]
    if chance.random() < 0.4:
        words.insert(chance.randrange(2), "--agent")
    return case, words


def _any_reader(left: Left) -> Left:
    """What is wrong with a line of TOML, each reader says in words of its own."""
    return left._replace(out=re.sub(r"(config\.toml: ).*?( \(at line )", r"\1…\2", left.out))


def test_homes_nobody_thought_of(both: Both, capfd: pytest.CaptureFixture[str]) -> None:
    both.settle = _any_reader
    for at in range(COUNT):
        chance = random.Random(f"{SEED}-{at}")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes
        case, words = _made_up(chance)
        # Python's restart breaks off without the program, in its own words.
        both.has_systemctl = "restart" in words or chance.random() < 0.95
        both.same(capfd, case, *words)


def test_a_restart_without_systemd_says_so(both: Both) -> None:
    both.has_systemctl = False
    case = next(case for case in WHOLE if case["command"] == "restart" and case.get("served"))

    left = both.program(case, "restart")

    assert (left.code, left.out) == (1, "jarvis: unknown\n")
    assert "could not reach the systemd user manager: [Errno 2]" in left.err


def case_of(command: str, **about: Any) -> Case:  # ruff: ignore[any-type] - a case is JSON
    served = next(
        case
        for case in WHOLE
        if command in {"setup", case["command"]} and "[strata]" in case["settings"]
    )
    return {"command": command, "run": "engine", "settings": served["settings"], **about}


def test_what_cannot_be_written_is_said(both: Both, capfd: pytest.CaptureFixture[str]) -> None:
    folder = both.home / "config/jarvis-host"
    lay_out = both.lay_out

    def shut(case: Case) -> None:
        if folder.exists():
            folder.chmod(0o700)
        lay_out(case)
        (folder / "strata-profile.json").write_text("{}")
        folder.chmod(0o500)

    both.lay_out = shut
    unit = f"config/systemd/user/{services.STRATA_UNIT}"
    case = case_of("restart", files={unit: "[Unit]\n"}, units={services.STRATA_UNIT: "active"})
    try:
        for words in (["restart"], ["restart", "--agent"]):
            assert "settings were left as they were" in both.same(capfd, case, *words).out
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("command", ["start", "stop", "restart"])
@pytest.mark.parametrize("state", ["active", "failed"])
def test_one_that_is_killed_is_made_good_by_the_next(both: Both, command: str, state: str) -> None:
    units = dict.fromkeys(UNITS, state) | {f"{services.STRATA_UNIT}.since": SINCE[0]}
    speech = {f"config/systemd/user/{services.SPEECH_UNIT}": "[Service]\n"}
    case = case_of(command, units=units, files=speech, served=True)
    whole = both.program(case, command)
    called = {call.split()[1] for call in whole.calls}
    states = [(both.home / "stand-in/units" / unit).read_text() for unit in UNITS]
    for verb in sorted(called - {"is-active", "show"}):
        # systemd does what it was told, and nobody hears how it went.
        kills = {f"{verb}.does": f': > "{both.home}/stand-in/units/{verb}.does"; kill -9 $PPID\n'}
        with both.ready(case | {"units": units | kills}):
            words = [NAMED, "command", str(both.environment), command]
            ended = subprocess.run(words, env=both.env(), capture_output=True, check=False)
            assert ended.returncode == -signal.SIGKILL, verb
            again = subprocess.run(words, env=both.env(), capture_output=True, check=False)
            assert again.returncode == 0, verb
        assert _files(both.home) == whole.files, verb
        now = [(both.home / "stand-in/units" / unit).read_text() for unit in UNITS]
        assert now == states, verb


def test_a_restart_waits_for_another_that_writes_the_servers_files(both: Both) -> None:
    case = case_of("restart", served=True, units={services.STRATA_UNIT: "active"})
    with both.ready(case):
        lock = both.home / "state/jarvis-host/mode.lock"
        lock.parent.mkdir(exist_ok=True)
        with lock.open("w", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            words = [NAMED, "command", str(both.environment), "restart"]
            with subprocess.Popen(words, env=both.env(), stdout=subprocess.DEVNULL) as started:
                called = both.home / "stand-in/calls"
                until = time.monotonic() + 10  # a busy computer takes a while to begin
                while not called.exists() and time.monotonic() < until:
                    time.sleep(0.01)
                time.sleep(0.5)
                calls = called.read_text()
                assert started.poll() is None
                assert "daemon-reload" not in calls
                fcntl.flock(held, fcntl.LOCK_UN)
                assert started.wait(20) == 0
        assert "daemon-reload" in called.read_text()


class _Loading(ThreadingHTTPServer):
    """A model server that has its model loaded after some questions."""

    def __init__(self, after: int) -> None:
        super().__init__(("127.0.0.1", 0), _Answers)
        self.after = after
        self.asked: list[str] = []


class _Answers(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = cast("_Loading", self.server)
        server.asked.append(self.path)
        state = "loaded" if len(server.asked) > server.after else "loading"
        body = json.dumps({"data": [{"id": "m", "status": {"value": state}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextlib.contextmanager
def _on_a_terminal(both: Both, after: int, url: str = "") -> Generator[tuple[_Loading, Any, int]]:
    """Run `start` with its errors on a terminal, beside a model server."""
    with _Loading(after) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = url or f"http://127.0.0.1:{server.server_port}/v1"
        case = case_of("start", files={"state/jarvis-host/strata.env": "STRATA_API_KEY=a-key\n"})
        case["settings"] += f'[model]\nbase_url = "{url}"\n'
        with both.ready(case):
            for name in ("journalctl", "tail"):
                write(both.home, f"stand-in/bin/{name}", "#!/bin/sh\necho starting the engine\n")
                (both.bin / name).chmod(0o700)
            screen, terminal = os.openpty()
            words = ["setsid", "--ctty", NAMED, "command", str(both.environment), "start"]
            with subprocess.Popen(
                words,
                env=both.env(),
                stdin=terminal,
                stdout=subprocess.PIPE,
                stderr=terminal,
                text=True,
            ) as started:
                os.close(terminal)
                try:
                    yield server, started, screen
                finally:
                    started.kill()
                    os.close(screen)
        server.shutdown()


def test_on_a_terminal_the_load_is_waited_for(both: Both) -> None:
    with _on_a_terminal(both, 1) as (server, started, screen):
        out, _ = started.communicate(timeout=20)
        assert (started.returncode, out) == (0, "jarvis: active, model server: active\n")
        assert set(server.asked) == {"/v1/models"}
        assert "Starting the engine" in os.read(screen, 1 << 16).decode()


def test_ctrl_c_ends_the_wait_and_not_the_load(both: Both) -> None:
    with _on_a_terminal(both, 1 << 30) as (server, started, screen):
        until = time.monotonic() + 10
        while not server.asked and time.monotonic() < until:
            time.sleep(0.01)
        os.write(screen, b"\x03")
        out, _ = started.communicate(timeout=20)
        assert started.returncode == 0
        assert out.splitlines() == [
            f"jarvis: {services.said('wait_ended')}",
            "jarvis: active, model server: active",
        ]


def test_a_server_that_does_not_answer_does_not_end_the_start(both: Both) -> None:
    with _on_a_terminal(both, 0, "https://127.0.0.1:1/v1") as (_, started, screen):
        assert "Starting the engine" in os.read(screen, 1 << 16).decode()
        os.write(screen, b"\x03")
        out, _ = started.communicate(timeout=20)
        assert started.returncode == 0
        assert out.splitlines()[-1] == "jarvis: active, model server: active"


def _older(both: Both, chance: random.Random) -> None:
    """Fill the older folders, and some of the new ones."""
    both.lay_out({})
    shutil.rmtree(both.home / "config/jarvis-host")
    moves = contract.SERVICES["moves"]
    names = [
        "config.toml",
        "audit.jsonl",
        "skills",
        "ü",
        ".hidden",
        "Z",
        "empty",
        *moves["clients"],
    ]

    def fill(folder: Path, deep: int) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in chance.sample(names, chance.randrange(len(names))):
            path = folder / name
            kind = chance.randrange(6)
            if kind == 0:
                path.symlink_to(chance.choice(["config.toml", "/nonexistent", ".."]))
                os.utime(path, ns=(1, chance.randrange(1 << 60)), follow_symlinks=False)
            elif kind < 3 and deep:
                fill(path, deep - 1)
                path.chmod(chance.choice([0o700, 0o755, 0o500]))
            else:
                path.write_text(f"{folder.name} {chance.random()}")
                path.chmod(chance.choice([0o600, 0o644, 0o400, 0o755]))
        for path in (folder, *(one for one in folder.iterdir() if not one.is_symlink())):
            os.utime(path, ns=(chance.randrange(1 << 60), chance.randrange(1 << 60)))

    for top in ("config", "state", "cache"):
        if chance.random() < 0.85:
            fill(both.home / top / moves["from"], 2)
        if chance.random() < 0.5:
            fill(both.home / top / moves["to"], 1)


def _times(home: Path) -> dict[str, int]:
    """When each entry was changed, but for the folders that something was put into."""
    found = [path for top in FOLDERS for path in (home / top).glob("*/**/*")]
    return {str(path.relative_to(home)): path.lstat().st_mtime_ns for path in found}


def _clear(home: Path) -> None:
    for path in [path for top in FOLDERS for path in (home / top).rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)


@pytest.mark.parametrize("words", [[], ["--dry-run"], ["--agent"], ["--agent", "--dry-run"]])
def test_the_older_folders_are_copied_as_in_python(
    both: Both, capfd: pytest.CaptureFixture[str], words: list[str]
) -> None:
    for at in range(max(4, COUNT // 4)):
        left: list[object] = []
        for side in (NAMED, ""):
            chance = random.Random(f"{SEED}-{at}")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - as above
            _older(both, chance)
            for _again in range(2):
                if side:
                    line = [side, "command", str(both.environment), "migrate-paths", *words]
                    ran = subprocess.run(line, capture_output=True, text=True, check=False)
                    done = (ran.returncode, ran.stdout, ran.stderr)
                else:
                    capfd.readouterr()
                    code = start.main(["migrate-paths", *words])
                    done = (code, *capfd.readouterr())
                left.append((done, _files(both.home), _times(both.home)))
            _clear(both.home)
        assert left[:2] == left[2:], at


def _older_state(both: Both) -> tuple[Path, Path]:
    both.lay_out({})
    old, new = host_paths.legacy_state_dir(), host_paths.host_state_dir()
    (old / "transcripts").mkdir(parents=True)
    for at in range(300):
        (old / "transcripts" / f"{at}.jsonl").write_text("words " * 500)
    return old, new


def test_a_copy_that_was_cut_short_is_none(both: Both) -> None:
    old, new = _older_state(both)
    line = [NAMED, "command", str(both.environment), "migrate-paths"]
    stopped = 0
    for wait in range(1, 40):
        shutil.rmtree(new, ignore_errors=True)
        with subprocess.Popen(line, stdout=subprocess.DEVNULL) as started:
            until = time.monotonic() + 10
            while not (new / ".migrating").exists() and time.monotonic() < until:
                pass
            time.sleep(wait / 2000)
            started.kill()
        stopped += started.wait() == -signal.SIGKILL
        if (new / "transcripts").exists():
            assert len(list((new / "transcripts").iterdir())) == 300
    assert stopped > 2

    assert subprocess.run(line, stdout=subprocess.DEVNULL, check=False).returncode == 0
    assert [path.name for path in new.iterdir()] == ["transcripts"]
    assert _files(both.home)
    assert len(list(old.glob("transcripts/*"))) == 300


def test_what_cannot_be_copied_is_named_and_the_rest_is_copied(both: Both) -> None:
    old, new = _older_state(both)
    (old / "audit.jsonl").write_text("an event\n")
    os.mkfifo(old / "transcripts" / "pipe")
    os.mkfifo(old / "pipe")

    ran = subprocess.run(
        [NAMED, "command", str(both.environment), "migrate-paths"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert ran.returncode == 1
    assert ran.stdout.splitlines() == [
        "ok   copied state/audit.jsonl",
        (
            "FAIL state/transcripts could not be copied  -> "
            f"{old}/transcripts/pipe is neither a file nor a folder"
        ),
        "note skipped 1 existing or user-CLI entry/entries",
    ]
    assert [path.name for path in new.iterdir()] == ["audit.jsonl"]


def test_a_name_cannot_write_on_the_terminal(both: Both) -> None:
    old, _ = _older_state(both)
    (old / "transcripts" / "\x1b]0;title\a").symlink_to("nowhere")
    os.mkfifo(old / "transcripts" / "pipe\x1b[2J")
    (old / "\x1b[31m\nok   copied all").write_text("")
    line = [NAMED, "command", str(both.environment), "migrate-paths"]

    ran = subprocess.run(line, capture_output=True, text=True, check=False, timeout=20)

    assert ran.returncode == 1
    first, second = ran.stdout.splitlines()
    assert first == "ok   copied state/\ufffd[31m\ufffdok   copied all"
    assert second.endswith("pipe\ufffd[2J is neither a file nor a folder")

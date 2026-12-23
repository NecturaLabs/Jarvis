"""Runs the tests of the plugins' downloads with the Rust program behind them.

`JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl JARVIS_PLUGINS_PROGRAM=<host-rs
target>/release/examples/plugins uv run pytest -p rust_plugins_plugin tests/test_plugins.py
tests/test_pluginsync_git.py`. The functions a test calls are Python's by name, and the program does
the work. The `git` it starts is a stand-in that asks the test's own launcher. What the program
leaves to Python fails the test. The number of its answers is said at the end.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from jarvis import __version__, config, paths
from jarvis.audit import AuditLog, last_event
from jarvis_host import cli, pluginsync
from jarvis_host.cli import entry
from jarvis_host.update import UpdateError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis_host.update import Launch

COMMAND = os.environ.get("JARVIS_CTL_PROGRAM", "")
PLUGINS = os.environ.get("JARVIS_PLUGINS_PROGRAM", "")
ROOT = Path(__file__).resolve().parent.parent
LEFT = 7
"""How the stand-in for Python ends."""
ANSWERED: list[str] = []
# These put something in the place of a function of Python's, or look at one alone.
_IN_PYTHON = {
    "test_a_crash_between_the_two_renames_of_a_swap_is_recovered_at_the_next_load",
    "test_a_record_that_cannot_be_written_is_said",
    "test_a_hold_survives_a_marketplace_swap_whose_record_could_not_be_saved",
    "test_a_commit_far_back_on_the_branch_is_found_by_deepening_and_one_pushed_away_is_not",
    "test_text_is_shown_whatever_a_file_or_an_attribute_says_about_it",
}
# The stand-in for Git: its folder has the socket of the test. Git gets no variable that could.
_GIT = """\
#!{python} -IS
import json, os, socket, sys
door = socket.socket(socket.AF_UNIX)
door.connect({door!r})
asked = {{"args": ["git", *sys.argv[1:]], "cwd": os.getcwd(), "env": dict(os.environ)}}
door.sendall(json.dumps(asked).encode() + b"\\n")
said = json.loads(door.makefile("rb").read())
sys.stdout.buffer.write(said["out"].encode("utf-8", "surrogateescape"))
sys.stderr.buffer.write(said["err"].encode("utf-8", "surrogateescape"))
sys.stdout.flush()
sys.exit(said["code"])
"""


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if item.name in _IN_PYTHON:
            item.add_marker(pytest.mark.skip(reason="replaces a function of Python's"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} times")


class Git:
    """Answers the stand-in for Git with the launcher of a test."""

    def __init__(self, folder: Path) -> None:
        """Put the stand-in into `folder` and listen there."""
        super().__init__()
        self.launch: Launch | None = None
        self.wrong: list[BaseException] = []
        self.folder = folder
        door = folder / "door"
        self._door = socket.socket(socket.AF_UNIX)
        self._door.bind(str(door))
        self._door.listen()
        program = folder / "git"
        program.write_text(_GIT.format(python=sys.executable, door=str(door)), encoding="utf-8")
        program.chmod(0o700)
        self._serves = threading.Thread(target=self._serve, daemon=True)
        self._serves.start()

    def _serve(self) -> None:
        while True:
            asking, _ = self._door.accept()
            with asking:
                asked = asking.makefile("rb").readline()
                if not asked:
                    return
                try:
                    said = self._answer(json.loads(asked), asking)
                    asking.sendall(json.dumps(said).encode())
                except BrokenPipeError, ConnectionResetError, UpdateError:
                    pass  # the program stopped its Git
                except BaseException as wrong:  # ruff: ignore[catch-exception-or-base-exception] - said by the test
                    self.wrong.append(wrong)

    def _answer(self, asked: dict[str, Any], asking: socket.socket) -> dict[str, object]:
        def ended() -> bool:
            asking.settimeout(1.5)  # the program looks at what Git makes twice a second
            try:
                return not asking.recv(1)
            except TimeoutError:
                return False

        assert self.launch is not None
        env = asked["env"]
        assert env["PATH"].split(os.pathsep)[0] == str(self.folder)
        done = self.launch(
            tuple(asked["args"]),
            cwd=Path(asked["cwd"]),
            timeout=60,
            env=env | {"PATH": os.environ["PATH"]},  # the real Git, where a test has it
            show=False,
            abort_when=ended if "clone" in asked["args"] else None,
        )
        return {"code": done.returncode, "out": done.stdout, "err": done.stderr}

    def end(self) -> None:
        """Answer no more."""
        with socket.socket(socket.AF_UNIX) as last:
            last.connect(str(self.folder / "door"))
        self._serves.join(5)
        self._door.close()


@pytest.fixture(scope="session")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The Python folder of a checkout with these sources, whose Python only says it was asked."""
    made = tmp_path_factory.mktemp("checkout")
    for name in ("contracts", "host-rs", "cli-rs"):
        (made / name).symlink_to(ROOT / name)
    packages = made / ".venv" / "lib" / "python3.14" / "site-packages"
    (packages / f"jarvis-{__version__}.dist-info").mkdir(parents=True)
    python = made / ".venv" / "bin" / "python"
    python.parent.mkdir()
    python.write_text(f'#!/bin/sh\necho "left to Python: $*"\nexit {LEFT}\n', encoding="utf-8")
    python.chmod(0o700)
    return made / ".venv"


class Program:
    """The functions of `pluginsync` and the command, as the program does them."""

    def __init__(self, git: Git, checkout: Path) -> None:
        """Answer the program's Git with `git`, and be the command of `checkout`."""
        super().__init__()
        self.git = git
        self.checkout = checkout

    def run(
        self, program: Sequence[str | Path], launch: Launch, asked: str = ""
    ) -> tuple[int, str, str]:
        """Run a program and return its exit code and what it said."""
        self.git.launch = launch
        search = f"{self.git.folder}{os.pathsep}{os.environ['PATH']}"
        if getattr(launch, "__name__", "") == "missing":  # a test without Git
            search = "/nonexistent"
        with subprocess.Popen(
            program,
            env=os.environ | {"PATH": search},
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as ran:
            out, err = ran.communicate(asked, timeout=60)
        if self.git.wrong:
            raise self.git.wrong.pop()
        assert "panicked" not in err, err
        ANSWERED.append(str(program[0]))
        return ran.returncode, out, err

    def ask(self, does: str, cfg: config.Config, launch: Launch, **more: object) -> dict[str, Any]:
        """Have one thing done, and return what the program told of it.

        Raises:
            PluginError: it was not done.
        """
        values = {"plugins": cfg.plugins.model_dump(mode="json"), "data_dir": str(cfg.data_dir)}
        asked = {"does": does, "values": values, "most_bytes": pluginsync.MAX_CLONE_BYTES, **more}
        code, out, err = self.run([PLUGINS], launch, json.dumps(asked))
        assert code == 0, err
        told: dict[str, Any] = json.loads(out)
        audit = AuditLog(paths.audit_file())
        for event in told["events"]:
            audit.record("plugin", **event)
        sys.stdout.write(told["out"])
        sys.stderr.write(told["err"])
        if "error" in told:
            raise pluginsync.PluginError(told["error"])
        return told

    def sync(
        self,
        settings: config.PluginsConfig,
        data_dir: Path,
        launch: Launch,
        _audit: AuditLog,
        *,
        update: bool,
        clock: Callable[[], float] = time.time,
    ) -> list[pluginsync.Change]:
        """Do what `pluginsync.sync` does."""
        cfg = config.Config(data_dir=data_dir, plugins=settings)
        changes: list[pluginsync.Change] = []
        for change in self.ask("sync", cfg, launch, clock=clock(), update=update)["answer"]:
            line = change.pop("line")
            lists = {name: tuple(change[name]) for name in ("files", "skill_files", "new_sources")}
            changes.append(pluginsync.Change(**(change | lists)))
            assert changes[-1].line() == line
        return changes

    def review(
        self,
        cfg: config.Config,
        launch: Launch,
        _audit: AuditLog,
        *,
        only: str | None = None,
        accept: str = "",
        clock: Callable[[], float] = time.time,
    ) -> list[dict[str, Any]]:
        """Do what `pluginsync.review` does."""
        told = self.ask("review", cfg, launch, clock=clock(), only=only, accept=accept)
        return told["answer"]

    def update_all(self, cfg: config.Config, launch: Launch, _audit: AuditLog) -> None:
        """Do what `pluginsync.update_all` does."""
        self.ask("update_all", cfg, launch)

    def doctor_notes(self, cfg: config.Config, launch: Launch) -> list[str]:
        """Do what `pluginsync.doctor_notes` does."""
        last = {
            name: event
            for name in self.ask("names", cfg, launch)["answer"]
            if (event := last_event(paths.audit_file(), "plugin", name=name))
        }
        return self.ask("notes", cfg, launch, last=last)["answer"]

    def main(self, words: Sequence[str]) -> int:
        """Be `jarvisctl plugins`."""
        code, out, err = self.run(
            [COMMAND, "command", self.checkout, *words], entry.launch_for_plugins
        )
        assert code != LEFT, out
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def rust_plugins(
    hermetic: list[str],
    checkout: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Program]:
    """Put the program in the place of the functions that the tests call."""
    del hermetic  # it sets the PATH that the program's Git comes before
    assert COMMAND, "JARVIS_CTL_PROGRAM names the built program"
    assert PLUGINS, "JARVIS_PLUGINS_PROGRAM names the built example"
    git = Git(tmp_path_factory.mktemp("git"))
    program = Program(git, checkout)
    python_main = cli.main
    for name in ("sync", "review", "update_all", "doctor_notes"):
        monkeypatch.setattr(pluginsync, name, getattr(program, name))
    monkeypatch.setattr(
        cli, "main", lambda words: (program.main if words[0] == "plugins" else python_main)(words)
    )
    yield program
    git.end()

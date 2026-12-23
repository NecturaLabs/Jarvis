"""`pc_shell` and `run_command` over the program, each command run by the test (ADR 0080).

The program's test build (`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`) judges
the folder, opens what a sandbox shows, builds the command line and says how the command went. What
runs it is the test's own stand-in (`runner`), which is given the same open files. A test that has
the program do something is skipped without that build. A test module lists the fixture
`command_programs` in its `__all__`.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import random
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from rust_relay import RELAYED, Relay, World

from jarvis_host.pc import coding_shell, shell
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Generator, Iterator

    from jarvis.config import CodingShellConfig, ShellConfig
    from jarvis_host.pc.boundary import Boundary


class Ran:
    """How a command went: its exit status (None past its time), its output, and its scope's end."""

    def __init__(self, status: int | None, output: str, *, ended: bool = True) -> None:
        """Say it."""
        self.status, self.output, self.ended = status, output, ended


class Nowhere:
    """No network: a command's own is not the program's."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Find nothing.

        Raises:
            OSError: always.
        """
        raise OSError(host, port)

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> None:
        """Refuse every connection.

        Raises:
            ConnectionRefusedError: always.
        """
        raise ConnectionRefusedError(address, port, name, offered)

    @staticmethod
    def answer(connection: None, stream: socket.socket) -> None:
        """Say nothing."""


class _NeedsBuild(ToolProgram):
    """Stands where the test build is missing: a test that asks it is skipped."""

    @override
    def call(self, name: str, args: dict[str, Any], **_given: Any) -> dict[str, Any]:
        pytest.skip(f"needs the program's test build (JARVIS_TOOLS_RELAYED) for {name}")


_FOLDERS: list[Path] = []
_RELAYS: list[Relay[None]] = []
_COUNT = itertools.count()


def _program(run: Callable[[dict[str, Any]], dict[str, Any]]) -> ToolProgram:
    if not RELAYED:
        return _NeedsBuild(Path("/nonexistent"))
    within = _FOLDERS[0] / f"program-{next(_COUNT)}"
    within.mkdir()
    world = World(time.monotonic, time.sleep, random.SystemRandom(), run=run)
    _RELAYS.append(Relay(Nowhere(), within, world))
    return _RELAYS[-1].program


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def command_programs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """End the programs of one test after it."""
    _FOLDERS[:] = [tmp_path_factory.mktemp("rust")]
    yield
    while _RELAYS:
        _RELAYS.pop().close()


def for_real(*_command: object, **_files: object) -> None:
    """Have the program run the command itself, in a scope of this PC."""


def _said(ran: Ran | None) -> dict[str, Any]:
    if ran is None:
        return {"real": True}
    return {"status": ran.status, "output": ran.output, "ended": ran.ended}


class ShellOps(shell.ShellOps):
    """`pc_shell`, with each command run by `runner`."""

    def __init__(
        self,
        config: ShellConfig,
        home: Path,
        *,
        max_chars: int,
        runner: Callable[..., Ran | None],
        workspace: Path | None = None,
    ) -> None:
        """Start the program."""

        def run(job: dict[str, Any]) -> dict[str, Any]:
            try:
                return _said(runner(job["command"], job["unit"], job["limit"], job["keep"]))
            except OSError, ValueError:
                return {"missing": True}

        super().__init__(config, home, _program(run), max_chars=max_chars, workspace=workspace)


class CodingShell(coding_shell.CodingShell):
    """`run_command`, with each command run by `runner`."""

    def __init__(
        self,
        config: CodingShellConfig,
        boundary: Boundary,
        *,
        max_chars: int,
        runner: Callable[..., Ran | None] | None = None,
        **given: Any,  # ruff: ignore[any-type] - as the class it stands for
    ) -> None:
        """Start the program."""

        def run(job: dict[str, Any]) -> dict[str, Any]:
            line, files = _given(job["command"], job["given"], program.pid)
            if self.caught is not None:
                self.caught.append((line, files))
                return _said(Ran(0, ""))
            if runner is None:
                pytest.fail(f"this test expects no command: {line}")
            try:
                return _said(runner(line, job["unit"], job["limit"], job["keep"], pass_fds=files))
            except OSError:
                return {"missing": True}
            finally:
                for file in files:
                    os.close(file)

        self.caught: list[tuple[list[str], tuple[int, ...]]] | None = None
        program = _program(run)
        super().__init__(config, boundary, program, max_chars=max_chars, **given)

    @contextlib.contextmanager
    def command_line(
        self, command: str, folder: Path, unit: str
    ) -> Generator[tuple[list[str], tuple[int, ...]]]:
        """Give the program's own command line, and what it had open for it."""
        self.caught = []
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + 10
        args = {"command": command, "folder": str(folder), "unit": unit, "until": until}
        said = self._program.call("run_command", args, session="", within=20, setting=self._setting)
        assert said, f"the program gave no answer for {folder}"
        ((line, files),), self.caught = self.caught, None
        try:
            yield line, files
        finally:
            for file in files:
                os.close(file)


def _given(command: list[str], numbers: list[int], pid: int) -> tuple[list[str], tuple[int, ...]]:
    """Open here what the program has open, and name it by the numbers it has here."""
    here = {
        number: os.open(f"/proc/{pid}/fd/{number}", os.O_PATH | os.O_CLOEXEC) for number in numbers
    }
    line = list(command)
    for index, word in enumerate(command):
        if word.endswith("bind-fd"):
            line[index + 1] = str(here[int(command[index + 1])])
    return line, tuple(here.values())

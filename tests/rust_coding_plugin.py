"""Runs the tests of `run_command` with the Rust program at work (ADR 0080).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p
rust_coding_plugin tests/test_pc_coding_shell.py`. The program judges the folder, opens what the
sandbox shows and builds the command line; what runs it is the test's own stand-in, which is given
the same open files. A call that the program has no answer for fails the test, where Jarvis would go
on in Python. Commands that go on in the background stay with Python here, as their tests stand in
for its processes: `host-rs/tools-pc/tests/coding.rs` has the same for the program.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import random
import time
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_coding_shell
from rust_commands_plugin import Nowhere
from rust_relay import Relay, World

from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.rustcoding import RustCodingShell

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from pathlib import Path

    from jarvis.config import CodingShellConfig
    from jarvis.operations import Result
    from jarvis_host.pc.boundary import Boundary
    from jarvis_host.pc.shell import OpenRunner

# They change what Python does between its own steps. `host-rs/tools-pc/tests/coding.rs` has the
# same for the program.
PYTHONS_OWN = {
    "test_nothing_runs_when_no_more_files_can_be_opened",
    "test_a_folder_swapped_for_a_link_after_the_check_is_not_opened[False]",
}


def _left(*asked: object, **given: object) -> Any:  # ruff: ignore[any-type] - never returns
    pytest.fail(f"the program left this to Python: {asked} {given}")


class _Shell(RustCodingShell):
    """`run_command` that says so when the program had no answer for a folder."""

    @override
    def run(self, args: dict[str, Any]) -> Result:
        return CodingShell.run(self, args) if args.get("background") else super().run(args)

    caught: list[tuple[list[str], tuple[int, ...]]] | None = None

    @override
    @contextlib.contextmanager
    def command_line(
        self, command: str, folder: Path, unit: str, *, port: int | None = None
    ) -> Generator[tuple[list[str], tuple[int, ...]]]:
        """Give the program's own command line, and what it had open for it."""
        if port is not None:  # it goes on in the background
            with super().command_line(command, folder, unit, port=port) as made:
                yield made
            return
        self.caught = []
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        args = {"command": command, "folder": str(folder), "unit": unit, "until": now + 10}
        said = self._program.call("run_command", args, session="", within=20, setting=self._setting)
        if not said:
            _left(command, folder)
        ((line, files),), self.caught = self.caught, None
        try:
            yield line, files
        finally:
            for file in files:
                os.close(file)

    @override
    def folder(self, raw: str) -> Path:
        said = self._program.call(
            "bind_project", {"folder": raw}, session="", within=20, setting=self._setting
        )
        if not said:
            _left(raw)
        return super().folder(raw)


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


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_shell(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    if request.node.name in PYTHONS_OWN:
        pytest.skip("it changes what Python does between its own steps")
    made: list[Relay[None]] = []
    folder = tmp_path_factory.mktemp("rust")
    count = itertools.count()

    def shell(
        config: CodingShellConfig,
        boundary: Boundary,
        *,
        max_chars: int,
        runner: OpenRunner = _left,
        **given: Any,  # ruff: ignore[any-type] - those of `CodingShell`
    ) -> RustCodingShell:
        """Return `CodingShell(...)` with the program behind it."""

        def run(job: dict[str, Any]) -> dict[str, Any]:
            line, files = _given(job["command"], job["given"], relay.program.pid)
            if made_shell.caught is not None:
                made_shell.caught.append((line, files))
                return {"status": 0, "output": "", "ended": True}
            try:
                ran = runner(line, job["unit"], job["limit"], job["keep"], pass_fds=files)
            except OSError:
                return {"missing": True}
            finally:
                for file in files:
                    os.close(file)
            return {"status": ran.status, "output": ran.output, "ended": ran.ended}

        within = folder / f"program-{next(count)}"
        within.mkdir()
        world = World(time.monotonic, time.sleep, random.SystemRandom(), run=run)
        relay = Relay(Nowhere(), within, world)
        made.append(relay)
        made_shell = _Shell(
            config, boundary, relay.program, max_chars=max_chars, runner=_left, **given
        )
        return made_shell

    monkeypatch.setattr(test_pc_coding_shell, "CodingShell", shell)
    yield
    for relay in made:
        relay.close()

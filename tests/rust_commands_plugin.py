"""Runs the tests of `pc_shell` with the Rust program at work (ADR 0080).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p
rust_commands_plugin tests/test_pc_shell.py`. The program builds the command line and says how the
command went; what runs it is the test's own stand-in. A call that the program has no answer for
fails the test, where Jarvis would go on in Python.
"""

from __future__ import annotations

import itertools
import random
import time
from typing import TYPE_CHECKING, Any

import pytest
import test_pc_shell
from rust_relay import Relay, World

from jarvis_host.pc.rustshell import RustShell
from jarvis_host.pc.shell import run_in_scope

if TYPE_CHECKING:
    import socket
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis.config import ShellConfig
    from jarvis_host.pc.shell import Runner


class _Nowhere:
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


def _python(argv: list[str], unit: str, timeout_s: float, keep: int) -> Any:  # ruff: ignore[any-type] - never returns
    pytest.fail(f"the program left this to Python: {argv} {unit} {timeout_s} {keep}")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_shell(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    made: list[Relay[None]] = []
    folder = tmp_path_factory.mktemp("rust")
    count = itertools.count()

    def shell(
        config: ShellConfig,
        home: Path,
        *,
        max_chars: int,
        runner: Runner = run_in_scope,
        workspace: Path | None = None,
    ) -> RustShell:
        """Return `ShellOps(...)` with the program behind it."""

        def run(job: dict[str, Any]) -> dict[str, Any]:
            try:
                ran = runner(job["command"], job["unit"], job["limit"], job["keep"])
            except OSError, ValueError:
                return {"missing": True}
            return {"status": ran.status, "output": ran.output, "ended": ran.ended}

        within = folder / f"program-{next(count)}"
        within.mkdir()
        world = World(time.monotonic, time.sleep, random.SystemRandom(), run=run)
        relay = Relay(_Nowhere(), within, world)
        made.append(relay)
        return RustShell(
            config,
            home,
            relay.program,
            max_chars=max_chars,
            runner=_python,
            workspace=workspace,
        )

    monkeypatch.setattr(test_pc_shell, "ShellOps", shell)
    yield
    for relay in made:
        relay.close()

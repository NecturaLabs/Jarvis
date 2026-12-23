"""Runs the tests of the process tools with the Rust program making the lists (ADR 0080).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p
rust_processes_plugin tests/test_pc_processes.py`. A test's own processes are files in a folder, and
its windows are served on a private socket, as Hyprland serves its own: the program never meets the
processes or the desktop of the PC. A list it has no answer for fails the test, where Jarvis would
go on in Python.
"""

import json
import socket
import threading
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_processes
from rust_desktop_plugin import Nowhere
from rust_relay import Relay

from jarvis_host.pc import processes, rustprocesses
from jarvis_host.pc.rustprocesses import RustProcesses

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis_host.pc.processes import Listing, ProcessOps, Window
    from jarvis_host.toolprogram import ToolProgram

# What a listing of all measures over begins with a first reading: the change a test makes while it
# measures comes after that, and before the second one.
_READ_FIRST_S = 0.25


def _client(w: Window) -> dict[str, object]:
    """Return a window as Hyprland lists it."""
    return {
        "pid": w.pid,
        "title": w.title,
        "class": w.klass,
        "workspace": {"address": w.workspace, "name": w.workspace},
        "fullscreen": 2 if w.fullscreen else 0,
        "tags": ["game*"] if w.game else [],
    }


class _Hyprland:
    """A socket that answers one request for the windows, or not as a list when they fail."""

    def __init__(self, windows: Callable[[], list[Window]], path: Path) -> None:
        super().__init__()
        self._windows = windows
        self.path = path
        self._server = socket.socket(socket.AF_UNIX)
        self._server.bind(str(path))
        self._server.listen()
        self._serving = threading.Thread(target=self._serve, daemon=True)
        self._serving.start()

    def close(self) -> None:
        self._server.shutdown(socket.SHUT_RDWR)
        self._serving.join()
        self._server.close()
        self.path.unlink()

    def _serve(self) -> None:
        while True:
            try:
                stream, _ = self._server.accept()
            except OSError:
                return
            with stream:
                stream.recv(65536)  # `j/clients`: nothing else is asked for
                try:
                    answer = json.dumps([_client(w) for w in self._windows()])
                except Exception:  # ruff: ignore[catch-exception-or-base-exception] - as a test says
                    answer = "no list"
                stream.sendall(answer.encode())


@pytest.fixture(scope="session")
def processes_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_processes(
    processes_program: ToolProgram,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path_factory.mktemp("hyprland") / "socket"

    class Processes(RustProcesses):
        """The process tools of one test. Python lists nothing."""

        def __init__(self, **given: Any) -> None:  # ruff: ignore[any-type] - as `ProcessOps` takes them
            super().__init__(processes_program, **given)

        @override
        def look(self, args: dict[str, Any]) -> Listing:
            served = _Hyprland(self._windows, path)
            change = threading.Timer(_READ_FIRST_S, self._sleep, [processes.CPU_SAMPLE_S])
            if "name" not in args:
                change.start()
            try:
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(rustprocesses.hyprland, "socket_path", lambda: path)
                    patch.setattr(processes.ProcessOps, "look", _python)
                    return super().look(args)
            finally:
                change.cancel()
                served.close()

    monkeypatch.setattr(test_pc_processes, "ProcessOps", Processes)


def _python(_ops: ProcessOps, args: dict[str, Any]) -> Listing:
    pytest.fail(f"the program did not list the processes of {args}")

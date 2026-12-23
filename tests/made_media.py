"""`media_download` and `watch_video` over the program, with stand-ins for the computer (ADR 0076).

What a test builds is done by the program's test build
(`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`), and a test that has it do
something is skipped without. The sandboxes it starts are the test's own stand-ins (`run`), given
the program's own command lines. Its proxy is real. A test module lists the fixture `media_program`
in its `__all__`.
"""

import itertools
import json
import os
import random
import re
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from rust_relay import RELAYED, Relay, World

from jarvis_host.media import download, watch
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.operations import Result
    from jarvis_host.pc.shell import Ran

BRIDGE_DIR = "/run/bridge"  # where a download's sandbox sees the folder of its Unix socket
JOB_FILE, SOCKET_FILE = "job.json", "proxy.sock"
_CREDENTIAL = 32  # characters of 24 random bytes


class _Computer:
    """What the program finds in the place of the user's systemd: a test's stand-in for it."""

    def __init__(self, run: Callable[..., Ran], proxy: Callable[[], Any] | None) -> None:
        super().__init__()
        self._run, self._proxy = run, proxy
        self._opened: dict[tuple[int, int], int] = {}
        self.proxies: list[tuple[Any, Path]] = []

    def run(self, job: dict[str, Any]) -> dict[str, Any]:
        """Run a job as `run_in_scope` would be asked to."""
        command: list[str] = job["command"]
        given = job["unit"], job["limit"], job["keep"]
        if BRIDGE_DIR in command:
            self._look_at_the_proxy(command)
            ran = self._run(command, *given)
        elif job["input"] is None:
            ran = self._run(command, *given)
        else:  # the program hands the file over as standard input
            fd = self._open(Path(job["input"]))
            command[command.index("--ro-bind-fd") + 1] = str(fd)
            ran = self._run(command, *given, pass_fds=(fd,))
        return {"status": ran.status, "output": ran.output, "ended": ran.ended}

    def _look_at_the_proxy(self, command: list[str]) -> None:
        """Note a proxy that listens, and give it the credential of the test's own."""
        sockets = Path(command[command.index(BRIDGE_DIR) - 1])
        if self._proxy is None:
            pytest.fail("this test expects no download")
        proxy = self._proxy()
        with socket.socket(socket.AF_UNIX) as asking:
            asking.connect(str(sockets / SOCKET_FILE))  # it listens
        proxy.start()
        self.proxies.append((proxy, sockets))
        file = Path(command[-3]) / JOB_FILE
        text = file.read_text("utf-8")
        credential = re.search(r"http://jarvis:([^@]+)@", text)
        if credential is None or len(credential.group(1)) != _CREDENTIAL:
            pytest.fail(f"no credential of the program's own in {text}")
        if file.stat().st_mode & 0o077:
            pytest.fail("others can read the credential")
        file.write_text(text.replace(credential.group(1), "secret"), "utf-8")
        json.loads(text)

    def _open(self, file: Path) -> int:
        """Open what the program has open: one number for one file."""
        found = file.stat()
        key = found.st_dev, found.st_ino
        if key not in self._opened:
            self._opened[key] = os.open(file, os.O_RDONLY)
        return self._opened[key]

    def over(self) -> None:
        """Note each proxy that is gone with its folder."""
        while self.proxies:
            proxy, sockets = self.proxies.pop()
            if sockets.exists():  # and with it its socket
                pytest.fail("the proxy's folder outlives its download")
            proxy.stop()

    def close(self) -> None:
        """Close the files."""
        for fd in self._opened.values():
            os.close(fd)


class _Swap:
    """What one test builds, each with a program of its own."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self._folder = folder
        self._count = itertools.count()
        self._made: list[tuple[Relay[Any], _Computer]] = []

    def relay(
        self,
        run: Callable[..., Ran],
        proxy: Callable[[], Any] | None,
        sleep: Callable[[float], None],
    ) -> tuple[Relay[Any], _Computer]:
        """Start a relay whose program runs its programs with `run`."""
        folder = self._folder / f"program-{next(self._count)}"
        folder.mkdir()
        computer = _Computer(run, proxy)
        world = World(time.monotonic, sleep, random.SystemRandom(), run=computer.run)
        relay: Relay[Any] = Relay(_Nowhere(), folder, world)
        self._made.append((relay, computer))
        return relay, computer

    def close(self) -> None:
        """End every program."""
        for relay, computer in self._made:
            relay.close()
            computer.close()


class _Nowhere:
    """A network without a server: the stand-ins for yt-dlp ask nothing."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Find nothing.

        Raises:
            socket.gaierror: always.
        """
        raise socket.gaierror(host, port)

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


_SWAPS: list[_Swap] = []


def _made(
    run: Callable[..., Ran],
    proxy: Callable[[], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[ToolProgram, _Computer]:
    if not RELAYED:  # what is refused before the program is asked needs none
        return ToolProgram(Path("/nonexistent")), _Computer(run, proxy)
    relay, computer = _SWAPS[0].relay(run, proxy, sleep)
    return relay.program, computer


def _needs_program() -> None:
    if not RELAYED:
        pytest.skip("needs the program's test build (JARVIS_TOOLS_RELAYED)")


class Downloads(download.Downloads):
    """The program's downloads, each run by the test."""

    def __init__(
        self,
        folder: Callable[[], Path],
        *,
        run: Callable[..., Ran],
        proxy: Callable[[], Any],
        **seams: Any,  # ruff: ignore[any-type] - as the class it stands for
    ) -> None:
        """Start the program; `run` stands in for its sandboxes, `proxy` for what it reaches."""
        program, self._computer = _made(run, proxy)
        super().__init__(program, folder, **seams)

    @override
    def _start(self, args: dict[str, Any]) -> Result:
        download.owner_address(args)
        _needs_program()
        return super()._start(args)

    @override
    def _ended(self, line: str) -> None:
        self._computer.over()
        super()._ended(line)


class Watcher(watch.Watcher):
    """The program's watching, with each sandbox run by the test."""

    def __init__(
        self,
        *rules: Any,  # ruff: ignore[any-type] - as the class it stands for
        run: Callable[..., Ran],
        proxy: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        **seams: Any,  # ruff: ignore[any-type] - as the class it stands for
    ) -> None:
        """Start the program; `run` stands in for its sandboxes, `sleep` for its waits."""
        program, self._computer = _made(run, proxy, sleep)
        super().__init__(program, *rules, **seams)

    @override
    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        _needs_program()
        try:
            return super().watch_admitted(url, path, args)
        finally:
            self._computer.over()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def media_program(tmp_path: Path) -> Iterator[None]:
    """Keep the programs of one test, and end them after it."""
    folder = tmp_path / "rust"
    folder.mkdir()
    _SWAPS[:] = [_Swap(folder)]
    yield
    _SWAPS.pop().close()

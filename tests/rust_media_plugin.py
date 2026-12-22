"""Runs the tests of `media_download` and `watch_video` with the Rust program at work (ADR 0076).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_media_plugin
tests/test_media_download.py tests/test_media_watch.py`. What a test builds is done by the program.
The sandboxes it starts are the test's own stand-ins, given the program's own command lines. Its
proxy is real. A call that the program has no answer for fails the test, where Jarvis would go on
in Python.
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
import test_media_download
import test_media_watch
from rust_relay import Relay, World

from jarvis_host.media.download import BRIDGE_DIR, JOB_FILE, SOCKET_FILE
from jarvis_host.media.rustmedia import RustDownloads, RustWatcher

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.operations import Result
    from jarvis_host.pc.shell import Ran

# Tests of Python's own parts, and where the program is held to the same.
_IN_PYTHON: dict[str, str] = {
    "test_a_folder_or_a_file_too_large_is_not_watched": "tools-media/src/watch.rs",
    "test_the_bridge_carries_a_connection_to_the_proxy_both_ways": "tools/tests/bridge.rs",
}


_CREDENTIAL = 32  # characters of 24 random bytes


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        if (elsewhere := _IN_PYTHON.get(name)) is not None:
            item.add_marker(pytest.mark.skip(reason=f"Python's insides; for Rust: {elsewhere}"))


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
        else:  # Python hands the file over by its number, and the program as standard input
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
        """Open what the program has open: one number for one file, as Python keeps it."""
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

    def downloads(self, folder: Callable[[], Path], **seams: Any) -> _Downloads:  # ruff: ignore[any-type] - as the class it stands for
        """Return `Downloads(...)` with the program behind it."""
        relay, computer = self.relay(seams["run"], seams["proxy"], time.sleep)
        return _Downloads(relay, computer, folder=folder, **seams)

    def watcher(self, *rules: Any, **seams: Any) -> _Watcher:  # ruff: ignore[any-type] - as the class it stands for
        """Return `Watcher(...)` with the program behind it."""
        relay, computer = self.relay(
            seams["run"], seams.get("proxy"), seams.get("sleep", time.sleep)
        )
        return _Watcher(relay, computer, rules, seams)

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


class _Downloads(RustDownloads):
    """The program's downloads. Python does none here."""

    def __init__(self, relay: Relay[Any], computer: _Computer, **seams: Any) -> None:  # ruff: ignore[any-type] - as the class it stands for
        super().__init__(relay.program, **seams)
        self._computer = computer

    @override
    def _ended(self, line: str) -> None:
        self._computer.over()
        super()._ended(line)

    @override
    def _work(self, job: object) -> None:
        pytest.fail(f"Python downloads {job}")


class _Watcher(RustWatcher):
    """The program's watching. Python watches nothing here."""

    def __init__(
        self, relay: Relay[Any], computer: _Computer, rules: tuple[Any, ...], seams: dict[str, Any]
    ) -> None:
        super().__init__(relay.program, *rules, **seams)
        self._computer = computer

    @override
    def watch_admitted(self, url: str, path: Path | None, args: dict[str, Any]) -> Result:
        try:
            return super().watch_admitted(url, path, args)
        finally:
            self._computer.over()

    @override
    def _watched(self, url: str, opened: tuple[int, Path] | None, args: dict[str, Any]) -> Result:
        pytest.fail(f"Python watches {url} {opened} {args}")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "rust"
    folder.mkdir()
    swap = _Swap(folder)
    monkeypatch.setattr(test_media_download, "Downloads", swap.downloads)
    monkeypatch.setattr(test_media_watch, "Watcher", swap.watcher)
    yield
    swap.close()

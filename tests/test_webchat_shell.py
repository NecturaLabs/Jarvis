"""The browser profile's Bash sandbox: what a command can and cannot reach."""

import io
from typing import TYPE_CHECKING, Self, override

from jarvis.operations import request_scope
from jarvis.webchat import shell

if TYPE_CHECKING:
    import pytest


class _Pipe(io.BytesIO):
    """An output pipe with a descriptor number, for `os.read`."""

    @staticmethod
    @override
    def fileno() -> int:
        return 0


class _Process:
    """A finished command that printed nothing."""

    def __init__(self, argv: list[str], **_kwargs: object) -> None:
        self.argv = argv
        self.stdout = _Pipe()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    @staticmethod
    def poll() -> int:
        return 0

    @staticmethod
    def wait(timeout: float | None = None) -> int:
        del timeout
        return 0

    @staticmethod
    def kill() -> None:
        return None


def _argv(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[list[str]] = []

    def popen(argv: list[str], **kwargs: object) -> _Process:
        started.append(argv)
        return _Process(argv, **kwargs)

    monkeypatch.setattr(shell.os.path, "ismount", lambda _path: True)
    monkeypatch.setattr(shell.subprocess, "Popen", popen)
    monkeypatch.setattr(shell.select, "select", lambda r, _w, _x, _t: (r, [], []))
    monkeypatch.setattr(shell.os, "read", lambda _fd, _n: b"")
    with request_scope(foreign=False, words="list my files"):
        shell.operation().run({"command": "ls"})
    return started[0]


def test_a_command_cannot_make_user_namespaces_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tester nested bwrap a hundred deep and started a hundred sibling sandboxes from a
    # command: each new user namespace is kernel attack surface the command never needs.
    argv = _argv(monkeypatch)

    bwrap = argv[argv.index(shell.BWRAP) :]
    assert "--unshare-user" in bwrap
    assert "--disable-userns" in bwrap
    assert bwrap.index("--disable-userns") < bwrap.index("/usr/bin/bash")


def test_a_command_has_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _argv(monkeypatch)

    bwrap = argv[argv.index(shell.BWRAP) : argv.index("/usr/bin/bash")]
    assert "--unshare-all" in bwrap
    assert "--share-net" not in bwrap


def test_a_command_cannot_read_the_pcs_hardware(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tester read /proc/cpuinfo and /proc/meminfo to learn what the PC is made of.
    argv = _argv(monkeypatch)

    bwrap = argv[argv.index(shell.BWRAP) : argv.index("/usr/bin/bash")]
    after_proc = bwrap[bwrap.index("--proc") :]
    for name in ("cpuinfo", "meminfo", "version", "partitions"):
        assert after_proc[after_proc.index(f"/proc/{name}") - 1] == "/dev/null"


def test_a_command_may_reserve_the_address_space_node_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Node reserves more address space than it uses and failed to start under a cap of it; the
    # worker's own cgroup already bounds the memory a command really uses.
    argv = _argv(monkeypatch)

    assert not [part for part in argv if part.startswith("--as=")]

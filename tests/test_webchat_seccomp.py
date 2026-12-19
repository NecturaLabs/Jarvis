"""The browser chat command's seccomp filter: what it refuses, and what still works under it."""

import errno
import json
import os
import platform
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Self

import pytest

from jarvis.operations import OperationError, request_scope
from jarvis_host.webchat import seccomp, shell

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() != "x86_64", reason="an x86-64 Linux filter"
)

# Loads the filter given on stdin into this process, then makes each call and prints its errno.
_PROBE = textwrap.dedent(
    """
    import ctypes, json, os, socket, subprocess, sys, threading

    libc = ctypes.CDLL(None, use_errno=True)
    program = sys.stdin.buffer.read()


    class Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


    if sys.argv[1] == "filtered":
        buffer = ctypes.create_string_buffer(program)
        prog = Prog(len(program) // 8, ctypes.cast(buffer, ctypes.c_void_p))
        assert libc.prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
        assert libc.prctl(22, 2, ctypes.byref(prog), 0, 0) == 0, ctypes.get_errno()


    def call(nr, *args):
        ctypes.set_errno(0)
        result = libc.syscall(ctypes.c_long(nr), *(ctypes.c_long(a) for a in args))
        return 0 if result >= 0 else ctypes.get_errno()


    def started():
        seen = []
        thread = threading.Thread(target=lambda: seen.append(1))
        thread.start()
        thread.join()
        return seen == [1]


    print(json.dumps({
        "io_uring_setup": call(425, 1, 0),
        "io_uring_enter": call(426, -1, 0, 0, 0, 0, 0),
        "io_uring_register": call(427, -1, 0, 0, 0),
        "add_key": call(248, 0, 0, 0, 0, 0),
        "request_key": call(249, 0, 0, 0, 0),
        "keyctl": call(250, 0, -3, 0),
        "bpf": call(321, 0, 0, 0),
        "userfaultfd": call(323, 0),
        "perf_event_open": call(298, 0, 0, -1, -1, 0),
        "clone3": call(435, 0, 0),
        "unshare_user": call(272, 0x10000000),
        "clone_user": call(56, 0x10000000 | 17, 0, 0, 0, 0),
        "socket_vsock": call(41, 40, 1, 0),
        "socketpair_vsock": call(53, 40, 1, 0, 0),
        "unshare_none": call(272, 0),
        "socket_inet": call(41, 2, 1, 0),
        "thread": started(),
        "child": subprocess.run(["/usr/bin/true"], check=False).returncode,
        "pid": os.getpid() > 0,
    }))
    """
)

REFUSED = {
    "io_uring_setup": errno.EPERM,
    "io_uring_enter": errno.EPERM,
    "io_uring_register": errno.EPERM,
    "add_key": errno.EPERM,
    "request_key": errno.EPERM,
    "keyctl": errno.EPERM,
    "bpf": errno.EPERM,
    "userfaultfd": errno.EPERM,
    "perf_event_open": errno.EPERM,
    "clone3": errno.ENOSYS,
    "unshare_user": errno.EPERM,
    "clone_user": errno.EPERM,
    "socket_vsock": errno.EPERM,
    "socketpair_vsock": errno.EPERM,
}


def _probe(mode: str) -> dict[str, object]:
    done = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE, mode],
        input=seccomp.program(),
        capture_output=True,
        check=True,
        timeout=30,
    )
    return json.loads(done.stdout)


def test_the_filter_refuses_the_kernel_interfaces_a_command_has_no_use_for() -> None:
    seen = _probe("filtered")

    assert {name: seen[name] for name in REFUSED} == REFUSED


def test_the_probe_sees_clone3_without_the_filter() -> None:
    # Guards the probe: the other calls may fail with EPERM unfiltered too, by the host's sysctls.
    seen = _probe("plain")

    assert seen["clone3"] == errno.EINVAL  # a null argument, not a missing call


def test_ordinary_work_still_runs_under_the_filter() -> None:
    seen = _probe("filtered")

    assert seen["unshare_none"] == 0
    assert seen["socket_inet"] == 0
    assert seen["thread"] is True
    assert seen["child"] == 0
    assert seen["pid"] is True


def test_the_filter_is_whole_instructions_and_ends_by_allowing() -> None:
    program = seccomp.program()

    assert len(program) % 8 == 0
    assert program[-8:] == bytes.fromhex("060000000000ff7f")  # return ALLOW


def test_the_filter_refuses_to_build_for_another_architecture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seccomp.platform, "machine", lambda: "aarch64")

    with pytest.raises(seccomp.UnsupportedError, match="aarch64"):
        seccomp.program()


def test_every_command_runs_under_the_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[list[str], tuple[int, ...], bytes]] = []
    close = os.close

    class Done:
        def __init__(self, argv: list[str], pass_fds: tuple[int, ...] = (), **_kw: object) -> None:
            fd = int(argv[argv.index("--seccomp") + 1])
            started.append((argv, pass_fds, os.pread(fd, 1 << 16, 0)))
            self.stdout = None

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(shell.os.path, "ismount", lambda _path: True)
    monkeypatch.setattr(shell, "open_tmp", lambda _root: 99)
    monkeypatch.setattr(shell.os, "close", lambda fd: None if fd == 99 else close(fd))
    monkeypatch.setattr(shell.subprocess, "Popen", Done)
    with request_scope(foreign=False, words="list my files"), pytest.raises(OperationError):
        shell.operation().run({"command": "ls"})

    ((argv, fds, program),) = started
    bwrap = argv[argv.index(shell.BWRAP) : argv.index("/usr/bin/python3")]
    assert int(bwrap[bwrap.index("--seccomp") + 1]) in fds
    assert program == seccomp.program()


def test_a_command_on_another_architecture_is_refused_in_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seccomp.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(shell.os.path, "ismount", lambda _path: True)
    monkeypatch.setattr(shell, "open_tmp", lambda _root: 99)
    close = os.close
    monkeypatch.setattr(shell.os, "close", lambda fd: None if fd == 99 else close(fd))

    with (
        request_scope(foreign=False, words="list my files"),
        pytest.raises(OperationError, match="x86-64"),
    ):
        shell.operation().run({"command": "ls"})


@pytest.mark.local
def test_a_real_command_is_refused_io_uring_and_still_runs_python_and_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if not Path(shell.BWRAP).is_file():
        pytest.skip("bwrap is not installed")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "probe.py").write_text(_PROBE, encoding="utf-8")
    monkeypatch.setattr(shell, "WORKSPACE", str(workspace))
    monkeypatch.setattr(shell.os.path, "ismount", lambda _p: True)
    node = " && node -e 'console.log(6 * 7)'" if Path("/usr/bin/node").is_file() else ""

    with request_scope(foreign=False, words="run the probe"):
        result = shell.operation().run({"command": f"python3 -I probe.py plain < /dev/null{node}"})

    assert result.ok, result.text
    seen = json.loads(result.text.splitlines()[1])
    assert {name: seen[name] for name in REFUSED} == REFUSED
    assert seen["thread"] is True
    assert seen["child"] == 0
    if node:
        assert result.text.rstrip().endswith("42")

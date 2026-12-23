"""The process tools, `pc_stats` and the watches over the program, on a PC that a test makes up.

The program's test build (`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`) reads
the processes of a folder (`FakeProc`), the windows from a private socket and the pictures from a
script in place of `grim`. The test itself answers for the disks and for what happens while
something is measured. So the program never meets the processes, the disks or the desktop of the PC.
A test that has the program do something is skipped without that build. A test module lists the
fixture `process_programs` in its `__all__`.

The program is never told to stop anything here. A test's PIDs are made up, and one of them may be
that of a real process: a stop is checked by the program and then given to the test's `FakeStopper`.
`host-rs/tools-processes/tests/cases.rs` stops what it started itself.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import random
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from rust_desktop_plugin import EDITOR, Hyprland, Programs
from rust_relay import RELAYED, Nowhere, Relay, World

from jarvis import contract
from jarvis_host.pc import processes, stats, watch
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from jarvis.operations import Result
    from jarvis_host.pc.stats import TemperatureUnit
    from jarvis_host.pc.windows import WindowOps

OWNER = 1000
SELF = 900  # Jarvis's own PID in the fake tree
BOOT = 1_000_000.0  # /proc/stat btime
TICKS = 100
NOW = BOOT + 10_000.0
APP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-graphical.slice/x.scope"
PAGE = 4096
CPUS = 4
CPU_WINDOW_S: float = contract.PROCESSES["stats"]["cpu_sample_s"]  # a wait of `pc_stats`
CPU_SAMPLE_S: float = contract.PROCESSES["limits"]["sample_s"]  # and one of a listing of all
_FIRST = 7000  # the PID of the first program that `pc_stats` finds


def add_process(  # ruff: ignore[too-many-parameters] - what Linux says of a process
    root: Path,
    pid: int,
    comm: str,
    *,
    ppid: int = 1459,
    uid: int = OWNER,
    uids: tuple[int, int, int, int] | None = None,
    start: int = 500_000,
    exe: str | None = None,
    argv: list[str] | None = None,
    flags: int = 0,
    cgroup: str = APP,
    state: str = "S",
    threads: int = 1,
    utime: int = 0,
    stime: int = 0,
    rss_kib: int = 0,
    session: int = 0,
) -> None:
    """Write the files that are read of a process below `root`."""
    folder = root / str(pid)
    folder.mkdir(exist_ok=True)
    # Fields 3 to 22 of /proc/<pid>/stat; the rest are zeros.
    rest = [state, str(ppid), "0", str(session), "0", "0", str(flags), *["0"] * 12, str(start)]
    rest[11:13] = [str(utime), str(stime)]
    stat = f"{pid} ({comm}) {' '.join(rest)} {' '.join(['0'] * 30)}\n"
    (folder / "stat").write_text(stat, encoding="utf-8")
    real, effective, saved, fs = uids or (uid, uid, uid, uid)
    (folder / "status").write_text(
        f"Name:\t{comm}\nState:\t{state}\nUid:\t{real}\t{effective}\t{saved}\t{fs}\n"
        f"Threads:\t{threads}\n",
        encoding="utf-8",
    )
    (folder / "comm").write_text(comm[:15] + "\n", encoding="utf-8")
    words = [f"/usr/bin/{comm}"] if argv is None else argv
    (folder / "cmdline").write_bytes(b"".join(w.encode() + b"\0" for w in words))
    link = folder / "exe"
    link.unlink(missing_ok=True)
    link.symlink_to(exe or (words[0] if words and words[0].startswith("/") else f"/x/{comm}"))
    (folder / "cgroup").write_text(cgroup + "\n", encoding="utf-8")
    pages = rss_kib * 1024 // PAGE
    (folder / "statm").write_text(f"{pages * 2} {pages} 0 0 0 0 0\n", encoding="utf-8")


@dataclass
class FakeProc:
    """A fake /proc tree: each `add` writes the files Jarvis reads for one process."""

    root: Path

    def __post_init__(self) -> None:
        """Write what runs on every PC: the kernel's, the session's and Jarvis itself."""
        self.root.mkdir(exist_ok=True)
        (self.root / "stat").write_text(f"cpu 1 2 3\nbtime {int(BOOT)}\n", encoding="utf-8")
        self.add(1, "systemd", ppid=0, uid=0, argv=["/sbin/init"])
        self.add(2, "kthreadd", ppid=0, uid=0, argv=[], flags=0x00200000)
        self.add(1356, "systemd", ppid=1, argv=["/usr/lib/systemd/systemd", "--user"])
        self.add(1459, "Hyprland", ppid=1454, argv=["Hyprland", "--watchdog-fd", "4"])
        self.add(1454, "start-hyprland", ppid=1356, argv=["/usr/bin/start-hyprland"])
        self.add(SELF, "jarvis", ppid=1356, argv=["/usr/bin/python3", "/usr/bin/jarvis", "run"])

    def add(self, pid: int, comm: str, **how: Any) -> None:  # ruff: ignore[any-type] - as `add_process` takes them
        """Write the files of one process."""
        add_process(self.root, pid, comm, **how)

    @contextlib.contextmanager
    def unreadable(self, pid: int) -> Generator[None]:
        """Let every read of the process fail, though it is still there."""
        stat = self.root / str(pid) / "stat"
        kept = stat.rename(stat.with_name("kept"))
        stat.mkdir()  # a folder is no text, for whoever reads it
        try:
            yield
        finally:
            stat.rmdir()
            kept.rename(stat)

    def remove(self, pid: int) -> None:
        """Have the process be gone."""
        folder = self.root / str(pid)
        for item in folder.iterdir():
            item.unlink()
        folder.rmdir()


@dataclass
class FakeStopper:
    """Keeps the signals a stop would send; `ends` says whether the process then ends."""

    ends: bool = True
    sent: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])


@dataclass(frozen=True, slots=True)
class Window:
    """One window that Hyprland lists: whose it is, what it is called and where it is."""

    pid: int
    title: str
    klass: str
    workspace: str = ""
    fullscreen: bool = False
    game: bool = False  # Omarchy tags it as one
    address: str = ""
    stable: str = ""

    def listed(self) -> dict[str, object]:
        """Return it as Hyprland lists it."""
        return {
            "address": self.address,
            "stableId": self.stable,
            "pid": self.pid,
            "title": self.title,
            "class": self.klass,
            "workspace": {"address": self.workspace, "name": self.workspace},
            "fullscreen": 2 if self.fullscreen else 0,
            "tags": ["game*"] if self.game else [],
        }


@dataclass(frozen=True, slots=True)
class Disk:
    """One file system: the name it is shown by, and its size and use in bytes."""

    name: str
    total: int
    used: int


@dataclass(frozen=True, slots=True)
class Usage:
    """One program's use of the PC: its memory in bytes, and its percent of the whole processor."""

    name: str
    processes: int
    rss: int
    cpu_percent: float


class _Windows:
    """A socket that answers each request for the windows, or not as a list when they fail."""

    def __init__(self, windows: Callable[[], list[Any] | None], path: Path) -> None:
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

    def _serve(self) -> None:
        while True:
            try:
                stream, _ = self._server.accept()
            except OSError:
                return
            with stream:
                stream.recv(65536)  # `j/clients`: nothing else is asked for
                stream.sendall(self._answer().encode())

    def _answer(self) -> str:
        try:
            windows = self._windows()
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - as a test says
            return "no list"
        if windows is None:
            return "no list"
        return json.dumps([w.listed() if isinstance(w, Window) else w for w in windows])


class _NeedsBuild(ToolProgram):
    """Stands where the test build is missing: a test that asks it is skipped."""

    @override
    def call(self, name: str, args: dict[str, Any], **_given: Any) -> dict[str, Any]:
        pytest.skip(f"needs the program's test build (JARVIS_TOOLS_RELAYED) for {name}")


@dataclass
class _Pc:
    """What the program is told of the PC of the test at work, and what serves it."""

    folder: Path = Path("/nonexistent")
    program: ToolProgram | None = None
    pause: Callable[[float], None] = time.sleep  # what happens while something is measured
    disks: dict[str, Disk] = field(default_factory=dict[str, Disk])
    ends: list[Callable[[], None]] = field(default_factory=list["Callable[[], None]"])

    def wait(self, seconds: float) -> None:
        """Have happen what does while something is measured."""
        self.pause(seconds)

    def space(self, folder: str) -> tuple[int, int] | None:
        """Return the bytes of a folder's disk: all, and used."""
        disk = self.disks.get(folder)
        return None if disk is None else (disk.total, disk.used)


_PC = _Pc()
_COUNT = itertools.count()


def _own_folder() -> Path:
    folder = _PC.folder / str(next(_COUNT))
    folder.mkdir()
    return folder


def _program() -> ToolProgram:
    """Return the one program of the test: it keeps nothing between two calls."""
    if _PC.program is None and RELAYED:
        world = World(
            now=time.monotonic,
            sleep=time.sleep,
            rng=random.SystemRandom(),
            pause=_PC.wait,
            space=_PC.space,
        )
        relay = Relay(Nowhere(), _own_folder(), world)
        _PC.program = relay.program
        _PC.ends.append(relay.close)
    return _PC.program or _NeedsBuild(Path("/nonexistent"))


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def process_programs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """End what serves the PC of one test after it."""
    _PC.folder, _PC.pause = tmp_path_factory.mktemp("pc"), time.sleep
    yield
    while _PC.ends:
        _PC.ends.pop()()
    _PC.program = None
    _PC.disks.clear()


class ProcessOps(processes.ProcessOps):
    """The process tools of one test, with an editor installed that is no game."""

    def __init__(
        self,
        *,
        windows: Callable[[], list[Any] | None] | None = None,
        stopper: FakeStopper | None = None,
        sleep: Callable[[float], None] = lambda _seconds: None,
        **given: Any,  # ruff: ignore[any-type] - as `processes.ProcessOps` takes them
    ) -> None:
        """Serve `windows`; without them there is no Hyprland. `sleep` is what a measuring waits."""
        super().__init__(_program(), **given)
        self.entries = _own_folder()
        (self.entries / "editor.desktop").write_text(EDITOR, encoding="utf-8")
        self.socket: Path | None = None
        self.pause = sleep
        self._stopper = stopper or FakeStopper()
        if windows is not None:
            served = _Windows(windows, self.entries / "socket")
            _PC.ends.append(served.close)
            self.socket = served.path

    @property
    def proc(self) -> Path:
        """The folder of its processes."""
        return self._proc

    @override
    def place(self) -> dict[str, Any]:
        _PC.pause = self.pause
        path = None if self.socket is None else str(self.socket)
        return super().place() | {"socket": path, "entries": [str(self.entries)]}

    @override
    def end(self, pid: int, program: str, start: int, *, force: bool, foreign: bool) -> bool:
        """Check it as the program does before it tells a process to end, and tell the stopper."""
        self.check(pid, program, start, foreign=foreign)
        self._stopper.sent.append((pid, signal.SIGKILL if force else signal.SIGTERM))
        return self._stopper.ends


class StatsOps(stats.StatsOps):
    """`pc_stats` of one test, whose figures are in the folders `proc` and `sys`."""

    def __init__(  # ruff: ignore[too-many-parameters] - what a test says of its PC, all but two keyword-only
        self,
        proc: Path,
        sys: Path,
        *,
        wait: Callable[[float], None] = lambda _seconds: None,
        disks: Callable[[], list[Disk]] = list,
        usage: Callable[[], list[Usage]] | None = None,
        unit: TemperatureUnit = "celsius",
    ) -> None:
        """Have `wait` happen while the CPU is measured, and the programs of `usage` run."""
        self._ours = ProcessOps(proc=proc, uid=OWNER, ticks_per_s=TICKS, cpus=CPUS, page_size=PAGE)
        super().__init__(self._ours, system=sys, unit=unit)
        self._wait, self._disks, self._usage = wait, disks, usage

    @override
    def stats(self, args: dict[str, Any]) -> Result:
        _PC.disks.clear()
        _PC.disks.update({f"/disks/{n}": disk for n, disk in enumerate(self._disks())})
        lines = [f"{n} 1 8:{n} / {at} rw - ext4 /dev/{n} rw" for n, at in enumerate(_PC.disks)]
        mounts = self._ours.entries / "mountinfo"
        mounts.write_text("\n".join(lines), encoding="utf-8")
        busy = self._programs() if args.get("programs", True) else None

        def pause(seconds: float) -> None:
            if seconds == CPU_WINDOW_S:
                self._wait(seconds)
            elif busy is None:
                pytest.fail("the programs were looked up")
            else:
                busy()

        self._ours.pause = pause
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(stats, "MOUNTS", str(mounts))
            return super().stats(args)

    @override
    def places(self) -> list[tuple[str, str]]:
        return [(disk.name, folder) for folder, disk in _PC.disks.items()]

    def _programs(self) -> Callable[[], None]:
        """Have the test's programs run, and return what they do while they are measured."""
        made = [] if self._usage is None else self._usage()

        def run(*, measured: bool) -> None:
            for pid, one in enumerate(made, _FIRST):
                share = one.cpu_percent * CPU_SAMPLE_S * TICKS * CPUS / 100
                add_process(
                    self._ours.proc,
                    pid,
                    one.name,
                    exe=f"/usr/bin/{one.name}",
                    utime=round(share) if measured else 0,
                    rss_kib=one.rss // 1024,
                )

        run(measured=False)
        return lambda: run(measured=True)


class ScreenWatch(watch.ScreenWatch):
    """The watches of one test: the windows are its desktop's, and `takes` stands for `grim`."""

    def __init__(
        self,
        windows: WindowOps,
        ours: ProcessOps,
        *,
        takes: Callable[[list[str]], bytes],
        **given: Any,  # ruff: ignore[any-type] - as `watch.ScreenWatch` takes them
    ) -> None:
        """Serve both."""
        super().__init__(windows, ours, **given)
        self._folder = _own_folder()
        hyprland = Hyprland(windows.desktop, self._folder)
        ours.socket = hyprland.path
        _PC.ends.append(hyprland.close)
        _PC.ends.append(Programs(self._folder, takes, lambda _data: False).close)

    @override
    def look(self, watch: watch.Watch, stop: Callable[[], bool], *, judged: bool) -> watch.Look:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PATH", str(self._folder))
            return super().look(watch, stop, judged=judged)

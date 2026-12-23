"""Runs the tests of `pc_stats` and of the watches with the Rust program behind them (ADR 0080).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_watch_plugin
tests/test_pc_stats.py tests/test_pc_watch.py tests/test_pc_procwatch.py`. A test's PC is files in a
folder. Its windows are served on a private socket, its pictures come from a script in place of
`grim`, and its disks and the waits of the figures are told to the test build: the program never
meets the processes, the disks or the desktop of the PC. A call that it has no answer for fails the
test, where Jarvis would go on in Python.
"""

import itertools
import random
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn, cast, override

import pytest
import test_pc_procwatch
import test_pc_stats
import test_pc_watch
from rust_desktop_plugin import EDITOR, Hyprland, Programs
from rust_relay import Nowhere, Relay, World
from test_pc_processes import FakeProc

from jarvis_host.pc import processes, rustprocesses, ruststats, screenshot, stats, watch
from jarvis_host.pc.rustprocesses import RustProcesses
from jarvis_host.pc.ruststats import RustStats
from jarvis_host.pc.rustwatch import RustWatch
from jarvis_host.pc.screenshot import ScreenshotOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Result
    from jarvis_host.pc.processes import Usage
    from jarvis_host.pc.stats import Disk
    from jarvis_host.pc.windows import WindowOps
    from jarvis_host.sysinfo import Sampler, TemperatureUnit
    from jarvis_host.toolprogram import ToolProgram

OWNER, TICKS, CPUS, PAGE = 1000, 100, 4, 4096
_FIRST = 7000  # the PID of a test's first program

# Tests that put something in place of a part of Python that the program does not have.
_PYTHON_ONLY = {
    # A name with a line break, which no line of /proc/cpuinfo can hold.
    "test_a_processor_name_with_a_newline_stays_on_one_line",
    # They count how often Python asks whether it is still idle. `test_rustwatch.py` has the
    # program's own.
    "test_a_check_is_dropped_whenever_the_service_stops_being_idle",
    # It reads the signature of Python's class.
    "test_the_watches_time_is_the_wall_clock_that_runs_through_a_suspend",
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave out what only Python can be asked."""
    left = [item for item in items if cast("pytest.Function", item).originalname in _PYTHON_ONLY]
    config.hook.pytest_deselected(items=left)
    items[:] = [item for item in items if item not in left]


@dataclass
class _Pc:
    """What the test at work has the program told of its PC."""

    wait: Callable[[float], None] = time.sleep
    disks: dict[str, Disk] = field(default_factory=dict)
    busy: Callable[[], None] | None = None  # the programs do what the test says they do

    def pause(self, seconds: float) -> None:
        if seconds == stats.CPU_WINDOW_S:
            self.wait(seconds)
        elif self.busy is None:
            pytest.fail("the programs were looked up")
        else:
            self.busy()

    def space(self, folder: str) -> tuple[int, int] | None:
        disk = self.disks.get(folder)
        return None if disk is None else (disk.total, disk.used)


@pytest.fixture(scope="session")
def pc() -> _Pc:
    """Give the PC of whichever test runs."""
    return _Pc()


@pytest.fixture(scope="session")
def watch_program(tmp_path_factory: pytest.TempPathFactory, pc: _Pc) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    world = World(
        now=time.monotonic,
        sleep=time.sleep,
        rng=random.Random(1),  # ruff: ignore[suspicious-non-cryptographic-random-usage] - nothing asks for it
        pause=pc.pause,
        space=pc.space,
    )
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"), world)
    yield relay.program
    relay.close()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_stats(
    watch_program: ToolProgram,
    pc: _Pc,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mounts = tmp_path_factory.mktemp("mounts") / "mountinfo"

    class Stats(RustStats):
        """`pc_stats` of one test. Python reads nothing."""

        def __init__(  # ruff: ignore[too-many-parameters] - as `StatsOps` takes them
            self,
            sampler: Sampler,
            *,
            proc: Path | None = None,
            wait: Callable[[float], None] = time.sleep,
            disks: Callable[[], list[Disk]] = list,
            usage: Callable[[], list[Usage]] | None = None,
            unit: TemperatureUnit = "celsius",
        ) -> None:
            given = {} if proc is None else {"proc": proc}
            ours = RustProcesses(
                watch_program, uid=OWNER, ticks_per_s=TICKS, cpus=CPUS, page_size=PAGE, **given
            )
            super().__init__(ours, sampler, unit=unit, **given)
            self._wait, self._disks, self._usage = wait, disks, usage

        @override
        def stats(self, args: dict[str, Any]) -> Result:
            pc.wait = self._wait
            pc.disks = {f"/disks/{n}": disk for n, disk in enumerate(self._disks())}
            lines = [f"{n} 1 8:{n} / {at} rw - ext4 /dev/{n} rw" for n, at in enumerate(pc.disks)]
            mounts.write_text("\n".join(lines), encoding="utf-8")
            named = args.get("programs", True)
            pc.busy = self._programs(self._usage) if named else None
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(ruststats, "MOUNTS", str(mounts))
                patch.setattr(stats.StatsOps, "stats", _python)
                return super().stats(args)

        @override
        def places(self) -> list[tuple[str, str]]:
            return [(disk.name, folder) for folder, disk in pc.disks.items()]

        def _programs(self, usage: Callable[[], list[Usage]] | None) -> Callable[[], None]:
            """Have these programs run, and return what they do while they are measured."""
            made = [] if usage is None else usage()

            def run(*, measured: bool) -> None:
                for pid, one in enumerate(made, _FIRST):
                    share = one.cpu_percent * processes.CPU_SAMPLE_S * TICKS * CPUS / 100
                    FakeProc.add(
                        cast("FakeProc", SimpleNamespace(root=self._proc)),
                        pid,
                        one.name,
                        exe=f"/usr/bin/{one.name}",
                        utime=round(share) if measured else 0,
                        rss_kib=one.rss // 1024,
                    )

            run(measured=False)
            return lambda: run(measured=True)

    monkeypatch.setattr(test_pc_stats, "StatsOps", Stats)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_watch(
    watch_program: ToolProgram,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    served: list[Hyprland | Programs] = []
    folder = tmp_path_factory.mktemp("desktop")
    (folder / "editor.desktop").write_text(EDITOR, encoding="utf-8")
    numbers = itertools.count()
    monkeypatch.setattr(rustprocesses, "application_dirs", lambda: [folder])
    monkeypatch.setattr(rustprocesses.hyprland, "socket_path", lambda: None)

    class Processes(RustProcesses):
        """The process tools of one test."""

        def __init__(self, **given: Any) -> None:  # ruff: ignore[any-type] - as `ProcessOps` takes them
            super().__init__(watch_program, **given)

    class Shots(ScreenshotOps):
        """The pictures of one test, with what takes them."""

        def __init__(
            self,
            windows: WindowOps,
            place: Path,
            *,
            capture: Callable[[list[str]], bytes] = screenshot.grim,
            **given: Any,  # ruff: ignore[any-type] - as `ScreenshotOps` takes them
        ) -> None:
            super().__init__(windows, place, capture=capture, **given)
            self.takes = capture

    class Watches(RustWatch):
        """The watches of one test. Python looks at nothing."""

        def __init__(
            self,
            windows: WindowOps,
            shots: Shots,
            ours: RustProcesses | None = None,
            **given: Any,  # ruff: ignore[any-type] - as `ScreenWatch` takes them
        ) -> None:
            super().__init__(windows, shots, ours or Processes(), **given)
            own = folder / str(next(numbers))
            own.mkdir()
            hyprland = Hyprland(windows.desktop, own)
            served.extend([hyprland, Programs(own, shots.takes, lambda _data: False)])
            monkeypatch.setattr(rustprocesses.hyprland, "socket_path", lambda: hyprland.path)
            monkeypatch.setenv("PATH", str(own))

    monkeypatch.setattr(test_pc_watch, "ProcessOps", Processes)
    monkeypatch.setattr(test_pc_procwatch, "ProcessOps", Processes)
    monkeypatch.setattr(test_pc_watch, "ScreenshotOps", Shots)
    monkeypatch.setattr(test_pc_procwatch, "ScreenshotOps", Shots)
    monkeypatch.setattr(test_pc_watch, "ScreenWatch", Watches)
    monkeypatch.setattr(test_pc_procwatch, "ScreenWatch", Watches)
    for name in ("look", "find"):
        monkeypatch.setattr(watch.ScreenWatch, name, _python)
    for name in ("look", "runs", "window_target", "sample"):
        monkeypatch.setattr(processes.ProcessOps, name, _python)
    yield
    for one in served:
        one.close()


def _python(_ops: object, *asked: object, **_more: object) -> NoReturn:
    pytest.fail(f"the program did not answer for {asked}")

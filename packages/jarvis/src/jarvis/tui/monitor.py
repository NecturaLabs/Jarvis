"""Read local counters and trusted project checks off the terminal thread."""

from __future__ import annotations

import json
import platform
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.client import client, gate
from jarvis.tui.console import sanitize_terminal
from jarvis.tui.windows_metrics import Counters

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.tui.footer import StatusInfo


_FULL_PERCENT = 100
_ROUNDING_ERROR_PCT = 2
_GIB = 1024**3


@dataclass(frozen=True, slots=True)
class Memory:
    """Keep only the displayed precision so small changes don't trigger a redraw."""

    used_gb: int | float
    total_gb: int
    percent: int


type Resources = tuple[tuple[str, int | Memory], ...]


def _memory(used: int, total: int) -> Memory | int | None:
    if total <= 0 or not 0 <= used <= total:
        return None
    percent = round(100 * used / total)
    total_gb = round(total / _GIB)
    if not total_gb:
        return percent
    whole = round(used / _GIB)
    shown = (
        round(used / _GIB, 1)
        if abs(100 * whole / total_gb - percent) > _ROUNDING_ERROR_PCT
        else whole
    )
    return Memory(shown, total_gb, percent)


def _number(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii"))
    except OSError, ValueError:
        return None


class Sampler:
    """Use CPU deltas and available memory. Omit missing devices and unsupported counters."""

    def __init__(self, proc: Path, drm: Path, *, wsl: bool = False) -> None:
        """Choose the GPU with the largest dedicated memory pool once."""
        self.proc = proc
        self.scope = "WSL " if wsl else ""
        self.previous: tuple[int, int] | None = None
        self.gpu: Path | None = None
        self.vram = 0
        for card in drm.glob("card[0-9]*"):
            if not card.name[4:].isdecimal():
                continue
            device = card / "device"
            total = _number(device / "mem_info_vram_total")
            if total and total > self.vram:
                self.gpu, self.vram = device, total

    def _cpu(self) -> int | None:
        try:
            with (self.proc / "stat").open(encoding="ascii") as handle:
                fields = [int(n) for n in handle.readline().split()[1:9]]
            total, idle = sum(fields), fields[3] + fields[4]
        except OSError, ValueError, IndexError:
            return None
        prior, self.previous = self.previous, (total, idle)
        if not prior or total <= prior[0]:
            return None
        return round(100 * (1 - (idle - prior[1]) / (total - prior[0])))

    def _ram(self) -> Memory | int | None:
        try:
            lines = (self.proc / "meminfo").read_text(encoding="ascii").splitlines()
            fields = {line.split()[0]: int(line.split()[1]) for line in lines}
            total = fields["MemTotal:"]
            return _memory((total - fields["MemAvailable:"]) * 1024, total * 1024)
        except OSError, ValueError, KeyError, IndexError:
            return None

    def read(self) -> Resources:
        """Return display readings without extrapolating a missing sample."""
        values = {"CPU": self._cpu(), "RAM": self._ram()}
        if self.gpu:
            values["GPU"] = _number(self.gpu / "gpu_busy_percent")
            used = _number(self.gpu / "mem_info_vram_used")
            if used is not None:
                values["VRAM"] = _memory(used, self.vram)
        return tuple(
            (self.scope + k, v)
            for k, v in values.items()
            if isinstance(v, Memory) or (v is not None and 0 <= v <= _FULL_PERCENT)
        )

    def close(self) -> None:
        """No persistent file handles are held on Linux."""


class WindowsSampler:
    """Convert Windows cumulative CPU counters and byte counts into footer readings."""

    def __init__(self, counters: Counters) -> None:
        """Capture the counter provider for the monitor lifetime."""
        self.counters = counters
        self.previous: tuple[int, int, int] | None = None

    def read(self) -> Resources:
        """Leave missing readings out until enough valid samples arrive."""
        values: list[tuple[str, int | Memory]] = []
        prior, self.previous = self.previous, self.counters.times()
        if prior and self.previous:
            idle, kernel, user = (a - b for a, b in zip(self.previous, prior, strict=True))
            total = kernel + user
            if total > 0 and 0 <= idle <= kernel and user >= 0:
                values.append(("CPU", round(100 * (total - idle) / total)))
        physical = self.counters.physical()
        if physical:
            total, available = physical
            if (ram := _memory(total - available, total)) is not None:
                values.append(("RAM", ram))
        load, dedicated = self.counters.graphics()
        if load is not None:
            values.append(("GPU", load))
        if dedicated and (vram := _memory(*dedicated)) is not None:
            values.append(("VRAM", vram))
        return tuple(values)

    def close(self) -> None:
        """Release the performance query."""
        self.counters.close()


def system_sampler() -> Sampler | WindowsSampler:
    """Label WSL guest counters separately from native Windows system counters."""
    if sys.platform == "win32":
        return WindowsSampler(Counters())
    wsl = sys.platform == "linux" and "microsoft" in platform.release().lower()
    return Sampler(Path("/proc"), Path("/sys/class/drm"), wsl=wsl)


def ci_state(raw: str | None) -> str:
    """Summarize all runs for one commit. An incomplete or missing run cannot pass."""
    try:
        rows = json.loads(raw or "")
    except ValueError, RecursionError:
        return "unavailable"
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("status"), str)
        and isinstance(row.get("conclusion"), str)
        for row in rows
    ):
        return "unavailable"
    if not rows:
        return "no runs"
    return _run_state(rows)


def _run_state(rows: list[dict[str, str]]) -> str:
    outcomes = {row["conclusion"] for row in rows}
    if outcomes & {"failure", "timed_out", "startup_failure", "action_required"}:
        return "failing"
    if any(row["status"] != "completed" for row in rows):
        return "running"
    if "cancelled" in outcomes:
        return "cancelled"
    if outcomes - {"success", "neutral", "skipped"}:
        return "unavailable"
    return "passing" if "success" in outcomes else "skipped"


_COUNTS = re.compile(
    r"\b([0-9]{1,9}) (passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)\b"
)
_PYTEST = re.compile(r"^=*\s*(\d+ \w+(?:, \d+ \w+)*) in [\d.]+s(?: \([\d:]+\))?\s*=*$")
_BUN = re.compile(r"^\s*(\d+) pass\s+(?:(\d+) skip\s+)?(\d+) fail\s*$", re.MULTILINE)


def test_summary(output: str) -> str:
    """Recognize completed pytest, Bun and Cargo summaries, without displaying raw output."""
    plain = sanitize_terminal(output)
    for line in reversed(plain.splitlines()):
        if match := _PYTEST.fullmatch(line.strip()):
            counts = {name: count for count, name in _COUNTS.findall(match[1])}
            return ", ".join(
                f"{counts[name]} {name}"
                for name in ("passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed")
                if name in counts
            )
        if match := re.match(r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed;", line):
            return f"{match[1]} passed, {match[2]} failed"
    if match := _BUN.search(plain):
        return f"{match[1]} passed, {match[3]} failed" + (
            f", {match[2]} skipped" if match[2] else ""
        )
    return ""


class Monitor:
    """Keep slow project reads separate from local samples and editor redraws."""

    def __init__(
        self,
        folder: Path,
        state_dir: Path | None,
        status: StatusInfo,
        refresh: Callable[[], None],
    ) -> None:
        """Track one interactive session."""
        self.folder = folder
        self.state_dir = state_dir
        self.status = status
        self.refresh = refresh
        self.stop = threading.Event()
        self.pending: client.CliUpdate | None = None
        self.workers: list[threading.Thread] = []

    def start(self, *, toolbar: bool = True, project_line: bool = True) -> None:
        """Start only the indicators enabled for this interactive terminal."""
        self.workers = [
            threading.Thread(target=task, daemon=True, name=task.__name__)
            for task, enabled in (
                (self._resources, toolbar),
                (self._project, project_line),
                (self._updates, gate.managed_cli()),
            )
            if enabled
        ]

        for worker in self.workers:
            worker.start()

    def close(self) -> None:
        """Wake idle workers without waiting on GitHub during exit."""
        self.stop.set()
        for worker in self.workers:
            worker.join(timeout=0.5)

    def _updates(self) -> None:
        def available(_version: str) -> None:
            if not self.stop.is_set():
                self.status.update = "Downloading update…"
                self.refresh()

        while not self.stop.is_set():
            try:
                release = client.check_cli_update(available)
            except client.GatewayError:
                release = None
            if self.stop.is_set():
                return
            if release:
                self.pending = release
                self.status.update = ""
                self.status.update_target = (
                    f"b{release.build}" if release.build else release.version
                )
                self.refresh()
                return
            if self.status.update:
                self.status.update = "Update failed. Retrying later."
                self.refresh()
            self.stop.wait(3600)

    def apply_update(self) -> bool:
        """Apply a completed download only after a normal exit."""
        return self.pending is None or gate.install_cli_update(self.pending, self.folder)

    def _resources(self) -> None:
        sampler = system_sampler()
        try:
            while not self.stop.is_set():
                values = sampler.read()
                if values != self.status.resources:
                    self.status.resources = values
                    self.refresh()
                self.stop.wait(2)
        finally:
            sampler.close()

    def _project(self) -> None:
        tick = 0
        while not self.stop.is_set():
            check = gate.project_checks(self.folder, self.state_dir, self.stop)
            if self.stop.is_set():
                return
            self.status.ci = ci_state(check[1]) if check else ""
            self.status.revision = check[0][:8] if check else ""
            if tick % 5 == 0:
                self.status.declarations = gate.count_test_declarations(
                    self.folder, self.state_dir, self.stop
                )
            if self.stop.is_set():
                return
            self.refresh()
            tick += 1
            self.stop.wait(60)

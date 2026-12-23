"""`pc_stats`: what this PC is and how busy it is (processor, memory, graphics card, disks).

Every figure is read from /proc, /sys and the file systems' own counters (`jarvis_host.sysinfo`), so
answering starts no program. The words are Jarvis's own, built from numbers. The processor's name
is a hardware name, so it is cut down to a few plain characters rather than trusted as read; program
names are other programs' words, so a result that holds one has the `process` origin.
"""

import contextlib
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final

from jarvis import contract
from jarvis.operations import Operation, Result
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut
from jarvis_host.sysinfo import in_unit

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.pc.processes import Usage
    from jarvis_host.sysinfo import Sampler, Specs, Stats, TemperatureUnit

GIB = 1024**3  # shown as "GB", the unit people say, as file sizes are (`jarvis_host.pc.files`)
_FACTS: Final = contract.PROCESSES["stats"]
_SAID: Final[dict[str, str]] = contract.PROCESSES["said"]["stats"]
CPU_WINDOW_S: Final[float] = _FACTS["cpu_sample_s"]  # between the two samples a CPU share needs
TOP: Final[int] = _FACTS["top"]  # programs named as using the most memory and CPU
BUSY_PERCENT: Final[float] = _FACTS["busy_percent"]  # one below this much CPU is not named as busy
MIB = 1024**2
MOUNT_POINT = 4  # the mount point's field in a /proc/self/mountinfo line
HOT_C: Final[float] = _FACTS["hot_c"]  # a part at this temperature (in °C) is named as hot
# Memory, video memory or a disk used this far is named as nearly full.
NEARLY_FULL: Final[float] = _FACTS["nearly_full"]
ALL_WELL: Final[str] = _SAID["well"]
DAY_S = 86400
HOUR_S = 3600
MINUTE_S = 60
NAME_LIMIT: Final[int] = _FACTS["hardware"]  # the longest hardware name or label kept
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9 ()@.,+\-_/]")


# What a plain question names, as the part of the PC the spoken line gives the figure of.
_PARTS = {"cpu": "cpu", "ram": "memory", "memory": "memory", "gpu": "graphics", "vram": "graphics"}


def _plain(groups: dict[str, str]) -> dict[str, Any]:
    """A plain question gets the short report, spoken or laid out for a window: no programs.

    A question about one part (the CPU, the graphics card) gets that part's figure.
    """
    part = _PARTS.get(groups.get("part", ""))
    return {"programs": False, **({"about": part} if part else {})}


_STATS = (
    Shortcut(r"(?:how is|hows) (?:my |the )?(?:pc|computer|system) (?:doing|running)", _plain),
    Shortcut(r"(?:my |the )?(?:pc|computer|system) (?:stats|status|load|usage|specs)", _plain),
    Shortcut(
        r"(?:(?:whats|what is) (?:my |the )?)?(?P<part>cpu|gpu|vram|ram|memory) "
        r"(?:usage|load|temperature|temp)",
        _plain,
    ),
)
ABOUT = ("cpu", "memory", "graphics", "disks")


@dataclass(frozen=True, slots=True)
class Disk:
    """One file system: the name it is shown by, and its size and use in bytes."""

    name: str
    total: int
    used: int


def _said(what: str, /, **with_: object) -> str:
    """Return one of the texts that Rust says as well."""
    return _SAID[what].format(**with_)


def _unescape(field: str) -> str:
    r"""Return a mountinfo field with its octal escapes (`\040` for a space) decoded."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mount_source(path: Path, mountinfo: str) -> tuple[str, str] | None:
    """Return the file system type and source of the mount `path` is on, from mountinfo's text.

    Two btrfs subvolumes of one file system have their own device numbers but one source.
    """
    target = os.path.realpath(path)
    best, found = "", None
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if not sep or len(fields) < MOUNT_POINT + 1 or len(rest) < 2:  # ruff: ignore[magic-value-comparison] - fs type and source
            continue
        point = _unescape(fields[MOUNT_POINT])
        inside = target == point or target.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(best):
            best, found = point, (rest[0], _unescape(rest[1]))
    return found


def home_disks(mountinfo: Path = Path("/proc/self/mountinfo")) -> list[Disk]:
    """Return the file systems of the home folder and the root, once each.

    One file system is known by its mount's type and source; without mountinfo, by its device
    number or, for btrfs subvolumes (own device numbers), by an equal size and use.
    """
    try:
        mounts = mountinfo.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        mounts = ""
    seen: set[object] = set()
    disks: list[Disk] = []
    for name, path in (("~", Path.home()), ("/", Path("/"))):
        try:
            usage = shutil.disk_usage(path)
            keys: tuple[object, ...] = (
                (source,)
                if (source := _mount_source(path, mounts)) is not None
                else (path.stat().st_dev, (usage.total, usage.used))
            )
        except OSError:
            continue
        if not seen.intersection(keys):
            seen.update(keys)
            disks.append(Disk(name, usage.total, usage.used))
    return disks


def _safe_name(name: str) -> str:
    """Return a hardware name cut down to letters, digits, space and `()@.,+-_/`, on one line.

    A processor's or disk's name comes from the system, so it is not trusted as read: anything
    else, markup and line breaks included, is dropped, and the length is capped.
    """
    plain = _UNSAFE_NAME.sub(lambda m: " " if m.group().isspace() else "", name)
    return " ".join(plain.split())[:NAME_LIMIT].rstrip()


def _size(value: int) -> str:
    if value >= GIB:
        return _said("gigabytes", size=_gib(value))
    return _said("megabytes", size=value // MIB)


def _gib(value: int) -> str:
    return f"{value / GIB:.1f}"


def _share(used: int, total: int) -> str:
    return f"{round(100 * used / total)}%" if total else "?"


def _degrees(celsius: float, unit: TemperatureUnit, *, words: bool = False) -> str:
    """Return a temperature read in °C in `unit`: "54 °C", or "129 degrees Fahrenheit"."""
    return _said(f"{unit}_said" if words else unit, degrees=round(in_unit(celsius, unit)))


def _in_words(line: str) -> str:
    """Return a figure line with its units in words ("12 percent", "54 degrees Celsius")."""
    line = re.sub(r"(\d)%", r"\1 percent", line)
    for unit, words in _FACTS["in_words"]:
        line = line.replace(unit, words)
    return line


def _uptime(seconds: float) -> str:
    days, rest = divmod(int(seconds), DAY_S)
    hours, rest = divmod(rest, HOUR_S)
    parts = [_counted(days, "day")] if days else []
    if hours or days:
        parts.append(_counted(hours, "hour"))
    if not days:
        parts.append(_counted(rest // MINUTE_S, "minute"))
    return " ".join(parts)


def _counted(count: int, unit: str) -> str:
    return _said(unit if count == 1 else f"{unit}s", count=count)


class StatsOps:
    """The `pc_stats` operation over one `Sampler`."""

    # What the model is told that it reads, and which parts it may ask about: more in Rust.
    covers: ClassVar[str] = "disks"
    about: ClassVar[tuple[str, ...]] = ABOUT

    def __init__(  # ruff: ignore[too-many-parameters] - all but `sampler` keyword-only, three for tests
        self,
        sampler: Sampler,
        *,
        proc: Path = Path("/proc"),
        wait: Callable[[float], None] = time.sleep,
        disks: Callable[[], list[Disk]] = home_disks,
        usage: Callable[[], list[Usage]] | None = None,
        unit: TemperatureUnit = "celsius",
    ) -> None:
        """Read through `sampler` and `proc`; `usage` names the programs that use the most.

        Temperatures are given in `unit`, the owner's (`[weather] temperature_unit`).

        `wait` and `disks` are for tests.
        """
        super().__init__()
        self._sampler = sampler
        self._proc = proc
        self._wait = wait
        self._disks = disks
        self._usage = usage
        self._unit: TemperatureUnit = unit

    def _read(self, name: str) -> list[str]:
        try:
            return (self._proc / name).read_text(encoding="utf-8").split()
        except OSError, UnicodeDecodeError:
            return []

    def stats(self, args: dict[str, Any]) -> Result:
        """Report what is near its limit, the PC's specs and load, and the busiest programs.

        The first line names what is hot, nearly full or swamped, or says that nothing is, so
        the model words a verdict that was measured. `programs=false` leaves the programs out.

        Program names are other programs' words, so a result that holds them carries the `process`
        origin, as `find_processes` does. The processor's name is made safe (`_safe_name`) and
        stays the tool's own words, so asking how the PC is doing blocks nothing that follows.
        """
        # The sampler reports the CPU since its last sample, which may be hours ago: read once to
        # start the window, wait, and read again, so the figure is the load now.
        self._sampler.sample()
        self._wait(CPU_WINDOW_S)
        sample = self._sampler.sample()
        specs = self._sampler.specs()
        swamped = self._swamped()
        about = str(args.get("about", ""))
        lines = [
            *self._cpu_lines(specs, sample, self._unit, swamped=swamped),
            *self._memory_lines(sample, self._unit),
            self._swap_line(),
        ]
        top = self._top_lines() if args.get("programs", True) else []
        lines.extend(top)
        disks = self._disks()
        lines.extend(
            _said(
                "disk",
                disk=_disk_label(d.name),
                used=round(d.used / GIB),
                total=round(d.total / GIB),
                share=_share(d.used, d.total),
                free=round((d.total - d.used) / GIB),
            )
            for d in disks
        )
        up = self._read("uptime")[:1]
        with contextlib.suppress(ValueError):
            lines.append(_said("up", time=_uptime(float(up[0]))) if up else "")
        strained = _strained(sample, disks, self._unit, swamped=swamped)
        verdict = ""
        if strained:
            verdict = _said("worth", what="; ".join(strained))
        elif any(lines[1:]):  # with nothing measured, nothing is known to be well
            verdict = ALL_WELL
        figures = [line for line in lines if line]
        # The model's text: the verdict first, the figures below it in words, to give only if asked.
        details = "\n".join(_in_words(line) for line in figures)
        text = f"{verdict}\n{_said('details')}\n{details}" if verdict else details
        spoken = _spoken(sample, strained, disks, about, self._unit)
        if top:
            return Result(text, Origin.PROCESS, spoken=spoken)
        # Laid out only without program names: those are other programs' words.
        return Result(
            text,
            Origin.TOOL_STATUS,
            spoken=spoken,
            written=_written(verdict, figures) if spoken else "",
        )

    def _swamped(self) -> bool:
        """Whether more work has waited over the last minute than the CPU's threads can run.

        The load average also counts tasks waiting on a disk, so it alone would call an idle CPU
        swamped beside a stalled share. It must be high and the tasks that can run right now (the
        first number of `loadavg`'s fourth field) must be more than the threads as well.
        """
        fields = self._read("loadavg")
        threads = os.cpu_count() or 0
        with contextlib.suppress(ValueError, IndexError):
            runnable = int(fields[3].split("/")[0])
            return threads > 0 and float(fields[0]) > threads and runnable > threads
        return False

    @staticmethod
    def _cpu_lines(
        specs: Specs, sample: Stats, unit: TemperatureUnit, *, swamped: bool
    ) -> list[str]:
        model = _safe_name(specs.cpu_model) or _said("processor")
        if specs.cpu_threads:
            model = f"{model} {_said('threads', count=specs.cpu_threads)}"
        parts = [model]
        if specs.ram_total:
            parts.append(_said("ram", size=_gib(specs.ram_total)))
        if specs.gpu_vram_total:
            parts.append(_said("vram", size=_gib(specs.gpu_vram_total)))
        cpu: list[str] = []
        if sample.cpu_percent is not None:
            cpu.append(_said("busy", percent=round(sample.cpu_percent)))
        if sample.cpu_temperature_c is not None:
            cpu.append(_degrees(sample.cpu_temperature_c, unit))
        if swamped:
            cpu.append(_said("swamped", count=os.cpu_count()))
        head = _said("pc", parts=", ".join(parts))
        return [head, _said("cpu", parts=", ".join(cpu)) if cpu else ""]

    def _swap_line(self) -> str:
        values: dict[str, int] = {}
        try:
            text = (self._proc / "meminfo").read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            return ""
        for line in text.splitlines():
            key, _, rest = line.partition(":")
            with contextlib.suppress(ValueError, IndexError):
                values[key] = int(rest.split()[0]) * 1024  # kB
        total, free = values.get("SwapTotal"), values.get("SwapFree")
        if not total or free is None:
            return ""
        used = total - free
        return _said("swap", used=_gib(used), total=_gib(total), share=_share(used, total))

    def _top_lines(self) -> list[str]:
        """Name the programs using the most memory and CPU, when a process reader is given."""
        if self._usage is None:
            return []
        try:
            usage = self._usage()
        except OSError:
            return []
        lines: list[str] = []
        by_memory = sorted(usage, key=lambda u: -u.rss)[:TOP]
        if by_memory:
            programs = ", ".join(f"{u.name} {_size(u.rss)}" for u in by_memory)
            lines.append(_said("most_memory", programs=programs))
        busy = [
            u for u in sorted(usage, key=lambda u: -u.cpu_percent) if u.cpu_percent >= BUSY_PERCENT
        ]
        if busy:
            programs = ", ".join(f"{u.name} {round(u.cpu_percent)}%" for u in busy[:TOP])
            lines.append(_said("most_cpu", programs=programs))
        return lines

    @staticmethod
    def _memory_lines(sample: Stats, unit: TemperatureUnit) -> list[str]:
        lines: list[str] = []
        if sample.ram_used is not None and sample.ram_total:
            free = sample.ram_total - sample.ram_used
            lines.append(
                _said(
                    "memory",
                    used=_gib(sample.ram_used),
                    total=_gib(sample.ram_total),
                    share=_share(sample.ram_used, sample.ram_total),
                    free=_gib(free),
                )
            )
        gpu = sample.gpu
        if gpu is None:
            return lines
        parts: list[str] = []
        if gpu.busy_percent is not None:
            parts.append(_said("busy", percent=gpu.busy_percent))
        if gpu.vram_used is not None and gpu.vram_total:
            parts.append(
                _said(
                    "vram_used",
                    used=_gib(gpu.vram_used),
                    total=_gib(gpu.vram_total),
                    share=_share(gpu.vram_used, gpu.vram_total),
                )
            )
        if gpu.temperature_c is not None:
            parts.append(_degrees(gpu.temperature_c, unit))
        if parts:
            lines.append(_said("graphics", parts=", ".join(parts)))
        return lines

    def operations(self) -> list[Operation]:
        """Return `pc_stats`."""
        return [
            Operation(
                "pc_stats",
                "Whole PC totals, specs, CPU load, RAM, graphics, VRAM, temperatures, "
                f"{self.covers} and uptime. For per-program rankings use find_processes. "
                "Report the verdict and the requested figure, not every figure. Use live data.",
                {
                    "type": "object",
                    "properties": {
                        "programs": {
                            "type": "boolean",
                            "default": True,
                            "description": "Include a brief program summary.",
                        },
                        "about": {
                            "type": "string",
                            "enum": list(self.about),
                            "description": "The part the owner asked about, whose figure the "
                            "spoken line then gives; left out, it gives the CPU and memory.",
                        },
                    },
                    "additionalProperties": False,
                },
                self.stats,
                side_effect=False,
                first_note=STATS_NOTE,
                spoken_summary=lambda _a: "check the PC",
                shortcuts=_STATS,
            )
        ]


# What the tool says of itself the first time it works in a conversation (`first_note`).
STATS_NOTE = (
    "Answer the question asked, not the whole report, and call something a problem only when the "
    "first line does."
)

# The disks by name in a verdict, which is also spoken: a voice would read "~" and "/" as signs.
_DISK_WORDS: Final = {"~": _SAID["home_disk"], "/": _SAID["root_disk"]}


def _disk_words(name: str) -> str:
    return _DISK_WORDS.get(name, _SAID["other_disk"])


def _disk_label(name: str) -> str:
    """Return a disk's label in the figures ("Home disk"), named as the verdict names it."""
    words = _DISK_WORDS.get(name) or _said("disk_named", name=_safe_name(name))
    words = words.removeprefix("the ")
    return words[0].upper() + words[1:]


def _percent(used: int, total: int) -> str:
    return _share(used, total).removesuffix("%")


def _strained(
    sample: Stats, disks: list[Disk], unit: TemperatureUnit, *, swamped: bool
) -> list[str]:
    """Return what is near its limit, each in words with the figure that says so.

    The figures are in words ("93 degrees Celsius", "95 percent"), as they are said. Hot is
    judged in °C whatever `unit` the figure is given in.
    """
    found: list[str] = []
    if sample.cpu_temperature_c is not None and sample.cpu_temperature_c >= HOT_C:
        degrees = _degrees(sample.cpu_temperature_c, unit, words=True)
        found.append(_said("cpu_hot", degrees=degrees))
    if swamped:
        found.append(_said("cpu_swamped"))
    ram_used, ram_total = sample.ram_used, sample.ram_total
    if ram_used is not None and ram_total and ram_used >= NEARLY_FULL * ram_total:
        found.append(_said("memory_full", percent=_percent(ram_used, ram_total)))
    gpu = sample.gpu
    if gpu is not None and gpu.temperature_c is not None and gpu.temperature_c >= HOT_C:
        found.append(_said("card_hot", degrees=_degrees(gpu.temperature_c, unit, words=True)))
    vram_used, vram_total = (gpu.vram_used, gpu.vram_total) if gpu is not None else (None, 0)
    if vram_used is not None and vram_total and vram_used >= NEARLY_FULL * vram_total:
        found.append(_said("vram_full", percent=_percent(vram_used, vram_total)))
    found.extend(
        _said("disk_full", disk=_disk_words(d.name), percent=_percent(d.used, d.total))
        for d in disks
        if d.total and d.used >= NEARLY_FULL * d.total
    )
    return found


def _written(verdict: str, figures: list[str]) -> str:
    """Return the report for a window: the verdict, each figure as a labelled bullet, the rest."""
    rows: list[str] = []
    rest: list[str] = []
    for line in figures:
        label, found, value = line.partition(": ")
        if found:
            rows.append(f"- **{label}**: {value.removesuffix('.')}")
        else:
            rest.append(line)
    return "\n\n".join(part for part in (verdict, "\n".join(rows), " ".join(rest)) if part)


def _spoken(
    sample: Stats,
    strained: list[str],
    disks: list[Disk],
    about: str,
    unit: TemperatureUnit,
) -> str:
    """Return the verdict as sentences, then the one figure asked for, or "" when unknown.

    What is near its limit comes first, each with its figure in words; then the part the owner
    asked about (`about`), or the CPU and memory when none was named. Never every figure.
    """
    figures = _asked(sample, disks, about, unit)
    if not figures:
        return ""
    return f"{_sentence(strained) if strained else ALL_WELL} {_sentence(figures)}"


def _asked(sample: Stats, disks: list[Disk], about: str, unit: TemperatureUnit) -> list[str]:
    """Return the figures to say aloud: the part asked about, else the CPU and memory."""
    parts: list[str] = []
    if about in {"", "cpu"} and sample.cpu_percent is not None:
        cpu = _said("cpu_said", percent=round(sample.cpu_percent))
        if about == "cpu" and sample.cpu_temperature_c is not None:
            cpu += f" and {_degrees(sample.cpu_temperature_c, unit, words=True)}"
        parts.append(cpu)
    if about in {"", "memory"} and sample.ram_used is not None and sample.ram_total:
        used, total = round(sample.ram_used / GIB), round(sample.ram_total / GIB)
        parts.append(_said("memory_said", used=used, total=total))
    gpu = sample.gpu
    if about == "graphics" and gpu is not None and gpu.busy_percent is not None:
        card = _said("card_said", percent=gpu.busy_percent)
        if gpu.vram_used is not None and gpu.vram_total:
            used, total = round(gpu.vram_used / GIB), round(gpu.vram_total / GIB)
            card += " " + _said("vram_said", used=used, total=total)
        if gpu.temperature_c is not None:
            card += f" and {_degrees(gpu.temperature_c, unit, words=True)}"
        parts.append(card)
    if about == "disks":
        parts.extend(
            _said("disk_said", disk=_disk_words(d.name), percent=_percent(d.used, d.total))
            for d in disks
            if d.total
        )
    return parts


def _sentence(parts: list[str]) -> str:
    sentence = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
    return sentence[0].upper() + sentence[1:] + "."

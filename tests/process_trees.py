"""A PC written down: its processes as Linux shows them, and what Python says of them.

The Rust side reads the same form in `host-rs/tools-processes/tests/cases.rs`.
"""

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from unittest import mock

from jarvis.operations import OperationError, OperationRefusedError
from jarvis_host.pc import hyprland
from jarvis_host.pc.processes import NoNameError, ProcessOps, hyprland_windows

if TYPE_CHECKING:
    from jarvis_host.pc.processes import Window

USER: Final = 1000
OWN: Final = 900  # Jarvis's own process
NOW: Final = 1_010_000.0
STAT: Final = "cpu 1 2 3\nbtime 1000000\n"
UNIT: Final = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/x.scope"
PAGE: Final = 4096
_LEFT = 30  # fields of `stat` after the start time, which nobody reads


def write(pc: dict[str, Any], root: Path) -> None:
    """Write the files that are read of each process."""
    (root / "stat").write_text(pc.get("stat", STAT), encoding="utf-8")
    for one in pc["processes"]:
        folder = root / str(one["pid"])
        folder.mkdir()
        command, users = one["command"], one.get("users", [USER] * 4)
        fields: list[object] = [one.get("state", "S"), one["parent"], 0, 0, 0, 0]
        fields += [one.get("flags", 0), 0, 0, 0, 0, *one.get("used", [0, 0]), *[0] * 6]
        fields += [one.get("start", 500_000), *[0] * _LEFT]
        stat = f"{one['pid']} ({command}) {' '.join(map(str, fields))}\n"
        status = f"Name:\t{command}\nUid:\t" + "\t".join(map(str, users)) + "\n"
        pages = one.get("pages", 0)
        arguments = one.get("args", [f"/usr/bin/{command}"])
        for name, text in (
            ("stat", one.get("stat", stat)),
            ("status", one.get("status", status)),
            ("cmdline", "".join(f"{word}\0" for word in arguments)),
            ("cgroup", one.get("cgroup", UNIT) + "\n"),
            ("statm", f"{pages * 2} {pages} 0 0 0 0 0\n"),
        ):
            (folder / name).write_bytes(os.fsencode(text))
        (folder / "exe").symlink_to(one.get("exe", f"/usr/bin/{command}"))


def _windows(pc: dict[str, Any]) -> list[Window]:
    """Return the windows as they are read of Hyprland's answer, which is none for `None`."""

    def listing(_request: bytes, _timeout_s: float) -> list[dict[str, object]] | None:
        return pc["windows"]

    with mock.patch.multiple(hyprland, socket_path=lambda: Path("/x"), listing=listing):
        return hyprland_windows()


def answer(pc: dict[str, Any], root: Path) -> dict[str, Any]:
    """Return what Python lists on `pc`, written below `root`, for its `args`."""
    write(pc, root)
    return listed(pc, root, pc["args"])


def listed(pc: dict[str, Any], root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Return what Python lists on `pc`, which is below `root` already."""
    try:
        found = _ops(pc, root).look(args)
    except NoNameError as exc:
        return {"failed": str(exc)}
    shown = [[one.pid, one.program, one.started, one.title, one.row] for one in found.shown]
    return {"text": found.text, "note": found.note, "shown": shown}


def checked(pc: dict[str, Any], root: Path, listed: list[Any]) -> list[str] | None:
    """Return why Python does not stop the process `listed`, or None when it may.

    `listed` is its PID, program and start time. The answer is the kind, the text, the note and
    whose words they are.
    """
    pid, program, started = listed
    try:
        _ops(pc, root).check(pid, program, started, foreign=False)
    except OperationError as exc:
        kind = "refused" if isinstance(exc, OperationRefusedError) else "operation"
        return [kind, str(exc), exc.note, exc.origin.value]
    return None


def _ops(pc: dict[str, Any], root: Path) -> ProcessOps:
    return ProcessOps(
        proc=root,
        uid=USER,
        self_pid=OWN,
        windows=lambda: _windows(pc),
        clock=lambda: pc.get("now", NOW),
        ticks_per_s=100,
        sleep=lambda _s: None,
        page_size=PAGE,
        cpus=4,
    )

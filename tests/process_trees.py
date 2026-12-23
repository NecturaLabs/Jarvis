"""A PC written down: its processes as Linux shows them, and what Python lists of them.

The Rust side reads the same form in `host-rs/tools-processes/tests/cases.rs`.
"""

import os
from typing import TYPE_CHECKING, Any, Final

from jarvis_host.pc.processes import NoNameError, ProcessOps, Window, WindowsUnreadableError

if TYPE_CHECKING:
    from pathlib import Path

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
    if pc["windows"] is None:
        raise WindowsUnreadableError
    return [Window(one["pid"], one["title"], one["class"]) for one in pc["windows"]]


def answer(pc: dict[str, Any], root: Path) -> dict[str, Any]:
    """Return what Python lists on `pc`, written below `root`, for its `args`."""
    write(pc, root)
    return listed(pc, root, pc["args"])


def listed(pc: dict[str, Any], root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """Return what Python lists on `pc`, which is below `root` already."""
    ops = ProcessOps(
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
    try:
        found = ops.look(args)
    except NoNameError as exc:
        return {"failed": str(exc)}
    shown = [[one.pid, one.program, one.started, one.title, one.row] for one in found.shown]
    return {"text": found.text, "note": found.note, "shown": shown}

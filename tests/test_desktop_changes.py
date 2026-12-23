"""What Python does to a window, from the cases the Rust program is held to as well
(`contracts/cases/desktop.json`, `host-rs/tools-desktop/tests/change.rs`)."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest

from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc import crashrisk, hyprland
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.pc.windows import Win, WindowOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from jarvis.operations import Request

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "desktop.json"
GROUPS: Final[list[dict[str, Any]]] = json.loads(FILE.read_text("utf-8"))["changes"]


class _Spawns(CallerSpawns):
    """Keeps which windows were said to be open."""

    open: list[list[object]] | None = None

    @override
    def keep_only(self, listed: Iterable[WindowId]) -> None:
        windows = list(listed)
        self.open = [[one.address, one.stable, one.klass, one.pid] for one in windows]
        super().keep_only(windows)


class _Hyprland:
    """Gives the windows of a case, and after each command the next lists, by turns."""

    def __init__(self, case: dict[str, Any]) -> None:
        self.lists = [case["first"]]
        self.after: list[list[str]] = []
        self.takes = list(case["takes"])
        self.screens: str = case["screens"]
        self.ran: list[str] = []

    def ask(self, _path: Path, request: bytes, _limit: float) -> bytes:
        asked = request.decode()
        if asked == "j/monitors":
            return self.screens.encode()
        if asked == "j/clients":
            turn = self.lists
        else:
            self.ran.append(asked.removeprefix("eval "))
            self.lists, turn = list(self.after.pop(0)), self.takes
        return (turn.pop(0) if len(turn) > 1 else turn[0]).encode()


def _ops(case: dict[str, Any], spawns: CallerSpawns, monkeypatch: pytest.MonkeyPatch) -> WindowOps:
    """Return the window tools with a clock of their own, and window 1 the one that was listed."""
    clock = [0.0]
    ops = WindowOps(
        clock=lambda: clock[0],
        sleep=lambda seconds: clock.append(clock.pop() + seconds),
        spawns=spawns,
    )
    if "window" in case["named"]:
        address, stable, klass, pid = case["named"]["window"]
        window = Win(address, stable, klass, "", "1", 0, 0, 0, 0, 0, pid=pid)
        monkeypatch.setattr(ops, "listed", lambda _number: window)
    return ops


def _args(case: dict[str, Any]) -> dict[str, Any]:
    args = {"window": 1} if "window" in case["named"] else dict(case["named"])
    if not case["close"]:
        args["action"] = case["action"]
        if case["workspace"] is not None:
            args["workspace"] = case["workspace"]
    return args


def _tried(
    spawns: _Spawns, opened: list[list[Any]], run: Callable[[], dict[str, object]]
) -> dict[str, object]:
    """Return what came of a call, with the windows that were said to be open."""
    for window in opened:
        spawns.add(WindowId(*window), since=0)
    spawns.open = None
    try:
        return {"done": run(), "open": spawns.open}
    except OperationError as error:
        failed = {
            "kind": "refused" if isinstance(error, OperationRefusedError) else "operation",
            "text": str(error),
            "note": error.note,
            "outside": error.origin is Origin.PROCESS,
        }
        return {"failed": failed, "open": spawns.open}


def _bound(
    find: Callable[[dict[str, Any]], dict[str, Any]], args: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Return what the call is bound to, and whether a game would leave fullscreen."""
    request.note_action()
    try:
        return {**find(args), "leaves": False}
    except OperationNudgeError:
        request.next_message()
        return {**find(args), "leaves": True}


@pytest.mark.parametrize(
    ("files", "case"), [(group["files"], case) for group in GROUPS for case in group["cases"]]
)
def test_windows_are_changed_as_the_cases_say(
    files: dict[str, str], case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "entries").mkdir()
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    monkeypatch.setattr(crashrisk, "application_dirs", lambda: [tmp_path / "entries"])
    crashrisk.known_game.cache_clear()
    desktop = _Hyprland(case)
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", desktop.ask)
    spawns = _Spawns()
    ops = _ops(case, spawns, monkeypatch)
    bound: dict[str, Any] = {}

    def look() -> dict[str, object]:
        bound.update(_bound(ops.bind_close if case["close"] else ops.bind, _args(case), request))
        return {name: bound[name] for name in ("app", "title", "address", "leaves")}

    def act() -> dict[str, object]:
        result = (ops.close if case["close"] else ops.act)(bound)
        assert result.origin is Origin.PROCESS
        return {name: getattr(result, name) for name in ("text", "note", "ok", "acted")}

    caller = {name: case["caller"][name] for name in ("foreign", "delegated", "scheduled")}
    with request_scope(**caller, pc_overlap=case["caller"]["overlap"]) as request:
        assert _tried(spawns, case["opened"], look) == case["checked"]
        assert not desktop.ran
        if case["done"] is not None:
            desktop.lists, desktop.after = [case["then"]], case["after"]
            assert _tried(spawns, case["opened"], act) == case["done"]
    assert desktop.ran == case["ran"]

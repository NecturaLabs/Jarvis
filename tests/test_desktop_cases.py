"""The windows and programs Python finds, from the cases the Rust program is held to as well
(`contracts/cases/desktop.json`, `host-rs/tools-desktop/tests/cases.rs`)."""

import contextlib
import json
import re
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from PIL import Image

from jarvis import contract
from jarvis.config import AppConfig
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc import apps, crashrisk, hyprland
from jarvis_host.pc.apps import AppOps, PageOps
from jarvis_host.pc.crashrisk import may_be_game
from jarvis_host.pc.desktopapps import installed_apps, program_is_game
from jarvis_host.pc.ownerrequest import refuse_unless_owner
from jarvis_host.pc.processes import Window
from jarvis_host.pc.screenshot import CaptureError, ScreenshotOps
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.pc.steamgames import steam_games
from jarvis_host.pc.windows import WindowOps

if TYPE_CHECKING:
    from collections.abc import Iterable

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "desktop.json"
CASES: Final[dict[str, Any]] = json.loads(FILE.read_text("utf-8"))


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.replace("<root>", str(root)).encode())


class _Spawns(CallerSpawns):
    """Keeps which windows were said to be open."""

    open: list[list[object]] | None = None

    @override
    def keep_only(self, listed: Iterable[WindowId]) -> None:
        self.open = [[one.address, one.stable, one.klass, one.pid] for one in listed]


@pytest.mark.parametrize("case", CASES["windows"])
def test_windows_are_listed_as_the_cases_say(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {b"j/clients": case["clients"], b"j/monitors": case["monitors"]}
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", lambda _path, request, _limit: answers[request].encode())
    args = {} if case["workspace"] is None else {"workspace": case["workspace"]}
    spawns = _Spawns()
    ops = WindowOps(spawns=spawns)

    if "failed" in case["answer"]:
        with pytest.raises(OperationError) as caught:
            ops.look(args)
        assert {"failed": str(caught.value), "open": spawns.open} == case["answer"]
        return
    seen = ops.look(args)

    assert {
        "text": seen.text,
        "note": seen.note,
        "windows": [asdict(window) for window in seen.windows],
        "open": spawns.open,
    } == case["answer"]


@pytest.mark.parametrize("case", CASES["programs"])
def test_programs_are_found_as_the_cases_say(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, case["files"])
    folders = [tmp_path / name for name in case["folders"]]
    monkeypatch.setattr(crashrisk, "application_dirs", lambda: folders)
    crashrisk.known_game.cache_clear()

    apps = {name: app.model_dump() for name, app in installed_apps(folders).items()}

    assert apps == case["installed"]
    for klass, game in case["games"]:
        assert program_is_game(klass, folders) is game, klass
    for klass, marked, spared in case["spared"]:
        assert may_be_game(Window(1, "", klass, game=marked)) is spared, klass


@pytest.mark.parametrize("case", CASES["steam"])
def test_steams_games_are_found_as_the_cases_say(case: dict[str, Any], tmp_path: Path) -> None:
    _write(tmp_path, case["files"])

    games = steam_games(tmp_path / name for name in case["roots"])

    assert {name: app.model_dump() for name, app in games.items()} == case["games"]


def test_files_that_are_too_large_are_passed_over(tmp_path: Path) -> None:
    entry = "[Desktop Entry]\nType=Application\nName=Editor\nExec=editor\n#"
    game = '"AppState"\n{\n"appid" "620"\n"name" "Portal"\n"StateFlags" "4"\n}\n'
    limits = contract.DESKTOP["limits"]
    for more, found in ((0, {"editor", "portal"}), (1, set[str]())):
        _write(
            tmp_path,
            {
                "a/editor.desktop": entry.ljust(limits["entry_bytes"] + more),
                "steamapps/appmanifest_620.acf": game.ljust(limits["steam_bytes"] + more),
            },
        )
        assert {*installed_apps([tmp_path / "a"]), *steam_games([tmp_path])} == found


@pytest.mark.parametrize(("caller", "may"), CASES["callers"])
def test_only_those_who_may_get_a_picture(caller: dict[str, Any], *, may: bool) -> None:
    with request_scope(foreign=False) as request:
        asks = replace(request, **caller)
        with contextlib.nullcontext() if may else pytest.raises(OperationRefusedError):
            refuse_unless_owner(asks, "ask", allow_delegated=True, allow_scheduled=True)


@pytest.mark.parametrize("case", CASES["screenshots"])
def test_pictures_are_those_of_the_cases(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers = {b"j/clients": case["clients"], b"j/monitors": case["monitors"]}
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", lambda _path, request, _limit: answers[request].encode())

    def capture(args: list[str]) -> bytes:
        picture = bytes.fromhex(case["pictures"].get(args[1] if args else "screen", ""))
        if not picture:
            raise CaptureError(contract.DESKTOP["said"]["screenshot"]["error"])
        return picture

    shots = ScreenshotOps(WindowOps(), tmp_path / "saved", capture=capture, copy=lambda _: True)
    if "failed" in case["answer"]:
        with pytest.raises(OperationError) as caught:
            shots.take(case["asked"])
        assert str(caught.value) == case["answer"]["failed"]
        assert not (tmp_path / "saved").exists()
        return
    taken = shots.take(case["asked"])

    with Image.open(taken.path) as saved:
        picture = saved.convert("RGB")
    assert taken.what == case["answer"]["what"]
    assert list(picture.size) == case["answer"]["size"]
    assert picture.tobytes().hex() == case["answer"]["pixels"]


def _by_turns(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Have Hyprland give the answers of a case in turn, and return what it is told to run."""
    turns = {name: list(case[name]) for name in ("lists", "screens", "takes")}
    ran: list[str] = []

    def ask(_path: Path, request: bytes, _limit: float) -> bytes:
        asked = request.decode()
        if (lua := asked.removeprefix("eval ")) != asked:
            ran.append(lua)
        turn = turns[{"j/clients": "lists", "j/monitors": "screens"}.get(asked, "takes")]
        return (turn.pop(0) if len(turn) > 1 else turn[0]).encode()

    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/nonexistent"))
    monkeypatch.setattr(hyprland, "ask", ask)
    return ran


def _failed(error: OperationError | UncertainOutcomeError) -> dict[str, object]:
    if isinstance(error, UncertainOutcomeError):
        said = {"kind": "uncertain", "text": str(error), "note": "", "outside": False}
        return {"failed": said}
    kind = "refused" if isinstance(error, OperationRefusedError) else "operation"
    outside = error.origin is Origin.PROCESS
    return {"failed": {"kind": kind, "text": str(error), "note": error.note, "outside": outside}}


def _apps(
    group: dict[str, Any], root: Path, monkeypatch: pytest.MonkeyPatch, *, installed: bool
) -> tuple[AppOps, _Opened]:
    """Return `open_app` on a PC with the programs of a group, with a clock of its own."""
    _write(root, group["files"])
    folders = [root / "entries"]
    monkeypatch.setattr(crashrisk, "application_dirs", lambda: folders)
    crashrisk.known_game.cache_clear()
    clock = [0.0]
    spawns = _Opened()
    ops = AppOps(
        {name: AppConfig(**app) for name, app in group["apps"].items()},
        clock=lambda: clock[0],
        sleep=lambda seconds: clock.append(clock.pop() + seconds),
        spawns=spawns,
        installed=lambda: (
            {**steam_games([root / "steam"]), **installed_apps(folders)} if installed else {}
        ),
    )
    return ops, spawns


class _Opened(CallerSpawns):
    """Keeps what PC audio opened."""

    def __init__(self) -> None:
        super().__init__()
        self.windows: list[list[object]] = []

    @override
    def add(self, window: WindowId, *, since: int) -> None:
        self.windows.append([window.address, window.stable, window.klass, window.pid])


@pytest.mark.parametrize(
    ("group", "case"), [(group, case) for group in CASES["open"] for case in group["checks"]]
)
def test_programs_are_known_by_their_names_as_the_cases_say(
    group: dict[str, Any], case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ops, _ = _apps(group, tmp_path, monkeypatch, installed=case["installed"])

    with request_scope(foreign=False, words=case["words"]):
        try:
            ops.bind({"app": case["app"]})
        except OperationNudgeError as nudge:
            answer = {"done": {"nudge": {"text": str(nudge), "note": nudge.note}}}
        except OperationError as error:
            answer = _failed(error)
        else:
            answer = {"done": {"nudge": None}}

    assert answer == case["answer"]


@pytest.mark.parametrize(
    ("group", "case"), [(group, case) for group in CASES["open"] for case in group["opens"]]
)
def test_programs_are_opened_as_the_cases_say(
    group: dict[str, Any], case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ops, spawns = _apps(group, tmp_path, monkeypatch, installed=case["installed"])
    ran = _by_turns(case, monkeypatch)
    marks: list[str] = []

    def carries(pid: int, mark: str) -> bool:
        marks.append(mark)
        return pid == case.get("ours")

    monkeypatch.setattr(apps, "carries", carries)
    args = {"app": case["app"]} | ({} if case["where"] is None else {"where": case["where"]})
    foreign = case["foreign"]

    answer: dict[str, object]
    with request_scope(
        foreign=foreign, delegated=foreign, cancelled=lambda: case["stopped"] and bool(ran)
    ):
        try:
            found = ops.open_app(args)
        except (OperationError, UncertainOutcomeError) as error:
            answer = _failed(error)
        else:
            done = {name: getattr(found, name) for name in ("text", "note", "spoken", "ok")}
            answer = {
                "done": {**done, "outside": found.origin is Origin.PROCESS},
                "opened": spawns.windows if foreign else None,
            }

    assert answer == case["answer"]
    assert [re.sub(r"(JARVIS_OPENED=)[0-9a-f]{32} ", r"\1MARK ", lua) for lua in ran] == case["ran"]
    assert all(f"JARVIS_OPENED={mark} " in ran[0] for mark in marks)


@pytest.mark.parametrize(("url", "why"), CASES["urls"])
def test_addresses_are_taken_and_refused_as_the_cases_say(url: str, why: str | None) -> None:
    pages = PageOps(lambda _args: url)

    with request_scope(foreign=False):
        if why is None:
            assert pages.bind({}) == {"url": url}
            return
        with pytest.raises(OperationRefusedError) as refused:
            pages.bind({})
    assert str(refused.value) == why


@pytest.mark.parametrize(
    ("group", "case"), [(group, case) for group in CASES["open"] for case in group["pages"]]
)
def test_pages_are_opened_as_the_cases_say(
    group: dict[str, Any], case: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _apps(group, tmp_path, monkeypatch, installed=True)
    ran = _by_turns(case, monkeypatch)
    pages = PageOps(lambda _args: "https://a.example/it's?a=1&b=\\%22;x")

    answer: dict[str, object]
    with request_scope(foreign=False):
        try:
            answer = {"done": {"text": pages.open_url({}).text}}
        except (OperationError, UncertainOutcomeError) as error:
            answer = _failed(error)

    assert answer == case["answer"]
    assert ran == case["ran"]

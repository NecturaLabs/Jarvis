"""The desktop through the Rust program, seen from Python: what holds when it fails (ADR 0072).

A small script stands in for the program. What the program itself does is tested in `host-rs`, and
with the tools themselves in `test_pc_windows.py`, `test_pc_apps.py` and `test_pc_screenshot.py`.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import scripts

from jarvis.operations import OperationError, request_scope
from jarvis_host.pc import desktop, screenshot
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.pc.windows import WindowOps

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripted_program import Make

WINDOW = {
    "address": "0xa1",
    "stable": "1a",
    "klass": "kitty",
    "title": "A shell",
    "workspace": "2",
    "monitor": 0,
    "x": 0,
    "y": 0,
    "width": 800,
    "height": 600,
    "focused": True,
    "fullscreen": False,
    "floating": False,
    "pid": 7,
    "game": False,
}
ROW = '1. kitty: "A shell" (on workspace 2)'
FAILED = {"kind": "operation", "text": "No list.", "note": "", "outside": False, "open": None}
FOUND = {
    "text": f"Open windows:\n{ROW}",
    "note": "Use them.",
    "rows": [ROW],
    "windows": [WINDOW],
    "open": [["0xa1", "1a", "kitty", 7]],
}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.setattr(desktop, "hyprland_socket", lambda: "/run/hypr/a/.socket.sock")
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def test_the_programs_list_is_the_one_the_other_window_tools_take(program: Make) -> None:
    script = program(f"answer(hear(), done={FOUND!r})")
    spawns = CallerSpawns()
    spawns.add(WindowId("0xb1", "", "gone", 1), since=0)
    ops = WindowOps(script.link, spawns=spawns)

    with request_scope(foreign=False) as request:
        result = ops.list_windows({"workspace": "2"})
        request.next_message()
        window = ops.listed(1)

    assert (result.text, result.note) == (FOUND["text"], FOUND["note"])
    assert (window.address, window.app, window.focused) == ("0xa1", "kitty", True)
    assert not spawns.opened_window(WindowId("0xb1", "", "gone", 1))  # it is no longer open
    (call,) = script.told[1:]
    assert (call["name"], call["args"]) == ("pc_windows", {"workspace": "2"})
    assert call["setting"] == {"socket": "/run/hypr/a/.socket.sock"}


def test_a_window_a_call_opened_is_forgotten_though_the_program_cannot_read_the_screens(
    program: Make,
) -> None:
    failed = {**FAILED, "text": "No screens.", "open": FOUND["open"]}
    script = program(f"answer(hear(), failed={failed!r})")
    spawns = CallerSpawns()
    spawns.add(gone := WindowId("0xb1", "", "gone", 1), since=0)
    spawns.add(still := WindowId("0xa1", "1a", "kitty", 7), since=0)

    with request_scope(foreign=False), pytest.raises(OperationError, match=r"No screens\."):
        WindowOps(script.link, spawns=spawns).list_windows({})

    assert not spawns.opened_window(gone)
    assert spawns.opened_window(still)


def test_a_row_that_was_cut_is_not_taken_from_the_programs_list_either(program: Make) -> None:
    script = program(f"answer(hear(), done={FOUND!r})")
    ops = WindowOps(script.link)

    with request_scope(foreign=False) as request:
        result = ops.list_windows({})
        assert result.delivered is not None
        result.delivered(result.text[:-5])
        request.next_message()
        with pytest.raises(OperationError, match="was not listed"):
            ops.listed(1)


@pytest.mark.parametrize("body", ["sys.exit()", "hear(); sys.exit()", "hear(); time.sleep(60)"])
def test_windows_that_nobody_listed_are_an_error_and_no_empty_desktop(
    program: Make, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setitem(desktop.WITHIN_S, "pc_windows", 0.5)

    with request_scope(foreign=False), pytest.raises(OperationError, match="could not be read"):
        WindowOps(program(body).link).list_windows({})


UNFIT: list[Any] = [
    {},
    [1],
    "x",
    {"failed": {}},
    {"failed": {**FAILED, "kind": "odd"}},
    {"failed": {**FAILED, "open": [["0xa1"]]}},
    {"failed": "x"},
    {"done": None},
    {"done": []},
    {"done": {**FOUND, "rows": []}},
    {"done": {**FOUND, "windows": [{**WINDOW, "address": 7}]}},
    {"done": {**FOUND, "windows": [{"address": "0xa1"}]}},
    {"done": {**FOUND, "open": [["0xa1", "1a", "kitty"]]}},
    {"done": {key: value for key, value in FOUND.items() if key != "note"}},
]


@pytest.mark.parametrize("said", UNFIT)
def test_a_list_in_another_form_is_none(program: Make, said: object) -> None:
    script = program(f"reply(hear(), {said!r})")
    spawns = CallerSpawns()
    ops = WindowOps(script.link, spawns=spawns)

    with request_scope(foreign=False) as request:
        with pytest.raises(OperationError, match="could not be read"):
            ops.list_windows({})
        request.next_message()
        with pytest.raises(OperationError, match="was not listed"):
            ops.listed(1)


def test_a_program_that_hangs_keeps_a_list_ten_seconds_and_a_picture_longer() -> None:
    assert desktop.WITHIN_S["pc_windows"] == 10
    assert desktop.WITHIN_S["pc_screenshot"] / 1.5 > screenshot.BEGIN_S


@pytest.mark.parametrize("name", ["", "..", "a/b"])
def test_a_signature_that_leaves_hyprlands_folder_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/7")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "abc")
    assert desktop.hyprland_socket() == "/run/user/7/hypr/abc/.socket.sock"

    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", name)
    assert desktop.hyprland_socket() is None


def test_programs_and_games_are_looked_for_where_this_user_has_them() -> None:
    environ = {"HOME": "/home/a", "XDG_DATA_HOME": "/data", "XDG_DATA_DIRS": "/one:/two"}

    entries = desktop.application_dirs(environ)

    assert entries == [Path(one) / "applications" for one in ("/data", "/one", "/two")]
    assert desktop.steam_roots(environ) == [Path("/data/Steam"), Path("/home/a/.steam/steam")]
    assert desktop.application_dirs({"HOME": "/home/a"})[0] == Path(
        "/home/a/.local/share/applications"
    )

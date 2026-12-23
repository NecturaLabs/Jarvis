"""The desktop through the Rust program, seen from Python: what holds when it fails (ADR 0072).

A small script stands in for the program. What the program itself does is tested in `host-rs`, and
with the window tools' own tests through `rust_desktop_plugin`.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import scripts

from jarvis.config import AppConfig, ToolsConfig
from jarvis.operations import OperationError, request_scope
from jarvis_host import toolprogram
from jarvis_host.pc import hyprland, rustdesktop
from jarvis_host.pc.rustdesktop import RustWindows
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.pc.windows import Seen, WindowOps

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
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/run/hypr/a/.socket.sock"))
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _answers(monkeypatch: pytest.MonkeyPatch, **lists: list[dict[str, object]] | None) -> None:
    """Let Python's own Hyprland answer with `lists`, by request."""
    monkeypatch.setattr(
        hyprland, "listing", lambda request, *_: lists[request.decode().removeprefix("j/")]
    )


def test_the_programs_list_is_the_one_the_other_window_tools_take(program: Make) -> None:
    script = program(f"answer(hear(), done={FOUND!r})")
    spawns = CallerSpawns()
    spawns.add(WindowId("0xb1", "", "gone", 1), since=0)
    ops = RustWindows(script.link, spawns=spawns)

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
        RustWindows(script.link, spawns=spawns).list_windows({})

    assert not spawns.opened_window(gone)
    assert spawns.opened_window(still)


def test_a_row_that_was_cut_is_not_taken_from_the_programs_list_either(program: Make) -> None:
    script = program(f"answer(hear(), done={FOUND!r})")
    ops = RustWindows(script.link)

    with request_scope(foreign=False) as request:
        result = ops.list_windows({})
        assert result.delivered is not None
        result.delivered(result.text[:-5])
        request.next_message()
        with pytest.raises(OperationError, match="was not listed"):
            ops.listed(1)


def test_windows_the_program_cannot_read_are_an_error_and_not_asked_for_again(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = program(f"answer(hear(), failed={FAILED!r})")
    monkeypatch.setattr(hyprland, "listing", lambda *_: pytest.fail("Python asked too"))

    with request_scope(foreign=False), pytest.raises(OperationError, match=r"No list\."):
        RustWindows(script.link).list_windows({})


@pytest.mark.parametrize("body", ["sys.exit()", "hear(); sys.exit()", "hear(); time.sleep(60)"])
def test_python_lists_the_windows_when_the_program_does_not(
    program: Make, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setitem(rustdesktop.WITHIN_S, "pc_windows", 0.5)
    monitor: dict[str, object] = {"id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 9}
    monitor |= {"height": 9, "scale": 1.0, "activeWorkspace": {"address": "2"}}
    _answers(monkeypatch, clients=[], monitors=[monitor])

    with request_scope(foreign=False):
        result = RustWindows(program(body).link).list_windows({})

    assert result.text == "No windows are open."


GOOD: dict[str, Any] = {"command": ["a"], "window": "a"}
NONE: dict[str, Any] = {"text": "No windows are open.", "note": "", "rows": [], "windows": []}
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
def test_python_lists_the_windows_when_the_programs_answer_has_another_form(
    program: Make, monkeypatch: pytest.MonkeyPatch, said: object
) -> None:
    script = program(f"reply(hear(), {said!r})")
    monkeypatch.setattr(WindowOps, "look", lambda *_: Seen(**NONE))
    spawns = CallerSpawns()
    ops = RustWindows(script.link, spawns=spawns)

    with request_scope(foreign=False) as request:
        result = ops.list_windows({})
        request.next_message()
        with pytest.raises(OperationError, match="was not listed"):
            ops.listed(1)

    assert result.text == "No windows are open."


@pytest.mark.parametrize(
    "said",
    [
        {"failed": {}},
        {"done": None},
        {
            "done": {
                "good": {"command": ["a"], "window": "a"},
                "bad": {"command": [], "window": "a"},
            }
        },
        {"done": {"bad": {**GOOD, "window": "("}}},
        {"done": {"bad": {}}},
    ],
)
def test_python_finds_the_programs_when_the_programs_answer_has_another_form(
    program: Make, monkeypatch: pytest.MonkeyPatch, said: object
) -> None:
    script = program(f"reply(hear(), {said!r})")
    monkeypatch.setattr(toolprogram, "shared", lambda _path: script.link)
    monkeypatch.setattr(rustdesktop, "application_dirs", list)
    monkeypatch.setattr(rustdesktop, "steam_roots", list)
    editor = AppConfig(command=["editor"], window="^editor$")
    monkeypatch.setattr(rustdesktop, "installed_apps", lambda _folders: {"editor": editor})

    assert rustdesktop.installed_programs(ToolsConfig(desktop="rust")) == {"editor": editor}


def test_the_setting_chooses_who_lists_windows_and_programs(
    program: Make, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app: dict[str, Any] = {"command": ["uwsm-app", "--", "a.desktop"], "window": "^(?:a)$"}
    script = program(f"answer(hear(), done={ {'editor': app}!r})")
    monkeypatch.setattr(toolprogram, "shared", lambda _path: script.link)
    monkeypatch.setattr(rustdesktop, "application_dirs", lambda: [tmp_path / "entries"])
    monkeypatch.setattr(rustdesktop, "steam_roots", lambda: [tmp_path / "steam"])
    rust, python = ToolsConfig(), ToolsConfig(desktop="python")

    assert type(rustdesktop.window_ops(python)) is WindowOps
    assert rustdesktop.installed_programs(python) == {}
    assert script.starts == 0

    assert isinstance(rustdesktop.window_ops(rust), RustWindows)
    found = rustdesktop.installed_programs(rust)
    assert {name: one.model_dump() for name, one in found.items()} == {"editor": app}
    assert script.told[-1]["setting"] == {
        "entries": [str(tmp_path / "entries")],
        "steam": [str(tmp_path / "steam")],
    }


def test_a_program_that_hangs_keeps_a_list_ten_seconds_and_a_picture_longer() -> None:
    assert rustdesktop.WITHIN_S["pc_windows"] == 10
    assert rustdesktop.WITHIN_S["installed_programs"] == 10
    assert rustdesktop.WITHIN_S["pc_screenshot"] / 1.5 > rustdesktop.PICTURE_S

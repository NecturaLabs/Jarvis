"""`open_app` and `open_url` through the Rust program, seen from Python: one start for one call
(ADR 0072).

A small script stands in for the program. What the program itself does is tested in `host-rs`, and
with the tools' own tests through `rust_apps_plugin`.
"""

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from scripted_program import scripts

from jarvis.config import AppConfig
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc import hyprland, rustdesktop
from jarvis_host.pc.apps import AppOps, PageOps
from jarvis_host.pc.rustdesktop import RustApps, RustPages
from jarvis_host.pc.spawned import CallerSpawns, WindowId
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from scripted_program import Make

    type Act = Callable[[ToolProgram], object]

EDITOR: Final = AppConfig(command=["editor"], window="^editor$")
OPENED: Final = {
    "text": "Opened editor on workspace 1.",
    "note": "",
    "spoken": "Opened editor.",
    "ok": True,
    "outside": False,
    "opened": [["0xa1", "1a", "editor", 7]],
    "since": 42,
}
FAILED: Final = {
    "kind": "operation",
    "text": "Not now.",
    "note": "",
    "outside": False,
    "open": None,
}
URL: Final = "https://a.example/"


class _Spawns(CallerSpawns):
    """Keeps what PC audio opened."""

    def __init__(self) -> None:
        super().__init__()
        self.added: list[tuple[WindowId, int]] = []

    @override
    def add(self, window: WindowId, *, since: int) -> None:
        self.added.append((window, since))


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.setattr(hyprland, "socket_path", lambda: Path("/run/hypr/a/.socket.sock"))
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _apps(link: ToolProgram, spawns: CallerSpawns | None = None) -> RustApps:
    return RustApps(link, {"editor": EDITOR}, spawns=spawns or _Spawns())


def _open_app(link: ToolProgram) -> object:
    return _apps(link).open_app({"app": "editor"})


def _open_url(link: ToolProgram) -> object:
    return RustPages(link, lambda _args: URL).hand_over(URL)


ACTS: Final = pytest.mark.parametrize("act", [_open_app, _open_url], ids=["open_app", "open_url"])


@pytest.fixture
def no_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test when Python opens it as well."""
    monkeypatch.setattr(AppOps, "open_app", lambda *_: pytest.fail("Python opened one too"))
    monkeypatch.setattr(PageOps, "hand_over", lambda *_: pytest.fail("Python opened one too"))


@ACTS
@pytest.mark.usefixtures("no_python")
@pytest.mark.parametrize(
    "body",
    [
        "hear(); sys.exit()",
        "hear(); time.sleep(60)",
        "reply(hear(), {'done': None})",
        "reply(hear(), [1])",
        "reply(hear(), {'failed': {}})",
    ],
)
def test_what_may_have_been_opened_is_not_opened_again(
    program: Make, monkeypatch: pytest.MonkeyPatch, act: Act, body: str
) -> None:
    monkeypatch.setattr(rustdesktop, "WITHIN_S", dict.fromkeys(rustdesktop.WITHIN_S, 1.0))
    script = program(body)

    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError):
        act(script.link)

    assert len([call for call in script.told if call.get("type") == "tool_call"]) == 1


@ACTS
def test_python_opens_it_when_the_program_did_not_begin(
    program: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, act: Act
) -> None:
    monkeypatch.setattr(AppOps, "open_app", lambda *_: pytest.skip("Python did"))
    monkeypatch.setattr(PageOps, "hand_over", lambda *_: pytest.skip("Python did"))
    for link in (program("reply(hear(), None)").link, ToolProgram(tmp_path / "none")):
        with request_scope(foreign=False), pytest.raises(pytest.skip.Exception, match="Python"):
            act(link)


@ACTS
@pytest.mark.usefixtures("no_python")
def test_a_request_that_is_cut_short_stops_the_program(program: Make, act: Act) -> None:
    stopped = threading.Event()
    script = program(f"""
        call = hear()
        assert hear()["type"] == "stop"
        reply(call, {{"failed": { ({**FAILED, "kind": "stopped"})!r}}})
    """)
    threading.Timer(0.3, stopped.set).start()

    with (
        request_scope(foreign=False, cancelled=stopped.is_set),
        pytest.raises(OperationStoppedError),
    ):
        act(script.link)


@ACTS
def test_the_program_is_told_until_when_it_may_begin(program: Make, act: Act) -> None:
    script = program(f"reply(hear(), {{'failed': {FAILED!r}}})")
    began = time.clock_gettime(time.CLOCK_BOOTTIME)

    with request_scope(foreign=False), pytest.raises(OperationError, match="Not now"):
        act(script.link)

    call = script.told[-1]
    until = call["setting"]["until"] - began
    # Opening waits fifteen seconds for a window after that, and one more.
    assert 0 < until < rustdesktop.WITHIN_S[call["name"]] - (17 if "app" in call["name"] else 5)


@pytest.mark.parametrize("foreign", [False, True])
def test_what_pc_audio_opened_is_noted(program: Make, *, foreign: bool) -> None:
    spawns = _Spawns()
    script = program(f"reply(hear(), {{'done': {OPENED!r}}})")

    with request_scope(foreign=foreign, delegated=foreign):
        result = _apps(script.link, spawns).open_app({"app": "editor", "where": "1"})

    assert (result.text, result.spoken, result.ok) == (OPENED["text"], OPENED["spoken"], True)
    assert result.origin is Origin.TOOL_STATUS
    window = WindowId("0xa1", "1a", "editor", 7)
    assert spawns.added == ([(window, 42)] if foreign else [])


def test_a_programs_own_name_is_outside_text_and_an_unsure_end_is_told(program: Make) -> None:
    done = {**OPENED, "ok": False, "outside": True, "spoken": ""}
    script = program(f"reply(hear(), {{'done': {done!r}}})")

    with request_scope(foreign=False):
        result = _apps(script.link).open_app({"app": "editor"})

    assert (result.ok, result.acted, result.origin) == (False, True, Origin.PROCESS)


@ACTS
@pytest.mark.usefixtures("no_python")
def test_a_start_that_the_desktop_did_not_answer_is_not_known(program: Make, act: Act) -> None:
    failed = {**FAILED, "kind": "uncertain", "text": "It may be open."}
    script = program(f"reply(hear(), {{'failed': {failed!r}}})")

    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError, match="may be open"):
        act(script.link)


def test_a_game_that_was_meant_is_named_once(program: Make) -> None:
    said: dict[str, Any] = {"nudge": {"text": "A game?", "note": "Open it."}}
    script = program(f"while True: reply(hear(), {{'done': {said!r}}})")
    ops, args = _apps(script.link), {"app": "steam"}

    with request_scope(foreign=False, words="open the game") as request:
        with pytest.raises(OperationNudgeError, match="A game"):
            ops.bind(args)
        request.next_message()
        assert ops.bind(args) == args

    assert script.told[-1]["setting"]["words"] == "open the game"


def test_the_program_is_not_asked_for_those_who_may_not(program: Make) -> None:
    script = program("reply(hear(), None)")
    apps, pages = _apps(script.link), RustPages(script.link, lambda _args: URL)

    for foreign, noted in ((True, ""), (False, "closed")):
        with request_scope(foreign=foreign, noted=noted):
            for ask in (apps.bind, apps.open_app, pages.bind, pages.open_url):
                with pytest.raises(OperationRefusedError):
                    ask({"app": "editor"})
    assert script.told == []


def test_python_says_which_addresses_may_be_opened(tmp_path: Path) -> None:
    pages = RustPages(ToolProgram(tmp_path / "none"), lambda _args: "ftp://a.example/")

    with request_scope(foreign=False):
        for ask in (pages.bind, pages.open_url):
            with pytest.raises(OperationRefusedError, match="http or https"):
                ask({})


def test_an_address_that_the_program_refuses_is_refused(program: Make) -> None:
    failed = {**FAILED, "kind": "refused", "text": "Not that one."}
    script = program(f"reply(hear(), {{'failed': {failed!r}}})")

    with request_scope(foreign=False), pytest.raises(OperationRefusedError, match="Not that"):
        _open_url(script.link)

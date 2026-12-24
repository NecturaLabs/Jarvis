"""What a request of Jarvis Web is handed to the program with, and what is made of its words."""

import base64
import io
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

from jarvis import __version__
from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis.pictures import Picture
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.turn_front import FrontTurn, can_ask, model_server
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis_host.webchat.turns import Keeper


class Front:
    """In place of the program: says the test's lines, and keeps what it is told."""

    def __init__(self, *lines: dict[str, Any]) -> None:
        super().__init__()
        self.lines = lines
        self.asked: dict[str, Any] = {}
        self.server: dict[str, Any] = {}
        self.said: list[tuple[str, dict[str, Any]]] = []
        self.watched = threading.Event()

    def follow(
        self, asked: dict[str, object], server: dict[str, object]
    ) -> Iterator[dict[str, Any]]:
        self.asked, self.server = asked, server
        for line in self.lines:
            yield line
            if line["say"] == "watch":
                assert self.watched.wait(5)

    def say(self, what: str, **values: object) -> None:
        self.said.append((what, values))
        if what == "watched":
            self.watched.set()


class Videos:
    """In place of the video host."""

    @staticmethod
    def offered() -> bool:
        return True

    @staticmethod
    def answer(call: dict[str, Any], workspace: Path, stopped: Callable[[], bool]) -> Any:  # ruff: ignore[any-type] - an answer
        assert not stopped()
        return {"id": call["id"], "text": f"{call['url']} in {workspace.name}"}


def _turn(front: Front, folder: Path, videos: object = None) -> FrontTurn:
    setup = SimpleNamespace(
        workspaces=SimpleNamespace(mount=lambda name: folder / name),
        videos=videos,
        limits=SimpleNamespace(chat={"steps": 3}, coding={"steps": 9}, shell_s=60.0),
        agent_browser=None,
        spotify_client_id="client",
        search_url="http://127.0.0.1:8888",
    )
    program = folder / "jarvis-engine"
    sandbox = EngineSandbox(cast("Any", setup), program, folder / "jarvis-web")
    return FrontTurn(sandbox, cast("Keeper", front))


def _model(**more: Any) -> StrataModel:  # ruff: ignore[any-type] - any setting
    config = ModelConfig(base_url="http://127.0.0.1:1/v1", model="fixture", **more)
    return StrataModel(config, "key")


def _reply(turn: FrontTurn, folder: Path, web: WebTurn | None = None, **more: Any) -> str:  # ruff: ignore[any-type] - `reply`'s own
    given: dict[str, Any] = {
        "session": "s",
        "effort": "low",
        "vision": True,
        "window": 32_000,
        "resume": None,
        **more,
    }
    history: Any = [
        {"content": "Hello", "role": "user"},
        {"content": "Hi.", "role": "assistant", "stopped": True},
    ]
    return turn.reply(
        folder / "p1",
        _model(),
        history,
        "When is high tide?",
        cancelled=lambda: False,
        web_turn=web or WebTurn(run_id="r1"),
        stats=given.pop("stats", {}),
        **given,
    )


def _drawn() -> str:
    drawn = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(drawn, format="PNG")
    return base64.b64encode(drawn.getvalue()).decode()


def test_the_program_is_handed_the_request_and_the_server(tmp_path: Path) -> None:
    front = Front({"say": "ended", "end": "reply", "text": "At noon."})
    picture = Picture("a.png", "image/png", b"x", 8, 8)
    said = _reply(_turn(front, tmp_path), tmp_path, pictures=[picture])
    assert said == "At noon."
    asked = front.asked
    assert (asked["words"], asked["request"], asked["session"]) == ("When is high tide?", "r1", "s")
    assert asked["history"] == [
        {"request": "Hello", "reply": "Hi.", "is_stopped": True, "memory": None}
    ]
    assert asked["pictures"] == [{"name": "a.png", "mime": "image/png", "data": "eA=="}]
    assert (asked["workspace"], asked["watches"]) == (str(tmp_path / "p1"), False)
    server = front.server
    assert server["served"]["name"] == "fixture"
    assert server["setup"]["version"] == __version__
    assert server["tools"]["toolbox"]["program"] == str(tmp_path / "jarvis-web")
    assert (server["chat"], server["coding"], server["shell_s"]) == ({"steps": 3}, {"steps": 9}, 60)
    assert "key" not in str(asked)


def test_what_is_told_on_the_way_reaches_whoever_listens(tmp_path: Path) -> None:
    def told(kind: str, value: object) -> dict[str, Any]:
        return {"say": "told", "kind": kind, "value": value}

    spent = [1] * len(Spent.__dataclass_fields__)
    front = Front(
        told("spent", spent),
        told("spent", spent),
        told("picture", [_drawn(), "Tides"]),
        told("picture", ["no picture", ""]),
        told("steered", ["and low tide"]),
        told("checkpoint", {"step": 1}),
        told("piece", "At "),
        told("nobody hears this", 1),
        {"say": "ended", "end": "reply", "text": "At noon.", "stats": {"calls": 2}},
    )
    heard: list[object] = []
    web, stats, steering = WebTurn(run_id="r1"), dict[str, object](), Steering()
    _reply(
        _turn(front, tmp_path),
        tmp_path,
        web,
        stats=stats,
        steering=steering,
        steered=heard.append,
        checkpoint=heard.append,
        piece=heard.append,
    )
    assert heard == [1, {"step": 1}, "At "]
    assert front.said == [("took", {})]
    assert stats["spent"] == Spent(*spent) + Spent(*spent)
    assert stats["calls"] == 2
    assert len(web.images) == 1


def test_a_video_is_watched_beside_the_request(tmp_path: Path) -> None:
    watch = {"say": "watch", "call": {"url": "https://tides.example/v"}}
    front = Front(watch, {"say": "ended", "end": "reply", "text": "Seen."})
    assert _reply(_turn(front, tmp_path, Videos()), tmp_path) == "Seen."
    assert front.asked["watches"] is True
    assert front.server["setup"]["videos"] is True
    assert front.said == [("watched", {"answer": {"text": "https://tides.example/v in p1"}})]


@pytest.mark.parametrize(
    ("ended", "error"),
    [
        ({"end": "stopped"}, ModelCancelledError),
        ({"end": "workspace"}, WorkspaceError),
        ({"end": "failed"}, ModelError),
        ({}, ModelCancelledError),  # the program is gone, and the next one goes on
    ],
)
def test_a_request_that_does_not_end_well_says_how(
    tmp_path: Path, ended: dict[str, Any], error: type[Exception]
) -> None:
    front = Front({"say": "ended", "text": "", **ended})
    with pytest.raises(error):
        _reply(_turn(front, tmp_path), tmp_path)


def test_what_is_left_of_a_request_is_noted(tmp_path: Path) -> None:
    ended = {
        "say": "ended", "end": "reply", "text": "Changed.", "is_changed": True, "memory": {"m": 1},
        "summary": {"s": 1}, "web_state": "{}", "site": {"path": "a"},
    }  # fmt: skip
    web = WebTurn(run_id="r1")
    _reply(_turn(Front(ended), tmp_path), tmp_path, web)
    assert (web.memory, web.summary, web.current) == ({"m": 1}, {"s": 1}, "{}")
    assert (web.site, web.changed) == ({"path": "a"}, "Changed.")


def test_the_program_asks_a_model_server_as_this_process_does() -> None:
    model = _model(request_timeout_s=5)
    assert can_ask(model)
    server = model_server(model)
    assert (server["is_remote"], server["patience_s"], server["connect_s"]) == (False, 5, 5)
    assert Path(str(server["certificates"])).is_file()

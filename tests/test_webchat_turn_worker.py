"""The work of one request as the Rust program asks for it (`turn_worker.py`, ADR 0070).

`contracts/cases/turn.json` has one conversation. Each side plays the other's lines from it, here
and in `host-rs/web/src/runs/turn.rs`.
"""

import io
import json
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from agent_words import MAINTENANCE, STOPPED
from PIL import Image
from summed import Sums
from waiting import wait_until
from web_site import Site

from jarvis.config import ModelConfig
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis_host.webchat import chaterrors, turn_worker
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis_host.webchat.engine import EngineSandbox

PROFILE, CHAT, REQUEST = "a" * 32, "c" * 32, "e" * 32
FILE = Path(__file__).parent.parent / "contracts" / "cases" / "turn.json"
CASES = json.loads(FILE.read_text(encoding="utf-8"))


@dataclass
class _Engine(Sums):
    """Stands in for the engine: does what the test says with what a request gets."""

    does: Callable[[SimpleNamespace], str]
    workspaces: None = None
    videos: None = None

    def reply(self, *given: object, **more: object) -> str:
        history = given[2] if len(given) > 2 else more.pop("history", [])
        return self.does(SimpleNamespace(history=history, **more))


@dataclass
class _Program:
    """The Rust program's end of the socket, and the service at the other end."""

    root: Path
    service: ChatService
    open: list[_Work] = field(default_factory=list["_Work"])

    @property
    def chats(self) -> Chats:
        return Chats(self.root / "profiles" / PROFILE / "chat.sqlite3")

    def begin(self, asked: dict[str, object]) -> _Work:
        ours, theirs = socket.socketpair()
        ours.settimeout(10)
        site = Site("", self.root, self.service)
        thread = threading.Thread(target=turn_worker.work, args=(site, {}, theirs), daemon=True)
        work = _Work(ours, thread)
        self.open.append(work)
        thread.start()
        work.tell(asked)
        return work

    def engine(self, does: Callable[[SimpleNamespace], str]) -> None:
        self.service.sandbox = cast("EngineSandbox", _Engine(does))


class _Work:
    def __init__(self, ours: socket.socket, thread: threading.Thread) -> None:
        self.socket, self.thread = ours, thread
        self.lines = ours.makefile("rb")

    def tell(self, said: dict[str, object]) -> None:
        self.socket.sendall(json.dumps(said).encode() + b"\n")

    def hear(self) -> dict[str, Any]:
        line = self.lines.readline()
        assert line, "the other side ended"
        return json.loads(line)

    def until(self, what: str) -> dict[str, Any]:
        while (said := self.hear())["say"] != what:
            pass
        return said

    def rest(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines]

    def leave(self) -> None:
        self.lines.close()
        self.socket.close()


@pytest.fixture
def program(tmp_path: Path) -> Generator[_Program]:
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})

    config = ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias")
    model = StrataModel(config, "k", transport=httpx.MockTransport(answer))
    (tmp_path / "profiles" / PROFILE).mkdir(parents=True)
    program = _Program(tmp_path, ChatService(model))
    yield program
    for work in program.open:
        work.leave()
        work.thread.join(10)
        assert not work.thread.is_alive()


def _message(**changes: object) -> dict[str, Any]:
    asked = json.loads(json.dumps(CASES["reply"][0][1]))
    meta = asked["meta"]
    for name, value in changes.items():
        (meta if name in meta else asked)[name] = value
    return asked


def _steady(said: dict[str, Any]) -> dict[str, Any]:
    """Return a line without what differs from one time to the next."""
    if "timings" in said:
        said["timings"] = {"waited_s": said["timings"]["waited_s"]}
    if "until" in said:
        said["until"] = 1
    if values := said.get("values"):
        said["values"] = _steady(values)
        values.update({"sent": 1} if "sent" in values else {})
    return said


def test_both_sides_hold_to_one_conversation(program: _Program) -> None:
    def does(turn: SimpleNamespace) -> str:
        turns, steering = turn.turns, turn.steering
        turns.want()
        assert wait_until(turns.poll)
        turn.step({"kind": "tool", "step_id": 1, "op": "read_file", "detail": "notes.md"})
        turns.done()
        turn.checkpoint({"version": 1, "words": "The first half."})
        turn.step({"kind": "tool_done", "step_id": 1, "outcome": "ok"})
        words: list[str] = []
        assert wait_until(lambda: words.extend(steering.pending()) or words)
        turn.steered(steering.took(1))
        turns.want()
        for ahead in (1, 0):
            assert wait_until(lambda ahead=ahead: turns.ahead() == ahead)
            turn.model_wait(turns.ahead())
        assert wait_until(turns.poll)
        turn.model_wait(None)
        turns.done()
        turns.close()
        turn.stats["spent"] = Spent(prompt=1200, completion=30, cached=1000)
        return f"I read it. {words[0]}"

    program.engine(does)
    [_, asked], *lines = CASES["reply"]
    work = program.begin(asked)
    for who, line in lines:
        if who == "rust":
            work.tell(line)
        else:
            assert _steady(work.hear()) == line
    assert not work.rest()
    title, messages = program.chats.get(asked["meta"]["chat"]) or ("", [])
    assert title == "Read my notes"
    assert [m["content"] for m in messages] == [
        "Read my notes\n\nShortly.",
        "I read it. Shortly.",
    ]


def _until_stopped(turn: SimpleNamespace) -> str:
    turn.step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
    assert wait_until(turn.cancelled)
    raise ModelCancelledError


def _stop(**how: bool) -> dict[str, object]:
    told = dict.fromkeys(("asked", "replaced", "signed_out", "cut"), False)
    return {"say": "stop", **told, **how}


def test_a_stopped_request_keeps_what_it_did_and_says_so(program: _Program) -> None:
    program.engine(_until_stopped)
    work = program.begin(_message())
    assert work.until("event")["kind"] == "started"
    work.until("event")
    work.tell(_stop(asked=True))
    said = work.rest()
    assert [line["say"] for line in said] == ["ending", "event", "over", "end"]
    assert (said[1]["kind"], said[1]["values"]) == ("stopped", {"saved": True})
    assert program.chats.get(CHAT) is not None


def test_a_request_that_a_restart_cuts_is_not_saved_here(program: _Program) -> None:
    program.engine(_until_stopped)
    work = program.begin(_message())
    assert [work.hear()["say"] for _ in range(2)] == ["event", "event"]
    work.tell(_stop(cut=True))
    assert work.rest()[1]["values"] == {}
    assert program.chats.get(CHAT) is None


def _cut_short(program: _Program) -> Path:
    file = program.root / "runs" / PROFILE / f"{CHAT}.{REQUEST}.json"
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(_message()["meta"]))
    return file


def test_a_request_goes_on_only_once_the_work_before_a_crash_has_ended(program: _Program) -> None:
    file = _cut_short(program)
    lets_go = threading.Event()

    def does(turn: SimpleNamespace) -> str:
        turn.checkpoint({"version": 1})  # nobody answers any more: the program is gone
        assert lets_go.wait(10)
        raise ModelCancelledError

    program.engine(does)
    work = program.begin(_message())
    work.until("checkpoint")
    work.leave()
    after = program.begin({"do": "recover", "profile": PROFILE, "file": str(file)})
    after.socket.settimeout(0.3)
    with pytest.raises(TimeoutError):
        after.socket.recv(1, socket.MSG_PEEK)
    after.socket.settimeout(10)
    lets_go.set()
    kept = after.until("answer")["value"]
    assert (kept["request"], kept["resumes"]) == (REQUEST, 1)
    assert program.chats.get(CHAT) is None


@pytest.mark.parametrize(
    "last",
    [
        b"",
        b'{"say": "ahead", "cou',
        b"\n",
        b"[]\n",
        b'{"say": "ahead"}\n',
        b'{"say": "steer", "id": 1}\n',
        b"\xff\n",
    ],
)
def test_no_work_waits_for_a_program_that_ended_or_cannot_be_read(
    program: _Program, caplog: pytest.LogCaptureFixture, last: bytes
) -> None:
    told: list[bool] = []

    def does(turn: SimpleNamespace) -> str:
        turn.checkpoint({"version": 1})
        told.append(turn.cancelled())
        raise ModelCancelledError

    program.engine(does)
    work = program.begin(_message(display="A secret"))
    work.until("checkpoint")  # all that was said is read, so its end is no reset
    work.socket.sendall(last)
    if not last.endswith(b"\n"):
        work.leave()
    work.thread.join(5)
    assert not work.thread.is_alive()
    assert told == [True]
    assert program.chats.get(CHAT) is None
    assert ("could not be read" in caplog.text) == last.endswith(b"\n")
    assert "say" not in caplog.text


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make both sides impatient, for tests in which one of them hangs."""
    monkeypatch.setattr(turn_worker, "PING_S", 0.1)
    monkeypatch.setattr(turn_worker, "SILENT_S", 0.5)


@pytest.mark.usefixtures("quick")
@pytest.mark.parametrize("waits", ["checkpoint", "turn", "sending"])
def test_work_ends_when_the_program_hangs(program: _Program, waits: str) -> None:
    """Its end of the socket stays open, and it neither says nor reads anything."""

    def does(turn: SimpleNamespace) -> str:
        if waits == "checkpoint":
            turn.checkpoint({"version": 1})
        elif waits == "turn":
            turn.turns.want()
        else:
            for _ in range(400):
                turn.todos([{"text": "x" * 50_000, "status": "pending"}])
        assert wait_until(turn.cancelled, 20)
        raise ModelCancelledError

    program.engine(does)
    work = program.begin(_message())
    work.thread.join(20)
    assert not work.thread.is_alive()
    assert program.chats.get(CHAT) is None


@pytest.mark.usefixtures("quick")
def test_a_program_that_hangs_before_it_asked_for_anything_is_left(program: _Program) -> None:
    ours, theirs = socket.socketpair()
    site = Site("", program.root, program.service)
    thread = threading.Thread(target=turn_worker.work, args=(site, {}, theirs), daemon=True)
    with ours:
        thread.start()
        ours.sendall(b'{"do": "rep')
        thread.join(10)
        assert not thread.is_alive()


def test_quiet_work_goes_on_while_each_side_shows_that_it_is_there(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Room for a busy PC, on which a sign may be late.
    monkeypatch.setattr(turn_worker, "PING_S", 0.05)
    monkeypatch.setattr(turn_worker, "SILENT_S", 1.5)
    lets_go = threading.Event()

    def does(_turn: SimpleNamespace) -> str:
        assert lets_go.wait(20)  # a long call: nothing to tell
        return "Here."

    program.engine(does)
    work = program.begin(_message())
    signs = 0
    for _ in range(60):
        signs += work.until("here") is not None
        work.tell({"say": "here"})
    lets_go.set()
    assert signs == 60  # twice the silence that ends it
    assert not work.until("over")["failed"]


def test_a_request_that_did_something_goes_on_after_the_program_ended(program: _Program) -> None:
    """Nothing of it is saved as stopped, or the next program would take it for answered."""
    file = _cut_short(program)
    program.engine(_until_stopped)
    work = program.begin(_message())
    assert [work.hear().get("kind") for _ in range(2)] == ["started", "step"]
    work.leave()
    work.thread.join(10)
    assert program.chats.get(CHAT) is None
    after = program.begin({"do": "recover", "profile": PROFILE, "file": str(file)})
    assert after.until("answer")["value"]["request"] == REQUEST


def test_a_message_that_is_being_kept_is_not_answered_after_a_crash(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = _cut_short(program)
    saves, lets_go, add = threading.Event(), threading.Event(), Chats.add

    def slowly(*given: Any, **more: Any) -> object:  # ruff: ignore[any-type] - as `add` takes it
        saves.set()
        assert lets_go.wait(10)
        return add(*given, **more)

    monkeypatch.setattr(Chats, "add", slowly)
    keeping = program.begin(_message(do="keep", replaced=True))
    assert saves.wait(10)
    keeping.leave()  # the program is gone, and the next one asks what is left to do
    after = program.begin({"do": "recover", "profile": PROFILE, "file": str(file)})
    after.socket.settimeout(0.3)
    with pytest.raises(TimeoutError):
        after.socket.recv(1, socket.MSG_PEEK)
    after.socket.settimeout(10)
    lets_go.set()
    assert after.until("answer")["value"] == CHAT  # it has all of it
    _, messages = program.chats.get(CHAT) or ("", [])
    assert [m["content"] for m in messages] == ["Read my notes", ""]


@pytest.mark.parametrize("how", ["replaced", "asked", "signed_out"])
def test_a_message_stopped_as_it_waits_for_cut_work_is_kept_as_in_the_line(
    program: _Program, how: str
) -> None:
    lets_go = threading.Event()

    def never(turn: SimpleNamespace) -> str:
        turn.step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        assert lets_go.wait(60)  # a call that hears no stop
        raise ModelCancelledError

    program.engine(never)
    cut = program.begin(_message())
    assert [cut.until("event")["kind"] for _ in range(2)] == ["started", "step"]
    cut.leave()
    began = time.monotonic()
    waits = program.begin(_message(request="f" * 32, display="New words", words="New words"))
    waits.socket.settimeout(0.3)
    with pytest.raises(TimeoutError):
        waits.socket.recv(1, socket.MSG_PEEK)
    waits.socket.settimeout(10)
    stops = {"signed_out": ("signed_out",), "replaced": ("asked", "replaced"), "asked": ("asked",)}
    waits.tell(_stop(**dict.fromkeys(stops[how], True)))
    said = waits.rest()
    assert time.monotonic() - began < turn_worker.ENDS_WITHIN_S / 4
    is_kept = how == "replaced"  # the page gives the words back when nothing took their place
    stopped = {"say": "event", "kind": "stopped", "values": {"saved": True} if is_kept else {}}
    assert said[0] == stopped
    _, messages = program.chats.get(CHAT) or ("", [])
    assert [m["content"] for m in messages] == (["New words", ""] if is_kept else [])
    lets_go.set()


def test_a_message_waits_only_so_long_for_work_that_does_not_end(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(turn_worker, "ENDS_WITHIN_S", 0.3)
    lets_go = threading.Event()

    def never(turn: SimpleNamespace) -> str:
        turn.step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        assert lets_go.wait(60)  # a call that hears no stop
        raise ModelCancelledError

    program.engine(never)
    cut = program.begin(_message())
    assert [cut.until("event")["kind"] for _ in range(2)] == ["started", "step"]
    cut.leave()
    said = program.begin(_message(request="f" * 32)).rest()
    assert [line["say"] for line in said] == ["event", "over", "end"]
    assert said[0]["values"] == {"error": chaterrors.BUSY}
    answer = program.begin(
        {"do": "compact", "profile": PROFILE, "request": REQUEST, "chat": CHAT, "focus": ""}
    ).rest()
    assert answer[0]["value"]["status"] == 409
    lets_go.set()
    program.engine(lambda _turn: "Here.")
    assert not program.begin(_message(request="f" * 32)).until("over")["failed"]


def test_a_reply_that_was_saved_as_the_program_crashed_is_not_made_again(
    program: _Program,
) -> None:
    file = _cut_short(program)
    program.engine(lambda _turn: "Here.")
    program.begin(_message()).until("title")  # it is saved, and then the program is gone
    after = program.begin({"do": "recover", "profile": PROFILE, "file": str(file)})
    assert after.until("answer")["value"] == CHAT


def test_a_request_goes_on_with_its_steps_and_words(program: _Program) -> None:
    file = _cut_short(program)
    events = file.with_suffix(".ndjson")
    step = {"kind": "tool", "step_id": 1, "op": "read_file", "detail": "notes.md"}
    events.write_text(json.dumps({"type": "step", "seq": 1, **step}) + "\n")
    program.engine(lambda turn: f"On from {turn.resume}")
    asked = _message(events=str(events), seq=1, goes_on=True, words="", file=str(file))
    work = program.begin(asked)
    assert not work.until("over")["failed"]
    _, messages = program.chats.get(CHAT, with_steps=True) or ("", [])
    assert messages[0]["content"] == "Read my notes"
    assert messages[1]["content"] == "On from None"
    assert "notes.md" in json.dumps(messages[1])


def test_a_reply_that_cannot_be_saved_is_told(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_given: object, **_more: object) -> None:
        raise sqlite3.OperationalError

    program.engine(lambda _turn: "Here.")
    monkeypatch.setattr(Chats, "add", full)
    said = program.begin(_message()).rest()
    assert said[-3]["values"] == {"error": "Could not save this reply. Try again."}
    assert said[-2]["failed"] == "OperationalError"


def test_neither_side_is_held_up_when_both_say_much_at_once(program: _Program) -> None:
    size, count = 50_000, 400  # far more than a socket holds, each way

    def does(turn: SimpleNamespace) -> str:
        for at in range(count):
            turn.todos([{"text": "x" * size, "status": str(at)}])
        assert wait_until(lambda: turn.turns.ahead() == count)
        return "Done."

    program.engine(does)
    work = program.begin(_message())
    for at in range(count):  # the program reads nothing meanwhile
        work.tell({"say": "ahead", "count": at + 1, "more": "x" * size})
    said = work.rest()
    assert sum(line.get("kind") == "todos" for line in said) == count
    assert said[-1] == {"say": "end"}


def _long_chat(program: _Program) -> None:
    program.chats.add(CHAT, "Title", "Early " * 800, "Response", 1)
    program.chats.add(CHAT, "Title", "Latest", "Still here", 2)


def test_a_chat_is_summed_up_for_the_button_and_for_a_message(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = iter(["Checked summary.", ModelError("away"), ModelError("away")])

    def chat(*_given: object, **_more: object) -> dict[str, object]:
        if isinstance(words := next(said), ModelError):
            raise words
        return {"content": words}

    monkeypatch.setattr(StrataModel, "chat", chat)
    program.engine(lambda _turn: "")
    _long_chat(program)
    button: dict[str, object] = {"do": "compact", "profile": PROFILE, "chat": CHAT}
    button |= {"request": REQUEST, "focus": ""}
    answer, end = program.begin(button).rest()
    assert (answer["value"]["status"], answer["value"]["body"]["compacted"]) == (200, True)
    assert end == {"say": "end"}
    for turn in range(3, 6):
        program.chats.add(CHAT, "Title", "Later " * 800, "Response", turn)
    answer, _ = program.begin(button).rest()
    assert answer["value"]["status"] == 503
    asked = _message(do="command", known=True, words="/compact")
    kinds = [line.get("kind", line["say"]) for line in program.begin(asked).rest()]
    assert kinds == ["started", "progress", "ending", "error", "over", "end"]


def test_a_title_gives_way_and_is_given_up_when_told(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    asks = threading.Event()

    def chat(*_given: object, **more: object) -> dict[str, object]:
        asks.set()
        cancelled = cast("Callable[[], bool]", more["cancelled"])
        assert wait_until(cancelled)
        raise ModelCancelledError

    monkeypatch.setattr(StrataModel, "chat", chat)
    until = time.time_ns() + 20 * 10**9
    program.chats.add(CHAT, "First words", "First words", "Reply", 1, title_until=until)
    asked = {"do": "title", "profile": PROFILE, "chat": CHAT, "request": REQUEST, "until": until}
    asked |= {"words": "First words", "reply": "Reply"}
    work = program.begin({**asked, "infers": True})
    assert asks.wait(10)
    work.tell(_stop())
    assert work.until("answer")["value"] is False
    assert program.chats.wants_title(CHAT, until)
    assert program.begin({**asked, "infers": False}).until("answer")["value"] is True
    assert not program.chats.wants_title(CHAT, until)
    assert (program.chats.get(CHAT) or ("",))[0] == "First words"


def test_a_message_stopped_in_the_line_is_kept_when_another_took_its_place(
    program: _Program,
) -> None:
    asked = _message(do="keep", replaced=False)
    assert program.begin(asked).until("answer")["value"] is False
    assert program.chats.get(CHAT) is None
    assert program.begin({**asked, "replaced": True}).until("answer")["value"] is True
    _, messages = program.chats.get(CHAT) or ("", [])
    assert messages[0]["content"] == "Read my notes"


def test_the_meter_the_tasks_and_the_wait_reach_the_page_and_the_chat(program: _Program) -> None:
    tasks = [{"content": "Plan it", "status": "in_progress"}]

    def does(turn: SimpleNamespace) -> str:
        turn.model_wait(2)
        turn.model_wait(None)
        turn.context({"used": 10, "window": 100, "estimated": False})
        turn.todos(tasks)
        return "Planned."

    program.engine(does)
    events = [line for line in program.begin(_message()).rest() if line["say"] == "event"]
    told = [(line["kind"], line["values"]) for line in events]
    assert [kind for kind, _ in told] == [
        "started",
        "model_wait",
        "model_wait",
        "context",
        "todos",
        "text",
        "done",
    ]
    assert told[1][1] == {"waiting": True, "ahead": 2}
    assert told[2][1] == {"waiting": False, "ahead": 0}
    assert (told[3][1]["used"], told[3][1]["window"]) == (10, 100)
    assert told[4][1] == {"todos": tasks}
    _, messages = program.chats.get(CHAT, with_steps=True) or ("", [])
    assert messages[1]["todos"] == tasks


@dataclass
class _Voice:
    """Stands in for the reply's speech."""

    heard: list[str]

    def feed(self, text: str) -> None:
        self.heard.append(text)

    def abort(self) -> None: ...
    def close(self) -> None: ...

    def finish_later(self, reply: str) -> threading.Thread:
        self.heard.append(reply)
        thread = threading.Thread(target=str)
        thread.start()
        return thread


def test_words_that_are_not_final_reach_neither_the_page_nor_speech(
    program: _Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[str] = []
    monkeypatch.setattr(ChatService, "_make_speaker", lambda *_a, **_k: _Voice(heard))

    def does(turn: SimpleNamespace) -> str:
        turn.draft("REPLACED. It is not final.")
        return "Final <think>PRIVATE</think>answer. `<tool_call>`<tool_call>ARGUMENT"

    program.engine(does)
    said = program.begin(_message(speak=True)).rest()
    assert heard == ["Final answer. `<tool_call>`"]
    assert all(word not in str(said) for word in ("REPLACED", "PRIVATE", "ARGUMENT"))


def _breaks(how: Exception | str) -> Callable[[SimpleNamespace], str]:
    def does(turn: SimpleNamespace) -> str:
        turn.step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        if isinstance(how, str):
            return how
        raise how

    return does


@pytest.mark.parametrize(
    ("how", "reply", "failed"),
    [
        (ModelError("The engine stopped."), MAINTENANCE, "ModelError"),
        (WorkspaceError(), "This profile's isolated workspace is unavailable.", "WorkspaceError"),
        (" ", "The model returned an empty reply. Try sending again.", ""),
    ],
)
def test_a_request_that_fails_after_it_began_something_is_kept_and_told_to_the_next(
    program: _Program, how: Exception | str, reply: str, failed: str
) -> None:
    program.engine(_breaks(how))
    said = program.begin(_message()).rest()
    done = next(line["values"] for line in said if line.get("kind") == "done")
    assert (done["text"], done["turn"]) == (reply, 0)
    assert said[-2]["failed"] == failed
    _, messages = program.chats.get(CHAT, with_steps=True) or ("", [])
    assert [m["content"] for m in messages] == ["Read my notes", reply]
    assert "stopped" not in messages[1]
    assert [step["status"] for step in messages[1]["steps"]] == ["unconfirmed"]

    histories: list[list[dict[str, Any]]] = []
    program.engine(lambda turn: histories.append(turn.history) or "Fine.")
    program.begin(_message(request="f" * 32, known=True)).rest()
    memory = histories[0][-1]["memory"]
    assert memory["actions"].startswith(
        "failed before it finished, after: Running a workspace command (unc"
    )
    assert memory["unfinished"] == "failed"


def test_a_request_that_fails_before_it_began_anything_keeps_nothing(program: _Program) -> None:
    def does(_turn: SimpleNamespace) -> str:
        raise ModelError

    program.engine(does)
    said = program.begin(_message()).rest()
    assert [line["kind"] for line in said if line["say"] == "event"] == ["started", "error"]
    assert program.chats.get(CHAT) is None


def test_a_request_that_fails_as_it_is_stopped_was_stopped(program: _Program) -> None:
    def does(turn: SimpleNamespace) -> str:
        turn.step({"kind": "tool", "step_id": 1, "op": "run_command", "detail": "make"})
        assert wait_until(turn.cancelled)
        raise ModelError

    program.engine(does)
    work = program.begin(_message())
    work.until("event")
    work.until("event")
    work.tell(_stop(asked=True))
    ends = [line for line in work.rest() if line["say"] == "event"]
    assert [(line["kind"], line["values"]) for line in ends] == [("stopped", {"saved": True})]


def test_a_stopped_request_keeps_its_steps_and_no_unchecked_words(program: _Program) -> None:
    def does(turn: SimpleNamespace) -> str:
        turn.draft("Checkers is older than")
        turn.step({"kind": "tool", "step_id": 1, "op": "web_search", "detail": "checkers"})
        assert wait_until(turn.cancelled)
        raise ModelCancelledError

    program.engine(does)
    work = program.begin(_message())
    said = [work.until("event") for _ in range(2)]
    work.tell(_stop(asked=True))
    assert "Checkers is older" not in str([*said, *work.rest()])
    _, messages = program.chats.get(CHAT, with_steps=True) or ("", [])
    assert (messages[1]["content"], messages[1]["stopped"]) == ("", True)
    steps = [(step["action"], step["status"]) for step in messages[1]["steps"]]
    assert steps == [("search", "stopped")]

    histories: list[list[dict[str, Any]]] = []
    program.engine(lambda turn: histories.append(turn.history) or "Fine.")
    program.begin(_message(request="f" * 32, known=True)).rest()
    last = histories[0][-1]
    assert "Checkers is older" not in str(last)
    assert last["content"].endswith(STOPPED.replace("owner", "user"))
    assert "Searching the web (unconfirmed)" in last["memory"]["actions"]


def test_a_request_whose_past_is_not_known_is_told_and_not_done_again(program: _Program) -> None:
    file = _cut_short(program)
    asked: list[SimpleNamespace] = []
    program.engine(lambda turn: asked.append(turn) or "Again.")
    meta = _message(reconcile=True)["meta"] | {"reconcile": True}
    program.begin(_message(goes_on=True, words="", file=str(file)) | {"meta": meta}).rest()
    assert not asked
    _, messages = program.chats.get(CHAT) or ("", [])
    assert "interrupted" in messages[1]["content"].lower()


def test_tasks_that_were_cleared_before_a_restart_stay_cleared(program: _Program) -> None:
    file = _cut_short(program)
    tasks = [{"content": "Plan it", "status": "pending"}]
    program.chats.add(CHAT, "Plan", "Plan it", "Started.", 1, todos=tasks)
    events = file.with_suffix(".ndjson")
    told = ({"type": "todos", "seq": n, "todos": now} for n, now in enumerate((tasks, []), 1))
    events.write_text("".join(json.dumps(event) + "\n" for event in told))
    program.engine(lambda _turn: "Dropped.")
    program.begin(
        _message(events=str(events), seq=2, goes_on=True, known=True, words="", file=str(file))
    ).rest()
    _, messages = program.chats.get(CHAT, with_steps=True) or ("", [])
    assert [message.get("todos") for message in messages[1::2]] == [tasks, []]


def test_a_request_goes_on_with_its_picture(program: _Program) -> None:
    file = _cut_short(program)
    data = io.BytesIO()
    Image.new("RGB", (4, 4)).save(data, format="PNG")
    image, uploads = "b" * 32, program.root / "uploads" / PROFILE
    uploads.mkdir(parents=True)
    (uploads / f"{image}.png").write_bytes(data.getvalue())
    seen: list[Any] = []

    def does(turn: SimpleNamespace) -> str:
        seen.extend(turn.pictures)
        return _until_stopped(turn)

    program.engine(does)
    first = program.begin(_message(images=[image], file=str(file)))
    first.until("event")
    first.until("event")
    first.tell(_stop(cut=True))
    first.rest()
    program.engine(lambda turn: seen.extend(turn.pictures) or "Four by four.")
    goes_on = _message(images=[image], file=str(file), goes_on=True, words="")
    assert not program.begin(goes_on).until("over")["failed"]
    assert [picture.width for picture in seen] == [4, 4]

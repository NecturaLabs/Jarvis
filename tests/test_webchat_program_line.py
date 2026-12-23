"""What this process asks the program that keeps Jarvis Web's requests, with a stand-in for it."""

import contextlib
import json
import socket
import threading
from typing import TYPE_CHECKING, Any

import pytest

from jarvis_host.webchat import program_line
from jarvis_host.webchat.chaterrors import ChatBusyError, ChatDrainingError, ChatStoppedError
from jarvis_host.webchat.program_line import ProgramLine

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class Program:
    """The program's end of the line: gives each question the test's answer for it."""

    def __init__(self, **answers: object) -> None:
        super().__init__()
        ours, self._link = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.line, self._ours, self.answers = ProgramLine(ours), ours, answers
        self.asked: list[dict[str, Any]] = []
        self.given_back = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            said, held, _, _ = socket.recv_fds(self._link, 65536, 1)
            if not said:
                return
            question = json.loads(said)
            self.asked.append(question)
            threading.Thread(
                target=self._answer, args=(question["what"], socket.socket(fileno=held[0]))
            ).start()

    def _answer(self, what: str, held: socket.socket) -> None:
        with held:
            if (answer := self.answers.get(what, self)) is self:
                return  # it goes away without an answer
            held.sendall(json.dumps(answer).encode() + b"\n")
            if what in {"claim", "edit"}:
                assert not held.recv(1)  # held until the block ends
                self.given_back.set()
                with contextlib.suppress(OSError):
                    held.sendall(b"\n")

    def close(self) -> None:
        self._ours.close()
        self._thread.join(5)
        self._link.close()


@pytest.fixture(name="program")
def _program() -> Iterator[Callable[..., Program]]:
    made: list[Program] = []

    def make(**answers: object) -> Program:
        made.append(Program(**answers))
        return made[-1]

    yield make
    for one in made:
        one.close()


def _never() -> bool:
    return False


def test_each_question_gets_its_answer(program: Callable[..., Program]) -> None:
    line = {"slots": 2, "running": 1, "waiting": 3, "place": 2, "mine_running": False, "last": {}}
    chat = {"running": {"id": "r"}, "steers": ["now"], "queue": {"items": [1], "held": True}}
    asked = program(
        line=line, holds=False, stop_profile=None, end_session=None, run={"id": "r"},
        chats={"waiting": ["c"], "running": "d"}, chat=chat, drain=4,
    )  # fmt: skip
    ask = asked.line
    assert ask.line("p") == line
    assert not ask.holds("p")
    ask.stop_profile("p", clears=True)
    ask.end_session("p", "s")
    assert ask.run("p") == {"id": "r"}
    assert ask.chats("p") == {"waiting": ["c"], "running": "d"}
    assert ask.chat("p", "c") == chat
    assert ask.drain(2.0) == 4
    assert asked.asked[2:4] == [
        {"what": "stop_profile", "profile": "p", "clears": True},
        {"what": "end_session", "profile": "p", "session": "s"},
    ]
    assert asked.asked[-1] == {"what": "drain"}


@pytest.mark.parametrize("is_gone", [False, True])
def test_while_the_program_is_away_an_account_counts_as_busy(
    program: Callable[..., Program], *, is_gone: bool
) -> None:
    away = program()  # one that ends at each question, or is not there at all
    if is_gone:
        away.close()
    ask = away.line
    assert ask.holds("p")
    assert ask.line("p")["slots"] == 1
    assert ask.run("p") is None
    assert ask.chats("p") == {"waiting": [], "running": None}
    assert ask.chat("p", "c")["queue"] == {"items": [], "held": False}
    assert ask.drain(0) == 0
    for hold in (ask.claim("p", _never), ask.edit("p")):
        with pytest.raises(ChatBusyError), hold:
            pytest.fail("nobody holds it")


def test_a_turn_of_the_model_is_held_until_the_block_ends(
    program: Callable[..., Program],
) -> None:
    asked = program(claim={}, edit={})
    for hold in (asked.line.claim("p", _never), asked.line.edit("p")):
        asked.given_back.clear()
        with hold:
            assert not asked.given_back.wait(0.05)
        assert asked.given_back.is_set()


@pytest.mark.parametrize(
    ("why", "error"),
    [
        ("stopped", ChatStoppedError),
        ("restarting", ChatDrainingError),
        ("busy", ChatBusyError),
    ],
)
def test_a_turn_that_is_not_given_says_why(
    program: Callable[..., Program], why: str, error: type[Exception]
) -> None:
    with pytest.raises(error), program(claim={"why": why}).line.claim("p", _never):
        pytest.fail("it was not given")


def test_a_call_that_waits_ends_once_nobody_wants_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(program_line, "LOOK_S", 0.01)
    looked = iter([False, False, True])
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with (
        ours,
        theirs,  # which never answers
        pytest.raises(ChatStoppedError),
        ProgramLine(ours).claim("p", lambda: next(looked)),
    ):
        pytest.fail("nobody gave it")

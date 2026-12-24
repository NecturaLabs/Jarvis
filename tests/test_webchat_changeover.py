"""Nothing that was asked for is lost or done twice when one web server follows another (ADR 0070).

Each test runs with the Python server before the Rust one, the other way round, and with two Rust
ones. The first ends as for an update (`drain`), or its state is copied as a crash would leave it.
"""

import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from front_chats import Served, Working
from front_files import Workspaces
from front_program import needs_program
from front_sides import Side, serving
from waiting import wait_until

from jarvis.model import ModelError
from jarvis_host.webchat.images import uploads_folder
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program  # both servers, in each order
CHAT = "c" * 32
PICTURE = "b" * 32
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
)


def _copy(running: Path, to: Path) -> None:
    """Copy the state of a server that runs. A database's side file may go away meanwhile."""
    for _ in range(5):
        with suppress(shutil.Error):
            shutil.copytree(running, to)
            return
        shutil.rmtree(to)
    pytest.fail("the state never stood still")


@dataclass
class _Changeover:
    """Servers that follow each other over one state."""

    folder: Path
    is_rust: tuple[bool, bool]
    crashes: bool
    opened: ExitStack

    def _serve(self, root: Path, number: int, before: Side | None) -> Served:
        worker = Working(Workspaces(self.folder / "files"))
        self.opened.callback(worker.closing.set)
        sandbox = cast("EngineSandbox", worker)
        side = self.opened.enter_context(
            serving(root, rust=self.is_rust[number], before=before, sandbox=sandbox)
        )
        self.opened.callback(worker.closing.set)
        return Served(side, worker)

    def first(self) -> Served:
        return self._serve(self.folder / "first", 0, None)

    def second(self, first: Served) -> Served:
        root = first.side.site.root
        if self.crashes:
            _copy(root, self.folder / "second")
            return self._serve(self.folder / "second", 1, first.side)
        first.side.site.chat.drain()
        self.opened.close()
        return self._serve(root, 1, first.side)


@pytest.fixture(params=["python-rust", "rust-python", "rust-rust"])
def servers(request: pytest.FixtureRequest) -> tuple[bool, bool]:
    first, second = request.param.split("-")
    return first == "rust", second == "rust"


@pytest.fixture(params=["update", "crash"])
def changeover(
    request: pytest.FixtureRequest, servers: tuple[bool, bool], tmp_path: Path
) -> Generator[_Changeover]:
    with ExitStack() as opened:
        yield _Changeover(tmp_path, servers, request.param == "crash", opened)


def test_a_request_the_line_and_the_queue_go_on(changeover: _Changeover) -> None:
    first = changeover.first()
    folder = uploads_folder(first.side.site.root / "profiles" / first.side.kept["tester profile"])
    folder.mkdir(parents=True)
    (folder / f"{PICTURE}.png").write_bytes(PNG)
    first.side.site.chat.vision = True
    chat = first.send("One", "1")
    first.works_on("One")
    for body in ({"message": "Two", "images": [PICTURE]}, {"message": "Three"}):
        assert first.ask("/api/queue/add", {"chat": chat, **body}).status_code == 200
    other = first.send("Another account's", "2", who="owner")

    second = changeover.second(first)
    second.side.site.chat.vision = True
    # Which of the two goes on first is not said.
    second.worker.ends |= {"One": "Done.", "Another account's": "Done."}
    assert wait_until(lambda: second.said(chat) == ["One", "Done."]), second.said(chat)
    assert wait_until(lambda: second.said(other, "owner") == ["Another account's", "Done."])
    waiting = second.chat(chat)["queue"]["items"]
    assert [item["text"] for item in waiting] == ["Two", "Three"]
    assert second.worker.began.count("One") == 1
    assert "Two" not in second.worker.began  # nobody is known to be signed in who sent it
    # An answer is there to read a moment before its request has let go of the account.
    assert wait_until(lambda: not second.side.site.chat.holds(second.side.kept["tester profile"]))
    for item in waiting:
        sent = second.ask("/api/queue/send", {"chat": chat, "id": item["id"]})
        assert sent.status_code == 200, sent.text
        second.end(item["text"])
        assert wait_until(lambda: second.said(chat)[-1:] == ["Done."])
        assert wait_until(
            lambda: not second.side.site.chat.holds(second.side.kept["tester profile"])
        )
    assert second.said(chat) == ["One", "Done.", "Two", "Done.", "Three", "Done."]
    assert second.worker.pictures[second.worker.began.index("Two")] == 1
    assert len(second.worker.began) == 4


def test_a_stop_holds_over_the_change(changeover: _Changeover) -> None:
    first = changeover.first()
    late, now = "7" * 32, "1" * 32
    assert first.ask("/api/stop", {"request": late}).json() == {"stopped": False}
    first.send("One", "1")
    first.works_on("One")
    first.send("Waits", "2", who="owner")
    assert first.ask("/api/stop", {"request": now}).json() == {"stopped": True}
    stop = {"request": "2" * 32}
    assert first.ask("/api/stop", stop, "owner").json() == {"stopped": True}

    second = changeover.second(first)
    body = {"message": "Late", "request": late}
    assert '"stopped"' in second.ask("/api/send", body).text
    chat = second.send("Next", "3")
    second.end("Next")
    assert wait_until(lambda: second.said(chat) == ["Next", "Done."])
    assert second.worker.began == ["Next"]


def test_a_message_whose_engine_died_waits_first(changeover: _Changeover) -> None:
    first = changeover.first()
    chat = first.send("One", "1")
    first.works_on("One")
    for words in ("Two", "Three"):
        assert first.ask("/api/queue/add", {"chat": chat, "message": words}).status_code == 200
    first.end("One")
    first.end("Two", ModelError("it is gone"))
    assert wait_until(lambda: first.chat(chat)["queue"]["held"])

    second = changeover.second(first)
    queue = second.chat(chat)["queue"]
    assert [item["text"] for item in queue["items"]] == ["Two", "Three"]
    assert queue["held"] is True
    assert second.said(chat) == ["One", "Done."]
    assert not second.worker.began


def test_a_chat_that_was_being_summed_up_stays_whole(changeover: _Changeover) -> None:
    first = changeover.first()
    root = first.side.site.root / "profiles" / first.side.kept["tester profile"]
    chats = Chats(root / "chat.sqlite3")
    chats.add(CHAT, "Title", "Early " * 800, "Response", 1)
    chats.add(CHAT, "Title", "Latest", "Still here", 2)
    whole = first.said(CHAT)
    first.send("Holds the model", "2", who="owner")
    first.works_on("Holds the model")
    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(first.ask, "/api/chats/compact", {"chat": CHAT})
        assert wait_until(first.is_busy)
        second = changeover.second(first)
        second.end("Holds the model")
        assert second.said(CHAT) == whole
        second.send("Next", "3", CHAT)
        second.end("Next")
        assert wait_until(lambda: second.said(CHAT) == [*whole, "Next", "Done."])
        first.worker.closing.set()
        asked.exception(20)  # its answer went with the first server


@pytest.mark.parametrize("rust", [False, True])
def test_neither_side_waits_for_good_when_both_are_busy(tmp_path: Path, *, rust: bool) -> None:
    """Many requests of several accounts share one turn, and nobody reads their many events."""

    class _Busy(Working):
        @override
        def reply(self, *given: Any, **more: Any) -> str:
            for number in range(40):
                more["turns"].want()
                assert wait_until(more["turns"].poll)
                more["todos"]([{"content": "x" * 50_000, "status": str(number)}])
                more["checkpoint"]({"version": 1, "words": "y" * 50_000})
                more["turns"].done()
            self.began.append(given[3])
            return "Done."

    worker = _Busy(Workspaces(tmp_path / "files"))
    with serving(tmp_path / "state", rust=rust, sandbox=cast("EngineSandbox", worker)) as side:
        server = Served(side, worker)

        def talk(who: str) -> None:
            chat = ""
            for number in range(1, 4):
                chat = server.send(f"{who} {number}", str(number), chat, who)
                assert wait_until(
                    lambda chat=chat, number=number: len(server.said(chat, who)) == 2 * number, 30
                )
                server.chat(chat, who)

        with ThreadPoolExecutor(3) as pool:
            for done in [pool.submit(talk, who) for who in ("tester", "owner", "discord")]:
                done.result(60)
        assert len(worker.began) == 9

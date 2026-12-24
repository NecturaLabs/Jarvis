"""What becomes of messages that wait when something goes wrong (ADR 0070)."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, cast

import pytest
from front_chats import Served, Working
from front_files import Workspaces
from front_server import logged, needs_program
from front_sides import TESTER, identity, serving
from waiting import settle, wait_until
from web_site import queue_file

from jarvis import contract
from jarvis.model import ModelError
from jarvis_host.webchat import maintenance

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program
CHAT = "c" * 32
SAID = contract.TEXTS


@pytest.fixture
def server(tmp_path: Path) -> Generator[Served]:
    worker = Working(Workspaces(tmp_path / "files"))
    sandbox = cast("EngineSandbox", worker)
    with serving(tmp_path / "state", sandbox=sandbox) as side:
        yield Served(side, worker)
        worker.closing.set()


def _texts(server: Served, chat: str) -> list[str]:
    return [item["text"] for item in server.chat(chat)["queue"]["items"]]


def _queue(server: Served, words: str, chat: str = CHAT, who: str = "tester") -> dict[str, Any]:
    added = server.ask("/api/queue/add", {"chat": chat, "message": words}, who)
    assert added.status_code == 200, added.text
    return added.json()


def _hold(server: Served, words: str, chat: str = CHAT) -> str:
    """Have a message wait in a held queue, and return its ID: its reply failed at once."""
    server.worker.ends[words] = ModelError("it is gone")
    _queue(server, words, chat)
    # Until it is back, the Python server knows no such chat.
    assert wait_until(lambda: server.chat(chat).get("queue", {}).get("held"))
    assert wait_until(lambda: not server.is_busy())
    server.worker.ends.pop(words)
    server.worker.began.clear()
    return server.chat(chat)["queue"]["items"][0]["id"]


@pytest.mark.parametrize("whole", [False, True])
def test_a_sign_out_ends_only_what_its_browser_runs_and_queued(
    server: Served, *, whole: bool
) -> None:
    for name in ("phone", "tablet"):
        server.side.kept[name] = (
            server.side.store.grant(identity(TESTER, "subject-of-tester")) or ""
        )
    server.worker.whole = whole  # so a reply may still end as if nothing had happened
    chat = server.send("One", "1", who="phone")
    server.works_on("One")
    _queue(server, "The phone's", chat, "phone")
    _queue(server, "Mine", chat)
    assert server.ask("/auth/logout", {}, "phone").status_code == 204
    assert wait_until(lambda: not server.is_busy())
    settle(0.2)
    assert _texts(server, chat) == ["Mine"]
    assert server.worker.began == ["One"]
    other = server.send("Two", "2")
    server.works_on("Two")
    assert server.ask("/auth/logout", {}, "tablet").status_code == 204
    settle(0.2)
    server.end("Two")
    assert wait_until(lambda: server.said(other) == ["Two", "Done."])  # it was another's sign-out


@pytest.mark.parametrize("whole", [False, True])
def test_a_revoked_account_runs_and_keeps_nothing(server: Served, *, whole: bool) -> None:
    server.worker.whole = whole
    chat = server.send("One", "1")
    server.works_on("One")
    for words in ("Two", "Three"):
        _queue(server, words, chat)
    waiting = queue_file(server.side.site.root / "profiles" / server.side.kept["tester profile"])
    assert waiting.exists()
    revoked = server.ask("/api/access/revoke", {"provider": "google", "id": TESTER}, "owner")
    assert revoked.status_code == 200
    assert wait_until(lambda: not server.is_busy())
    settle(0.2)
    assert server.worker.began == ["One"]
    assert not waiting.exists()


def test_a_message_that_cannot_start_waits_first_again(server: Served) -> None:
    entry = _hold(server, "Keep me")
    runs = server.side.site.root / "runs"
    aside = runs.rename(runs.with_name("aside"))
    runs.write_text("a file where the folder should be")
    said = server.ask("/api/queue/send", {"chat": CHAT, "id": entry})
    assert said.status_code == 503
    assert said.json()["error"] == SAID["queue"]["not_started"]
    assert [item["text"] for item in said.json()["queue"]["items"]] == ["Keep me"]
    page = server.ask("/api/send", {"message": "New", "request": "2" * 32})
    assert json.loads(page.text) == {"type": "error", "error": SAID["run"]["unsaved"]}
    assert not server.is_busy()
    runs.unlink()
    aside.rename(runs)
    assert server.ask("/api/queue/send", {"chat": CHAT, "id": entry}).status_code == 200
    server.end("Keep me")
    assert wait_until(lambda: server.said(CHAT) == ["Keep me", "Done."])


def test_a_held_queue_stays_held_when_the_service_restarts(server: Served) -> None:
    _hold(server, "Waits")
    server.side.server.stop()
    server.side.server.start()
    assert server.chat(CHAT)["queue"]["held"] is True
    assert _texts(server, CHAT) == ["Waits"]


def test_a_message_that_waits_is_not_begun_once_the_site_is_closed(server: Served) -> None:
    chat = server.send("One", "1")
    server.works_on("One")
    _queue(server, "Two", chat)
    maintenance.switch(server.side.site.root, closed=True)
    server.end("One")
    assert wait_until(lambda: not server.is_busy())
    settle(0.2)
    assert server.worker.began == ["One"]
    maintenance.switch(server.side.site.root, closed=False)
    assert _texts(server, chat) == ["Two"]


def test_a_message_stopped_before_its_turn_is_logged_without_a_wait(server: Served) -> None:
    server.send("First", "1")
    server.works_on("First")
    second = "2" * 32
    body = {"message": "Second", "request": second}
    with ThreadPoolExecutor(1) as page:
        shown = page.submit(server.ask, "/api/send", body, "owner")
        assert wait_until(lambda: server.side.line()["waiting"] == 1)
        assert server.ask("/api/stop", {"request": second}, "owner").json() == {"stopped": True}
        assert [json.loads(line)["type"] for line in shown.result(20).text.splitlines()] == [
            "queued",
            "stopped",
        ]
    assert wait_until(lambda: logged("web.run.ended"))
    (ended,) = logged("web.run.ended")
    assert ended["outcome"] == "stopped"
    assert "waited_ms" not in ended
    assert server.worker.began == ["First"]


def test_a_page_does_not_wait_for_a_message_that_another_chat_holds_up(server: Served) -> None:
    server.send("Over there", "1")
    server.works_on("Over there")
    _queue(server, "Later")
    began = time.monotonic()
    said = server.ask("/api/run/follow", {"chat": CHAT, "after": 0})
    assert json.loads(said.text) == {"type": "error", "error": SAID["run"]["none"]}
    assert "running" not in server.chat(CHAT)
    assert time.monotonic() - began < 2


def test_a_chat_is_never_lost_between_two_of_its_messages(server: Served) -> None:
    """Each message is stopped before anything of the chat is kept, and the next one follows."""
    chat = server.send("0", "f")
    server.works_on("0")
    is_over = False

    def looks() -> int:
        count = 0
        while not is_over:
            seen = server.chat(chat)
            assert seen.get("running") or seen["queue"]["items"], seen
            count += 1
        return count

    with ThreadPoolExecutor(2) as pool:
        looking = [pool.submit(looks) for _ in range(2)]
        for number in range(1, 15):
            request = server.chat(chat)["running"]["request"]
            body = {"chat": chat, "request": request, "message": str(number), "interrupt": True}
            assert server.ask("/api/queue/add", body).status_code == 200
            server.works_on(str(number))
        is_over = True
        assert all(look.result(20) for look in looking)


def test_a_chat_is_there_as_soon_as_its_first_message_failed(server: Served) -> None:
    """Nothing of it is kept but that message, which goes back into the queue."""
    server.worker.ends["Fails"] = ModelError("it is gone")

    def looks(chat: str) -> None:
        while not (seen := server.chat(chat)).get("queue", {}).get("held"):
            assert seen.get("running"), seen

    with ThreadPoolExecutor(6) as pages:
        for number in range(40):
            chat = f"{number:032x}"
            _queue(server, "Fails", chat)
            for looked in [pages.submit(looks, chat) for _ in range(6)]:
                looked.result(20)
            assert wait_until(lambda: not server.is_busy())

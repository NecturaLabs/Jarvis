"""Web chat carries only approved link references within the same chat."""

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from jarvis.app import web_ops
from jarvis.config import Config
from jarvis.operations import OperationError, OperationRefusedError, request_scope
from jarvis.web.arctic import ArcticShift
from jarvis.web.openmeteo import OpenMeteo
from jarvis.web.ops import REMEMBERED, Clients, Found, WebOps
from jarvis.web.page import PageReader
from jarvis.web.searxng import Searxng
from jarvis.webchat.store import Chats
from jarvis.webchat.web_state import (
    MAX_STATE,
    clean_web_state,
    restore_web_state,
    snapshot_web_state,
)

if TYPE_CHECKING:
    from pathlib import Path

LISTED = "https://docs.example.test/listed?id=1"
UNLISTED = "https://docs.example.test/not-listed"
CHANGED = "https://docs.example.test/listed?id=2"
OWNER_URL = "https://docs.example.test/pasted?ref=owner-only-test"


def _ops(found: Found) -> WebOps:
    return WebOps(
        Config(),
        Clients(Searxng("http://127.0.0.1:8888"), OpenMeteo(), ArcticShift(), PageReader()),
        found=found,
    )


def _listed_state(url: str) -> str:
    found = Found()
    found.listed.add([url])
    found.urls.append(url)
    return snapshot_web_state(found)


def test_new_worker_restores_only_tool_listed_urls_and_owner_matches() -> None:
    found = restore_web_state("")
    found.listed.add([LISTED])
    found.urls.extend((LISTED, UNLISTED))
    with request_scope(foreign=False, words=f"Read {OWNER_URL}"):
        assert _ops(found).admit(OWNER_URL) == OWNER_URL

    saved = snapshot_web_state(found)
    assert OWNER_URL not in saved
    assert UNLISTED not in saved
    restored = _ops(restore_web_state(saved))
    with request_scope(foreign=False, words="Read those again"):
        assert restored.admit(LISTED) == LISTED
        assert restored.admit(OWNER_URL) == OWNER_URL
        for url in (UNLISTED, CHANGED, OWNER_URL + "-changed"):
            with pytest.raises(OperationRefusedError, match="neither a search"):
                restored.admit(url)


def test_a_restored_search_result_still_cannot_read_loopback() -> None:
    saved = _listed_state("http://127.0.0.1/restricted")
    restored = web_ops(Config(), found=restore_web_state(saved))
    with pytest.raises(OperationError, match="can't be reached"):
        restored.web_read({"result": 1})


def test_web_state_keeps_recent_result_numbers_without_reusing_them() -> None:
    found = Found()
    count = REMEMBERED + 3
    urls = [f"https://docs.example.test/results/{index}" for index in range(count)]
    found.listed.add(urls)
    found.urls.extend(urls)

    restored = restore_web_state(snapshot_web_state(found))
    assert restored.listed.last == count
    assert list(restored.listed.items) == list(range(4, count + 1))
    assert restored.listed.items[count] == urls[-1]
    assert restored.listed.add(["https://docs.example.test/next"]) == count + 1


def test_oversized_snapshot_keeps_newest_links_and_the_original_last_number() -> None:
    found = Found()
    urls = [f"https://docs.example.test/{index}/" + "é" * 1_000 for index in range(REMEMBERED)]
    found.listed.add(urls)

    saved = snapshot_web_state(found)
    assert len(saved.encode()) <= MAX_STATE
    restored = restore_web_state(saved)
    assert restored.listed.last == REMEMBERED
    assert 0 < len(restored.listed.items) < REMEMBERED
    assert restored.listed.items[REMEMBERED] == urls[-1]
    assert 1 not in restored.listed.items


@pytest.mark.parametrize("raw", [None, 7, "not JSON", " " * 1_000_000 + "{}"])
def test_invalid_or_oversized_web_state_is_ignored(raw: object) -> None:
    assert clean_web_state(raw) is None


def test_web_state_belongs_to_one_chat_and_profile_and_is_deleted_with_it(tmp_path: Path) -> None:
    alice = Chats(tmp_path / "alice" / "chat.sqlite3")
    bob = Chats(tmp_path / "bob" / "chat.sqlite3")
    key, other = uuid4().hex, uuid4().hex
    saved = _listed_state(LISTED)

    alice.add(key, "first", "search", "answer", 1, web_state=saved)
    alice.add(other, "second", "hello", "hello", 2)
    bob.add(key, "different profile", "hello", "hello", 3)

    assert alice.web_state(key) == saved
    assert not alice.web_state(other)
    assert not bob.web_state(key)
    assert alice.delete(key)
    assert not alice.web_state(key)
    # A row with the same identifier cannot pick up orphaned provenance.
    alice.add(key, "new chat", "hello", "hello", 4)
    assert not alice.web_state(key)

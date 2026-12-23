"""Web chat carries only approved link references within the same chat."""

import json
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from jarvis.config import Config
from jarvis.operations import OperationError, request_scope
from jarvis.web.page import PageReader
from jarvis_host.app import web_ops
from jarvis_host.web.arctic import ArcticShift
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import REMEMBERED, Clients, Found, WebOps
from jarvis_host.web.searxng import ImageHit, Searxng
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.web_state import (
    MAX_STATE,
    restore_web_state,
    snapshot_web_state,
)

if TYPE_CHECKING:
    from pathlib import Path

LISTED = "https://docs.example.test/listed?id=1"
UNLISTED = "https://docs.example.test/not-listed"
CHANGED = "https://docs.example.test/listed?id=2"
OWNER_URL = "https://docs.example.test/pasted?ref=owner-only-test"
LEGACY = (
    '{"last":1,"results":[[1,"https://docs.example.test/a"]],"owner_hashes":[],"blocked":[],'
    '"unreadable":[]}'
)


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


def test_new_worker_restores_only_the_search_results() -> None:
    found = restore_web_state("")
    found.listed.add([LISTED])
    found.urls.extend((LISTED, UNLISTED))
    with request_scope(foreign=False, words=f"Read {OWNER_URL}"):
        assert _ops(found).admit(OWNER_URL) == OWNER_URL

    saved = snapshot_web_state(found)
    assert OWNER_URL not in saved
    assert UNLISTED not in saved
    assert "owner_hashes" not in saved
    restored = _ops(restore_web_state(saved))
    with request_scope(foreign=False, words="Read those again"):
        for url in (LISTED, UNLISTED, CHANGED, OWNER_URL):
            assert restored.admit(url) == url


def test_a_snapshot_saved_with_owner_hashes_still_restores() -> None:
    found = restore_web_state("")
    found.listed.add([LISTED])
    saved = json.loads(snapshot_web_state(found))
    saved["owner_hashes"] = ["a" * 64]

    restored = restore_web_state(json.dumps(saved))

    assert restored.listed.items == {1: LISTED}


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


@pytest.mark.parametrize("raw", ["not JSON", " " * 1_000_000 + LEGACY])
def test_invalid_or_oversized_web_state_is_ignored(raw: str) -> None:
    assert restore_web_state(LEGACY).listed.items
    assert not restore_web_state(raw).listed.items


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


def test_web_state_persists_reddit_posts_and_images_across_turns() -> None:
    found = restore_web_state("")
    found.listed_posts.add(["abc123", "xyz789"])
    found.posts.extend(("abc123", "xyz789"))
    found.post_heads["abc123"] = "r/python: Fast parsers"
    diagram = ImageHit(
        "Diagram",
        "https://img.example.test/1.png",
        "https://docs.example.test/page",
        800,
        600,
        "https://img.example.test/1-thumb.png",
    )
    # By the name that a search gives it, which the model has read.
    shown = [found.remember_image(diagram, searched=True) for _ in range(2)]

    saved = snapshot_web_state(found)
    restored = restore_web_state(saved)

    assert restored.listed_posts.last == 2
    assert restored.listed_posts.items == {1: "abc123", 2: "xyz789"}
    assert list(restored.posts) == ["abc123", "xyz789"]
    assert restored.post_heads == {"abc123": "r/python: Fast parsers"}
    assert restored.image_number == 2
    assert restored.images == dict.fromkeys(shown, diagram)
    assert not restored.searched  # the next request asks about its address anew


def test_web_state_accepts_legacy_json_and_rejects_malformed_reddit_or_image_entries() -> None:
    restored = restore_web_state(LEGACY)
    assert restored.listed.items == {1: "https://docs.example.test/a"}
    assert not restored.posts
    assert not restored.images

    bad_post = (
        '{"last":0,"results":[],"owner_hashes":[],"blocked":[],"unreadable":[],'
        '"post_last":1,"posts":[[1,"../bad"]],"post_heads":[],"image_number":0,"images":[]}'
    )
    bad_head = (
        '{"last":0,"results":[],"owner_hashes":[],"blocked":[],"unreadable":[],'
        '"post_last":0,"posts":[],"post_heads":[["abc123","orphan"]],"image_number":0,"images":[]}'
    )
    bad_img = (
        '{"last":0,"results":[],"owner_hashes":[],"blocked":[],"unreadable":[],'
        '"post_last":0,"posts":[],"post_heads":[],"image_number":1,'
        '"images":[{"id":"i1","title":"x","image_url":"file:///etc/passwd"}]}'
    )
    for invalid in (bad_post, bad_head, bad_img):
        restored = restore_web_state(invalid)
        assert not (restored.listed_posts.items)
        assert not (restored.post_heads)
        assert not (restored.images)

"""What is kept of a request that a restart cut: only this service's own file is gone on with."""

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis_host.webchat import run_meta
from jarvis_host.webchat.store import Chats

CASES = Path(__file__).parent.parent / "contracts" / "cases" / "turn.json"
META: dict[str, Any] = json.loads(CASES.read_text(encoding="utf-8"))["reply"][0][1]["meta"]
CHAT, REQUEST = META["chat"], META["request"]
CHECKPOINT = {
    "version": 1,
    "words": "Read my notes",
    "steers": ["Shortly."],
    "summary": "Half done.",
    "ledger": [],
    "todos": [{"content": "Read them", "status": "in_progress"}],
    "mode": "normal",
    "provenance": {},
    "elapsed_s": 1234.0,
    "thorough": False,
}


def _kept(folder: Path, name: str = f"{CHAT}.{REQUEST}", /, **changes: object) -> Path:
    file = folder / f"{name}.json"
    file.write_text(json.dumps({**META, **changes}), encoding="utf-8")
    return file


@pytest.mark.parametrize("name", [f"{CHAT}.{REQUEST}", CHAT])
def test_a_cut_request_goes_on_with_what_it_had(tmp_path: Path, name: str) -> None:
    """Its file is named by the chat and the request. An earlier version named it by the chat."""
    chats = Chats(tmp_path / "chat.sqlite3")
    left = run_meta.cut_meta(_kept(tmp_path, name, checkpoint=CHECKPOINT), chats)
    assert isinstance(left, dict)
    assert (left["resumes"], left["prompt"]) == (1, "Read my notes")
    resume = run_meta.Resume.from_meta(left)
    assert not resume.reconcile
    assert resume.steers == ("Shortly.",)
    assert resume.checkpoint
    assert resume.checkpoint["summary"] == "Half done."


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"chat": "../../etc"},
        {"chat": "d" * 32},  # another chat's than the file is named by
        {"request": "d" * 32},
        {"session": "not-a-session"},
        {"effort": "enormous"},
        {"display": "x" * (run_meta.MAX_INPUT * 2 + 1)},
        {"prompt": 5},
        {"web_owner": "yes"},
        {"existing": 1},
        {"resumes": -1},
        {"resumes": 4},
        {"images": ["../../etc/passwd"]},
        {"images": ["a" * 32] * 100},
        *({"sent_ms": bad} for bad in (1.5, 10**500, -(10**20), True)),
        *({"started_at": bad} for bad in (10**500, -1, True, "1", float("nan"))),
    ],
    ids=lambda changes: next(f"{name}-{str(value)[:12]}" for name, value in changes.items()),
)
def test_a_damaged_or_forged_file_is_nothing_to_go_on_with(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    assert run_meta.cut_meta(_kept(tmp_path, **changes), chats) is None


@pytest.mark.parametrize("text", ["not json", "", "{}", "[]", "null", "\ud800"])
def test_a_file_that_is_no_request_is_nothing_to_go_on_with(tmp_path: Path, text: str) -> None:
    file = tmp_path / f"{CHAT}.{REQUEST}.json"
    file.write_bytes(text.encode("utf-8", "surrogatepass"))
    chats = Chats(tmp_path / "chat.sqlite3")
    assert run_meta.cut_meta(file, chats) is None
    assert run_meta.cut_meta(tmp_path / "gone.json", chats) is None


@pytest.mark.parametrize(
    "checkpoint",
    [
        {"version": 2, "words": "Read my notes", "proof": {}},
        {"version": 1, "words": 5},
        "half",
        [],
    ],
)
def test_a_checkpoint_that_does_not_hold_never_begins_the_request_anew(
    tmp_path: Path, checkpoint: object
) -> None:
    """What the request did already is not known, so doing it again could do it twice."""
    left = run_meta.cut_meta(_kept(tmp_path, checkpoint=checkpoint), Chats(tmp_path / "c.sqlite3"))
    assert isinstance(left, dict)
    assert run_meta.Resume.from_meta(left).reconcile


def test_a_request_that_was_cut_too_often_is_given_up(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    last = run_meta.cut_meta(_kept(tmp_path, resumes=run_meta.MAX_RESUMES - 1), chats)
    assert isinstance(last, dict)
    assert last["resumes"] == run_meta.MAX_RESUMES
    assert run_meta.cut_meta(_kept(tmp_path, resumes=run_meta.MAX_RESUMES), chats) is None


def test_a_request_whose_reply_was_saved_before_the_cut_names_its_chat(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    session = "20261201-120000-abcdef"
    file = _kept(tmp_path, session=session, sent_ms=1234)
    chats.add(CHAT, "Notes", "Read my notes", "Saved.", 1, sent=1234, session=session)
    assert run_meta.cut_meta(file, chats) == CHAT

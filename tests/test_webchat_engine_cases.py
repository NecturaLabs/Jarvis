"""What the web server's end of the engine must do, the same in Python as in Rust.

`contracts/cases/web_engine.json` holds what went in and what came of it. The Rust tests of the same
file are in `host-rs/web/src/engine/`.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.model import ModelError
from jarvis.operations import Heard
from jarvis_host.webchat.engine_chat import chat_data, kept_summary, kept_turn, marks
from jarvis_host.webchat.engine_receipts import Receipts
from jarvis_host.webchat.engine_turn import (
    cut_short,
    how_it_ended,
    read_by_engine,
    without_reply,
)
from jarvis_host.webchat.turn_memory import clean_summary
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from jarvis_host.webchat.store import Message

CASES = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/web_engine.json").read_text(encoding="utf-8")
)


def test_a_reply_says_what_its_tools_came_to_as_the_shared_cases_say() -> None:
    for case in CASES["receipts"]:
        receipts = Receipts(acting=case["acting"])
        for name, args, code, exit_code in case["ended"]:
            receipts.ended(name, args, code, exit_code)
        again = Receipts(acting=case["acting"])
        again.restore(json.loads(json.dumps(receipts.kept())))
        for one in (receipts, again):  # a restart changes nothing
            told = one.told(case["reply"], case["beside"], checked=case["checked"])
            assert told == case["told"], case


def _cases(part: str) -> list[dict[str, Any]]:
    """Return the cases of one part, with `<long>` in each as long as the case says."""
    return [
        json.loads(json.dumps(case).replace("<long>", "x" * case.get("long", 0)))
        for case in CASES[part]
    ]


def _history(turns: list[dict[str, Any]]) -> list[Message]:
    lines: list[Any] = []
    for turn in turns:
        kept = {key: turn[key] for key in ("stopped", "memory") if key in turn}
        lines += [
            {"role": "user", "content": turn["request"]},
            {"role": "assistant", "content": turn["reply"], **kept},
        ]
    return lines


def test_a_kept_chat_is_read_as_the_shared_cases_say() -> None:
    for case in _cases("chats"):
        data = chat_data(_history(case["turns"]), case["summary"])
        for turn, expected in zip(data["turns"], case["data"]["turns"], strict=True):
            if "uid" not in expected:  # Rust leaves it out where Python makes one up
                del turn["uid"]
        assert data == case["data"], case["name"]
        assert marks(data) == case["marks"], case["name"]


def test_what_a_chat_keeps_of_a_request_is_what_the_shared_cases_say() -> None:
    for case in _cases("kept_turns"):
        assert kept_turn(case["turn"]) == case["kept"], case["name"]
    for case in _cases("kept_summaries"):
        assert kept_summary(case["chat"], case["sent"]) == case["kept"], case["name"]
    for case in _cases("summaries"):
        assert clean_summary(case["raw"]) == case["clean"], case["name"]


def test_a_listings_names_are_kept_apart_as_the_shared_cases_say() -> None:
    for case in _cases("listings"):
        heard = read_by_engine(case["name"], Heard("file", case["text"]), case["args"])
        entries = [[entry.path, entry.spelling] for entry in heard.entries]
        told = {"entries": entries, "prose": heard.prose} if heard.listing else None
        assert told == case["told"], case


def _ends(code: str, error: str) -> dict[str, str]:
    try:
        return {"told": without_reply(code, error)}
    except WorkspaceError:
        return {"raises": "start"}
    except ModelError as exc:
        return {"raises": "ended", "words": str(exc)}


def test_a_call_and_a_request_end_as_the_shared_cases_say() -> None:
    for case in _cases("categories"):
        event = case["event"]
        assert how_it_ended(event, str(event.get("outcome", ""))) == case["code"], case
    for case in _cases("failures"):
        assert _ends(case["code"], case["error"]) == case["ends"], case
    for case in _cases("cut_short"):
        assert cut_short(case["turn"], case["receipts"], case["how"]) == case["kept"], case

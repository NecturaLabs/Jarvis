"""Which paths a listing prints, the same in Python as in Rust (`contracts/cases/gate.json`).

Whether a call may run is decided in Rust: `host-rs/gate/tests/cases.rs` runs the calls of the same
file. `told_request` and `operation` are what `rust_gate.py` makes its random calls of.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import grounding
from jarvis.operations import (
    FileReference,
    Operation,
    Request,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.pc.ownerrequest import refuse_unless_owner

type Json = dict[str, Any]
FOLDER = Path(__file__).parents[1] / "contracts/cases"
CALLS: Json = json.loads((FOLDER / "gate.json").read_text(encoding="utf-8"))


def told_request(case: Json) -> Request:
    """Return the request a case tells of, after all that happened in it."""
    said: Json = {"foreign": False, **case}
    happened: list[Json] = said.pop("then", [])
    said.pop("private", None)
    request = Request(
        foreign=said.pop("foreign"),
        typed=said.pop("words", ""),
        pc_overlap=said.pop("overlap", False),
        **said,
    )
    for one in happened:
        _happens(request, one)
    return request


def _happens(request: Request, one: Json) -> None:
    text = one.get("text", "") * one.get("times", 1)
    match one:
        case {"listed": tool}:
            printed = grounding.printed_paths(tool, text)
            prose = grounding.unprinted(tool, text)
            request.saw(Origin.FILE.value, text, printed=printed, prose=prose)
        case {"file": path}:
            space = one.get("space", "")  # Jarvis's own folder, when the file is in it
            itself = FileReference(one.get("at", path), "", "read_file", space, path)
            printed = grounding.read_path(path)
            shown = "\n".join(filter(None, (one.get("heading"), text)))
            request.saw(Origin.FILE.value, shown, printed=printed, entries=(itself,), prose=text)
        case {"names": names}:  # a listing of the web, whose names are apart from its text
            entries = tuple(
                FileReference(path, "", "list_dir", space, shown) for path, space, shown in names
            )
            request.saw(
                Origin.FILE.value, text, printed=(), entries=entries, prose=one.get("prose", "")
            )
        case {"read": origin}:
            request.saw(origin, text)
        case {"ran": tool, "args": args}:
            request.ran(tool, args)
        case {"said": words}:
            request.added(words)
        case {"taken_over": heard}:
            request.take_over(heard, pc_overlap=one["overlap"])
        case _:
            pytest.fail(f"no such thing happens in a request: {sorted(one)}")


def operation(name: str, tool: Json) -> Operation:
    """Return an operation of which the gate reads what the case says of the tool."""
    owner_only: Json | None = tool.get("owner_only")

    def bind(args: Json) -> Json:
        assert owner_only is not None
        limits = {key: value for key, value in owner_only.items() if key.startswith("allow_")}
        outside = owner_only.get("allowed_outside")
        refuse_unless_owner(
            current_request(),
            owner_only["action"],
            **limits,
            allowed_outside=None if outside is None else frozenset(outside),
        )
        return args

    targets = tuple(tool.get("targets", ()))
    return Operation(
        name,
        name,
        {"type": "object", "properties": {key: {"type": "string"} for key in targets}},
        lambda _args: Result("Done."),
        side_effect=tool.get("side_effect", False),
        prepare=None if owner_only is None else bind,
        hashed=frozenset(tool.get("hashed", ())),
        withheld=lambda _args: tool.get("withheld", ()),
        serious=(lambda _args: tool["serious"]) if "serious" in tool else None,
        contained=tool.get("contained", False),
        sends_out=tool.get("sends_out", False),
        targets=targets,
        unsteered=(lambda _args: True) if tool.get("unsteered") else None,
    )


def test_a_listing_prints_the_paths_of_the_shared_cases() -> None:
    for case in CALLS["printed"]:
        assert sorted(grounding.printed_paths(case["tool"], case["text"])) == case["paths"], case
        assert grounding.unprinted(case["tool"], case["text"]) == case["besides"], case
    for case in CALLS["read"]:
        assert sorted(grounding.read_path(case["path"])) == case["paths"], case

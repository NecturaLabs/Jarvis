"""Whether a tool call may run, the same in Python as in Rust (`contracts/cases/gate*.json`).

A case holds a call, the request it belongs to and the settings, and then what came of it: whether
it runs, the words the model reads and the lines of the audit log, the last of which has the reason.
The Rust tests of the same files are in `host-rs/gate/`.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from operator import itemgetter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis import grounding, paths
from jarvis.audit import AuditLog
from jarvis.callgate import AFTER_OUTSIDE, NOT_GROUNDED, ApprovedCall, CallGate
from jarvis.operations import (
    FileReference,
    Operation,
    Request,
    Result,
    current_request,
    handling,
)
from jarvis.policy import TRUSTED_ORIGINS, Origin, decide
from jarvis.ratelimit import ActionRate
from jarvis.redact import TYPING
from jarvis_host.pc.ownerrequest import refuse_unless_owner

type Json = dict[str, Any]
FOLDER = Path(__file__).parents[1] / "contracts/cases"
CALLS: Json = json.loads((FOLDER / "gate.json").read_text(encoding="utf-8"))
SESSION = "20260101-120000-000001"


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
        case {"inspected": _}:  # only Rust's engine of the web chat keeps which files it looked at
            pass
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


def _told(result: Result) -> Json:
    """Return what a refusal says, without what is empty."""
    said = {
        "text": result.text,
        "spoken": result.spoken,
        "category": result.category,
        "source": result.source,
    }
    assert not result.ok
    return {key: value for key, value in said.items() if value}


def decided(case: Json) -> Json:
    """Return what Python's gate answers to the call of a case, and what the audit log keeps."""
    name, args, settings = case["tool"], case["args"], case.get("settings", {})
    classes = {name: settings["class"]} if "class" in settings else {}
    if (tool := CALLS["tools"].get(name)) is None:
        return {"runs": False, "unknown": decide(None, name, classes).reason}
    audit, request = AuditLog(None), told_request(case["request"])
    private = case["request"].get("private", False)
    who = SimpleNamespace(foreign=request.foreign, private=private, request=request)
    limit, window_s = settings.get("actions", (30, 60.0))
    rate = ActionRate(None, limit=limit, window_s=window_s)
    if settings.get("full"):
        assert all(rate.take() for _ in range(limit))
    gate = CallGate(audit, classes, rate, settings.get("web_root", ""))
    op = operation(name, {**tool, **case.get("but", {})})
    paths.select_profile(settings.get("profile", paths.LIVE))
    try:
        with handling(request):
            found = gate.weighed(op, args, who)
            if not isinstance(found, Result):
                found = gate.decided(
                    (op, args), ("", found), who, bound=lambda *_: None, unbound=lambda _: None
                )
    finally:
        paths.select_profile(paths.LIVE)
    lines = [{k: v for k, v in line.items() if k not in {"ts", "op"}} for line in audit.events]
    if TYPING.get(name, "") in args:  # its digest holds what each start of Jarvis makes up anew
        lines = [{**line, "action": "salted"} if "action" in line else line for line in lines]
    if isinstance(found, ApprovedCall):
        return {"runs": True, "audit": lines}
    return {"runs": False, **_told(found), "audit": lines}


# What a request looked at allows this one, and only Rust keeps that.
OF_RUST = {"web chat: a file that another imports"}


@pytest.mark.parametrize(
    "case",
    [case for case in CALLS["calls"] if case["name"] not in OF_RUST],
    ids=itemgetter("name"),
)
def test_a_call_runs_or_not_as_the_shared_case_says(case: Json) -> None:
    given = copy.deepcopy(case)
    assert decided(case) == case["answer"]
    assert case == given  # nothing of the call was changed to decide it


def test_a_listing_prints_the_paths_of_the_shared_cases() -> None:
    for case in CALLS["printed"]:
        assert sorted(grounding.printed_paths(case["tool"], case["text"])) == case["paths"], case
        assert grounding.unprinted(case["tool"], case["text"]) == case["besides"], case
    for case in CALLS["read"]:
        assert sorted(grounding.read_path(case["path"])) == case["paths"], case


def test_every_reason_of_the_gate_has_a_case() -> None:
    reasons = Counter(
        str(line.get("reason") or line["event"])
        for case in CALLS["calls"]
        for line in case["answer"].get("audit", ())
        if not case["answer"]["runs"]
    )
    assert reasons.keys() >= {
        "volume, heard in PC audio",
        "serious, heard in PC audio",
        "serious, PC audio just played",
        "serious, scheduled",
        "heard without the owner's grant",
        "not available in the sandbox",
        "not available to PC audio in the sandbox",
        "private text, heard in PC audio",
        "class deny",
        NOT_GROUNDED,
        AFTER_OUTSIDE,
        "action_limit",
        "tool_failed",
    }
    steered = {
        line["origin"]
        for case in CALLS["calls"]
        for line in case["answer"].get("audit", ())
        if line.get("reason") == NOT_GROUNDED
    }
    assert steered >= {origin.value for origin in Origin if origin not in TRUSTED_ORIGINS}


# What the user of the web chat allows and rules out

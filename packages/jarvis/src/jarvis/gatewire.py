"""A call as the gate in Rust is asked about it (ADR 0086, `host-rs/gate`).

Every field is always there: the gate refuses a call with one missing. Of its answer only the forms
that `ruled` knows count, and any other lets nothing run.
"""

import re
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from jarvis import contract, paths
from jarvis.jsonutil import obj, unbroken
from jarvis.operations import Result, place_of
from jarvis.redact import typed_how

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.callgate import Caller, CallGate
    from jarvis.operations import Heard, Operation, Request

_HALF: Final = re.compile(r"[\ud800-\udfff]")


class Ruling(NamedTuple):
    """What the gate in Rust said of a call, with the fields of the audit log that it filled in.

    `line` is the line `tool_call`. A call that an earlier rule refused has none, and `why` is its
    line `event`. `full` is the line of a call for which the window of actions has no room.
    """

    refused: Result | None
    line: dict[str, object] | None = None
    full: dict[str, object] | None = None
    event: str = ""
    why: dict[str, object] = {}  # ruff: ignore[mutable-class-default] - never changed


def ruled(said: object) -> Ruling | None:
    """Return what the gate decided, or None for an answer that is none."""
    match said:
        case {"runs": True, "refusal": None, "lines": [{"event": "tool_call"} as only]}:
            ruling = _weighed(None, only)
        case {"runs": False, "refusal": {"text": str(text), **more}, "lines": lines} if text:
            told = _fields(more, (), ("spoken", "category", "source"))
            if told is None:
                return None
            refused = Result(text, ok=False, **cast("dict[str, Any]", told))
            ruling = _refused(refused, lines)
        case _:
            ruling = None
    return ruling


def _refused(refused: Result, lines: object) -> Ruling | None:
    match lines:
        case [{"event": "tool_call"} as only]:
            return _weighed(refused, only)
        case [{"event": "tool_call"} as first, {"event": "action_limit"} as last]:
            full = _fields(last, ("limit", "window_s"))
            ruling = _weighed(None, first)
            return ruling._replace(refused=refused, full=full) if ruling and full else None
        case [{"event": "tool_denied" | "tool_rejected" as event} as only]:
            why = _fields(only, ("reason",), ("arg", "origin"))
            return Ruling(refused, event=str(event), why=why) if why else None
        case _:
            return None


def _weighed(refused: Result | None, said: object) -> Ruling | None:
    line = _fields(said, ("verdict", "reason"), ("serious", "contained"))
    verdict = "run" if refused is None else "deny"
    return Ruling(refused, line) if line and line["verdict"] == verdict else None


def _fields(
    said: object, needed: tuple[str, ...], also: tuple[str, ...] = ()
) -> dict[str, object] | None:
    """Return these fields of an answer, or None when one is missing or of another kind."""
    given = obj(said)
    found = {key: given[key] for key in (*needed, *also) if key in given}
    kinds = {"contained": bool, "limit": int, "window_s": int | float}
    if not all(isinstance(value, kinds.get(key, str)) for key, value in found.items()):
        return None
    return found if all(key in found for key in needed) else None


def reason_of(text: str) -> str:
    """Return which refusal of the contract a text is, by name; "runs" for none."""
    for name, said in contract.GATE["refused"].items():
        start, _, rest = said["text"].partition("{")
        if text and text.startswith(start) and text.endswith(rest.rpartition("}")[2]):
            return name
    return "another" if text else "runs"


def asked(  # ruff: ignore[too-many-parameters] - the call, what it is and whose it is
    gate: CallGate,
    op: Operation,
    args: Mapping[str, Any],
    who: Caller,
    *,
    serious: str,
    bound: Mapping[str, Any] | None = None,
    asked_for: str = "",
    owner_only: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return all that decides about a call of `op`, for a request there is."""
    request = who.request
    path = args.get("path")
    return {
        "tool": {
            "name": op.name,
            "known": True,
            "side_effect": op.side_effect,
            "contained": op.contained,
            "sends_out": op.sends_out,
            "targets": list(op.target_args),
            "unsteered": op.unsteered is not None and bool(op.unsteered(dict(args))),
            "serious": serious,
            "hashed": sorted(op.hashed),
            "withheld": sorted(op.withheld(dict(args))) if op.withheld else [],
            "typed_words": typed_how(op.name, args) == {"typed": "words"},
            "owner_only": owner_only,
        },
        "args": dict(args),
        "bound": None if bound is None else dict(bound),
        "asked": asked_for,
        "place": _place(path, request) if isinstance(path, str) and request else None,
        "request": None
        if request is None
        else request_fields(request, op.name, private=who.private),
        "settings": {
            "class": "deny" if gate.classes.get(op.name) == "deny" else "safe",
            "profile": paths.profile(),
            "web_root": gate.web_root,
            "actions": {
                "limit": gate.actions.limit,
                "window_s": gate.actions.window_s,
                "full": op.side_effect and gate.actions.full(),
            },
        },
    }


def _place(path: str, request: Request) -> dict[str, str] | None:
    """Return where a path leads, and Jarvis's own folder, as a listing of it names that."""
    roots = (ref.namespace for heard in request.heard_text for ref in heard.entries)
    root = next((root for root in roots if root), "")
    at = place_of(path, root)
    return {"root": _path(root), "at": _path(at)} if at else None


def _path(path: str) -> str:
    """Return a path as text. No two become one: no path holds what stands for half a character."""
    return _HALF.sub(lambda half: f"\0{ord(half[0]):x}", path)


def request_fields(request: Request, tool: str, *, private: bool = False) -> dict[str, Any]:
    """Return all that decides about a call of `tool` in a request, but for the call."""
    before = request.before.get(tool)  # of the other tools nothing is compared
    return {
        "foreign": request.foreign,
        "delegated": request.delegated,
        "scheduled": request.scheduled,
        "overlap": request.pc_overlap,
        "noted": request.noted,
        "private": private,
        "words": [unbroken(words) for words in (request.typed, *request.steered)],
        "outside": sorted(request.outside),
        "first_outside": next(iter(request.first_outside), None),
        "heard": [_heard(heard) for heard in request.heard_text],
        "lost": sorted(request.lost_sources),
        "keeps": request.keeps,
        "printed": sorted(request.printed),
        "before": {} if before is None else {tool: before},
        "inspected": [],  # only the engine of Jarvis Web looks at files this way
    }


def _heard(heard: Heard) -> dict[str, Any]:
    return {
        "origin": heard.origin,
        "text": unbroken(heard.text),
        "listing": heard.listing,
        "entries": [
            {
                "path": _path(ref.path),
                "source": ref.source,
                "namespace": _path(ref.namespace),
                "spelling": _path(ref.spelling),
            }
            for ref in heard.entries
        ],
        "prose": unbroken(heard.prose),
    }

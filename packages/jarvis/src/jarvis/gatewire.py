"""A call as the gate in Rust is asked about it (ADR 0086, `host-rs/gate`).

Every field is always there: the gate refuses a call with one missing.
"""

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from jarvis import contract, paths
from jarvis.operations import place_of
from jarvis.redact import typed_how

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.callgate import Caller, CallGate
    from jarvis.operations import Heard, Operation, Request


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
    """Return all that decides about a call of `op`, for a request there is.

    It stays as it is now, whatever the call and its request become.
    """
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
        "args": deepcopy(dict(args)),
        "bound": None if bound is None else deepcopy(dict(bound)),
        "asked": asked_for,
        "place": _place(path, request) if isinstance(path, str) and request else None,
        "request": None if request is None else request_fields(request, private=who.private),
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
    return {"root": root, "at": at} if at else None


def request_fields(request: Request, *, private: bool = False) -> dict[str, Any]:
    """Return all that decides about a call of a request, but for the call."""
    return {
        "foreign": request.foreign,
        "delegated": request.delegated,
        "scheduled": request.scheduled,
        "overlap": request.pc_overlap,
        "noted": request.noted,
        "private": private,
        "words": [request.typed, *request.steered],
        "outside": sorted(request.outside),
        "first_outside": next(iter(request.first_outside), None),
        "heard": [_heard(heard) for heard in request.heard_text],
        "lost": sorted(request.lost_sources),
        "keeps": request.keeps,
        "printed": sorted(request.printed),
        "before": deepcopy(request.before),
        "inspected": sorted(request.inspections),
    }


def _heard(heard: Heard) -> dict[str, Any]:
    return {
        "origin": heard.origin,
        "text": heard.text,
        "listing": heard.listing,
        "entries": [
            {
                "path": ref.path,
                "source": ref.source,
                "namespace": ref.namespace,
                "spelling": ref.spelling,
            }
            for ref in heard.entries
        ],
        "prose": heard.prose,
    }

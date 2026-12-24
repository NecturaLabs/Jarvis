"""A request as the gate in Rust reads it (`host-rs/gate/src/request.rs`)."""

import re
from typing import TYPE_CHECKING, Any, Final

from jarvis.jsonutil import unbroken

if TYPE_CHECKING:
    from jarvis.operations import Heard, Request

_HALF: Final = re.compile(r"[\ud800-\udfff]")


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

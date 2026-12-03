"""The model's own line about its work (#120), and whether a call asks for a thorough look.

A narrated look-up (`Operation.narrated`) may carry `progress`: one short line the model wrote
beside the call, said aloud while the call runs. It is the model's text, read only to be spoken:
it never runs a tool, never joins the request as the owner's words and never reaches the
operation. Only a short line of plain words is said: one past `MAX_PROGRESS` keeps the whole
sentences that fit, and one that holds an address, markup or a claim of a deed no action did is
not said at all.
"""

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis.agent.claims import call_markup, claimed_deeds, whole_sentences
from jarvis.jsonutil import obj
from jarvis.operations import DEPTH, MAX_PROGRESS, PROGRESS, THOROUGH, one_line

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from jarvis.operations import Operation, Registry

# An address, a tag, braces or brackets: read out, they would be a page's text, not the model's.
_NOT_SAID = re.compile(r"https?://|www\.|[<>{}\[\]`]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Narration:
    """The line one model message carries for the owner, or why it is not said (`dropped`)."""

    op: str
    line: str = ""
    dropped: str = ""


def _args(call: Mapping[str, Any]) -> dict[str, Any]:
    """Return a call's arguments as written, or none when they cannot be read."""
    raw = obj(call.get("function")).get("arguments")
    try:
        return obj(json.loads(raw) if isinstance(raw, str) else raw)
    except ValueError, RecursionError:
        return {}


def _cleaned(op: str, written: str, deeds: int) -> Narration:
    line = one_line(written)
    if len(line) > MAX_PROGRESS:
        line = whole_sentences(line[:MAX_PROGRESS])
        if not line:
            return Narration(op, dropped="too long")
    if _NOT_SAID.search(line) or call_markup(line) is not None:
        return Narration(op, dropped="an address or markup")
    if claimed_deeds(line) > deeds:
        return Narration(op, dropped="claims a deed")
    return Narration(op, line)


def narration_of(
    calls: Iterable[Mapping[str, Any]], registry: Registry, *, deeds: int
) -> Narration | None:
    """Return the first line the narrated calls of one message carry; None when none has one.

    `deeds` is how many actions of the request succeeded: a line may claim no more than that.
    """
    for call in calls:
        op = registry.get(str(obj(call.get("function")).get("name", "")))
        if op is None or not op.narrated:
            continue
        written = _args(call).get(PROGRESS)
        if isinstance(written, str) and written.strip():
            return _cleaned(op.name, written, deeds)
    return None


def asks_thorough(op: Operation, call: Mapping[str, Any]) -> bool:
    """Whether `call` asks `op`, a look-up that may deepen the request, for a thorough look."""
    return op.deepens and _args(call).get(DEPTH) == THOROUGH

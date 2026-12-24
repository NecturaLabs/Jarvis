"""Requests simple enough to run without the model: "pause", "next song", "volume 40".

The exact phrasings that mean an operation are in `contracts/shortcuts.json` (`of`). A request
that is nothing but one of them goes straight to that operation, through the same policy and audit
as a call the model proposes, and skips the model: no load, no thinking time. Anything else, however
close, is left to the model, so a shortcut can only ever save time, never guess. Only words spoken
to Jarvis take one (`Reach`): typed words always reach the model.
"""

import enum
import re
from dataclasses import dataclass, field
from functools import cache, partial
from typing import TYPE_CHECKING, Any, Final

from jarvis.contract import SHORTCUTS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

MAX_REQUEST_CHARS: Final[int] = SHORTCUTS["most_letters"]
MULTI_WORD: Final[int] = SHORTCUTS["few_words"]  # the fewest of one heard without the wake word
# "would you" and "will you" ask something ("would you like this song?"): they stay in the words.
_OPENERS = re.compile(SHORTCUTS["openers"])
_CLOSERS = re.compile(SHORTCUTS["closers"])
_DROPPED = re.compile(SHORTCUTS["dropped"])
_MINUS = re.compile(SHORTCUTS["minus"])  # a sign, not a hyphen
_APOSTROPHES: Final = str.maketrans("", "", SHORTCUTS["apostrophes"])


class Reach(enum.Enum):
    """How far the way a request was made lets it take a shortcut."""

    NONE = "none"  # typed words, or a request that began over Jarvis's own speech
    MULTI_WORD = "multi_word"  # heard without the wake word: only a phrasing of two words or more
    ANY = "any"  # spoken to Jarvis after its wake word


def normalise(text: str, names: Iterable[str] = ()) -> str:
    """Return a request as bare lowercase words: no punctuation, politeness or assistant's name."""
    heard = _MINUS.sub(" minus ", text.casefold().translate(_APOSTROPHES))
    words = _DROPPED.sub(" ", heard)
    words = " ".join(words.split())
    for name in names:
        bare = " ".join(_DROPPED.sub(" ", name.casefold()).split())
        if bare:
            words = re.sub(rf"^(?:hey |ok |okay )?{re.escape(bare)} ", "", words)
            words = re.sub(rf" {re.escape(bare)}$", "", words)
    for _ in range(2):
        words = _CLOSERS.sub("", _OPENERS.sub("", words)).strip()
    return words


@dataclass(frozen=True, slots=True)
class Shortcut:
    """Phrasings that mean one operation call.

    `pattern` is a regular expression over the normalised request and must match all of it.
    `arguments` builds the call's arguments from the match (named groups arrive as strings).
    """

    pattern: str
    arguments: Callable[[dict[str, str]], dict[str, Any]] = field(default=lambda _groups: {})


def _arguments(said: dict[str, Any], groups: dict[str, str]) -> dict[str, Any]:
    """Return the arguments of a contract's phrasing. `{"number": name}` is one that was said."""
    return {
        name: int(groups[value["number"]]) if isinstance(value, dict) else value
        for name, value in said.items()
    }


@cache
def of(tool: str) -> tuple[Shortcut, ...]:
    """Return the phrasings that mean a tool of Jarvis."""
    return tuple(
        Shortcut(said["words"], partial(_arguments, said["args"]))
        for said in SHORTCUTS["says"]
        if said["tool"] == tool
    )


@dataclass(frozen=True, slots=True)
class Matched:
    """The operation a request maps to, with its arguments (not yet validated)."""

    operation: str
    arguments: dict[str, Any]


def match(
    text: str,
    shortcuts: Iterable[tuple[str, Shortcut]],
    names: Iterable[str] = (),
    *,
    reach: Reach = Reach.ANY,
) -> Matched | None:
    """Return the one operation `text` plainly asks for, or None to leave it to the model.

    `shortcuts` pairs operation names with their phrasings. A request that fits two different
    calls is ambiguous and matches nothing. A `reach` of `MULTI_WORD` leaves a one-word request
    to the model, and `NONE` leaves every one.
    """
    if reach is Reach.NONE or len(text) > MAX_REQUEST_CHARS:
        return None
    words = normalise(text, names)
    if not words or (reach is Reach.MULTI_WORD and len(words.split()) < MULTI_WORD):
        return None
    found: list[Matched] = []
    for operation, shortcut in shortcuts:
        hit = re.fullmatch(shortcut.pattern, words)
        if hit is None:
            continue
        groups = {k: v for k, v in hit.groupdict().items() if v is not None}
        candidate = Matched(operation, shortcut.arguments(groups))
        if candidate not in found:
            found.append(candidate)
    return found[0] if len(found) == 1 else None

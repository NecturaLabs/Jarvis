"""The narrow guard on a reply's edges: a stock interjection before it and a stock offer after it.

The prompt asks for replies without them (`core.md`, "How you sound"), and names them only by
kind, since a phrase quoted in a prompt can raise its own odds. Small models still open with one
word of eagerness or close by offering more. This guard drops only those two things: the
interjection when it stands before the answer (with nothing of the answer in it), and a whole
last sentence that only offers more help or hopes it helped. It never touches the middle of a
reply or a sentence that carries a fact (a figure, a name in quotes), and a reply that would be
left empty is kept as it was. What it drops is audited (`reply_trimmed`).

Its lists are of what Jarvis says, never of what the owner says: the model still decides what
every request means (AGENTS.md, product rules).

`lead_trimmed` is safe on a reply still being written: once it drops an interjection from the
start of some text, it drops the same one from every longer text that starts the same way, so
what was spoken stays the start of the final reply (`agent._ReplyStream`).
"""

import functools
import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

# The words a reply most often opens with out of eagerness, as the model writes them at a reply's
# start. Each makes the model a little less likely to write it (`opener_bias`), not unable to:
# the guard below still drops what gets through, and a request that needs the word still gets it.
OPENERS = ("Sure", "Certainly", "Absolutely", "Definitely")
OPENER_BIAS = -10.0
_SPACE = "\u0120"  # how a byte-level tokenizer writes the space before a word ("Ġ")

# One word or two of eagerness, said before the answer: "Sure!", "Of course,", "Great question."
_LEAD_WORDS = (
    "sure thing",
    "sure",
    "certainly",
    "absolutely",
    "of course",
    "definitely",
    "great question",
    "good question",
    "excellent question",
    "interesting question",
    "great",
    "perfect",
    "excellent",
    "awesome",
    "alright",
    "all right",
    "okay",
    "ok",
    "got it",
    "no problem",
    "happy to help",
)
_LEAD_BEFORE = r"\A\s*(?:(?:oh|ah|well),?\s+)?"  # what may come before one: "Oh, sure!"
_LEAD = re.compile(
    _LEAD_BEFORE
    + "(?:"
    + "|".join(word.replace(" ", r"\s+") for word in _LEAD_WORDS)
    + ")"
    + r"(?:\s*[!.,:;\u2014\u2013-])+\s+(?=\S)",
    re.IGNORECASE,
)
# A last sentence that only offers more or hopes it helped: "Let me know if you need anything
# else.", "Hope that helps!", "Is there anything else?". Judged on the whole sentence.
# What an offer offers: more help in general, never a named thing ("anything else", "any other
# questions", "more help").
_MORE = (
    r"(?:anything(?:\s+else)?|something\s+else|more(?:\s+help)?|"
    r"(?:any\s+)?(?:more\s+|other\s+|further\s+)?(?:questions|help))"
)
# "you need anything else", "there's anything else I can help with".
_NEED = (
    rf"(?:you\s+(?:need|want|have|'d\s+like)\s+{_MORE}|"
    r"there(?:'s|\s+is)\s+anything\s+else(?:\s+i\s+can\s+(?:do|help\s+with)(?:\s+for\s+you)?)?)"
)
# A last sentence that only offers more or hopes it helped: "Let me know if you need anything
# else.", "Hope that helps!", "Is there anything else?". Judged on the whole sentence, and each
# form ends in a closed set of words: a sentence that goes on to name something is an answer.
_OFFER = re.compile(
    r"\A(?:"
    rf"(?:just\s+)?let\s+me\s+know\s+if\s+{_NEED}|"
    r"(?:i\s+)?hope\s+(?:this|that|it)\s+helps(?:\s+(?:you|a\s+bit|a\s+little))?|"
    r"feel\s+free\s+to\s+(?:ask|reach\s+out|let\s+me\s+know)"
    rf"(?:\s+(?:if\s+{_NEED}|any\s*time|again|me\s+anything))?|"
    r"(?:is\s+there\s+)?anything\s+else"
    r"(?:\s+(?:i\s+can\s+(?:do|help\s+with)(?:\s+for\s+you)?|you\s+(?:need|want|'d\s+like)|"
    r"for\s+you))?|"
    r"(?:if\s+)?(?:you\s+)?need\s+anything\s+else,?(?:\s+(?:just\s+)?(?:let\s+me\s+know|ask))?|"
    # an offer to try again: "If you meant something else, tell me and I'll look again."
    r"if\s+(?:you\s+meant\s+something\s+else|that(?:'s|\s+is)\s+not\s+(?:it|the\s+one|what\s+you\s+"
    r"meant)|that\s+isn't\s+(?:it|the\s+one|what\s+you\s+meant)),?\s+(?:just\s+)?"
    r"(?:tell\s+me|let\s+me\s+know|say\s+so)(?:\s+and\s+i'?ll\s+(?:look|check|search|try)"
    r"(?:\s+again)?)?|"
    r"(?:i'?m\s+)?(?:always\s+)?happy\s+to\s+help"
    r"(?:\s+(?:with\s+anything\s+else|any\s*time|further|more))?|"
    r"enjoy\b[^.!?]{0,20}"
    r")[.!?]*\Z",
    re.IGNORECASE | re.DOTALL,
)
# The start of a reply that may still become one of `_LEAD`'s interjections as it is written.
_LEAD_OPEN = re.compile(_LEAD.pattern.removesuffix(r"\s+(?=\S)") + r"\s*\Z", re.IGNORECASE)
_BREAK = re.compile(r"[.!?,:;\u2014\u2013-]\s")  # a sentence or clause ended: the stream may speak
_FACT = re.compile(r"\d|[\"“”`]")  # a figure or a quoted name: a sentence that informs
_LAST_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=\S[^.!?]*[.!?]*\s*\Z)")


@dataclass(frozen=True, slots=True)
class Trimmed:
    """A reply after the guard, and what it dropped from each edge ("" for none)."""

    reply: str
    lead: str = ""
    offer: str = ""


def opener_bias(tokenizer: Path | None) -> dict[str, float]:
    """Return Strata's `logit_bias` against `OPENERS`, from the model's tokenizer folder.

    Only a word that is one whole token, alone or after a space, is biased: the IDs come from the
    tokenizer's own `vocab.json`, so nothing model-specific is written here. Without a tokenizer,
    or one this cannot read, there is no bias and the guard alone does the work.
    """
    if tokenizer is None:
        return {}
    return dict.fromkeys(map(str, _opener_ids(tokenizer)), OPENER_BIAS)


@functools.cache
def _opener_ids(tokenizer: Path) -> tuple[int, ...]:
    """Return the token IDs of `OPENERS` in `tokenizer`'s vocab, read once per folder (a few MB)."""
    try:
        vocab: object = json.loads((tokenizer / "vocab.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("no bias against stock openers: cannot read the tokenizer's vocab (%s)", exc)
        return ()
    if not isinstance(vocab, dict):
        return ()
    ids: list[object] = [
        cast("dict[str, object]", vocab).get(f"{space}{word}")
        for word in OPENERS
        for space in ("", _SPACE)
    ]
    return tuple(i for i in ids if isinstance(i, int) and not isinstance(i, bool))


def lead_trimmed(text: str) -> str:
    """Return `text` without a stock interjection before its answer.

    The answer's first letter is made upper case where the interjection held the sentence's
    start ("Sure, it's" becomes "It's"). Nothing is dropped when nothing would be left.
    """
    found = _LEAD.match(text)
    if found is None:
        return text
    rest = text[found.end() :]
    return rest[:1].upper() + rest[1:]


def may_lead(text: str) -> bool:
    """Whether `text`, the start of a reply still being written, may still open with one.

    True until a sentence or clause in it has ended, unless it is one of the interjections and
    nothing more yet. A stream speaks nothing before a sentence or clause ends, so holding the
    start back until then costs nothing (`agent._ReplyStream`).
    """
    return _LEAD_OPEN.match(text) is not None or _BREAK.search(text) is None


_LEAD_START = re.compile(_LEAD_BEFORE, re.IGNORECASE)


def may_open_with_lead(text: str) -> bool:
    """Whether `text`, the start of a reply still being written, may yet open with one.

    Unlike `may_lead`, which waits for a clause to end, it is False once the words can no
    longer become an interjection, so a window shows them from the first word on.
    """
    if _LEAD_OPEN.match(text):
        return True
    rest = " ".join(text[_LEAD_START.match(text).end() :].lower().split())  # pyright: ignore[reportOptionalMemberAccess] - the pattern matches any text
    words = (*_LEAD_WORDS, "oh", "ah", "well")
    return any(word.startswith(rest) for word in words) or rest in {"oh,", "ah,", "well,"}


def _offer_at(text: str) -> int | None:
    """Return where a closing offer sentence starts in `text`, or None when it ends otherwise."""
    *before, last = _LAST_SENTENCE.split(text.rstrip())
    if not before:  # an offer alone is the whole reply: keep it
        return None
    if not is_offer(last):
        return None
    return len(text.rstrip()) - len(last)


def is_offer(sentence: str) -> bool:
    """Whether `sentence`, as a whole, only offers more help or hopes it helped."""
    sentence = sentence.strip()
    return bool(sentence) and not _FACT.search(sentence) and bool(_OFFER.match(sentence))


def trimmed(reply: str) -> Trimmed:
    """Return `reply` without a leading interjection and a closing offer, saying what went."""
    start = lead_trimmed(reply)
    lead = reply[: len(reply) - len(start)] if start != reply else ""
    at = _offer_at(start)
    if at is None:
        return Trimmed(start, lead.strip())
    kept = start[:at].rstrip()
    return Trimmed(kept, lead.strip(), start[at:].strip())

"""What a look-up may not carry off this PC: the check every search query passes first (#162).

A search's query goes to the public engines behind SearXNG, which see and keep it. The model writes
it, so text from a page, a tool result or PC audio could have it put something private there:
the owner's details from the prompt, a token it saw. ADR 0009 accepted that channel until private
data came into the conversation; its amendment (2026-12-08) puts this check in its place.

- Always refused: text shaped like a secret (`looks_secret`: a key, a token, a password in an
  address, a long code, a card number). No search needs one.
- Refused while outside text is in the request or the conversation it remembers: an e-mail address,
  a phone number, an address on this PC or a private network, and the owner's own details as they
  set them (`[owner]`: name, birthday, about). The owner may search for any of these on purpose,
  so before outside text came in they go through.
- Refused after outside text too: a query that repeats `MIN_QUOTE` characters or more of a kept
  long-term memory word for word, unless the owner's own words of the request hold that run (they
  asked for it). The memories checked are the few that share the most words with the query.

The place of `time_now` and `weather` goes to a public weather service. It is checked too
(`check_place`), but not for the owner's details and memories: the town they live in stands in both.

Values are compared in the plain form of `jarvis.grounding`: case, accents and punctuation do not
hide one. Never a list of phrasings: the query's content is checked, not how it was asked.
"""

import ipaddress
import re
import unicodedata
from typing import TYPE_CHECKING

from jarvis.grounding import MIN_VALUE, RUN_WORDS, plain
from jarvis.longterm.store import looks_secret
from jarvis.operations import OperationRefusedError, current_request
from jarvis.web.guard import is_public

if TYPE_CHECKING:
    from collections.abc import Iterable

MIN_PHONE_DIGITS = 9
MIN_QUOTE = 20  # characters of a kept memory a query may not repeat, in plain form
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Digits with at most two spaces, dots, dashes or brackets between two of them, nine or more.
_DIGITS = re.compile(r"(?<![\w.])\+?\(?\d(?:[ .()-]{0,2}\d){8,15}(?![\w])")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.*\d)")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,8}[0-9A-Fa-f]{0,4}(?![\w:])")
_LOCAL_NAME = re.compile(
    r"(?<![\w.-])(?:localhost|[\w-]+(?:\.[\w-]+)*\.(?:local|lan|internal|home\.arpa))(?![\w-])",
    re.IGNORECASE,
)


def _shown(text: str) -> str:
    """Return `text` as a reader sees it, so look-alike forms hide nothing.

    Compatibility forms are made one (a full-width at sign or digit is the plain one) and format
    characters are dropped (a zero width space splits nothing).
    """
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf")


def _local_address(text: str) -> bool:
    """Whether `text` names this PC or a private network.

    By a local host name, or an IP address that is not a public one (`jarvis.web.guard.is_public`).
    """
    if _LOCAL_NAME.search(text):
        return True
    found = (*_IPV4.findall(text), *_IPV6.findall(text))
    return any(_is_address(address) and not is_public(address) for address in found)


def _is_address(text: str) -> bool:
    if text == "::":  # of C++, and of no address
        return False
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _phone(text: str) -> bool:
    """Whether `text` holds a phone number: nine to sixteen digits written as one.

    As a phone number is written: with a leading plus, a dash, dot or bracket, in one run, or in
    groups split by spaces that start with a trunk 0 ("020 7946 0958"). Numbers split by spaces
    alone and not starting with 0 are years, sizes and counts ("2024 2025 2026").
    """
    for found in _DIGITS.findall(text):
        if len(re.sub(r"\D", "", found)) < MIN_PHONE_DIGITS:
            continue
        if found.startswith(("+", "(", "0")) or any(c in found for c in ".-()") or " " not in found:
            return True
    return False


def _carries(query: str, value: str) -> bool:
    """Whether `query` holds `value` whole, or a run of `RUN_WORDS` of its words, in plain form."""
    wanted = plain(value)
    if len(wanted.strip()) < MIN_VALUE:
        return False
    asked = plain(query)
    if wanted in asked:
        return True
    words = wanted.split()
    return any(
        f" {' '.join(words[start : start + RUN_WORDS])} " in asked
        for start in range(len(words) - RUN_WORDS + 1)
    )


def quotes(query: str, kept: str, said: str = "") -> bool:
    """Whether `query` repeats `MIN_QUOTE` characters or more of `kept` word for word.

    In plain form, so case and punctuation hide nothing. A run that the owner's own words `said`
    also hold doesn't count.
    """
    asked, held, own = plain(query), plain(kept), plain(said)
    return any(
        (run := asked[start : start + MIN_QUOTE]) in held and run not in own
        for start in range(len(asked) - MIN_QUOTE + 1)
    )


def refusal(
    query: str,
    *,
    mine: Iterable[str],
    outside: bool,
    kept: Iterable[str] = (),
    said: str = "",
) -> str:
    """Return why `query` may not be sent to the search engines, or "" when it may.

    `mine` are the owner's own details as they set them; `outside` says outside text is in the
    request or the conversation it remembers; `kept` are long-term memories, and `said` the owner's
    own words of the request (`quotes`). The reason names the kind of text, never the text.
    """
    query = _shown(query)
    if looks_secret(query):
        return "it holds what looks like a key, a token, a password or a card number"
    if not outside:
        return ""
    checks: tuple[tuple[bool, str], ...] = (
        (bool(_EMAIL.search(query)), "it holds an e-mail address"),
        # Before phone numbers: an IP address's digits look like one.
        (_local_address(query), "it holds an address on this PC or a private network"),
        (_phone(query), "it holds a phone number"),
        (any(_carries(query, v) for v in mine if v), "it holds the owner's own details"),
        (any(quotes(query, text, said) for text in kept), "it quotes a kept memory"),
    )
    return next((why for found, why in checks if found), "")


def after_outside() -> bool:
    """Whether outside text may steer what is sent now.

    It may when it is in the request or the conversation it remembers, when the request itself was
    heard in PC audio, and outside any request.
    """
    request = current_request()
    return request is None or request.foreign or bool(request.outside)


def check_place(place: str) -> None:
    """Refuse a place that the weather service may not be sent.

    Raises:
        OperationRefusedError: `place` holds a secret, or after outside text an e-mail address, a
            phone number or a private address.
    """
    if why := refusal(place, mine=(), outside=after_outside()):
        msg = (
            f"the place was not looked up, because {why} and it would go to a public weather "
            "service. Use the name of a place alone"
        )
        raise OperationRefusedError(msg)

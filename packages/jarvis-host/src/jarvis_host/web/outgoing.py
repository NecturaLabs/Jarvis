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
from dataclasses import dataclass
from typing import Final

from jarvis import contract
from jarvis.grounding import plain
from jarvis.longterm.store import looks_secret
from jarvis.operations import OperationRefusedError, current_request
from jarvis.web.guard import is_public

NOT_SENT: Final = (
    "the search was not sent, because {why} and it would go to the public search engines. "
    "Search again without it"
)
_FACTS: Final = contract.WEB["outgoing"]
_SAID: Final[dict[str, str]] = contract.WEB["said"]["outgoing"]
MIN_PHONE_DIGITS: Final[int] = _FACTS["phone_digits"]["least"]
MAX_PHONE_DIGITS: Final[int] = _FACTS["phone_digits"]["most"]
THOUSANDS: Final = 3  # digits of a group in a large number
MIN_COLONS: Final = 2  # of an IPv6 address
MIN_VALUE: Final[int] = _FACTS["detail"]["characters"]  # in plain form; a shorter one is anywhere
RUN_WORDS: Final[int] = _FACTS["detail"]["words"]  # this many of its words in a row are it too
_LOCAL_NAMES: Final[list[str]] = _FACTS["local_names"]
# Characters of a kept memory a query may not repeat, in plain form.
MIN_QUOTE: Final[int] = _FACTS["quote_characters"]
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Digits with at most two spaces, dots, dashes or brackets between two of them.
_DIGITS = re.compile(
    r"(?<![\w.])\+?\(?\d(?:[ .()-]{0,2}\d)"
    rf"{{{MIN_PHONE_DIGITS - 1},{MAX_PHONE_DIGITS - 1}}}(?![\w])"
)
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6_RUN = re.compile(r"[\w:.]+")
_IPV6_ENDS = re.compile(r"[:._]|$")
_IPV6_LONGEST = 45  # characters, with an IPv4 address at its end
# Where addresses are given out. One in them is read whole; elsewhere its first group may be a word.
_IPV6_USED = tuple(map(ipaddress.IPv6Network, ("2000::/3", "64:ff9b::/96")))
# A phone number up to where it goes on: with a plus, a bracket or a trunk 0.
_DIALLED = re.compile(r"(?<![\w.])(?:\+|\(\d|0\d)[\d ().-]*\Z")
_LOCAL_NAME = re.compile(
    r"(?<![\w.-])(?:localhost|[\w-]+(?:\.[\w-]+)*\."
    rf"(?:{'|'.join(map(re.escape, _LOCAL_NAMES))}))(?![\w-])",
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
    return any(map(_private_ipv4, _IPV4.findall(text))) or any(
        map(_private_ipv6, _IPV6_RUN.findall(text))
    )


def _private_ipv4(text: str) -> bool:
    """Whether four numbers are a private address, also as `010.0.0.1`."""
    try:
        address = ipaddress.IPv4Address(
            ".".join(part.lstrip("0") or "0" for part in text.split("."))
        )
    except ValueError:
        return False
    return not is_public(str(address))


def _private_ipv6(run: str) -> bool:
    """Whether a run of words, colons and dots holds a private address.

    A word and a colon may stand before it (`ip:fe80::1`) and a colon behind it, as in a log.
    """
    if run.count(":") < MIN_COLONS:
        return False
    ends = [found.start() for found in _IPV6_ENDS.finditer(run)]
    after = 0
    for start in (0, *(end + 1 for end in ends)):
        if start < after:
            continue
        for end in reversed([e for e in ends if start < e <= start + _IPV6_LONGEST]):
            address = _ipv6(run[start:end])
            if address is None:
                continue
            if not is_public(str(address)):
                return True
            if any(address in network for network in _IPV6_USED):
                after = end
            break
    return False


def _ipv6(text: str) -> ipaddress.IPv6Address | None:
    try:
        address = ipaddress.IPv6Address(text)
    except ValueError:
        return None
    # `::add` and `::` are of C++ or CSS. Of the addresses that begin so, only `::1` is used.
    return None if int(address) >> 32 == 0 and int(address) != 1 else address


def _without_ipv4(text: str) -> str:
    """Return `text` without its IPv4 addresses, whose digits look like a phone number's.

    Four numbers with a leading 0, or behind the start of a phone number ("(030) 12.34.56.78"), are
    no address.
    """
    left, at = "", 0
    for found in _IPV4.finditer(text):
        left += text[at : found.start()]
        at = found.end()
        left += found[0] if _DIALLED.search(left) or not _is_ipv4(found[0]) else "\n"
    return left + text[at:]


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _phone(text: str) -> bool:
    """Whether `text` holds a phone number: nine to sixteen digits written as one.

    As a phone number is written: with a leading plus, a dash, dot or bracket, in one run, or in
    groups split by spaces that start with a trunk 0 ("020 7946 0958"). Numbers split by spaces
    alone and not starting with 0 are years, sizes and counts ("2024 2025 2026"). One of those may
    stand before a phone number ("port 80 4155550134").
    """
    return any(map(_dialled, _DIGITS.findall(_without_ipv4(text))))


def _dialled(number: str) -> bool:
    if number.startswith("+") or any(c in number for c in ".-()"):
        return True
    groups = number.split()
    if any(len(group) >= MIN_PHONE_DIGITS for group in groups):
        return True
    rests = (groups[start:] for start, group in enumerate(groups) if group.startswith("0"))
    # Groups of three behind another number are its thousands: "10 000 000 000".
    return any(
        len("".join(rest)) >= MIN_PHONE_DIGITS
        and (rest == groups or any(len(group) != THOUSANDS for group in rest))
        for rest in rests
    )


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


@dataclass(frozen=True, slots=True)
class Measure:
    """What a query is measured by.

    `outside` says outside text is in the request or the conversation it remembers; `mine` are the
    owner's own details as they set them, `kept` long-term memories, and `said` the owner's own
    words of the request (`quotes`).
    """

    outside: bool
    mine: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    said: str = ""


def refusal(query: str, by: Measure) -> str:
    """Return why `query` may not be sent to the search engines, or "" when it may.

    The reason names the kind of text, never the text.
    """
    query = _shown(query)
    if looks_secret(query):
        return _SAID["secret"]
    if not by.outside:
        return ""
    checks: tuple[tuple[bool, str], ...] = (
        (bool(_EMAIL.search(query)), "email"),
        (_local_address(query), "address"),
        (_phone(query), "phone"),
        (any(_carries(query, detail) for detail in by.mine if detail), "detail"),
        (any(quotes(query, text, by.said) for text in by.kept), "quote"),
    )
    return next((_SAID[why] for found, why in checks if found), "")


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
    if why := refusal(place, Measure(outside=after_outside())):
        raise OperationRefusedError(_SAID["place"].format(why=why))

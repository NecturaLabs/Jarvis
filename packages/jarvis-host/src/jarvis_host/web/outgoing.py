"""What a look-up may not carry off this PC: the check of every search and address first (#162).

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

An address the model names is checked too (`Addresses`), before `web_read`, the browser or a tool
that opens or downloads one reaches it, and one it types into a page's form. It may carry neither a
secret nor, after outside text, what a search may not, unless that very address was given: it stood
in the user's own words, in a search's results or in a page read in this conversation (`Given`).
Such a one tells a site only what it knows. One with anything added to it is the model's own.

Values are compared in the plain form of `jarvis.grounding`: case, accents and punctuation do not
hide one. Never a list of phrasings: the query's content is checked, not how it was asked.
"""

import hashlib
import ipaddress
import re
import threading
import unicodedata
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote, urlsplit

from jarvis import contract
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.grounding import MAX_KEPT, MIN_VALUE, RUN_WORDS, plain
from jarvis.longterm.store import looks_secret, luhn
from jarvis.operations import OperationRefusedError, current_request
from jarvis.redact import redact
from jarvis.web.guard import is_public
from jarvis.web.page import canonical, is_one_word, site_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from jarvis.operations import Operation
    from jarvis_host.web.found import Found

MIN_PHONE_DIGITS = 9
MIN_COLONS = 2  # of an IPv6 address
MIN_QUOTE = 20  # characters of a kept memory a query may not repeat, in plain form
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Digits with at most two spaces, dots, dashes or brackets between two of them, nine or more.
_DIGITS = re.compile(r"(?<![\w.])\+?\(?\d(?:[ .()-]{0,2}\d){8,15}(?![\w])")
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6_RUN = re.compile(r"[\w:.]+")
_IPV6_ENDS = re.compile(r"[:._]|$")
_IPV6_LONGEST = 45  # characters, with an IPv4 address at its end
# Where addresses are given out. One in them is read whole; elsewhere its first group may be a word.
_IPV6_USED = tuple(map(ipaddress.IPv6Network, ("2000::/3", "64:ff9b::/96", "::ffff:0:0/96")))
_LOCAL_NAME = re.compile(
    r"(?<![\w.-])(?:localhost|[\w-]+(?:\.[\w-]+)*\.(?:local|lan|internal|home\.arpa))(?![\w-])",
    re.IGNORECASE,
)
_KEY_LIKE = "it holds what looks like a key, a token, a password or a card number"
_TOO_LONG = "it is too long to be checked"


def _spans(spans: Iterable[str]) -> frozenset[str]:
    ends = [span.partition("-") for span in spans]
    return frozenset(
        chr(code)
        for first, _, last in ends
        for code in range(int(first, 16), int(last or first, 16) + 1)
    )


# What shows nothing though its category does not say so: a blank letter, a variation selector.
_UNSEEN: Final = _spans(contract.WEB["outgoing"]["unseen"])
_LINES: Final = "\t\n\r"


def _shown(text: str) -> tuple[str, ...]:
    """Return `text` as a reader sees it, so look-alike forms and unseen characters hide nothing.

    Compatibility forms are made one (a full-width at sign or digit is the plain one), and marks on
    a letter or digit are dropped. Format and control characters and those of `_UNSEEN` are dropped
    in one form and a space in the other: dropped they split no number, and as a space they glue
    none to a word. There a run of them and of blanks is one space, however wide. Both are checked.
    """
    dropped: list[str] = []
    spaced: list[str] = [""]
    for char in unicodedata.normalize("NFKC", text):
        category = unicodedata.category(char)
        unseen = char in _UNSEEN or (category in {"Cf", "Cc"} and char not in _LINES)
        if not unseen:
            if category in {"Mn", "Me"}:
                continue
            dropped.append(" " if char.isspace() and char not in _LINES else char)
        if not (unseen or char.isspace()):
            spaced.append(char)
        elif spaced[-1] != " ":
            spaced.append(" ")
    return tuple(dict.fromkeys(("".join(dropped), "".join(spaced))))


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
    forms = _shown(query)
    if any(map(looks_secret, forms)):
        return _KEY_LIKE
    return _private(forms, forms, mine=mine, kept=kept, said=said) if outside else ""


def _private(
    texts: Sequence[str],
    numbers: Sequence[str],
    *,
    mine: Iterable[str],
    kept: Iterable[str],
    said: str,
) -> str:
    """Return what private detail `texts` hold, or ""; phone numbers are looked for in `numbers`."""
    mine, kept = [value for value in mine if value], list(kept)
    checks: tuple[tuple[Callable[[str], object], Sequence[str], str], ...] = (
        (_EMAIL.search, texts, "it holds an e-mail address"),
        # Before phone numbers: an IP address's digits look like one.
        (_local_address, texts, "it holds an address on this PC or a private network"),
        (_phone, numbers, "it holds a phone number"),
        (lambda t: any(_carries(t, v) for v in mine), texts, "it holds the owner's own details"),
        (lambda t: any(quotes(t, k, said) for k in kept), texts, "it quotes a kept memory"),
    )
    return next((why for found, where, why in checks if any(map(found, where))), "")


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


# --- addresses ------------------------------------------------------------------------------

MAX_ADDRESS = 2000  # characters of the longest address that is remembered as given
MAX_SHOWN = 4000  # characters of the longest one nobody gave that is looked at, as `_shown` has it
_GIVEN = 500  # addresses remembered as given, the newest
_STRIPPED = 4  # characters of punctuation behind an address that may not be its own
_BEHIND = ".,;:!?)]}*_|~\\"
# An address in a text: with its scheme, or a host and what is asked of it.
_WRITTEN = re.compile(
    r"(?:https?://|(?<![\w.@/:-])(?:[\w-]+\.)+[\w-]+(?::\d+)?(?=[/?#]))[^\s<>\"'`]+", re.IGNORECASE
)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
# The same in words for a page's form, with every way to write one that a browser follows.
_DOTS = ".\u3002\uff0e\uff61"
_TYPED = re.compile(
    r"(?:https?:[/\\]*|[/\\]{2,}|"
    rf"(?<![\w{_DOTS}@/:-])(?:(?:[\w-]+[{_DOTS}])+[\w-]+|localhost)(?::\d+)?(?=[/?#\\]))"
    r"[^\s<>\"'`]+",
    re.IGNORECASE,
)
_TYPED_SCHEME = re.compile(r"(https?):[/\\]*", re.IGNORECASE)
_HOST_ENDS = re.compile(r"[/?#\\]")
_DROPPED_BY_BROWSERS = re.compile(r"[\t\r\n]")
_WORD = re.compile(r"[0-9A-Za-z]+")
_CHANGE = re.compile(r"(?<=[A-Za-z])[0-9]|(?<=[0-9])[A-Za-z]")
_UUID = re.compile(r"(?i)(?<![0-9a-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-z])")
# Letters and digits in one run: a key, as in `looks_secret`.
_LONG_CODE: Final[int] = contract.WEB["outgoing"]["long_code"]
# ... and in words that go from one to the other more than once, together.
_MIXED_CODE: Final[int] = contract.WEB["outgoing"]["mixed_code"]
_LOGIN = re.compile(r"[^:\n]*:[^\n]*@")  # a name and a password before the site
# A run of 32 as `looks_secret` takes it, slashes and hyphens too, which changes at every fourth
# character or more between letters and digits or from small letters to capitals: no words do.
_RUN = re.compile(rf"[0-9A-Za-z+/_=-]{{{_LONG_CODE},}}")
_TURN = re.compile(rf"{_CHANGE.pattern}|(?<=[a-z])[A-Z]")
_DENSE = 4
_CUT_OVER = 9  # parts of an address that may hold one key together
_CARD_RUN = re.compile(r"[0-9]+(?:[^0-9A-Za-z]{1,3}[0-9]+)*")
_CARD_GROUP = 4  # digits in each part of a card's number but the last; coordinates have fewer
_CARD_BEGINS = re.compile(r"[3-6]|2(?:2[2-9]|[3-6]|7[01]|720)")
_CARD_DIGITS = range(13, 20)
# A word of a path, and the date one may begin with: digits in such a word are part of a name.
_PATH_WORD = re.compile(r"[\w-]+")
# What follows the name of a package ("react@18.2.0"): not the site of an e-mail address.
_VERSION = re.compile(r"@\d+(?:\.\d+){1,2}(?![\w.-])")
_DIGIT_RUN = re.compile(r"\d+(?:-\d+)*")
_DATED = re.compile(r"(?:19|20)\d\d-(?:0[1-9]|1[0-2])(?![0-9])")
# The arguments of each tool that are an address or may hold one, for the audit log. A click's are
# the page it is on and where its link goes.
ADDRESS_ARGS: Final[dict[str, tuple[str, ...]]] = {
    "browser_act": ("text", "page", "goes_to"),
    "browser_open": ("url",),
    "media_download": ("url",),
    "open_url": ("url",),
    "see_pictures": ("url",),
    "watch_video": ("source",),
    "web_read": ("url",),
}
_MIXED_ARGS: Final = frozenset({"text", "source"})  # words, which may have an address in them
_NOT_KEPT: Final = "[an address with a secret in it]"


def _written(text: str) -> Iterator[list[str]]:
    """Yield each address in `text`, as the ways it may be meant.

    Whole, without the punctuation a sentence puts behind it, and with a scheme where it has none.
    """
    for found in _WRITTEN.finditer(text):
        address = found[0].partition("](")[0]  # Markdown whose words are the address too
        yield _ways(address, with_scheme=_SCHEME.match(address) is not None)


def _ways(address: str, *, with_scheme: bool) -> list[str]:
    ways = [address]
    while len(ways) <= _STRIPPED and ways[-1][-1:] in _BEHIND:
        ways.append(ways[-1][:-1])
    if with_scheme:
        return ways
    return [scheme + way for way in ways for scheme in ("https://", "http://")]


def _apart(text: str) -> tuple[str, list[list[str]]]:
    """Return words for a form without the addresses in them, and those, as each may be meant."""
    rest, addresses, at = "", list[list[str]](), 0
    for found in _TYPED.finditer(text):
        after = found[0].lstrip("/\\")
        scheme = _TYPED_SCHEME.match(after)
        after = after[scheme.end() if scheme is not None else 0 :]
        host = _HOST_ENDS.split(after, maxsplit=1)[0]
        address = re.sub(rf"[{_DOTS}]", ".", host) + after[len(host) :]
        if scheme is not None:
            address = f"{scheme[1]}://{address}"
        addresses.append(_ways(address, with_scheme=scheme is not None))
        rest, at = f"{rest}{text[at : found.start()]} ", found.end()
    return rest + text[at:], addresses


class Given:
    """The addresses that came from the user, a search or a page, as digests, the newest 500.

    Two spellings of one address are one (`canonical`), its fragment included.
    """

    def __init__(self) -> None:
        """Remember none."""
        super().__init__()
        self._seen: dict[str, None] = {}
        self._own: dict[str, None] = {}
        self._words = ""
        self._lock = threading.Lock()

    def add(self, *addresses: str) -> None:
        """Remember addresses, each as it was given."""
        digests = [digest for address in addresses if (digest := self._digest(address))]
        with self._lock:
            _keep(self._seen, digests)

    def read(self, *texts: str) -> None:
        """Remember the addresses written in texts."""
        written = (way for text in texts for ways in _written(text[:MAX_KEPT]) for way in ways)
        self.add(*(way for way in written if len(way) <= MAX_ADDRESS))

    def heard(self, words: str) -> None:
        """Take in the user's own words: the addresses in them, and what else they may repeat."""
        self.read(words)
        with self._lock:
            if words and words not in self._words:
                self._words = f"{self._words}\n{words}"[-MAX_KEPT:]

    def says(self, text: str) -> bool:
        """Whether the user said exactly `text`, on its own and not within a longer word."""
        with self._lock:
            words = self._words
        at = words.find(text)
        while at >= 0:
            around = words[at - 1 : at] + words[at + len(text) : at + len(text) + 1]
            if not any(map(str.isalnum, around)):
                return True
            at = words.find(text, at + 1)
        return False

    def named(self, address: str) -> None:
        """Note an address that the model put together and may open: a page there gives no other."""
        with self._lock:
            _keep(self._own, [_told(address)])

    def reached(self, address: str) -> None:
        """Remember where a page is, unless that is all the model's own words.

        The browser may write them another way (`_told`). Where a site sent it on is the site's.
        """
        with self._lock:
            own = _told(address) in self._own
        if not own:
            self.add(address)

    def __contains__(self, address: str) -> bool:
        """Whether this very address was given."""
        with self._lock:
            return self._digest(address) in self._seen

    def newest(self, most: int) -> list[str]:
        """Return the digests of the newest addresses, to keep with a chat."""
        with self._lock:
            return list(self._seen)[-most:]

    def restore(self, digests: Iterable[str]) -> None:
        """Take back what `newest` returned."""
        with self._lock:
            self._seen.update(dict.fromkeys(digests))

    def clear(self) -> None:
        """Forget them all."""
        with self._lock:
            self._seen.clear()
            self._own.clear()
            self._words = ""

    @staticmethod
    def _digest(address: str) -> str:
        if not is_one_word(address):
            return ""
        spelled = canonical(address, fragment=True).encode(errors="surrogatepass")
        return hashlib.sha256(spelled).hexdigest()[:32]


def _keep(kept: dict[str, None], new: Iterable[str]) -> None:
    """Put `new` at the end of `kept`, which holds the newest `_GIVEN`."""
    for one in new:
        kept.pop(one, None)
        kept[one] = None
    while len(kept) > _GIVEN:
        del kept[next(iter(kept))]


def _told(address: str) -> str:
    """Return what an address tells its site, in whatever spelling, or the site where nothing."""
    after = re.sub(r"^[^:/?#]*:?[/\\]*[^/?#\\]*", "", address, count=1)
    return plain(_decoded(after)).strip() or site_of(address)


def spelled(address: str) -> str:
    """Return a given address in its one spelling, so that how it was written tells nothing.

    A slash at the end of the path stays: it may be another page.
    """
    one = canonical(address, fragment=True)
    parts = urlsplit(one)
    if not urlsplit(address).path.endswith("/") or parts.path.endswith("/"):
        return one
    return parts._replace(path=f"{parts.path}/").geturl()


@dataclass(frozen=True, slots=True)
class _Carried:
    """What an address carries, decoded: `whole`, and its `values` with no parameter's name.

    `numbers` is where a phone number is looked for: in a word of the path with a letter in it or a
    date at its start ("article-1234567890") only in the digits that begin with 0.
    """

    whole: str
    values: str
    numbers: str


def _decoded(text: str) -> str:
    while (plainer := unquote(text)) != text:
        text = plainer
    return text


def _named(found: re.Match[str]) -> str:
    word = found[0]
    if not (any(map(str.isalpha, word)) or _DATED.match(word)):
        return word
    return "\n".join(("", *(run for run in _DIGIT_RUN.findall(word) if run[0] == "0"), ""))


def _carried(address: str) -> list[_Carried]:
    """Return what an address carries, in each form of `_shown`."""
    address = _DROPPED_BY_BROWSERS.sub("", address)
    try:
        parts = urlsplit(address)
        site, path, query, fragment = parts.netloc, parts.path, parts.query, parts.fragment
    except ValueError:
        site, path, query, fragment = "", "", address, ""
    asked = [one.partition("=") for one in query.replace("+", " ").split("&")]
    values = [site, path, *(value or name for name, _, value in asked), fragment]
    forms = {
        shown: None
        for gap in (0, -1)
        for shown in [tuple(_decoded(_shown(_decoded(v))[gap]) for v in (address, *values))]
    }
    return [
        _Carried(
            whole,
            "\n".join((host, road, *rest)),
            "\n".join((host.replace(".", "\n"), _PATH_WORD.sub(_named, road), *rest)),
        )
        for whole, host, road, *rest in forms
    ]


def _code(text: str) -> bool:
    """Whether an address holds a long key or code, and not only words, dates and numbers.

    `looks_secret` takes 32 letters, digits, slashes and hyphens for one, which most paths are.
    """
    words = _WORD.findall(text)
    mixed = [(word, len(_CHANGE.findall(word))) for word in words]
    return (
        any(changes and len(word) >= _LONG_CODE for word, changes in mixed)
        or sum(len(word) for word, changes in mixed if changes > 1) >= _MIXED_CODE
        or any(len(_TURN.findall(run)) * _DENSE >= len(run) for run in _RUN.findall(text))
        or _UUID.search(text) is not None
    )


def _card(text: str) -> bool:
    """Whether numbers that follow each other are a card's, one or several of them joined."""
    for run in _CARD_RUN.findall(text):
        groups = _WORD.findall(run)
        for start in range(len(groups)):
            number = ""
            for group in groups[start:]:
                number += group
                if len(number) >= _CARD_DIGITS.stop:
                    break
                if len(number) in _CARD_DIGITS and _CARD_BEGINS.match(number) and luhn(number):
                    return True
                if len(group) < _CARD_GROUP:
                    break
    return False


def _secret(carried: _Carried) -> bool:
    """Whether an address holds a secret, also one cut over several of its parts."""
    if (
        redact(carried.whole) != carried.whole
        or _LOGIN.match(carried.values)
        or _code(carried.whole)
        or _card(carried.values)
    ):
        return True
    # A small word between two halves is no part of a key.
    cut = [p for p in re.split(r"[^\w-]+", carried.values) if not re.fullmatch(r"[a-z]*", p)]
    joined = ("".join(cut[start : start + _CUT_OVER]) for start in range(len(cut) - 1))
    return any(redact(text) != text for text in joined)


def _long(carried: _Carried) -> bool:
    return len(carried.whole) > MAX_SHOWN


def _holds_key(text: str) -> bool:
    return any(map(looks_secret, _shown(text)))


def _unsaid(text: str, says: Callable[[str], bool]) -> str:
    """Return `text` without the keys and numbers in it that the user said exactly so."""
    words = [found.span() for found in re.finditer(r"\S+", text)]
    for many in range(min(_CUT_OVER, len(words)), 0, -1):
        for first in range(len(words) - many + 1):
            start, end = words[first][0], words[first + many - 1][1]
            part = text[start:end]
            if says(part) and _holds_key(part):
                text = f"{text[:start]}{' ' * len(part)}{text[end:]}"
    return text


def address_refusal(
    address: str,
    *,
    mine: Iterable[str],
    outside: bool,
    kept: Callable[[str], Iterable[str]] = lambda _text: (),
    said: str = "",
) -> str:
    """Return why an address nobody gave may not be opened, or "" when it may; see `refusal`.

    `kept` returns the long-term memories closest to a text.
    """
    carried = _carried(address)
    if any(map(_long, carried)):
        return _TOO_LONG
    if any(map(_secret, carried)):
        return _KEY_LIKE
    if not outside:
        return ""
    texts = [_VERSION.sub(" ", f"{one.whole}\n{one.values}") for one in carried]
    numbers = [one.numbers for one in carried]
    return _private(texts, numbers, mine=mine, kept=kept(texts[0]), said=said)


class Addresses:
    """Checks the addresses the model names in one conversation, whose look-ups `found` keeps."""

    def __init__(
        self,
        found: Found,
        mine: Callable[[], Iterable[str]],
        kept: Callable[[str], Iterable[str]],
    ) -> None:
        """Compare with the owner's details `mine` and the memories `kept` finds for a text."""
        super().__init__()
        self._found = found
        self._mine = mine
        self._kept = kept

    def heard(self, words: str) -> None:
        """Remember the user's own words, also where the request names no address."""
        self._found.given.heard(words)

    def shown(self, address: str, *texts: str) -> None:
        """Remember where a web page is, and the addresses in its texts."""
        self._found.given.reached(address)
        self._found.given.read(*texts)

    def linked(self, address: str) -> None:
        """Remember where a link of a web page goes."""
        self._found.given.add(address)

    def _said(self) -> str:
        """Return the user's own words of the request, remembered from now on.

        A request set for later has none: the model wrote it.
        """
        request = current_request()
        said = request.words if request is not None and not request.scheduled else ""
        self.heard(said)
        return said

    def why(self, address: str) -> str:
        """Return why `address` may not be opened, or "" when it may."""
        said = self._said()
        if self._found.was_given(address):
            return ""
        outside = after_outside()
        if not (
            why := address_refusal(
                address, mine=self._mine(), outside=outside, kept=self._kept, said=said
            )
        ):
            self._found.given.named(address)
        return why

    def check(self, address: str) -> str:
        """Return the address to open for `address`: a given one in its one spelling (`spelled`).

        Raises:
            OperationRefusedError: it holds a secret, or private details after outside text.
        """
        if why := self.why(address):
            msg = (
                f"the address was not opened, because {why} and it did not come, exactly so, from "
                "the owner, a search or a page read here"
            )
            raise OperationRefusedError(msg)
        return spelled(address) if self._found.was_given(address) else address

    def _refused(self, ways: Sequence[str]) -> str:
        """Return why an address in a text may not go out, unless one way to mean it was given."""
        whys = [self.why(way) for way in ways]
        return whys[0] if all(whys) else ""

    def check_typed(self, text: str) -> None:
        """Refuse words for a page's form that hold what may not go out.

        An address in them that `check` refuses, or a key, a token, a password or a card number,
        unless the user said exactly that in this conversation.

        Raises:
            OperationRefusedError: they hold one.
        """
        rest, addresses = _apart(text)
        for ways in addresses:
            if why := self._refused(ways):
                msg = (
                    f"nothing was typed, because of an address in it: {why} and it did not come, "
                    "exactly so, from the owner, a search or a page read here"
                )
                raise OperationRefusedError(msg)
        self._said()
        if _holds_key(rest) and _holds_key(_unsaid(rest, self._found.given.says)):
            msg = (
                f"nothing was typed, because {_KEY_LIKE} and the owner did not say it, exactly "
                "so, in this conversation"
            )
            raise OperationRefusedError(msg)

    def hides(self, text: str, *, whole: bool) -> bool:
        """Whether the audit log keeps `text` as a digest: it is or has an address with a secret.

        One that is refused counts too. With `whole` the text itself is an address.
        """
        if whole:
            return _exposes(text) or bool(self.why(text))
        rest, addresses = _apart(text)
        return _holds_key(rest) or any(
            _exposes(ways[0]) or self._refused(ways) for ways in addresses
        )

    def withheld(self, op: Operation) -> Operation:
        """Return `op` so that no address the audit log may not show gets into it."""
        if (keys := ADDRESS_ARGS.get(op.name)) is None:
            return op
        return replace(
            op,
            withheld=lambda args: [
                key
                for key in keys
                if (text := str(args.get(key) or ""))
                and self.hides(text, whole=key not in _MIXED_ARGS)
            ],
            kept_text=masked,
        )


def _exposes(address: str) -> bool:
    return any(_long(one) or _secret(one) for one in _carried(address))


def masked(text: str) -> str:
    """Return a result's text as the audit log keeps it: no address with a secret in it."""
    text = text[: MAX_AUDIT_TEXT + MAX_ADDRESS]
    return _WRITTEN.sub(lambda found: _NOT_KEPT if _exposes(found[0]) else found[0], text)

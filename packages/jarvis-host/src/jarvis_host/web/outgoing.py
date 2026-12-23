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
from jarvis.grounding import plain
from jarvis.longterm.store import looks_secret, luhn
from jarvis.operations import OperationRefusedError, current_request
from jarvis.redact import redact
from jarvis.web.guard import is_public
from jarvis.web.page import canonical, is_one_word

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from jarvis.operations import Operation
    from jarvis_host.web.found import Found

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


def _spans(spans: Iterable[str]) -> frozenset[str]:
    ends = [span.partition("-") for span in spans]
    return frozenset(
        chr(code)
        for first, _, last in ends
        for code in range(int(first, 16), int(last or first, 16) + 1)
    )


# What shows nothing though its category does not say so: a blank letter, a variation selector.
_UNSEEN: Final = _spans(_FACTS["unseen"])
_LINES: Final = "\t\n\r"


def _shown(text: str) -> tuple[str, ...]:
    """Return `text` as a reader sees it, so look-alike forms and unseen characters hide nothing.

    Compatibility forms are made one (a full-width at sign or digit is the plain one). Format and
    control characters and those of `_UNSEEN` are dropped in one form and a space in the other:
    dropped they split no number, and as a space they glue none to a word. Both are checked.
    """
    kept: tuple[list[str], list[str]] = ([], [])
    for char in unicodedata.normalize("NFKC", text):
        seen = char
        if char not in _LINES:
            if char in _UNSEEN or unicodedata.category(char) in {"Cf", "Cc"}:
                kept[1].append(" ")
                continue
            if char.isspace():
                seen = " "
        for form in kept:
            form.append(seen)
    return tuple(dict.fromkeys("".join(form) for form in kept))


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
        return _SAID["secret"]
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
        (_EMAIL.search, texts, "email"),
        (_local_address, texts, "address"),
        (_phone, numbers, "phone"),
        (lambda t: any(_carries(t, v) for v in mine), texts, "detail"),
        (lambda t: any(quotes(t, k, said) for k in kept), texts, "quote"),
    )
    return next((_SAID[why] for found, where, why in checks if any(map(found, where))), "")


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
        raise OperationRefusedError(_SAID["place"].format(why=why))


# --- addresses ------------------------------------------------------------------------------

# Characters of the longest address that is remembered as given, and how many are, the newest.
MAX_ADDRESS: Final[int] = _FACTS["given"]["characters"]
_GIVEN: Final[int] = _FACTS["given"]["kept"]
_READ: Final[int] = _FACTS["given"]["text"]  # characters of a text whose addresses are
_STRIPPED = 4  # characters of punctuation behind an address that may not be its own
_BEHIND = ".,;:!?)]}*_|~\\"
# An address in a text: with its scheme, or a host and what is asked of it.
_WRITTEN = re.compile(
    r"(?:https?://|(?<![\w.@/:-])(?:[\w-]+\.)+[\w-]+(?::\d+)?(?=[/?#]))[^\s<>\"'`]+", re.IGNORECASE
)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_DROPPED_BY_BROWSERS = re.compile(r"[\t\r\n]")
_WORD = re.compile(r"[0-9A-Za-z]+")
_CHANGE = re.compile(r"(?<=[A-Za-z])[0-9]|(?<=[0-9])[A-Za-z]")
_UUID = re.compile(r"(?i)(?<![0-9a-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-z])")
# Letters and digits in one run: a key, as in `looks_secret`.
_LONG_CODE: Final[int] = _FACTS["long_code"]
# ... and in words that go from one to the other more than once, together.
_MIXED_CODE: Final[int] = _FACTS["mixed_code"]
_LOGIN = re.compile(r"[^:\n]*:[^\n]*@")  # a name and a password before the site
# A run of 32 as `looks_secret` takes it, slashes and hyphens too, which changes at every fourth
# character or more between letters and digits or from small letters to capitals: no words do.
_RUN = re.compile(rf"[0-9A-Za-z+/_=-]{{{_LONG_CODE},}}")
_TURN = re.compile(rf"{_CHANGE.pattern}|(?<=[a-z])[A-Z]")
_DENSE = 4
_CARD_RUN = re.compile(r"[0-9]+(?:[^0-9A-Za-z]{1,3}[0-9]+)*")
_CARD_GROUP = 4  # digits in each part of a card's number but the last; coordinates have fewer
_CARD_BEGINS = re.compile(r"[3-6]|2(?:2[2-9]|[3-6]|7[01]|720)")
_CARD_DIGITS = range(13, 20)
# A word of a path, and the date one may begin with: digits in such a word are part of a name.
_PATH_WORD = re.compile(r"[\w-]+")
# What follows the name of a package ("react@18.2.0"): not the site of an e-mail address.
_VERSION = re.compile(r"@\d+(?:\.\d+){1,2}(?![\w.-])")
_DATED = re.compile(r"(?:19|20)\d\d-(?:0[1-9]|1[0-2])(?![0-9])")
# The argument of each tool that may hold an address, for the audit log.
ADDRESS_ARGS: Final[dict[str, str]] = _FACTS["address_args"]


def _written(text: str) -> Iterator[list[str]]:
    """Yield each address in `text`, as the ways it may be meant.

    Whole, without the punctuation a sentence puts behind it, and with a scheme where it has none.
    """
    for found in _WRITTEN.finditer(text):
        address = found[0].partition("](")[0]  # Markdown whose words are the address too
        ways = [address]
        while len(ways) <= _STRIPPED and ways[-1][-1:] in _BEHIND:
            ways.append(ways[-1][:-1])
        yield (
            ways
            if _SCHEME.match(address)
            else [scheme + way for way in ways for scheme in ("https://", "http://")]
        )


class Given:
    """The addresses that came from the user, a search or a page, as digests, the newest 500.

    Two spellings of one address are one (`canonical`), its fragment included.
    """

    def __init__(self) -> None:
        """Remember none."""
        super().__init__()
        self._seen: dict[str, None] = {}
        self._lock = threading.Lock()

    def add(self, *addresses: str) -> None:
        """Remember addresses, each as it was given."""
        digests = [digest for address in addresses if (digest := self._digest(address))]
        with self._lock:
            for digest in digests:
                self._seen.pop(digest, None)
                self._seen[digest] = None
            while len(self._seen) > _GIVEN:
                del self._seen[next(iter(self._seen))]

    def read(self, *texts: str) -> None:
        """Remember the addresses written in texts."""
        written = (way for text in texts for ways in _written(text[:_READ]) for way in ways)
        self.add(*(way for way in written if len(way) <= MAX_ADDRESS))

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

    @staticmethod
    def _digest(address: str) -> str:
        if not is_one_word(address):
            return ""
        spelled = canonical(address, fragment=True).encode(errors="surrogatepass")
        return hashlib.sha256(spelled).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class _Carried:
    """What an address carries, decoded: `whole`, and its `values` with no parameter's name.

    `numbers` is where a phone number is looked for: not in a word of the path with a letter in it
    or a date at its start ("article-1234567890").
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
    return "\n" if any(map(str.isalpha, word)) or _DATED.match(word) else word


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
    joined = ("".join(cut[start:]) for start in range(len(cut) - 1))
    return any(redact(text) != text for text in joined)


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
    if any(map(_secret, carried)):
        return _SAID["secret"]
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

    def shown(self, address: str, *texts: str) -> None:
        """Remember where a web page or a link of it is, and the addresses in the page's texts."""
        self._found.given.add(address)
        self._found.given.read(*texts)

    def why(self, address: str) -> str:
        """Return why `address` may not be opened, or "" when it may.

        The user's own words of the request give addresses. A request set for later has none: the
        model wrote it.
        """
        request = current_request()
        said = request.words if request is not None and not request.scheduled else ""
        self._found.given.read(said)
        if self._found.was_given(address):
            return ""
        outside = after_outside()
        return address_refusal(
            address, mine=self._mine(), outside=outside, kept=self._kept, said=said
        )

    def check(self, address: str) -> None:
        """Refuse an address the model put together that carries what may not leave.

        Raises:
            OperationRefusedError: it holds a secret, or private details after outside text.
        """
        if why := self.why(address):
            raise OperationRefusedError(_SAID["opened"].format(why=why))

    def _refused(self, ways: Sequence[str]) -> str:
        """Return why an address in a text may not go out, unless one way to mean it was given."""
        whys = [self.why(way) for way in ways]
        return whys[0] if all(whys) else ""

    def check_typed(self, text: str) -> None:
        """Refuse words for a page's form that hold an address `check` refuses.

        Raises:
            OperationRefusedError: one of the addresses in them may not go out.
        """
        for ways in _written(text):
            if why := self._refused(ways):
                raise OperationRefusedError(_SAID["typed"].format(why=why))

    def hides(self, text: str, *, whole: bool) -> bool:
        """Whether the audit log keeps `text` as a digest: it is or has an address with a secret.

        One that is refused counts too. With `whole` the text itself is an address.
        """
        found = [[text]] if whole else []
        return any(
            any(map(_secret, _carried(ways[0]))) or self._refused(ways)
            for ways in (*found, *_written(text))
        )

    def withheld(self, op: Operation) -> Operation:
        """Return `op` so that no address the audit log may not show gets into it."""
        if (key := ADDRESS_ARGS.get(op.name)) is None:
            return op
        return replace(
            op,
            withheld=lambda args: (
                (key,) if self.hides(str(args.get(key) or ""), whole=key == "url") else ()
            ),
        )

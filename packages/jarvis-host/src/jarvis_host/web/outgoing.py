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
that opens or downloads one reaches it. It may carry no secret, unless that very address was given:
it stood in the user's own words, in a search's results, in a page or preview, in a file or in what
a command printed in this conversation (`Given`). Such a one tells a site only what it knows. One
with anything added to it is the model's own. An address on this PC is never refused. That no
address holds the user's personal details is an instruction to the model, and no check.

Values are compared in the plain form of `jarvis.grounding`: case, accents and punctuation do not
hide one. Never a list of phrasings: the query's content is checked, not how it was asked.
"""

import bisect
import hashlib
import ipaddress
import itertools
import re
import threading
import unicodedata
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from jarvis import contract
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.grounding import MAX_KEPT, MIN_VALUE, RUN_WORDS, plain
from jarvis.longterm.store import looks_secret, luhn
from jarvis.operations import OperationRefusedError, current_request
from jarvis.redact import redact
from jarvis.web.guard import is_public
from jarvis.web.page import canonical, is_one_word

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from jarvis.operations import Operation
    from jarvis_host.web.found import Found

_RULES: Final = contract.WEB["outgoing"]  # `cli-rs/outgoing` holds a look-up to the same ones
_SAID: Final[dict[str, str]] = _RULES["said"]
_KEY_LIKE = _SAID["secret"]
_TOO_LONG = _SAID["long"]
_PHONE: Final[dict[str, int]] = _RULES["phone_digits"]
_LOCAL_NAMES: Final[list[str]] = _RULES["local_names"]
MIN_COLONS = 2  # of an IPv6 address
MIN_QUOTE: Final[int] = _RULES["quote_characters"]  # of a kept memory, in plain form
# Characters of the longest text that is looked at, as `_shown` has it.
MAX_SHOWN: Final[int] = _RULES["shown_characters"]
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Digits with at most two spaces, dots, dashes or brackets between two of them, nine or more.
_DIGITS = re.compile(
    rf"(?<![\w.])\+?\(?\d(?:[ .()-]{{0,2}}\d){{{_PHONE['least'] - 1},{_PHONE['most'] - 1}}}(?![\w])"
)
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6_RUN = re.compile(r"[\w:.]+")
_IPV6_ENDS = re.compile(r"[:._]|$")
_IPV6_LONGEST = 45  # characters, with an IPv4 address at its end
# Where addresses are given out. One in them is read whole; elsewhere its first group may be a word.
_IPV6_USED = tuple(map(ipaddress.IPv6Network, ("2000::/3", "64:ff9b::/96", "::ffff:0:0/96")))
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
_UNSEEN: Final = _spans(_RULES["unseen"])
_LINES: Final = "\t\n\r"
# Letters of other scripts, each with the Latin one it looks like.
_ALIKE: Final = str.maketrans(*_RULES["look_alikes"])
_LATIN = re.compile(r"[A-Za-z]")
_RUN_OF_WORD = re.compile(r"\w+")
# The full stop of Chinese and Japanese, which a browser takes for a dot.
_FULL_STOP = re.compile(r"(?<=\w)\u3002(?=\w)")
_HYPHEN: Final = "\u2010"  # also what NFKC makes of the one that keeps a line together
_DASHES: Final = str.maketrans(dict.fromkeys("\u2012\u2013\u2014\u2212", "-"))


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
    ways = ("".join(way).replace(_HYPHEN, "-") for way in (dropped, spaced))
    return tuple(dict.fromkeys(ways))


def _forms(text: str) -> tuple[str, ...]:
    """Return each form of `_shown`, and those behind its percent signs.

    A reader undoes them, so a key written as `%67hp…` is one.
    """
    found: dict[str, None] = {}
    left = [text]
    while left:
        for form in _shown(left.pop()):
            if form not in found:
                found[form] = None
                left.append(_decoded(form))
    return tuple(found)


def _alike(text: str) -> str:
    """Return `text` with the letters that look Latin as Latin ones, in each word that has any.

    A word all of another script is one of that script.
    """

    def latin(word: re.Match[str]) -> str:
        return word[0].translate(_ALIKE) if _LATIN.search(word[0]) else word[0]

    return _FULL_STOP.sub(".", _RUN_OF_WORD.sub(latin, text))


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
    alone and not starting with 0 are years, sizes and counts ("2024 2025 2026"). With the longer
    dashes it has to start with a plus or a 0: ranges of years and prices are written with them.
    """
    for found in _DIGITS.findall(text):
        if len(re.sub(r"\D", "", found)) < _PHONE["least"]:
            continue
        if found.startswith(("+", "(", "0")) or any(c in found for c in ".-()") or " " not in found:
            return True
    dashed = text.translate(_DASHES)
    return dashed != text and any(
        found.lstrip("(").startswith(("+", "0")) for found in _DIGITS.findall(dashed)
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
    if len(query) > MAX_SHOWN:
        return _TOO_LONG
    forms = _forms(query)
    if any(len(form) > MAX_SHOWN for form in forms):
        return _TOO_LONG
    alike = tuple(dict.fromkeys((*forms, *map(_alike, forms))))
    if any(_holds_secret(form) for form in alike):
        return _KEY_LIKE
    if not outside:
        return ""
    mine, kept = [value for value in mine if value], list(kept)
    checks: tuple[tuple[Callable[[str], object], tuple[str, ...], str], ...] = (
        (_EMAIL.search, alike, _SAID["email"]),
        # Before phone numbers: an IP address's digits look like one.
        (_local_address, alike, _SAID["address"]),
        (_phone, forms, _SAID["phone"]),
        (lambda form: any(_carries(form, v) for v in mine), alike, _SAID["detail"]),
        (lambda form: any(quotes(form, k, said) for k in kept), alike, _SAID["quote"]),
    )
    return next((why for found, ways, why in checks if any(map(found, ways))), "")


def search_refused(why: str) -> str:
    """Return what the model is told of a search that was not sent."""
    return _SAID["search"].format(why=why)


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

# Characters of the longest address that is remembered as given.
MAX_ADDRESS: Final[int] = _RULES["given"]["characters"]
MAX_GIVEN: Final[int] = _RULES["given"]["kept"]  # addresses remembered as given, the newest
_READ: Final[int] = _RULES["given"]["text"]  # characters of a text whose addresses are given
_STRIPPED = 4  # characters of punctuation behind an address that may not be its own
_BEHIND = ".,;:!?)]}*_|~\\"
# An address in a text: with its scheme, or a host and what is asked of it.
_WRITTEN = re.compile(
    r"(?:https?://|(?<![\w.@/:-])(?:[\w-]+\.)+[\w-]+(?::\d+)?(?=[/?#]))[^\s<>\"'`]+", re.IGNORECASE
)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_DROPPED_BY_BROWSERS = re.compile(r"[\t\r\n]")
# On this PC, however a browser or `urlsplit` reads it: a name and a password may stand before it.
_ON_THIS_PC = re.compile(
    r"https?://(?:[^/?#@\\\s]*@)?(?:(?:[a-z0-9-]+\.)*localhost|127(?:\.[0-9]{1,3}){3}|\[::1\])"
    r"(?::[0-9]+)?(?=[/?#]|$)",
    re.IGNORECASE,
)
_WORD = re.compile(r"[0-9A-Za-z]+")
# A part of a path that is a commit or a checksum, and nothing else.
_CHECKSUM = re.compile(r"(?i)(?<=[^/]/)(?:[0-9a-f]{40}|[0-9a-f]{64})(?=/|$)")
_CHANGE = re.compile(r"(?<=[A-Za-z])[0-9]|(?<=[0-9])[A-Za-z]")
_UUID = re.compile(r"(?ai)(?<![0-9a-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-z])")
# Letters and digits in one run: a key, as in `looks_secret`.
_LONG_CODE: Final[int] = _RULES["long_code"]
# ... and in words that go from one to the other more than once, together.
_MIXED_CODE: Final[int] = _RULES["mixed_code"]
_LOGIN = re.compile(r"[^:\n]*:[^\n]*@")  # a name and a password before the site
# A run of 32 as `looks_secret` takes it, slashes and hyphens too, which changes at every fourth
# character or more between letters and digits or from small letters to capitals: no words do.
_RUN = re.compile(rf"[0-9A-Za-z+/_=-]{{{_LONG_CODE},}}")
_TURN = re.compile(rf"{_CHANGE.pattern}|(?<=[a-z])[A-Z]")
_DENSE = 4
_CUT_OVER: Final[int] = _RULES["parts"]  # parts of an address that may hold one key together
_CARD_RUN = re.compile(r"[0-9]+(?:[^0-9]{1,8}[0-9]+)*")
_NUMBER = re.compile(r"[0-9]+")
# Digits in each part of a card's number but the last, unless each has as many as the first. The
# parts of coordinates and dates are neither.
_CARD_GROUP = 4
_CARD_BEGINS = re.compile(r"[3-6]|2(?:2[2-9]|[3-6]|7[01]|720)")
_CARD_DIGITS = range(13, 20)
_CARD_SHAPES: Final = [
    [int(size) for size in shape.split()] for shape in contract.MEMORY["secret"]["card_groups"]
]
# A card's groups in a query, with a sign between two: "4111.1111.1111.1111". A comma is of a list.
_SIGNED_RUN = re.compile(r"[0-9]+(?: ?(?:[^\w\s,;]|_){1,3} ?[0-9]+)*")
# A known key's beginning, with the words behind it as in "sk-proj-", and an AWS key's.
_KEY_BEGINS = re.compile(
    r"(?:sk-|(?i:gh[pousr]_|github_pat_|xox[abprs]-))(?:[a-z]+[0-9]{0,2}[_-])*"
)
_KEY_ID = re.compile(r"AKIA([0-9A-Z]{16})")
_PIECE = re.compile(r"[0-9A-Za-z_-]+")
_PLAIN_WORD = re.compile(r"[A-Z]?[a-z]{3,}|[A-Z]{4,}")  # "learn" behind "sk-"
_KEY_CODE = 20  # characters of a key's code that are looked at
# ... and how often they change at least, as in `_TURN`: more behind "sk-", which names things too.
_KEY_TURNS: Final = {"s": 5}
_FEWEST_TURNS = 3
_SLACK_DIGITS = 8  # how a Slack token goes on
# The most characters of an address as written: each shown one may take twelve.
_MOST_WRITTEN = 12 * MAX_SHOWN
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
        ways = [found[0].partition("](")[0]]  # Markdown whose words are the address too
        while len(ways) <= _STRIPPED and ways[-1][-1:] in _BEHIND:
            ways.append(ways[-1][:-1])
        if _SCHEME.match(ways[0]) is None:
            ways = [scheme + way for way in ways for scheme in ("https://", "http://")]
        yield ways


class Given:
    """The addresses this conversation was given, not by the model, as digests, the newest 500.

    Two spellings of one address are one (`canonical`), its fragment included.
    """

    def __init__(self) -> None:
        """Remember none."""
        super().__init__()
        self._seen: dict[str, None] = {}
        self._words = ""  # the user's own
        self.web = False  # whether text of the web is in the conversation
        # What was added since the Rust program was told, where it keeps them too (`rustanswers`).
        self.new: dict[str, None] | None = None
        self._lock = threading.Lock()

    def add(self, *addresses: str) -> None:
        """Remember addresses, each as it was given."""
        digests = [digest for address in addresses if (digest := self._digest(address))]
        with self._lock:
            for digest in digests:
                self._seen.pop(digest, None)
                self._seen[digest] = None
                if self.new is not None:
                    self.new.pop(digest, None)
                    self.new[digest] = None
            while len(self._seen) > MAX_GIVEN:
                del self._seen[next(iter(self._seen))]

    def read(self, *texts: str) -> None:
        """Remember the addresses written in texts."""
        written = (way for text in texts for ways in _written(text[:_READ]) for way in ways)
        self.add(*(way for way in written if len(way) <= MAX_ADDRESS))

    def from_web(self, *texts: str) -> None:
        """Remember the addresses in what a search or a page said."""
        self.web = True
        self.read(*texts)

    def from_work(self, text: str) -> None:
        """Remember the addresses in what a file, a command or a preview showed.

        Only while no text of the web is in the conversation: a page could have the model write an
        address there and read it back.
        """
        if not self.web:
            self.read(text)

    def heard(self, words: str) -> None:
        """Remember the user's own words, and the addresses in them."""
        self.read(words)
        self.keep(words)

    def keep(self, words: str) -> None:
        """Remember the user's own words alone, where the Rust program reads the addresses."""
        with self._lock:
            if words and words not in self._words:
                self._words = f"{self._words}\n{words}"[-MAX_KEPT:]

    def says(self, text: str) -> bool:
        """Whether the user wrote exactly `text`, on its own and not within a longer word."""
        with self._lock:
            words = self._words
        at = words.find(text)
        while at >= 0:
            around = words[at - 1 : at] + words[at + len(text) : at + len(text) + 1]
            if not any(map(str.isalnum, around)):
                return True
            at = words.find(text, at + 1)
        return False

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

    def replace(self, digests: Iterable[str], *, web: bool) -> None:
        """Take what the Rust program keeps in the place of these, and what it was not told yet."""
        with self._lock:
            self._seen = dict.fromkeys((*digests, *(self.new or ())))
            self.web = self.web or web

    def news(self) -> list[str]:
        """Return the digests the Rust program was not told of yet, as it is told of them now."""
        with self._lock:
            news, self.new = self.new or {}, {}
        return list(news)

    def unsaid(self, digests: Iterable[str]) -> None:
        """Have the Rust program told these again, before what came since."""
        with self._lock:
            self.new = dict.fromkeys((*digests, *(self.new or ())))

    def clear(self) -> None:
        """Forget them all."""
        with self._lock:
            self._seen.clear()
            self._words = ""
            self.web = False
            if self.new is not None:
                self.new.clear()

    @staticmethod
    def _digest(address: str) -> str:
        if not is_one_word(address):
            return ""
        spelled = canonical(address, fragment=True).encode(errors="surrogatepass")
        return hashlib.sha256(spelled).hexdigest()[:32]


def spelled(address: str) -> str:
    """Return a given address in its one spelling, so that how it was written tells nothing.

    A slash at the end of the path stays: it may be another page.
    """
    one = canonical(address, fragment=True)
    try:
        asked, parts = urlsplit(address), urlsplit(one)
    except ValueError:  # nothing opens it
        return one
    if not asked.path.endswith("/") or parts.path.endswith("/"):
        return one
    return parts._replace(path=f"{parts.path}/").geturl()


@dataclass(frozen=True, slots=True)
class _Carried:
    """What an address carries, decoded: `whole`, and its `values` with no parameter's name."""

    whole: str
    values: str


_HEX: Final = frozenset(b"0123456789abcdefABCDEF")


def _decoded(text: str) -> str:
    """Return `text` with its percent codes undone until none is left, in one pass."""
    if "%" not in text:
        return text
    out = bytearray()
    for byte in text.encode(errors="surrogatepass"):
        out.append(byte)
        # What was undone may end another code.
        while out[-3:-2] == b"%" and out[-2] in _HEX and out[-1] in _HEX:
            out[-3:] = (int(out[-2:], 16),)
    return out.decode(errors="replace")


def _carried(address: str) -> list[_Carried]:
    """Return what an address carries, in each form of `_shown`."""
    address = _DROPPED_BY_BROWSERS.sub("", address)
    path_ends = min((at for mark in "?#" if (at := address.find(mark)) >= 0), default=len(address))
    address = _CHECKSUM.sub("", address[:path_ends]) + address[path_ends:]
    try:
        parts = urlsplit(address)
        site, path, query, fragment = parts.netloc, parts.path, parts.query, parts.fragment
    except ValueError:
        site, path, query, fragment = "", "", address, ""
    asked = [one.partition("=") for one in re.split(r"[&;]", query.replace("+", " "))]
    values = [site, path, *(value or name for name, _, value in asked), fragment]
    forms = {
        shown: None
        for gap in (0, -1)
        for shown in [tuple(_decoded(_shown(_decoded(v))[gap]) for v in (address, *values))]
    }
    ways = [(whole, "\n".join(parts)) for whole, *parts in forms]
    ways += [(_alike(whole), _alike(values)) for whole, values in ways]
    return list(itertools.starmap(_Carried, dict.fromkeys(ways)))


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


def _plain_digits(text: str) -> str:
    return "".join(str(unicodedata.decimal(char)) if char.isdecimal() else char for char in text)


def _is_card(number: str) -> bool:
    return _CARD_BEGINS.match(number) is not None and luhn(number)


def _card(text: str) -> bool:
    """Whether numbers that follow each other are a card's, one or several of them joined."""
    for run in _CARD_RUN.findall(_plain_digits(text)):
        groups = _NUMBER.findall(run)
        for start in range(len(groups)):
            number = ""
            for group in groups[start:]:
                number += group
                if len(number) >= _CARD_DIGITS.stop:
                    break
                if len(number) in _CARD_DIGITS and _is_card(number):
                    return True
                first = len(groups[start])
                if len(group) != first and min(len(group), first) < _CARD_GROUP:
                    break
    return False


def _cut_card(text: str) -> bool:
    """Whether a card's number is in a query, in groups as cards have them with a sign between two.

    A comma is no such sign: a list of model numbers is an ordinary search.
    """
    for run in _SIGNED_RUN.findall(_plain_digits(text)):
        groups = _NUMBER.findall(run)
        for shape in _CARD_SHAPES:
            for start in range(len(groups) - len(shape) + 1):
                part = groups[start : start + len(shape)]
                if [len(group) for group in part] == shape and _is_card("".join(part)):
                    return True
    return False


def _cut_key(text: str) -> bool:
    """Whether a key whose beginning is known is cut over several words of a query.

    The words are joined. Only changes within one count, or between two of a single character: the
    code of a key has many, and "sk-learn 1.8 py312" few.
    """
    pieces = _PIECE.findall(text)
    joined = "".join(pieces)
    starts = [0]
    for piece in pieces:
        starts.append(starts[-1] + len(piece))
    singles = {at for at, piece in zip(starts, pieces, strict=False) if len(piece) == 1}
    within = {at for at in starts if not (at in singles and at - 1 in singles)}
    turns = {found.start() for found in _TURN.finditer(joined)} - within
    for at, piece in zip(starts, pieces, strict=False):
        if (key := _KEY_ID.match(joined, at)) and _NUMBER.search(key[1]):
            return True
        if (begins := _KEY_BEGINS.match(joined, at)) is None:
            continue
        code = joined[begins.end() : begins.end() + _KEY_CODE]
        if len(code) < _KEY_CODE:
            continue
        following = bisect.bisect_right(starts, begins.end())
        if _PLAIN_WORD.fullmatch(joined, begins.end(), starts[following]):
            continue
        changes = sum(begins.end() < turn < begins.end() + _KEY_CODE for turn in turns)
        if changes >= _KEY_TURNS.get(piece[0], _FEWEST_TURNS):
            return True
        if piece[0] in "xX" and re.match(rf"[0-9]{{{_SLACK_DIGITS}}}", code):
            return True
    return False


def _holds_secret(text: str) -> bool:
    """Whether words hold a secret, also one cut over several of them or in an address there."""
    return bool(looks_secret(text) or _holds_address(text) or _cut_key(text) or _cut_card(text))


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


def _exposes(address: str) -> bool:
    return len(address) > _MOST_WRITTEN or any(
        _long(one) or _secret(one) for one in _carried(address)
    )


def _holds_address(text: str) -> bool:
    """Whether an address in `text` holds a secret, also one cut over several of its parts."""
    return any(_exposes(found[0]) for found in _WRITTEN.finditer(text))


def masked(text: str) -> str:
    """Return a result's text as the audit log keeps it: no address with a secret in it."""
    text = text[: MAX_AUDIT_TEXT + MAX_ADDRESS]
    return _WRITTEN.sub(lambda found: _NOT_KEPT if _exposes(found[0]) else found[0], text)


def on_this_pc(address: str) -> bool:
    """Whether an address leads to this PC, however a browser reads it."""
    return _ON_THIS_PC.match(_DROPPED_BY_BROWSERS.sub("", address)) is not None


def address_refusal(address: str) -> str:
    """Return why an address nobody gave may not be opened, or "" when it may.

    It holds a secret, or is too long to be checked for one. On this PC neither counts: a site
    under test may be asked with a token, and nobody else is told.
    """
    if on_this_pc(address):
        return ""
    if len(address) > _MOST_WRITTEN:
        return _TOO_LONG
    carried = _carried(address)
    if any(map(_long, carried)):
        return _TOO_LONG
    return _KEY_LIKE if any(map(_secret, carried)) else ""


def own_words() -> str:
    """Return the user's own words of the request at hand: a scheduled one has the model's."""
    request = current_request()
    return request.words if request is not None and not request.scheduled else ""


class Addresses:
    """Checks the addresses the model names in one conversation, whose look-ups `found` keeps."""

    def __init__(self, found: Found) -> None:
        """Take what was given from `found`, and keep there what is."""
        super().__init__()
        self._found = found

    def heard(self, words: str) -> None:
        """Remember the user's own words, and the addresses in them."""
        self._found.given.heard(words)

    def gave(self, text: str) -> None:
        """Remember the addresses in a file or in what a command printed."""
        self._found.given.from_work(text)

    def listen(self) -> None:
        """Remember the user's own words of the request at hand."""
        if words := own_words():
            self.heard(words)

    def says(self, text: str) -> bool:
        """Whether the user wrote exactly `text` in this conversation."""
        self.listen()
        return self._found.given.says(text)

    def shown(self, address: str, *texts: str, preview: bool = False) -> None:
        """Remember where an open page is or a link of it goes, and the addresses in its texts."""
        given = self._found.given
        if not preview:
            given.from_web(*texts)
        elif given.web:
            return
        given.add(address)
        given.read(*texts)

    def why(self, address: str) -> str:
        """Return why `address` may not be opened, or "" when it may."""
        self.listen()
        return "" if self._found.was_given(address) else address_refusal(address)

    def check(self, address: str) -> str:
        """Return the address to open for `address`: a given one in its one spelling (`spelled`).

        Raises:
            OperationRefusedError: it holds a secret, and nobody gave it.
        """
        if why := self.why(address):
            raise OperationRefusedError(_SAID["opened"].format(why=why))
        return spelled(address) if self._found.was_given(address) else address

    @staticmethod
    def withheld(op: Operation) -> Operation:
        """Return `op` so that no address or key the audit log may not show gets into it."""
        if (keys := ADDRESS_ARGS.get(op.name)) is None:
            return op
        return replace(
            op,
            withheld=lambda args: [
                key
                for key in keys
                if (text := str(args.get(key) or "")) and _hides(text, whole=key not in _MIXED_ARGS)
            ],
            kept_text=masked,
        )


def _hides(text: str, *, whole: bool) -> bool:
    """Whether the audit log keeps `text` as a digest; with `whole` the text itself is an address.

    Else it is words, which may hold a key or an address with one.
    """
    if whole:
        return _exposes(text)
    return any(_holds_secret(way) for form in _forms(text) for way in {form, _alike(form)})

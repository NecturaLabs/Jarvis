"""Reads one web page or picture: checked destinations, a size cap, and a page's main text.

Redirects are followed here, one hop at a time, so each new address is checked before it is
reached (the connection itself is checked again in `jarvis.web.guard`).
"""

import codecs
import copy
import re
import string
import threading
import time
import warnings
import zlib
from collections import deque
from dataclasses import dataclass
from http import HTTPStatus
from itertools import islice
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urljoin, urlsplit

import httpx

from jarvis import contract
from jarvis.web import guard, structured
from jarvis.web.guard import WITHIN, UnknownCompressionError, inflater

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

_LIMITS = contract.WEB["limits"]
_SAID = contract.WEB["said"]["page"]  # why a page was not read
MAX_REDIRECTS: int = _LIMITS["redirects"]
# A whole read, every redirect, header and chunk: the guard's connection ends each read at it, so
# a server that sends a byte at a time cannot go past. A hop begun just before it may still spend
# its DNS lookup (5 s) and its connect and read timeouts, cut at it: the worst case is about 20 s,
# inside the agent's 90 s.
READ_LIMIT_S: float = _LIMITS["page_s"]
MAX_TITLE = 160
MAX_PAGE_IMAGES = 24  # pictures of one page kept, in its order
MIN_IMAGE_SIDE = 64  # a picture said to be smaller than this is an icon or a pixel
MAX_ALT = 100  # characters of a picture's alternative text kept
MAX_BYTES = 2_000_000
# Most HTML elements trafilatura is given. Its time grows faster than the size of the page
# (about 0.7 s at 20,000 elements, 3 s at 60,000), and it runs outside the read deadline, so a
# page with more is read from its start only.
MAX_ELEMENTS = 20_000
# Hidden text shorter than this stays in a browser's text of a page: it could as well be part of a
# visible word or number ("1" in "$19.99").
MIN_HIDDEN_CHARS = 3
# At most this many characters searched, for each of the page's own, to take hidden text out of
# it; past that, the rest of the page is left out unchecked.
SEARCH_WORK = 50
# Cap the size of the search index for pathological pages with long hidden texts.
MAX_HIDDEN_KEY_CHARS = 160_000
# The first import of trafilatura changes the warning filters for a moment; two reads at once must
# not, or the filter one sets can be left in place for good.
_IMPORTING = threading.Lock()
MAX_PICTURE_BYTES = 8_000_000
_MARKDOWN_TYPES = frozenset({"text/markdown", "text/x-markdown"})
_JSON_TYPES = frozenset({"application/json"})  # read as plain text, as an API answers
_TEXT_TYPES = frozenset(
    {"text/html", "application/xhtml+xml", "text/plain", *_MARKDOWN_TYPES, *_JSON_TYPES}
)
_PICTURE_TYPES = frozenset(contract.CHOICES["picture_type"])
# Markdown first: a site that offers a page as Markdown (Cloudflare's "Markdown for Agents") then
# answers with its clean text, and every other site answers with the HTML it always did.
_ACCEPT_PAGE: str = contract.WEB["accept"]
_ACCEPT_PICTURE = ",".join(contract.CHOICES["picture_type"])
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


# What a read says when it is refused because its site answered 403 earlier; Jarvis's own words,
# never the site's name (that is outside text).
REFUSED_EARLIER: str = _SAID["refused_earlier"]
NO_TEXT = "the page has no readable text"


class PageError(Exception):
    """The page could not be read; the message says why in plain words.

    `status` is the HTTP status the site answered with, or 0 when it gave none, and `url` the
    address that answered with it (after any redirect), or "".
    """

    def __init__(self, message: str, *, status: int = 0, url: str = "") -> None:
        """Keep the message, the status and the address that answered with it."""
        super().__init__(message)
        self.status = status
        self.url = url


class NoTextError(PageError):
    """The page was read but holds no text to give: it is built by scripts, or is a video."""


@dataclass(frozen=True, slots=True)
class Page:
    """A page's final address, its title and its main text (all someone else's words).

    `image` is the page's own picture (`og:image`) at a full address Jarvis may open, or "".
    `images` are the pictures the page shows (`<img>`, hidden ones left out), each as its full
    address and its alternative text, at most `MAX_PAGE_IMAGES`, in the page's order.
    """

    url: str
    title: str
    text: str
    image: str = ""
    images: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Body:
    """What one address answered in the end: the bytes (capped), their type and text encoding."""

    url: str
    data: bytes
    kind: str
    encoding: str


def fetched(url: str, data: bytes, kind: str, content_type: str) -> Body:
    """Return what the Rust program fetched, with the encoding its `Content-Type` header names."""
    named = httpx.Response(HTTPStatus.OK, headers=[(b"content-type", content_type.encode())])
    return Body(url, data, kind, named.charset_encoding or "")


def _picture_address(image: str, page: str) -> str:
    """Return a page's picture at its full address, or "" when Jarvis may not open it."""
    if not image.strip():
        return ""
    try:
        return check_url(urljoin(page, image.strip()))
    except PageError, ValueError:  # the second from `urljoin`, for `//[`
        return ""


def _pictures(tree: _Element, page: str) -> tuple[tuple[str, str], ...]:
    """Return the pictures a page shows, as (full address, alternative text), at most a few.

    An icon or a tracking pixel (said to be under `MIN_IMAGE_SIDE` pixels), a picture written
    into the page (`data:`) and a drawing (SVG, which no picture reader takes) are left out; a
    lazily loaded picture is found by the address its loader reads (`data-src`).
    """
    found: dict[str, str] = {}
    for element in tree.xpath("//img"):
        get = cast("Any", element).get
        source = next(
            (str(get(key)) for key in ("src", "data-src", "data-original") if get(key)), ""
        )
        if not source or source.startswith("data:") or ".svg" in source.lower().split("?")[0]:
            continue
        sides = [str(get(key) or "") for key in ("width", "height")]
        if any(side.isdecimal() and int(side) < MIN_IMAGE_SIDE for side in sides):
            continue
        address = _picture_address(source, page)
        if address and address not in found:
            found[address] = " ".join(str(get("alt") or "").split())[:MAX_ALT]
        if len(found) >= MAX_PAGE_IMAGES:
            break
    return tuple(found.items())


def _inflater(encoding: str) -> Callable[[bytes, int], bytes] | None:
    """Return the inflate step for a body's `Content-Encoding`, or None when it is not compressed.

    The step takes compressed bytes and the most bytes it may return.

    Raises:
        PageError: a compression other than gzip or deflate.
    """
    try:
        return inflater(encoding)
    except UnknownCompressionError as exc:
        msg = _SAID["compression"]
        raise PageError(msg) from exc


# A page's own word on its text encoding, in its first bytes: `<meta charset=...>` or the
# `http-equiv` form's `content="...; charset=..."` (the HTML standard's prescan reads 1024).
_DECLARED = re.compile(
    rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]{1,40})", re.IGNORECASE
)
_PRESCAN = 1024
_BOMS = ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))


_HTML_STARTS = (b"<!doctype html", b"<html", b"<head", b"<body", b"<title", b"<!--", b"<div", b"<p")
# Bytes that never begin plain text (the WHATWG sniffing standard's binary data bytes).
_BINARY = re.compile(rb"[\x00-\x08\x0b\x0e-\x1a\x1c-\x1f]")
_SNIFF_BYTES = 512


def _sniffed(data: bytes) -> str:
    """Return the type of a body sent with none: HTML, plain text, or "" for anything else."""
    head = data[:_SNIFF_BYTES]
    for mark, _name in _BOMS:
        head = head.removeprefix(mark)
    start = head.lstrip(b" \t\r\n\f").lower()
    if start.startswith(_HTML_STARTS):
        return "text/html"
    return "" if _BINARY.search(head) else "text/plain"


def _charset(data: bytes, kind: str, header: str | None) -> str:
    """Return the text encoding of a body.

    The header's, else a byte order mark's, else the page's own declaration, else UTF-8; one
    Python does not know, or that is not a text encoding (`hex`, `zlib`), counts as none.
    """
    found = header
    if not found:
        found = next((name for mark, name in _BOMS if data.startswith(mark)), None)
    if not found and kind != "text/plain" and kind not in _MARKDOWN_TYPES | _JSON_TYPES:
        declared = _DECLARED.search(data[:_PRESCAN])
        found = declared.group(1).decode("ascii") if declared else None
    try:
        if not found:
            return "utf-8"
        name = codecs.lookup(found).name
        b"".decode(name)  # a LookupError for a codec that does not make text
    except LookupError:
        return "utf-8"
    return name


def _decoded(data: bytes, encoding: str) -> str:
    """Return `data` as text in `encoding`, or as UTF-8 when it does not decode (`idna`)."""
    try:
        return data.decode(encoding, errors="replace")
    except LookupError, UnicodeError:
        return data.decode("utf-8", errors="replace")


_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _spelled(text: str) -> str:
    """Return percent-escapes in `text` in capitals, and those of plain characters undone."""

    def one(found: re.Match[str]) -> str:
        char = chr(int(found[1], 16))
        return char if char in _UNRESERVED else found[0].upper()

    return _ESCAPE.sub(one, text)


def is_one_word(url: str) -> bool:
    """Return whether an address holds no space, line break or other control character.

    `urlsplit` reads over some of them, so one can stand in an address that looks right.
    """
    return url.isprintable() and not any(char.isspace() for char in url)


def canonical(url: str, *, fragment: bool = False) -> str:
    """Return `url` with the spellings that name one resource written one way.

    Only what cannot change which page is asked for or carry anything to it: the scheme and
    host in lower case, a default port left out, no fragment (never sent), a trailing slash
    after a path left out, and percent-escapes in capitals with those of plain characters
    undone. The query stays as it is, and an address with a user name or password stays whole,
    so it only equals itself. With `fragment` that is kept too: it is not sent, but the page's
    scripts read it.
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return url
    if not host or parts.username is not None or parts.password is not None:
        return url
    scheme = parts.scheme.lower()
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        netloc += f":{port}"
    path = _spelled(parts.path).rstrip("/") or "/"
    query = f"?{_spelled(parts.query)}" if parts.query else ""
    kept = f"#{_spelled(parts.fragment)}" if fragment and parts.fragment else ""
    return f"{scheme}://{netloc}{path}{query}{kept}"


_WRITTEN_HOST = re.compile(
    r"https?://([a-z0-9._-]+)(?::[0-9]*)?(?:[/?#].*)?", re.IGNORECASE | re.DOTALL | re.ASCII
)


def site_of(url: str) -> str:
    """Return the host `url` reaches, as one spelling of its site, or "" when it has none.

    IDNA-decoded as the request itself sends it, so `xn--` and Unicode names and the ideographic
    and fullwidth dots are one site, in lower case and without a fully qualified name's dot. A
    browser opens names that cannot be decoded (`xn--n3h`), which stay as it writes them: "" would
    make one site of them all. "" is no site, so it is never the same as another.
    """
    try:
        return httpx.URL(url).host.rstrip(".")
    except TypeError:
        return ""
    except httpx.InvalidURL, ValueError:
        written = _WRITTEN_HOST.fullmatch(url)
        return written[1].lower().rstrip(".") if written else ""


def check_url(url: str) -> str:
    """Return `url` when it is a plain http or https address Jarvis may open.

    Raises:
        PageError: another scheme, a user name or password, an unusual port, no host, or an
            address the web client cannot make a request of.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
        _ = httpx.URL(url).host  # what the client will do with it, which urlsplit does not say
    except (ValueError, httpx.InvalidURL, UnicodeError) as exc:
        msg = _SAID["invalid"]
        raise PageError(msg) from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = _SAID["scheme"]
        raise PageError(msg)
    if parts.username is not None or parts.password is not None:
        msg = _SAID["user"]
        raise PageError(msg)
    if port not in {None, 80, 443}:
        msg = _SAID["port"]
        raise PageError(msg)
    return url


# What a browser does not show: the `hidden` attribute, and inline styles that hide or shrink
# text to nothing. Injected instructions are often put there (page text is someone else's words).
_LOWER = "'ABCDEFGHIJKLMNOPQRSTUVWXYZ \t\n\r'"
_STYLE = f"concat(translate(@style, {_LOWER}, 'abcdefghijklmnopqrstuvwxyz'), ';')"
_ZERO_SIZES = ("", "px", "pt", "em", "rem", "%", "ex", "ch", "vw", "vh")
_HIDING_STYLES = (
    "display:none",
    "visibility:hidden",
    "opacity:0",
    *(f"font-size:0{unit}" for unit in _ZERO_SIZES),
)
_HIDDEN = " | ".join(
    [
        "//*[@hidden]",
        "//*[translate(@aria-hidden, 'TRUE', 'true')='true']",
        *(
            f"//*[contains({_STYLE}, '{style}{end}')]"
            for style in _HIDING_STYLES
            for end in (";", "!important")
        ),
    ]
)


class _Element(Protocol):
    """The part of an lxml element used to trim a page (lxml has no type information)."""

    def xpath(self, path: str) -> list[_Element]: ...
    def iter(self) -> Iterator[_Element]: ...
    def itertext(self) -> Iterator[str]: ...
    def iterancestors(self) -> Iterator[_Element]: ...
    def getparent(self) -> _Element | None: ...
    def drop_tree(self) -> None: ...
    def remove(self, element: _Element) -> None: ...


def _without_hidden_and_excess(tree: _Element) -> None:
    """Remove what a browser hides from the page, then every element past `MAX_ELEMENTS`."""
    for element in tree.xpath(_HIDDEN):
        if element.getparent() is not None:
            element.drop_tree()
    elements = list(tree.iter())
    # Last first, so a parent goes only after its children.
    for element in reversed(elements[MAX_ELEMENTS:]):
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)


def _trafilatura() -> ModuleType:
    """Import trafilatura on first use."""
    with _IMPORTING, warnings.catch_warnings():
        # urllib3, which trafilatura imports for its own downloads (unused here), warns that
        # optional SOCKS proxy support is not installed.
        warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
        import trafilatura

    return trafilatura


@dataclass(frozen=True, slots=True)
class Hidden:
    """What a page hides from view, found in its rendered HTML by the rules `web_read` uses.

    `keys` are the words of each hidden element, without whitespace, in page order (one element
    for nested ones, none shorter than `MIN_HIDDEN_CHARS`). `names` are the one-line starts of
    every element inside a hidden one, as an accessibility tree names them; None when the
    page has more than `MAX_ELEMENTS` elements or more than `MAX_HIDDEN_KEY_CHARS` of hidden
    text, too much to check; nothing of such a page is shown.
    """

    keys: tuple[str, ...]
    names: frozenset[str] | None


def hidden_parts(html: str, name_chars: int) -> Hidden:
    """Return what the page's rendered `html` hides from view.

    That is what `web_read` drops: the `hidden` attribute, `aria-hidden`, and inline styles that
    hide text or make it transparent or of no size. `name_chars` is how much of an element's
    name is kept (`names` are cut to it).
    """
    tree = _trafilatura().load_html(f"<html><body>{html}</body></html>")
    if tree is None:
        return Hidden((), frozenset())
    root = cast("_Element", tree)
    if next(islice(root.iter(), MAX_ELEMENTS, None), None) is not None:
        return Hidden((), None)
    found = root.xpath(_HIDDEN)
    marked = set(found)
    outer = [e for e in found if not any(parent in marked for parent in e.iterancestors())]
    keys = tuple(
        key
        for element in outer
        if len(key := "".join("".join(element.itertext()).split())) >= MIN_HIDDEN_CHARS
    )
    if sum(map(len, keys)) > MAX_HIDDEN_KEY_CHARS:
        return Hidden((), None)  # too much hidden text to take out of the page's text
    names: set[str] = set()
    for element in outer:
        for inner in element.iter():
            if name := _start(inner, name_chars):
                names.add(name)
    return Hidden(keys, frozenset(names))


def _start(element: _Element, chars: int) -> str:
    """Return the start of an element's words on one line, as far as `chars` (read no further)."""
    pieces: list[str] = []
    size = 0
    for piece in element.itertext():
        pieces.append(piece)
        size += len(piece)
        if size > 2 * chars:
            break
    return " ".join("".join(pieces).split())[:chars]


def _keys_in_text(text: str, keys: set[str]) -> set[str]:
    """Find which distinct keys occur, with one pass through the text.

    A trie with links to the longest suffix that is also a trie prefix (Aho-Corasick).
    Record visited states, then mark their suffixes in reverse breadth-first order: even
    when many keys end at the same character, each state is marked at most once.
    """
    edges: list[dict[str, int]] = [{}]
    ends: dict[str, int] = {}
    for key in keys:
        state = 0
        for char in key:
            child = edges[state].get(char)
            if child is None:
                child = len(edges)
                edges[state][char] = child
                edges.append({})
            state = child
        ends[key] = state

    suffixes = [0] * len(edges)
    pending = deque(edges[0].values())
    order: list[int] = []
    while pending:
        state = pending.popleft()
        order.append(state)
        for char, child in edges[state].items():
            suffix = suffixes[state]
            while suffix and char not in edges[suffix]:
                suffix = suffixes[suffix]
            suffixes[child] = edges[suffix].get(char, 0)
            pending.append(child)

    visited = bytearray(len(edges))
    state = 0
    for char in text:
        while state and char not in edges[state]:
            state = suffixes[state]
        state = edges[state].get(char, 0)
        visited[state] = 1
    for state in reversed(order):
        visited[suffixes[state]] |= visited[state]
    return {key for key, end in ends.items() if visited[end]}


def without_hidden(text: str, hidden: Hidden) -> str:
    """Return a browser's text of a page (`innerText`) without what the page hides from view.

    `innerText` already leaves out what CSS hides (`display: none`, `visibility: hidden`). What
    `web_read` also drops (`hidden`) is taken out of `text`, best effort: each hidden element's
    words in page order, each found after the one before it, whatever whitespace `innerText` put
    between them. Texts omitted by the browser are discarded in one pass. If an ordered search
    would exceed the remaining work budget, leave out the unchecked suffix of the page.
    """
    if hidden.names is None:
        return ""
    if not hidden.keys:
        return text
    squeezed = "".join(text.split())
    keys = {key for key in hidden.keys if len(key) <= len(squeezed)}
    if not keys:
        return text
    if sum(map(len, keys)) > MAX_HIDDEN_KEY_CHARS:
        return ""
    present = _keys_in_text(squeezed, keys)
    budget = SEARCH_WORK * len(squeezed)
    gone: list[tuple[int, int]] = []
    cursor = 0
    for key in hidden.keys:
        if key not in present:
            continue
        limit = min(cursor + budget, len(squeezed))
        at = squeezed.find(key, cursor, limit)
        if at == -1 and limit < len(squeezed):
            gone.append((cursor, len(squeezed)))
            break
        if at == -1:
            budget -= limit - cursor
            continue
        end = at + len(key)
        gone.append((at, end))
        budget -= end - cursor
        cursor = end
    return _cut_out(text, gone) if gone else text


def _cut_out(text: str, gone: list[tuple[int, int]]) -> str:
    """Return `text` without the spans `gone`, counted in characters that are not whitespace."""
    out: list[str] = []
    counted = 0  # characters other than whitespace before the chunk
    span = 0
    for chunk in re.split(r"(\s+)", text):
        if not chunk or chunk[0].isspace():
            out.append(chunk)
            continue
        start, end = counted, counted + len(chunk)
        counted = end
        at = start
        while span < len(gone) and gone[span][0] < end:
            first, last = gone[span]
            if first > at:
                out.append(chunk[at - start : first - start])
            at = max(at, min(last, end))
            if last > end:
                break  # the span goes on into the next chunk
            span += 1
        out.append(chunk[at - start :])
    return "".join(out)


def _main_text(trafilatura: ModuleType, source: object, url: str, *, precise: bool) -> str:
    """Return the main text trafilatura keeps of `source`, for precision or for recall."""
    text = trafilatura.extract(
        source,
        url=url,
        include_comments=False,
        # Tables hold the figures a page is often read for (sizes, prices, results); trafilatura
        # writes them as rows of text. Hidden rows are already gone (`_without_hidden_and_excess`).
        include_tables=True,
        include_links=False,
        include_images=False,
        favor_precision=precise,
        favor_recall=not precise,
        # Its duplicate check remembers text across calls, so a page read again (or one much
        # like an earlier one) would come back empty.
        deduplicate=False,
    )
    return str(text or "")


_FENCE = re.compile(r"\s{0,3}(```|~~~)")
_HEADING = re.compile(r"#[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*")
_BLANKS = re.compile(r"\n{3,}")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)  # one left open runs to the end
# How far into a Markdown page its first heading is looked for.
MAX_HEADING_LINES = 200


def _markdown(text: str) -> tuple[str, str]:
    """Return a Markdown page's title (its first `# ` heading, outside code) and its text as is.

    Only the line endings and runs of blank lines are tidied, and what a reader of the page never
    sees is taken out: Markdown may carry HTML comments and raw HTML, which hides text by the same
    rules as an HTML page's (`hidden_parts`). It goes through no extractor.
    """
    if "<" in text:
        text = without_hidden(_COMMENT.sub("", text), hidden_parts(text, 0))
    text = _BLANKS.sub("\n\n", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
    fence = ""
    for line in islice(text.split("\n"), MAX_HEADING_LINES):
        opening = _FENCE.match(line)
        if opening:
            fence = "" if fence == opening.group(1) else fence or opening.group(1)
        elif not fence and (heading := _HEADING.fullmatch(line)):
            return " ".join(heading.group(1).split())[:MAX_TITLE], text
    return "", text


def _title_and_picture(trafilatura: ModuleType, source: object, url: str) -> tuple[str, str]:
    """Return a page's title and its own picture's address as the page writes it.

    Read from a copy, since a reader may trim the tree it is given.
    """
    try:
        meta = trafilatura.extract_metadata(copy.deepcopy(source), default_url=url)
    except ValueError:
        # A picture address like `//[`: trafilatura joins it to the page's own, which it finds in a
        # `<link>` or is told.
        tree = copy.deepcopy(source)
        for link in cast("_Element", tree).xpath("//link"):
            link.drop_tree()
        meta = trafilatura.extract_metadata(tree)
    return str(meta.title or ""), str(meta.image or "")


def _extract(html: str, url: str) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """Return the page's title, main text, own picture and the pictures it shows.

    Trafilatura is imported on first use.
    """
    trafilatura = _trafilatura()
    tree = trafilatura.load_html(html)
    images: tuple[tuple[str, str], ...] = ()
    if tree is not None:
        _without_hidden_and_excess(cast("_Element", tree))
        images = _pictures(cast("_Element", tree), url)
    # The title too comes from what is shown (trafilatura takes it from an `<h1>`).
    title, image = _title_and_picture(trafilatura, tree if tree is not None else html, url)
    text = _main_text(
        trafilatura, copy.deepcopy(tree) if tree is not None else html, url, precise=True
    )
    if not text.strip():
        # A listing page (an index of articles or releases) has no one main text for precision
        # to keep, though it shows plenty; recall keeps its entries, from the same shown tree.
        text = _main_text(trafilatura, tree if tree is not None else html, url, precise=False)
    if not text.strip():
        # Nothing shown to read: a page built by scripts often keeps its content as data for
        # search engines or for its own framework (`jarvis.web.structured`).
        data_title, text = structured.read(html)
        title = title or data_title
    own = _picture_address(image, url)
    return " ".join(title.split())[:MAX_TITLE], text or "", own, images


def page_of(body: Body) -> Page:
    """Return what a page says, from the bytes its site answered with.

    Raises:
        NoTextError: the page has no readable text.
    """
    text = _decoded(body.data, _charset(body.data, body.kind, body.encoding))
    if body.kind == "text/plain" or body.kind in _JSON_TYPES:
        return Page(body.url, "", " ".join(text.split()))
    if body.kind in _MARKDOWN_TYPES:
        title, main = _markdown(text)
        image, images = "", ()
    else:
        title, main, image, images = _extract(text, body.url)
    if not main.strip():
        raise NoTextError(NO_TEXT)
    return Page(body.url, title, main, image, images)


class PageReader:
    """Fetches pages through a client that reaches only public addresses."""

    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        factory: Callable[[], httpx.Client] | None = None,
        max_bytes: int = MAX_BYTES,
        max_picture_bytes: int = MAX_PICTURE_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Use `http` (tests) or a client `factory` makes on first use (no socket while idle)."""
        super().__init__()
        self._http = http
        self._factory = factory
        self._max_bytes = max_bytes
        self._max_picture_bytes = max_picture_bytes
        self._clock = clock
        self._lock = threading.Lock()
        self.turn: Callable[[Body], Page] = page_of  # `jarvis_host.reader` does it in a process

    def read(self, url: str, *, refuse: Callable[[str], bool] | None = None) -> Page:
        """Return the page at `url`, following at most `MAX_REDIRECTS` redirects.

        A redirect to an address `refuse` is true for is not followed: nothing is sent to it, and
        the error is a 403 from that address (`REFUSED_EARLIER`).

        A `PageError` says the address or a redirect is refused, the page failed, or is not text,
        and a `NoTextError` that it has no readable text.
        """
        return self.turn(self.fetch(url, picture=False, limit=self._max_bytes, refuse=refuse))

    def picture(self, url: str, *, refuse: Callable[[str], bool] | None = None) -> bytes:
        """Return the bytes of the picture at `url`, following redirects as `read` does.

        An address `refuse` is true for, `url` or a redirect's target, is not requested.

        Raises:
            PageError: the address or a redirect is refused, the answer failed, is not a
                picture, or is larger than `max_picture_bytes`.
        """
        # One byte more than may be shown, so a picture over the limit can be told apart.
        limit = self._max_picture_bytes + 1
        body = self.fetch(url, picture=True, limit=limit, refuse=refuse)
        if len(body.data) > self._max_picture_bytes:
            msg = "that picture is too big to show"
            raise PageError(msg)
        return body.data

    def fetch(
        self,
        url: str,
        *,
        picture: bool,
        limit: int,
        refuse: Callable[[str], bool] | None = None,
    ) -> Body:
        """Return at most `limit` bytes of the page or picture `url` leads to.

        A `PageError` says that the address or a redirect is refused, or that the answer failed or
        is of another kind.
        """
        self._admit(url, refuse)
        return self._fetched(url, picture=picture, limit=limit, refuse=refuse)

    @staticmethod
    def _admit(url: str, refuse: Callable[[str], bool] | None) -> None:
        """Check an address, the first or a redirect's target, before anything is sent to it.

        Raises:
            PageError: it may not be opened, or `refuse` is true for it.
        """
        check_url(url)
        if refuse is not None and refuse(url):
            raise PageError(REFUSED_EARLIER, status=HTTPStatus.FORBIDDEN, url=url)

    def _fetched(
        self, url: str, *, picture: bool, limit: int, refuse: Callable[[str], bool] | None
    ) -> Body:
        """Return at most `limit` bytes of what an admitted `url` answers in the end (`_follow`)."""
        # Each read keeps its own deadline: two pages of one request may be read side by side.
        deadline = self._clock() + READ_LIMIT_S
        return self._follow(url, picture=picture, limit=limit, refuse=refuse, deadline=deadline)

    def _follow(  # ruff: ignore[too-many-parameters] - what a read asks for, and what it has left
        self,
        url: str,
        *,
        picture: bool,
        limit: int,
        refuse: Callable[[str], bool] | None,
        deadline: float,
        hops: int = MAX_REDIRECTS + 1,
    ) -> Body:
        """Return what an admitted `url` answers in the end, one checked redirect at a time.

        Raises:
            PageError: a refused redirect, a failed or slow answer, a type that is not a page's (or
                a picture's), or no address left among `hops`.
        """
        current = url
        kinds = _PICTURE_TYPES if picture else _TEXT_TYPES
        accept = _ACCEPT_PICTURE if picture else _ACCEPT_PAGE
        for _ in range(hops):
            self._in_time(deadline)
            body, location, status = self._fetch(current, accept, kinds, limit, deadline=deadline)
            if status in _REDIRECTS:
                if not location:
                    msg = _SAID["nowhere"]
                    raise PageError(msg)
                try:
                    current = urljoin(current, location)
                except ValueError as exc:
                    msg = _SAID["unread"]
                    raise PageError(msg) from exc
                self._admit(current, refuse)
                continue
            if status != HTTPStatus.OK:
                msg = _SAID["status"].format(status=status)
                raise PageError(msg, status=status, url=current)
            return Body(current, body.data, body.kind, body.encoding)
        msg = _SAID["redirects"]
        raise PageError(msg)

    def forget(self) -> None:
        """Drop the cookies that sites set: the next conversation is a new visitor."""
        with self._lock:
            if self._http is not None:
                self._http.cookies.clear()

    def _client(self) -> httpx.Client:
        """Return the web client, made on first use (once, however many reads start at once).

        Raises:
            PageError: no client and no way to make one was given.
        """
        with self._lock:
            if self._http is None:
                if self._factory is None:
                    msg = "no web client is set up"
                    raise PageError(msg)
                self._http = self._factory()
            return self._http

    def _fetch(
        self,
        url: str,
        accept: str,
        kinds: frozenset[str],
        limit: int,
        *,
        deadline: float,
    ) -> tuple[Body, str, int]:
        """Return the body (capped at `limit`), any redirect target and the status.

        Raises:
            PageError: the site is unreachable, too slow, of a type outside `kinds`, or the read
                failed.
        """
        try:
            headers = {"Accept": accept, "Accept-Encoding": "gzip, deflate"}
            # The guard's client ends the whole answer, headers too, at the deadline; a server
            # that sends one header byte at a time never trips its per-read timeout.
            within = {WITHIN: max(deadline - self._clock(), 0.0)}
            with self._client().stream("GET", url, headers=headers, extensions=within) as resp:
                return self._body(resp, kinds, limit, deadline=deadline)
        except httpx.ConnectError as exc:
            msg = _SAID["unreachable"]
            raise PageError(msg) from exc
        except httpx.TimeoutException as exc:
            msg = _SAID["slow"]
            raise PageError(msg) from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            msg = _SAID["unread"]
            raise PageError(msg) from exc

    def _in_time(self, deadline: float) -> None:
        """Stop a read that has taken longer than `READ_LIMIT_S` in all (it ends at `deadline`).

        Raises:
            PageError: the time is up.
        """
        if self._clock() > deadline:
            msg = _SAID["slow"]
            raise PageError(msg)

    def _body(
        self, resp: httpx.Response, kinds: frozenset[str], limit: int, *, deadline: float
    ) -> tuple[Body, str, int]:
        """Read at most `limit` bytes of an answer of a type in `kinds`, or note its redirect.

        Raises:
            PageError: the answer is of another type, arrives too slowly or is badly compressed.
        """
        if resp.status_code in _REDIRECTS:
            empty = Body("", b"", "", "")
            return empty, resp.headers.get("location", ""), resp.status_code
        if resp.status_code != HTTPStatus.OK:
            # An error's body is never used, and one that cannot be read must not hide its status.
            return Body(str(resp.url), b"", "", ""), "", resp.status_code
        kind = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        # A page sent with no type at all is known by what it holds (`_sniffed`), as a browser does.
        sniff = not kind and kinds is _TEXT_TYPES
        if kind not in kinds and not sniff:
            msg = _SAID["not_picture" if kinds is _PICTURE_TYPES else "not_page"]
            raise PageError(msg)
        inflate = _inflater(resp.headers.get("content-encoding", ""))
        chunks: list[bytes] = []
        size = 0
        for raw_chunk in resp.iter_raw():
            # Inflated here, never more than the cap allows: a small compressed body can hold
            # gigabytes of text.
            try:
                chunk = inflate(raw_chunk, limit - size + 1) if inflate else raw_chunk
            except zlib.error as exc:
                msg = _SAID["broken"]
                raise PageError(msg) from exc
            chunks.append(chunk)
            size += len(chunk)
            if size >= limit:
                break
            self._in_time(deadline)
        raw = b"".join(chunks)[:limit]
        if sniff and not (kind := _sniffed(raw)):
            msg = _SAID["not_page"]
            raise PageError(msg)
        return Body(str(resp.url), raw, kind, resp.charset_encoding or ""), "", resp.status_code


def public_download(
    url: str,
    limit: int,
    *,
    cancelled: Callable[[], bool],
    refuse: Callable[[str], bool] = lambda _url: False,
) -> bytes:
    """Download a public resource with checked redirects and no cookies.

    A redirect to an address `refuse` is true for is not followed. What it raises comes through.

    Raises:
        PageError: interrupted, too large or unavailable.
    """
    try:
        return _public_file(url, limit, cancelled, refuse)
    except httpx.HTTPError, httpx.InvalidURL, ValueError:
        raise PageError("Download unavailable.") from None


def _public_file(
    url: str, limit: int, cancelled: Callable[[], bool], refuse: Callable[[str], bool]
) -> bytes:
    with guard.public_client() as client:
        for _ in range(MAX_REDIRECTS + 1):
            if cancelled():
                raise PageError("Download stopped.")
            client.cookies.clear()
            # The body has a limit of its own. This one ends an answer whose head never does.
            within = {WITHIN: 2 * guard.ANSWER_LIMIT_S}
            with client.stream("GET", check_url(url), extensions=within) as response:
                if response.is_redirect and "location" in response.headers:
                    url = check_url(urljoin(url, response.headers["location"]))
                    if refuse(url):
                        raise PageError(REFUSED_EARLIER)
                    continue
                response.raise_for_status()
                return guard.read_capped(response, limit, whole=True)
    raise PageError("Too many redirects.")

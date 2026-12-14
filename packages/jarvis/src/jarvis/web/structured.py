"""Reads the text a page keeps in its structured data, for a page whose body is built by scripts.

Some pages show nothing to a plain fetch, yet carry their content as JSON for search engines
(`<script type="application/ld+json">`) or for the framework that draws them (Next.js's
`<script id="__NEXT_DATA__">`). That JSON is read here as data only (`json.loads`, never run),
with a cap on the bytes parsed, the blocks read, the nodes walked, the depth and the text built.
Every word it gives is someone else's, exactly as the page's own text is.
"""

import html as html_entities
import json
import re
from typing import Any, cast

# One block bigger than this is not read (cut short it would not parse), nor more than this many
# blocks of one page.
MAX_BLOCK_CHARS = 1_000_000
MAX_BLOCKS = 16
# The most nodes (objects, lists and strings) walked in one block, how deep, and the text made.
MAX_NODES = 20_000
MAX_DEPTH = 12
MAX_CHARS = 100_000
MAX_STRING = 20_000
# A line of a Next.js page's data counts as text when it is at least this long (a title or a name
# is short and found in the page's own head).
MIN_NEXT_CHARS = 40
MAX_NEXT_DEPTH = 8

_OPEN = re.compile(r"<script\b([^>]{0,500})>", re.IGNORECASE)
_CLOSE = re.compile(r"</script\s*>", re.IGNORECASE)
_LD_TYPE = re.compile(r"""\btype\s*=\s*["']?\s*application/ld\+json""", re.IGNORECASE)
_NEXT_ID = re.compile(r"""\bid\s*=\s*["']?\s*__NEXT_DATA__""", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]{0,2000}>")
_BASE64 = re.compile(r"[A-Za-z0-9+/_=-]{40,}")
_CODE_MARKS = frozenset("{}[]();=<>$\\|`")

# What JSON-LD gives, a small fixed set. A node is read when its `@type` is one of these, or when a
# node already read points to it by one of `_LD_CHILDREN`; an organisation, a web site or a
# breadcrumb elsewhere in the page is not the page's text.
_LD_TYPES = frozenset(
    {
        "Article",
        "NewsArticle",
        "BlogPosting",
        "TechArticle",
        "ScholarlyArticle",
        "Report",
        "WebPage",
        "Product",
        "Recipe",
        "Event",
        "FAQPage",
        "QAPage",
        "Question",
        "Answer",
        "HowTo",
        "HowToSection",
        "HowToStep",
        "Review",
        "Book",
        "Movie",
        "Course",
        "JobPosting",
        "SoftwareApplication",
        "VideoObject",
        "ItemList",
    }
)
# The nodes a read node leads to: a page's graph, its main entity (a FAQ's questions), a question's
# answers, a recipe's steps, a list's items, a product's offers and an event's place.
_LD_CHILDREN = (
    "@graph",
    "mainEntity",
    "acceptedAnswer",
    "suggestedAnswer",
    "recipeInstructions",
    "itemListElement",
    "step",
    "offers",
    "location",
)
# Its words, in this order: the title, then the paragraphs of text.
_LD_TITLES = ("headline", "name")
_LD_TEXTS = ("description", "abstract", "articleBody", "text")
# Then short facts, each with the label it is written under.
_LD_FACTS = (
    ("recipeIngredient", "Ingredients"),
    ("startDate", "Starts"),
    ("endDate", "Ends"),
    ("price", "Price"),
)


class _Text:
    """The lines built so far: each once, up to `MAX_CHARS` in all."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._lines: list[str] = []
        self._seen: set[str] = set()
        self._chars = 0

    def add(self, line: str) -> bool:
        """Keep `line` (a new, non-empty one), and say whether there is still room."""
        line = line.strip()
        if line and line not in self._seen and not self.full:
            line = line[: MAX_CHARS - self._chars]
            self._seen.add(line)
            self._lines.append(line)
            self._chars += len(line) + 1
        return not self.full

    @property
    def full(self) -> bool:
        """Whether `MAX_CHARS` are kept already."""
        return self._chars >= MAX_CHARS

    def text(self) -> str:
        """Return the lines, one to a line."""
        return "\n".join(self._lines)


def _plain(value: object) -> str:
    """Return a JSON string as plain text: markup taken out, entities read, spaces squeezed."""
    if not isinstance(value, str):
        return ""
    cut = value[:MAX_STRING]
    if "<" in cut:
        cut = _TAGS.sub(" ", cut)
    return " ".join(html_entities.unescape(cut).split())


def blocks(page: str) -> list[tuple[str, str]]:
    """Return the page's structured-data blocks as (kind, json text), kind `ld` or `next`.

    At most `MAX_BLOCKS`, none longer than `MAX_BLOCK_CHARS`, in page order.
    """
    found: list[tuple[str, str]] = []
    for opening in _OPEN.finditer(page):
        if len(found) >= MAX_BLOCKS:
            break
        attributes = opening.group(1)
        kind = (
            "ld" if _LD_TYPE.search(attributes) else "next" if _NEXT_ID.search(attributes) else ""
        )
        if not kind:
            continue
        closing = _CLOSE.search(page, opening.end())
        if closing is None or closing.start() - opening.end() > MAX_BLOCK_CHARS:
            continue
        found.append((kind, page[opening.end() : closing.start()]))
    return found


def _load(block: str) -> object:
    """Return the block's JSON, or None when it is not JSON (or nested past what Python reads)."""
    try:
        return json.loads(block)
    except ValueError, RecursionError:
        return None


def _types(node: dict[str, Any]) -> set[str]:
    """Return a JSON-LD node's `@type` as a set of names (a string or a list of them)."""
    kind = node.get("@type")
    names = kind if isinstance(kind, list) else [kind]
    return {name.rsplit("/", 1)[-1] for name in names if isinstance(name, str)}


def _ld_node(node: dict[str, Any], out: _Text) -> None:
    """Add what one JSON-LD node says: its title and texts, then its short facts."""
    for key in _LD_TITLES:
        if title := _plain(node.get(key)):
            out.title = out.title or title
            out.add(title)
    for key in _LD_TEXTS:
        out.add(_plain(node.get(key)))
    for key, label in _LD_FACTS:
        value = node.get(key)
        items = value if isinstance(value, list) else [value]
        said = ", ".join(
            text
            for item in items[:100]
            if (text := _plain(item if isinstance(item, str) else _number(item)))
        )
        if said:
            currency = _plain(node.get("priceCurrency")) if key == "price" else ""
            out.add(f"{label}: {said} {currency}".strip())


def _number(value: object) -> str:
    """Return a JSON number as text ("" for anything else, a true or false included)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    return str(value)


def _ld(data: object, out: _Text) -> None:
    """Add the text of a JSON-LD document: the nodes of the known types, and what they lead to."""
    # (node, was it reached from one that was read): a stack, so nothing recurses.
    stack: list[tuple[object, int, bool]] = [(data, 0, False)]
    seen = 0
    while stack:
        node, depth, led = stack.pop()
        seen += 1
        if seen > MAX_NODES or depth > MAX_DEPTH:
            return
        if isinstance(node, list):
            stack.extend(
                (item, depth + 1, led) for item in reversed(cast("list[Any]", node)[:1000])
            )
            continue
        if not isinstance(node, dict):
            if led and isinstance(node, str):
                out.add(_plain(node))  # a recipe's step written as a plain sentence
            continue
        fields = cast("dict[str, Any]", node)
        if led or _types(fields) & _LD_TYPES:
            _ld_node(fields, out)
            if out.full:
                return
            stack.extend(
                (fields[key], depth + 1, True) for key in reversed(_LD_CHILDREN) if key in fields
            )
        else:
            # An organisation or a web site is not the text, but a graph may hold the article
            # next to it.
            stack.extend(
                (fields[key], depth + 1, False)
                for key in reversed(("@graph", "mainEntity"))
                if key in fields
            )


def _human(value: str) -> str:
    """Return a Next.js data string as plain text when it reads as someone's words, else "".

    Long enough, not an address or a path, not one unbroken run of letters and digits (a hash, a
    token, base64, a slug), mostly letters, and not code.
    """
    text = _plain(value)
    if len(text) < MIN_NEXT_CHARS or "://" in text[:12] or text.startswith(("/", "data:")):
        return ""
    if (" " not in text and text.isascii()) or _BASE64.fullmatch(text):
        return ""
    if sum(char.isalpha() for char in text) < 0.6 * len(text):
        return ""
    if sum(char in _CODE_MARKS for char in text) > 0.02 * len(text):
        return ""
    return text


def _next(data: object, out: _Text) -> None:
    """Add the long human-language strings of a Next.js page's `props.pageProps`, in page order."""
    props = cast("dict[str, Any]", data).get("props") if isinstance(data, dict) else None
    page = cast("dict[str, Any]", props).get("pageProps") if isinstance(props, dict) else None
    stack: list[tuple[object, int]] = [(page, 0)]
    seen = 0
    while stack:
        node, depth = stack.pop()
        seen += 1
        if seen > MAX_NODES:
            return
        if isinstance(node, str):
            if not out.add(_human(node)):
                return
        elif depth < MAX_NEXT_DEPTH and isinstance(node, dict):
            stack.extend(
                (child, depth + 1)
                for child in reversed(list(cast("dict[str, Any]", node).values()))
            )
        elif depth < MAX_NEXT_DEPTH and isinstance(node, list):
            stack.extend((child, depth + 1) for child in reversed(cast("list[Any]", node)))


def read(page: str) -> tuple[str, str]:
    """Return the title and text a page's structured data gives, or ("", "") when it gives none.

    The JSON-LD blocks first, then a Next.js page's data; a line that two of them hold is kept once.
    """
    out = _Text()
    found = blocks(page)
    for kind in ("ld", "next"):
        for block_kind, block in found:
            if block_kind != kind:
                continue
            data = _load(block)
            if data is None:
                continue
            (_ld if kind == "ld" else _next)(data, out)
    return out.title, out.text()

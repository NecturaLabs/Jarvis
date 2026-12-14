"""The parts of a long page that best match a search, so the model reads those instead of its start.

A page longer than the room a read has (`research.page_chars`) used to be cut at that room, so a
question answered further down the page was not answered. Here its paragraphs are ranked against
the search that listed the page with BM25 (Robertson and Zaragoza, "The Probabilistic Relevance
Framework: BM25 and Beyond", 2009; k1 1.5, b 0.75), counted over the page's own paragraphs, and the
best are kept in page order, with the first paragraph, until the room is used. A page that fits, or
whose words share none with the search, is left as it is.

Plain Python: one page and one query at a time, a few thousand words, well under a millisecond
beside a fetch of most of a second, so no index or library is needed.
"""

import math
import re
from collections import Counter

K1 = 1.5
B = 0.75
GAP = "[…]"  # stands where paragraphs were left out
# The first paragraph is kept when it takes no more than this share of the room: a page's lead
# often says what the rest is about.
LEAD_SHARE = 0.25
MIN_PARAGRAPHS = 2  # one paragraph has nothing to choose from
MIN_WORD = 2  # shorter words ("a", "I") match everything and say nothing
_WORD = re.compile(r"\w+")
_PARAGRAPHS = re.compile(r"\n\s*\n|\n")


def _words(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.casefold()) if len(w) >= MIN_WORD]


def _scores(paragraphs: list[list[str]], query: set[str]) -> list[float]:
    """Return each paragraph's BM25 score for `query`, the paragraphs being the collection."""
    count = len(paragraphs)
    average = sum(map(len, paragraphs)) / count or 1.0
    holding = Counter(word for words in paragraphs for word in set(words) & query)
    idf = {w: math.log(1 + (count - n + 0.5) / (n + 0.5)) for w, n in holding.items()}
    scores: list[float] = []
    for words in paragraphs:
        counts = Counter(w for w in words if w in idf)
        norm = K1 * (1 - B + B * len(words) / average)
        scores.append(sum(idf[w] * c * (K1 + 1) / (c + norm) for w, c in counts.items()))
    return scores


def best(text: str, query: str, room: int) -> str:
    """Return `text` cut to `room` characters by its paragraphs that best match `query`.

    The paragraphs kept stay in page order, `GAP` where any were left out. The text itself when
    it fits, when `query` has no word to look for, or when no paragraph holds one of its words.
    """
    if len(text) <= room:
        return text
    wanted = set(_words(query))
    paragraphs = [p.strip() for p in _PARAGRAPHS.split(text) if p.strip()]
    if not wanted or len(paragraphs) < MIN_PARAGRAPHS:
        return text
    scores = _scores([_words(p) for p in paragraphs], wanted)
    if not any(scores):
        return text
    kept = _chosen(paragraphs, scores, room)
    if not kept - {0}:
        return text  # not even the best paragraph fits: the start is as good a cut as any
    return _joined(paragraphs, kept)


def _chosen(paragraphs: list[str], scores: list[float], room: int) -> set[int]:
    """Return the paragraphs kept: the lead when short, then the best that still fit in `room`."""
    kept: set[int] = set()
    used = 0
    if len(paragraphs[0]) <= room * LEAD_SHARE:
        kept.add(0)
        used = len(paragraphs[0]) + 1
    for index in sorted(range(len(paragraphs)), key=lambda i: -scores[i]):
        if scores[index] <= 0:
            break
        size = len(paragraphs[index]) + len(GAP) + 2
        if index not in kept and used + size <= room:
            kept.add(index)
            used += size
    return kept


def _joined(paragraphs: list[str], kept: set[int]) -> str:
    """Return the `kept` paragraphs in page order, `GAP` where any were left out."""
    parts: list[str] = []
    for index in sorted(kept):
        if index and index - 1 not in kept:
            parts.append(GAP)
        parts.append(paragraphs[index])
    if max(kept) < len(paragraphs) - 1:
        parts.append(GAP)
    return "\n".join(parts)

"""Offline alternatives for small catalogs. This module never runs inside Jarvis."""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import Counter
from typing import TYPE_CHECKING, NamedTuple

import numpy as np
from guide_eval import CASES, native_text

from jarvis.config import Config
from jarvis_host import skills
from jarvis_host.rustguides import guides_for

if TYPE_CHECKING:
    from guide_eval import Row
    from numpy.typing import NDArray

type Vector = NDArray[np.float64]
RUST = {
    "project_repair": "Diagnose and repair bugs or regressions.",
    "security_guidance": (
        "Review and implement code handling permissions, secrets, untrusted input, "
        "file IO, network requests and access control."
    ),
    "frontend_design": "Design new interfaces and redesign UI layouts.",
    "project_setup": "Start a new project or restructure one.",
    "testing": "Build behavior test first, or write and fix tests.",
    "databases": "Find, count or change data in a database, or write queries and schemas.",
    "game_design": "Build, design or improve a game.",
    "rendered_ui": "Check a running interface in the browser.",
    "documentation": "Write and review documentation.",
    "linting": "Check formatting and lint configuration.",
}
METHODS = ("lexical", "dense_lsa", "hybrid", "reranked", "hierarchical")
MIN_LINE = 20


def catalog(surface: str) -> dict[str, str]:
    """Describe the synthetic profiles, without loading owner or plugin documents."""
    if surface == "web":
        return {
            g.name: skills.web_purpose(g) + "\n" + g.body
            for g in guides_for(Config()).every(web=True)
            if g.name not in {"pc", "rendered-ui"}
        }
    return {name: desc + "\n" + native_text(name) for name, desc in RUST.items()}


def words(text: str) -> Counter[str]:
    """Use one normalization for both documents and queries."""
    return Counter(re.findall(r"[a-z]{3,}", text.lower()))


def norm(values: Vector) -> Vector:
    """Normalize rows, leaving empty ones at zero."""
    return values / np.maximum(np.linalg.norm(values, axis=-1, keepdims=True), 1e-8)


class Index:
    """Fit TF-IDF and a 24-dimensional latent semantic index on guide text only."""

    def __init__(self, docs: dict[str, str]) -> None:
        """Build vectors for documents and their constituent lines."""
        corpus = [
            *docs.values(),
            *(line for d in docs.values() for line in d.splitlines() if len(line) > MIN_LINE),
        ]
        counts = [words(s) for s in corpus]
        df = Counter(term for doc in counts for term in doc)
        self.terms = sorted(df)
        self.idf = np.log((1 + len(corpus)) / (1 + np.array([df[t] for t in self.terms]))) + 1
        full = np.array([self.encode(d) for d in counts])
        self.lexical = full[: len(docs)].copy()
        self.latent = np.linalg.svd(full, full_matrices=False)[2][:24].T.copy()
        self.dense = norm(self.lexical @ self.latent)
        self.brief = np.array([self.encode(words(d.splitlines()[0])) for d in docs.values()])

    def encode(self, counts: Counter[str]) -> Vector:
        """Project term counts into the shared vocabulary."""
        return norm(np.log1p([counts[t] for t in self.terms]) * self.idf)

    def rank(self, text: str) -> tuple[Vector, ...]:
        """The shortlist is an advisory ranking. No tool or guide is removed at runtime."""
        query = self.encode(words(text))
        lexical = self.lexical @ query
        dense = self.dense @ norm(query @ self.latent)
        hybrid = lexical * 0.7 + dense * 0.3
        brief = self.brief @ query
        top = hybrid.argsort()[-3:]
        ranked = np.zeros_like(hybrid)
        ranked[top] = 0.5 * hybrid[top] + 0.5 * brief[top]
        hierarchy = np.zeros_like(hybrid)
        topic = brief.argsort()[-2:]
        hierarchy[topic] = lexical[topic]
        return lexical, dense, hybrid, ranked, hierarchy

    def size(self) -> int:
        """Bytes in resident numeric arrays, excluding temporary matrices and Python objects."""
        return sum(a.nbytes for a in (self.lexical, self.dense, self.latent, self.brief, self.idf))


class Example(NamedTuple):
    """One query scored by each method before choosing a threshold."""

    split: str
    scores: tuple[Vector, ...]
    expected: set[str]
    allowed: set[str]


def evaluate(
    rows: list[Example], names: list[str], method: int, threshold: float, split: str
) -> tuple[float, int, int, int, int, int]:
    """Return F1, true positives, false positives, misses, stray queries and exact sets."""
    tp = fp = fn = stray = correct = 0
    for row in rows:
        if row.split != split:
            continue
        predicted = {
            name
            for name, score in zip(names, row.scores[method], strict=True)
            if score >= threshold and name in row.allowed
        }
        tp += len(predicted & row.expected)
        fp += len(predicted - row.expected)
        fn += len(row.expected - predicted)
        stray += int(bool(predicted) and not row.expected)
        correct += int(predicted == row.expected)
    return round(2 * tp / max(1, 2 * tp + fp + fn), 4), tp, fp, fn, stray, correct


def eligible(surface: str, case: Row, names: set[str]) -> set[str]:
    """Mirror only the benchmark's three denial configurations."""
    if not case["deny"]:
        return names
    if surface == "web" and case["deny"][0] == "run_command":
        return names - {"rea", "coding-workspace"}
    return set()


def compare(surface: str, cases: list[Row]) -> None:
    """Calibrate on development families, then report one validation result per method."""
    start = time.perf_counter()
    docs = catalog(surface)
    index = Index(docs)
    setup = time.perf_counter() - start
    rows = []
    timings = []
    for case in cases:
        if case["split"] == "locked":
            continue
        start = time.perf_counter()
        scores = index.rank(case["words"])
        timings.append(time.perf_counter() - start)
        rows.append(
            Example(case["split"], scores, set(case[surface]), eligible(surface, case, set(docs)))
        )
    print(
        surface,
        "setup ms",
        round(1000 * setup, 2),
        "bytes",
        index.size(),
        "query microseconds",
        round(1e6 * statistics.median(timings)),
    )
    for method, name in enumerate(METHODS):
        thresholds = [i / 200 for i in range(1, 201)]
        threshold = max(
            thresholds, key=lambda t, m=method: (evaluate(rows, list(docs), m, t, "dev")[0], t)
        )
        print(name, threshold, evaluate(rows, list(docs), method, threshold, "validation"))


if __name__ == "__main__":
    for channel in ("web", "rust"):
        compare(channel, json.loads(CASES.read_text(encoding="utf-8")))

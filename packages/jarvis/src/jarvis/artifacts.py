"""Saved workspace artifacts: Jarvis tools to create, update, list and delete them (ADR 0061).

Artifacts live sorted under `artifacts/<category>/<slug>.<ext>` inside the user's workspace:
reports, plans, code snippets and notes. The model gives the facts and Markdown of a report or plan,
and `Reports` writes its page (ADR 0085). Any other page is a Site. All writes stay inside
`artifacts/` without following symlinks. The same operations run against either a local workspace
folder or a signed-in tester's remote workspace backend.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Protocol

from jarvis import contract
from jarvis.operations import (
    OperationError,
)

ARTIFACTS_DIR = "artifacts"
SAID: dict[str, str] = contract.TEXTS["artifact_tools"]  # to the model
PAGE_REFUSED: str = contract.TEXTS["artifacts"]["page"]
CATEGORIES: tuple[str, ...] = tuple(contract.CHOICES["artifact_category"])
KINDS: tuple[str, ...] = tuple(contract.CHOICES["artifact_kind"])
MADE: tuple[str, ...] = tuple(contract.CHOICES["artifact_made"])
BUILT = frozenset({"report", "plan"})  # whose page `Reports` writes
TYPED = tuple(kind for kind in KINDS if kind in MADE)  # what a person can write in the page
MAX_ARTIFACT_BYTES: int = contract.LIMITS["artifact"]["bytes"]
MAX_SHOWN: int = contract.LIMITS["report"]["all_bytes"]  # characters of one, as long as a report
_SLUG_MAX: int = contract.LIMITS["artifact"]["slug_characters"]
PATH_PATTERN = (
    rf"artifacts/(?:{'|'.join(CATEGORIES)})"
    rf"/[a-zA-Z0-9][a-zA-Z0-9._-]{{0,{contract.LIMITS['artifact']['name_characters'] - 1}}}"
)


def slugify(title: str) -> str:
    """Turn a title into a short lowercase ASCII slug safe for filenames."""
    cleaned = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")
    return slug[:_SLUG_MAX].rstrip("-") or "untitled"


def artifact_extension(kind: str, language: str = "") -> str:
    """Choose the file extension for an artifact `kind` and optional code `language`."""
    known = contract.CHOICES["kind_extension"].get("html" if kind in BUILT else kind)
    if known:
        return f".{known[0]}"
    return f".{contract.CHOICES['code_extension'].get(language.strip().lower(), 'txt')}"


def artifact_kind(path: str) -> str:
    """Infer viewer kind (`markdown`, `html`, or `code`) from an artifact's path."""
    _, dot, extension = path.lower().rpartition(".")
    kinds = contract.CHOICES["kind_extension"].items()
    return next((kind for kind, known in kinds if dot and extension in known), "code")


def _is_path(rel: str) -> bool:
    return bool(re.fullmatch(PATH_PATTERN, rel)) and ".." not in rel


def validate_artifact_path(rel: str) -> tuple[str, str]:
    """Validate `artifacts/<category>/<filename>` and return `(category, filename)`.

    Raises:
        ValueError: `rel` is not a clean artifact path under a known category.
    """
    if not _is_path(rel):
        raise ValueError(contract.TEXTS["artifacts"]["path_shape"])
    _, category, name = rel.split("/")
    if name in {".", ".."} or name.startswith("."):
        raise ValueError(SAID["visible"])
    return category, name


def stamp(text: str) -> str:
    """Return what tells one version of an artifact from another."""
    return hashlib.sha256(text.encode()).hexdigest()


class NotBuiltError(OperationError):
    """The page is not one that `Reports` wrote."""

    def __init__(self) -> None:
        """Say what can be done instead."""
        super().__init__(NOT_BUILT)


class Reports(Protocol):
    """Writes the page of a report or plan. Each raises `OperationError` with what went wrong."""

    def create(self, fields: dict[str, Any]) -> str:
        """Return the page of these fields."""
        ...

    def read(self, page: str) -> dict[str, Any]:
        """Return the fields a page was made from, or raise `NotBuiltError`."""
        ...

    def show(self, page: str) -> str:
        """Return the page as others get it, built anew, or raise `NotBuiltError`."""
        ...

    def update(self, page: str, changes: dict[str, Any]) -> str:
        """Return the page with these changes in it, or raise `NotBuiltError`."""
        ...


def as_shown(path: str, text: str, reports: Reports, *, earlier: bool) -> tuple[str, str]:
    """Return the kind of an artifact by what it holds, and its text as it is sent.

    Whatever way HTML came to the artifacts, only a page that our code builds is shown as a page,
    and it is built anew for that. So nothing in the file is trusted, and what the page was made
    from stays with its owner. Any other HTML is code, shown as its text. A page from before
    reports were built is `earlier`, and stays one. Without what builds pages, `reports` raises.
    """
    kind = artifact_kind(path)
    if kind != "html":
        return kind, text
    try:
        return kind, reports.show(text)
    except NotBuiltError:
        return (kind if earlier else "code"), text


NOT_BUILT: str = contract.TEXTS["artifacts"]["not_built"]

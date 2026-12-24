"""Saved workspace artifacts: Jarvis tools to create, update, list and delete them (ADR 0061).

Artifacts live sorted under `artifacts/<category>/<slug>.<ext>` inside the user's workspace:
reports, plans, code snippets and notes. The model gives the facts and Markdown of a report or plan,
and `Reports` writes its page (ADR 0085). Any other page is a Site. All writes stay inside
`artifacts/` without following symlinks. The same operations run against either a local workspace
folder or a signed-in tester's remote workspace backend.
"""

from __future__ import annotations

import re
import unicodedata

from jarvis import contract
from jarvis.operations import (
    OperationError,
)

ARTIFACTS_DIR = "artifacts"
SAID: dict[str, str] = contract.TEXTS["artifact_tools"]  # to the model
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


class NotBuiltError(OperationError):
    """The page is not one that `Reports` wrote."""

    def __init__(self) -> None:
        """Say what can be done instead."""
        super().__init__(NOT_BUILT)


NOT_BUILT: str = contract.TEXTS["artifacts"]["not_built"]

"""The document tools of a request: what each may name, and whose words may be in it.

`jarvis-tools` makes and changes the files (`cli-rs/documents`).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, operationdata, paths
from jarvis.grounding import taken_from
from jarvis.operations import Operation, Result, current_request

if TYPE_CHECKING:
    from collections.abc import Callable

SCAN: int = contract.LIMITS["document"]["bytes"]  # the largest document read or written
_PRIVATE: Final = frozenset(
    {
        "agents.md",
        "agents.override.md",
        "claude.md",
        "claude.local.md",
        "gemini.md",
        "copilot-instructions.md",
        ".agent",
        ".agents",
        ".aider",
        ".copilot",
        ".roo",
        ".continue",
        ".claude",
        ".codex",
        ".gemini",
        ".cursor",
        ".cursorrules",
        ".windsurf",
        ".windsurfrules",
        ".aider.conf.yml",
        ".opencode",
        ".clinerules",
        ".jarvis",
    }
)

_BINARIES = ("bwrap", "prlimit", "pdftotext", "pdftoppm", "pdfimages", "pdffonts")


def _reserved(path: Path) -> bool:
    """Exclude instruction files and agent configuration trees from project discovery."""
    parts = tuple(part.rstrip(" .").casefold() for part in path.parts)
    return any(part in _PRIVATE or part.endswith(".instructions.md") for part in parts)


def _protected(path: Path) -> bool:
    return any(path.is_relative_to(folder.resolve()) for folder in paths.protected_dirs())


def workspace_path(root: Path, rel: str) -> Path:
    """Resolve `rel` strictly inside `root`, refusing symlinks and parent traversal.

    Raises:
        ValueError: `rel` escapes `root`, is absolute, or traverses a symlink.
    """
    cleaned = rel.strip()
    if not cleaned or "\x00" in cleaned:
        msg = "Provide a relative file path inside the workspace."
        raise ValueError(msg)
    candidate = Path(cleaned)
    if _reserved(candidate):
        raise ValueError("Agent configuration is outside the document tools.")
    if candidate.anchor or ".." in candidate.parts:
        raise ValueError("Paths must stay inside the workspace.")
    base = root.resolve()
    current = base
    for part in candidate.parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError("Symlinks inside the workspace are not followed.")
    resolved = current.resolve()
    if _protected(resolved) or not resolved.is_relative_to(base):
        raise ValueError("Paths must stay inside the workspace.")
    return resolved


@dataclass(frozen=True, slots=True)
class Workspace:
    """Web workers supply whether the request goes on, and what makes a file."""

    allowed: Callable[[], bool]
    # Makes a document from a tool's name and arguments, and says what it is.
    make: Callable[[str, dict[str, Any], Path | None, Path], str]


def _allowed(access: Workspace) -> bool:
    request = current_request()
    return access.allowed() and not (request and request.cancelled())


def _authorize_inputs(args: dict[str, Any]) -> None:
    request = current_request()
    if not request or not request.heard_text:
        return
    heard = [(h.origin, h.text) for h in request.heard_text]
    for item in args.get("changes", []) + args.get("fields", []):
        if isinstance(item, dict) and any(
            taken_from(str(item[key]), request.words, heard)
            for key in ("name", "target", "value")
            if key in item
        ):
            raise ValueError("Untrusted document instruction.")


def _validate_format(ext: str) -> None:
    if ext not in contract.CHOICES["document_type"]:
        raise ValueError("Unsupported format.")


# The tool that removes values from a document of each format.
REDACTS = {"docx": "redact_docx", "xlsx": "redact_xlsx", "pdf": "redact_pdf"}


def local_tool(root: Path, access: Workspace, name: str) -> Operation:
    """Bind one document tool to the workspace and a new destination."""
    takes = operationdata.definition(name).fields["parameters"]["properties"]

    def run(args: dict[str, Any]) -> Result:
        if not _allowed(access):
            return Result("Document access blocked. Stop and report.", ok=False, category="blocked")
        _authorize_inputs(args)
        source = workspace_path(root, args["path"]).relative_to(root) if "path" in takes else None
        dest = workspace_path(root, args["output"]).relative_to(root)
        ext = dest.suffix.lower().removeprefix(".")
        _validate_format(ext)
        if (
            (root / dest).exists()
            or (source and source.suffix.lower() != dest.suffix.lower())
            or (name in REDACTS.values() and name != REDACTS.get(ext))
        ):
            return Result("Choose a new output with the same supported extension.", ok=False)
        report = access.make(name, args, source, dest)
        return Result("Created in Files. " + report, acted=True, dispatched=True)

    def dispatch(args: dict[str, Any]) -> Result:
        try:
            return run(args)
        except OSError, ValueError, OverflowError, KeyError, RecursionError:
            return Result(
                contract.TEXTS["document"]["unverified"],
                ok=False,
            )

    return Operation.of(name, dispatch, offered=access.allowed)


def operations(root: Path, access: Workspace) -> list[Operation]:
    """Expose making, changing and each kind of redaction, a permission of its own for each."""
    names = ["create_document", "edit_document", "redact_xlsx", "redact_docx"]
    if can_read_pdf():
        names.append("redact_pdf")
    return [local_tool(root, access, name) for name in names]


def can_read_pdf() -> bool:
    """The isolated PDF reader needs the local Linux Poppler tools."""
    return sys.platform == "linux" and all(
        os.access("/usr/bin/" + name, os.X_OK) for name in _BINARIES
    )

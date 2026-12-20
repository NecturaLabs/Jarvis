"""Saved workspace artifacts: Jarvis tools to create, update, list and delete them (ADR 0061).

Artifacts live sorted under `artifacts/<category>/<slug>.<ext>` inside the user's workspace:
research reports, plans, standalone HTML pages, code snippets and notes. All writes stay inside
`artifacts/` without following symlinks. The same operations run against either a local workspace
folder or a signed-in tester's remote workspace backend.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from importlib.resources import files
from typing import TYPE_CHECKING, Any, Protocol

from jarvis.files import write_atomic_bytes
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from pathlib import Path

ARTIFACTS_DIR = "artifacts"
CATEGORIES: tuple[str, ...] = ("research", "plans", "code", "html", "notes")
KINDS: tuple[str, ...] = ("markdown", "html", "code")
ARTIFACT_TEMPLATES: tuple[str, ...] = ("report", "plan")
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_LIST = 200
_SLUG_MAX = 80
_PATH_PATTERN = r"artifacts/(?:research|plans|code|html|notes)/[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}"
_LANG_PATTERN = r"[a-z0-9_+-]{1,24}"
_CODE_EXT: dict[str, str] = {
    "bash": ".sh",
    "c": ".c",
    "cpp": ".cpp",
    "c++": ".cpp",
    "css": ".css",
    "diff": ".diff",
    "go": ".go",
    "html": ".html",
    "java": ".java",
    "javascript": ".js",
    "js": ".js",
    "json": ".json",
    "jsx": ".jsx",
    "markdown": ".md",
    "md": ".md",
    "php": ".php",
    "py": ".py",
    "python": ".py",
    "rb": ".rb",
    "ruby": ".rb",
    "rs": ".rs",
    "rust": ".rs",
    "sh": ".sh",
    "shell": ".sh",
    "sql": ".sql",
    "svg": ".svg",
    "toml": ".toml",
    "ts": ".ts",
    "tsx": ".tsx",
    "typescript": ".ts",
    "xml": ".xml",
    "yaml": ".yaml",
    "yml": ".yaml",
}


def slugify(title: str) -> str:
    """Turn a title into a short lowercase ASCII slug safe for filenames."""
    cleaned = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")
    return slug[:_SLUG_MAX].rstrip("-") or "untitled"


def load_artifact_template(kind: str) -> str:
    """Return the shipped light/dark one-page sidebar HTML starter template.

    Raises:
        ValueError: `kind` is not one of `ARTIFACT_TEMPLATES`.
    """
    if kind not in ARTIFACT_TEMPLATES:
        msg = f"Template must be one of {list(ARTIFACT_TEMPLATES)}."
        raise ValueError(msg)
    return (
        files("jarvis.prompts")
        .joinpath("templates", f"artifact-{kind}.html")
        .read_text(encoding="utf-8")
    )


def artifact_extension(kind: str, language: str = "") -> str:
    """Choose the file extension for an artifact `kind` and optional code `language`."""
    if kind == "markdown":
        return ".md"
    if kind == "html":
        return ".html"
    return _CODE_EXT.get(language.strip().lower(), ".txt")


def artifact_kind(path: str) -> str:
    """Infer viewer kind (`markdown`, `html`, or `code`) from an artifact's path."""
    lower = path.lower()
    if lower.endswith((".md", ".markdown")):
        return "markdown"
    if lower.endswith((".html", ".htm")):
        return "html"
    return "code"


def validate_artifact_path(rel: str) -> tuple[str, str]:
    """Validate `artifacts/<category>/<filename>` and return `(category, filename)`.

    Raises:
        ValueError: `rel` is not a clean artifact path under a known category.
    """
    if not re.fullmatch(_PATH_PATTERN, rel) or ".." in rel:
        msg = "Use an artifact path under artifacts/<category>/<filename>."
        raise ValueError(msg)
    _, category, name = rel.split("/")
    if name in {".", ".."} or name.startswith("."):
        msg = "Use a visible artifact filename."
        raise ValueError(msg)
    return category, name


@dataclass(frozen=True, slots=True)
class ArtifactEntry:
    """One saved artifact in the user's workspace."""

    path: str
    category: str
    name: str
    kind: str
    size: int


class ArtifactBackend(Protocol):
    """Storage interface for workspace artifacts (local folder or remote gateway)."""

    def create(self, rel: str, data: bytes, *, overwrite: bool) -> ArtifactEntry:
        """Create a new artifact at `rel`."""
        ...

    def update(self, rel: str, data: bytes) -> ArtifactEntry:
        """Replace an existing artifact at `rel`."""
        ...

    def list_all(self, category: str | None = None) -> list[ArtifactEntry]:
        """List saved artifacts, optionally filtered to one category."""
        ...

    def delete(self, rel: str) -> str:
        """Delete the artifact at `rel` and return its normalized path."""
        ...


class LocalArtifactBackend:
    """Store artifacts sorted under `<workspace>/artifacts/<category>/`, refusing symlinks."""

    def __init__(self, workspace: Path) -> None:
        """Bind storage to `workspace`."""
        super().__init__()
        self._workspace = workspace

    def _safe_dir(self, *parts: str, create: bool) -> Path:
        current = self._workspace
        if create:
            current.mkdir(parents=True, exist_ok=True)
        if current.is_symlink():
            msg = "Workspace root cannot be a symlink."
            raise OperationError(msg)
        for part in parts:
            current /= part
            if current.is_symlink():
                msg = "Refused to follow a symbolic link inside artifacts/."
                raise OperationError(msg)
            if create:
                current.mkdir(exist_ok=True)
        return current

    def create(self, rel: str, data: bytes, *, overwrite: bool) -> ArtifactEntry:
        """Create an artifact under `artifacts/<category>/<name>`, refusing symlinks.

        Raises:
            OperationError: the path is invalid, already exists without `overwrite`, or is a link.
        """
        category, name = validate_artifact_path(rel)
        folder = self._safe_dir(ARTIFACTS_DIR, category, create=True)
        target = folder / name
        if target.is_symlink():
            msg = "Refused to overwrite a symbolic link."
            raise OperationError(msg)
        if target.exists() and not overwrite:
            msg = (
                f"{rel} already exists. Use artifact_update to replace it, "
                "or call artifact_create with overwrite=true."
            )
            raise OperationError(msg)
        if target.is_dir():
            msg = f"{rel} is a folder, not an artifact file."
            raise OperationError(msg)
        write_atomic_bytes(target, data, 0o600)
        return ArtifactEntry(rel, category, name, artifact_kind(rel), len(data))

    def update(self, rel: str, data: bytes) -> ArtifactEntry:
        """Replace an existing artifact file under `artifacts/`.

        Raises:
            OperationError: the artifact does not exist or is a symbolic link.
        """
        category, name = validate_artifact_path(rel)
        folder = self._safe_dir(ARTIFACTS_DIR, category, create=False)
        target = folder / name
        if target.is_symlink() or not target.is_file():
            msg = f"{rel} was not found. Call artifact_list to see saved artifacts."
            raise OperationError(msg)
        write_atomic_bytes(target, data, 0o600)
        return ArtifactEntry(rel, category, name, artifact_kind(rel), len(data))

    def list_all(self, category: str | None = None) -> list[ArtifactEntry]:
        """List saved artifacts sorted by category and filename, skipping symlinks."""
        base = self._workspace / ARTIFACTS_DIR
        if base.is_symlink() or not base.is_dir():
            return []
        wanted = (category,) if category in CATEGORIES else CATEGORIES
        found: list[ArtifactEntry] = []
        for cat in wanted:
            folder = base / cat
            if folder.is_symlink() or not folder.is_dir():
                continue
            for item in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
                if item.is_symlink() or not item.is_file() or item.name.startswith("."):
                    continue
                rel = f"{ARTIFACTS_DIR}/{cat}/{item.name}"
                try:
                    size = item.stat().st_size
                except OSError:
                    continue
                found.append(ArtifactEntry(rel, cat, item.name, artifact_kind(rel), size))
                if len(found) >= MAX_LIST:
                    return found
        return found

    def delete(self, rel: str) -> str:
        """Delete one saved artifact under `artifacts/`.

        Raises:
            OperationError: the artifact does not exist or is a symbolic link.
        """
        category, name = validate_artifact_path(rel)
        folder = self._safe_dir(ARTIFACTS_DIR, category, create=False)
        target = folder / name
        if target.is_symlink() or not target.is_file():
            msg = f"{rel} was not found."
            raise OperationError(msg)
        target.unlink()
        return rel


class ArtifactOps:
    """Typed Jarvis operations for creating, updating, listing and deleting workspace artifacts."""

    def __init__(self, backend: ArtifactBackend) -> None:
        """Bind operations to `backend`."""
        super().__init__()
        self._backend = backend

    @classmethod
    def for_workspace(cls, workspace: Path) -> ArtifactOps:
        """Build `ArtifactOps` backed by `<workspace>/artifacts/`."""
        return cls(LocalArtifactBackend(workspace))

    @classmethod
    def operations_for(cls, workspace: Path | None) -> list[Operation]:
        """Return artifact operations for `workspace`, or none when no workspace is set."""
        return cls.for_workspace(workspace).operations() if workspace is not None else []

    def operations(self) -> list[Operation]:
        """Return the four artifact operations."""
        return [
            Operation(
                name="artifact_create",
                description=(
                    "Save a new document under artifacts/<category>/ in the workspace. "
                    "Use by default for research reports, plans, standalone HTML pages, "
                    "and reusable code."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1, "maxLength": 120},
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                        "kind": {"type": "string", "enum": list(KINDS)},
                        "content": {"type": "string", "minLength": 1},
                        "language": {"type": "string", "pattern": _LANG_PATTERN},
                        "overwrite": {"type": "boolean"},
                    },
                    "required": ["title", "category", "kind", "content"],
                    "additionalProperties": False,
                },
                run=self._create,
                side_effect=True,
                contained=True,
                targets=("title",),
                audit_text=False,
                spoken_summary=lambda args: f"save artifact {args.get('title', '')}",
            ),
            Operation(
                name="artifact_update",
                description=(
                    "Replace the content of an existing artifact under artifacts/. "
                    "Pass its workspace path from artifact_create or artifact_list."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "pattern": _PATH_PATTERN},
                        "content": {"type": "string", "minLength": 1},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                run=self._update,
                side_effect=True,
                contained=True,
                targets=("path",),
                audit_text=False,
                spoken_summary=lambda args: f"update artifact {args.get('path', '')}",
            ),
            Operation(
                name="artifact_list",
                description="List saved artifacts sorted under artifacts/, optionally by category.",
                parameters={
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                    },
                    "additionalProperties": False,
                },
                run=self._list,
                side_effect=False,
                contained=True,
            ),
            Operation(
                name="artifact_delete",
                description="Delete one saved artifact under artifacts/ by its workspace path.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "pattern": _PATH_PATTERN},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                run=self._delete,
                side_effect=True,
                contained=True,
                targets=("path",),
                audit_text=False,
                spoken_summary=lambda args: f"delete artifact {args.get('path', '')}",
            ),
        ]

    @staticmethod
    def _encode(content: str) -> bytes:
        if "\x00" in content:
            msg = "Artifact content cannot hold null bytes."
            raise OperationError(msg)
        data = content.encode("utf-8")
        if len(data) > MAX_ARTIFACT_BYTES:
            limit_kb = MAX_ARTIFACT_BYTES // 1024
            msg = f"Artifact exceeds the {limit_kb} KB size limit."
            raise OperationError(msg)
        return data

    def _create(self, args: dict[str, Any]) -> Result:
        title = str(args["title"])
        category = str(args["category"])
        kind = str(args["kind"])
        language = str(args.get("language", ""))
        overwrite = bool(args.get("overwrite"))
        data = self._encode(str(args["content"]))
        ext = artifact_extension(kind, language)
        rel = f"{ARTIFACTS_DIR}/{category}/{slugify(title)}{ext}"
        try:
            entry = self._backend.create(rel, data, overwrite=overwrite)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc
        return Result(f"Saved artifact {entry.path} ({entry.size:,} bytes).")

    def _update(self, args: dict[str, Any]) -> Result:
        rel = str(args["path"])
        data = self._encode(str(args["content"]))
        try:
            entry = self._backend.update(rel, data)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc
        return Result(f"Updated artifact {entry.path} ({entry.size:,} bytes).")

    def _list(self, args: dict[str, Any]) -> Result:
        raw_cat = args.get("category")
        category = str(raw_cat) if isinstance(raw_cat, str) else None
        try:
            entries = self._backend.list_all(category)
        except OSError as exc:
            raise OperationError(str(exc)) from exc
        entries = [
            item
            for item in entries
            if re.fullmatch(_PATH_PATTERN, item.path) and ".." not in item.path
        ]
        if not entries:
            scope = f" under artifacts/{category}/" if category else ""
            return Result(f"No saved artifacts{scope}.")
        lines = [f"- {item.path} ({item.kind}, {item.size:,} bytes)" for item in entries]
        return Result("\n".join(lines), origin=Origin.FILE)

    def _delete(self, args: dict[str, Any]) -> Result:
        rel = str(args["path"])
        try:
            removed = self._backend.delete(rel)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc
        return Result(f"Deleted artifact {removed}.")

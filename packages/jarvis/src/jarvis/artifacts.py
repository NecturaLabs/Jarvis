"""Saved workspace artifacts: Jarvis tools to create, update, list and delete them (ADR 0061).

Artifacts live sorted under `artifacts/<category>/<slug>.<ext>` inside the user's workspace:
reports, plans, code snippets and notes. The model gives the facts and Markdown of a report or plan,
and `Reports` writes its page (ADR 0085). Any other page is a Site. All writes stay inside
`artifacts/` without following symlinks. The same operations run against either a local workspace
folder or a signed-in tester's remote workspace backend.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from jarvis import contract
from jarvis.files import write_atomic_bytes
from jarvis.operations import Operation, OperationError, OperationRefusedError, Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from pathlib import Path

ARTIFACTS_DIR = "artifacts"
CATEGORIES: tuple[str, ...] = tuple(contract.CHOICES["artifact_category"])
KINDS: tuple[str, ...] = tuple(contract.CHOICES["artifact_kind"])
MADE: tuple[str, ...] = tuple(contract.CHOICES["artifact_made"])
BUILT = frozenset({"report", "plan"})  # whose page `Reports` writes
TYPED = tuple(kind for kind in KINDS if kind in MADE)  # what a person can write in the page
MAX_ARTIFACT_BYTES: int = contract.LIMITS["artifact"]["bytes"]
MAX_LIST = 200
MAX_SHOWN: int = contract.LIMITS["report"]["all_bytes"]  # characters of one, as long as a report
_SLUG_MAX: int = contract.LIMITS["artifact"]["slug_characters"]
_TITLE_MAX: int = contract.LIMITS["artifact"]["title_characters"]
_PATH_PATTERN = (
    rf"artifacts/(?:{'|'.join(CATEGORIES)})"
    rf"/[a-zA-Z0-9][a-zA-Z0-9._-]{{0,{contract.LIMITS['artifact']['name_characters'] - 1}}}"
)
_LANG_PATTERN = r"[a-z0-9_+-]{1,24}"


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


def validate_artifact_path(rel: str) -> tuple[str, str]:
    """Validate `artifacts/<category>/<filename>` and return `(category, filename)`.

    Raises:
        ValueError: `rel` is not a clean artifact path under a known category.
    """
    if not re.fullmatch(_PATH_PATTERN, rel) or ".." in rel:
        raise ValueError(contract.TEXTS["artifacts"]["path_shape"])
    _, category, name = rel.split("/")
    if name in {".", ".."} or name.startswith("."):
        msg = "Use a visible artifact filename."
        raise ValueError(msg)
    return category, name


PAGE_REFUSED = (
    "A web page among the artifacts can only be a report or plan that artifact_create builds. "
    "Write any other page outside artifacts/ and host it with site_manage."
)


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

    def update(self, page: str, changes: dict[str, Any]) -> str:
        """Return the page with these changes in it, or raise `NotBuiltError`."""
        ...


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

    def read(self, rel: str) -> str:
        """Return the text of the artifact at `rel`."""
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

    def read(self, rel: str) -> str:
        """Return the text of an artifact, refusing links.

        Raises:
            OperationError: there is no such artifact, or it is no text of an artifact's size.
        """
        category, name = validate_artifact_path(rel)
        target = self._safe_dir(ARTIFACTS_DIR, category, create=False) / name
        if target.is_symlink() or not target.is_file():
            msg = f"{rel} was not found. Call artifact_list to see saved artifacts."
            raise OperationError(msg)
        with target.open("rb") as file:
            data = file.read(MAX_ARTIFACT_BYTES + 1)
        if len(data) > MAX_ARTIFACT_BYTES:
            msg = f"{rel} is too large to change."
            raise OperationError(msg)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            msg = f"{rel} is not text."
            raise OperationError(msg) from None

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


_FIELDS = ("status", "facts", "sections", "sources")
CHANGED = "The artifact changed meanwhile. Show it again with artifact_list before changing it."
# It never quotes the report: its text is a file's, and only a result says so.
UNSEEN = "Not changed. Show what it holds with artifact_list and its path first, then change it."
NOT_BUILT = (
    "This page is not a report or plan that Jarvis built, so it cannot be changed here. Make a "
    "report or plan with artifact_create, or host the page with site_manage."
)


def _new_path(args: dict[str, Any]) -> str:
    extension = artifact_extension(str(args["kind"]), str(args.get("language", "")))
    return f"{ARTIFACTS_DIR}/{args['category']}/{slugify(str(args['title']))}{extension}"


def _list_of(
    fields: dict[str, Any], *required: str, most: int = 0, about: str = ""
) -> dict[str, Any]:
    said: dict[str, Any] = {"description": about} if about else {}
    if most:
        said["maxItems"] = most
    # A key it does not name is refused without saying so here: every request carries this.
    item = {"type": "object", "properties": fields, "required": list(required)}
    return {"type": "array", **said, "items": item}


def _report_fields(*, new: bool) -> dict[str, Any]:
    """Return the schema of what a report or plan is made from, or of a change to one.

    `Reports` checks every limit and says what is too much. A limit is named here only where the
    check of all tools' arguments would stop at less.
    """
    most = contract.LIMITS["report"]
    text = {"type": "string"}
    long = {**text, "maxLength": most["source_characters"]}
    icons = {"enum": list(contract.CHOICES["section_icon"])} if new else {}
    section = {
        "name": text,
        "icon": {**text, **icons},
        "content": {**text, "maxLength": most["section_characters"]},
    }
    about = (
        "Of a report or plan, in Markdown without HTML. A quote that opens the first section is "
        "the main point. ```figures with label: value lines shows large numbers. ```chart draws "
        "chart JSON as in chat, and Mermaid stays text. [1] links to source 1. In a plan, a "
        "heading above - [x] tasks is a phase."
        if new
        else "Only those to replace by name or add. Empty content removes one."
    )
    status = {"description": "How sure a report is, or how far a plan is."} if new else {}
    return {
        "status": {**text, **status},
        "facts": _list_of(
            {"label": text, "value": text},
            "label",
            "value",
            about="Shown at the top, such as date and scope." if new else "",
        ),
        "sections": _list_of(
            section, *(section if new else ("name", "content")), most=most["sections"], about=about
        ),
        "sources": _list_of({"text": long, "url": long}, "text", most=most["sources"]),
    }


class ArtifactOps:
    """Typed Jarvis operations for creating, updating, listing and deleting workspace artifacts."""

    def __init__(self, backend: ArtifactBackend, reports: Reports) -> None:
        """Bind operations to `backend`, with `reports` for the pages of reports and plans."""
        super().__init__()
        self._backend = backend
        self._reports = reports
        self._seen: dict[str, str] = {}  # the version of each report the model was shown

    @classmethod
    def operations_for(cls, workspace: Path | None, reports: Reports) -> list[Operation]:
        """Return artifact operations for `workspace`, or none when no workspace is set."""
        if workspace is None:
            return []
        return cls(LocalArtifactBackend(workspace), reports).operations()

    def operations(self) -> list[Operation]:
        """Return the four artifact operations."""
        return [
            Operation(
                name="artifact_create",
                description=(
                    "Save a new artifact: a report or plan, whose page Jarvis designs from your "
                    "sections, or Markdown notes or code in content. Any other web page is a Site "
                    "(site_manage)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1, "maxLength": _TITLE_MAX},
                        "category": {
                            "type": "string",
                            "enum": [name for name in CATEGORIES if name != "html"],
                        },
                        "kind": {"type": "string", "enum": list(MADE)},
                        "content": {"type": "string", "minLength": 1},
                        "language": {"type": "string", "pattern": _LANG_PATTERN},
                        **_report_fields(new=True),
                        "overwrite": {"type": "boolean"},
                    },
                    "required": ["title", "category", "kind"],
                    "additionalProperties": False,
                },
                run=self._create,
                prepare=self._made,
                side_effect=True,
                contained=True,
                targets=("title",),
                audit_text=False,
                spoken_summary=lambda args: f"save artifact {args.get('title', '')}",
            ),
            Operation(
                name="artifact_update",
                description=(
                    "Change an artifact by its path. Of a report or plan give only what changes, "
                    "and of any other file its whole new content."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "pattern": _PATH_PATTERN},
                        "content": {"type": "string", "minLength": 1},
                        "title": {"type": "string", "maxLength": _TITLE_MAX},
                        **_report_fields(new=False),
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                run=self._update,
                prepare=self._changed,
                side_effect=True,
                contained=True,
                targets=("path",),
                audit_text=False,
                spoken_summary=lambda args: f"update artifact {args.get('path', '')}",
            ),
            Operation(
                name="artifact_list",
                description=(
                    "List saved artifacts, optionally by category. With a path, show what that "
                    "artifact holds."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                        "path": {"type": "string", "pattern": _PATH_PATTERN},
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

    def _made(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the page of a report or plan as their content.

        Raises:
            OperationError: the arguments of one kind were given for another, or none.
        """
        given = {name: args[name] for name in _FIELDS if name in args}
        if args["kind"] not in BUILT:
            if given or not args.get("content"):
                msg = f"Give {args['kind']} its text in content, and nothing of a report."
                raise OperationError(msg)
            return args
        if {"part", "more"} & args.keys():
            msg = "Send a report or plan whole. Add more sections later with artifact_update."
            raise OperationError(msg)
        if "content" in args or not given.get("sections"):
            msg = f"Give a {args['kind']} its text in sections, not in content."
            raise OperationError(msg)
        page = self._reports.create({"kind": args["kind"], "title": args["title"], **given})
        self._seen[_new_path(args)] = stamp(page)
        kept = {name: value for name, value in args.items() if name not in given}
        return {**kept, "content": page}

    def _changed(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the whole new page of a report or plan as their content.

        Raises:
            OperationError: the file or the arguments do not fit each other.
            OperationRefusedError: the model has not seen what it is about to change.
        """
        changes = {name: args[name] for name in ("title", *_FIELDS) if name in args}
        rel = str(args["path"])
        if artifact_kind(rel) != "html":
            if changes or not args.get("content"):
                msg = "Give this file its whole new text in content, and nothing of a report."
                raise OperationError(msg)
            return args
        page = self._opened(rel)
        self._reports.read(page)
        if "content" in args or not changes:
            msg = "Give what changes in title, status, facts, sections or sources, not in content."
            raise OperationError(msg)
        if self._seen.get(rel) != stamp(page):
            raise OperationRefusedError(UNSEEN)
        changed = self._reports.update(page, changes)
        self._seen[rel] = stamp(changed)
        return {"path": rel, "content": changed, "built": stamp(page)}

    def _opened(self, rel: str) -> str:
        try:
            return self._backend.read(rel)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc

    def _shown(self, rel: str) -> str:
        """Return what an artifact holds: the fields of a report or plan, or its text.

        Raises:
            OperationError: it cannot be read, or it is too long to show at once.
        """
        text = self._opened(rel)
        if artifact_kind(rel) == "html":
            with suppress(NotBuiltError):
                fields = self._reports.read(text)
                self._seen[rel] = stamp(text)
                return json.dumps(fields, ensure_ascii=False)
        if len(text) > MAX_SHOWN:
            msg = f"{rel} is too long to show at once. Read its passages with read_file."
            raise OperationError(msg)
        return text

    def _create(self, args: dict[str, Any]) -> Result:
        overwrite = bool(args.get("overwrite"))
        data = self._encode(str(args["content"]))
        try:
            entry = self._backend.create(_new_path(args), data, overwrite=overwrite)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc
        return Result(f"Saved artifact {entry.path} ({entry.size:,} bytes).")

    def _update(self, args: dict[str, Any]) -> Result:
        rel = str(args["path"])
        data = self._encode(str(args["content"]))
        try:
            if "built" in args and stamp(self._backend.read(rel)) != args["built"]:
                raise OperationError(CHANGED)
            entry = self._backend.update(rel, data)
        except (ValueError, OSError) as exc:
            raise OperationError(str(exc)) from exc
        return Result(f"Updated artifact {entry.path} ({entry.size:,} bytes).")

    def _list(self, args: dict[str, Any]) -> Result:
        if rel := str(args.get("path", "")):
            return Result(self._shown(rel), origin=Origin.FILE)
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

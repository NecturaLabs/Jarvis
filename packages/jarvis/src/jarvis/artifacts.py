"""Saved workspace artifacts: Jarvis tools to create, update, list and delete them (ADR 0061).

Artifacts live sorted under `artifacts/<category>/<slug>.<ext>` inside the user's workspace:
reports, plans, code snippets and notes. The model gives the facts and Markdown of a report or plan,
and `Reports` writes its page (ADR 0085). Any other page is a Site. All writes stay inside
`artifacts/` without following symlinks. The same operations run against either a local workspace
folder or a signed-in tester's remote workspace backend.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import stat
import unicodedata
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

from jarvis import contract
from jarvis.files import FolderBusyError, alone_in, write_atomic_bytes
from jarvis.operations import (
    Operation,
    OperationError,
    OperationNudgeError,
    Result,
    cut_inert,
    inert_chars,
    reached,
)
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

ARTIFACTS_DIR = "artifacts"
SAID: dict[str, str] = contract.TEXTS["artifact_tools"]  # to the model
PAGE_REFUSED: str = contract.TEXTS["artifacts"]["page"]
CATEGORIES: tuple[str, ...] = tuple(contract.CHOICES["artifact_category"])
KINDS: tuple[str, ...] = tuple(contract.CHOICES["artifact_kind"])
MADE: tuple[str, ...] = tuple(contract.CHOICES["artifact_made"])
BUILT = frozenset({"report", "plan"})  # whose page `Reports` writes
TYPED = tuple(kind for kind in KINDS if kind in MADE)  # what a person can write in the page
MAX_ARTIFACT_BYTES: int = contract.LIMITS["artifact"]["bytes"]
_FILE: dict[str, Any] = {"type": "string", "maxLength": MAX_ARTIFACT_BYTES}
MAX_LIST = 200
MAX_SHOWN: int = contract.LIMITS["report"]["all_bytes"]  # characters of one, as long as a report
_SLUG_MAX: int = contract.LIMITS["artifact"]["slug_characters"]
_TITLE_MAX: int = contract.LIMITS["artifact"]["title_characters"]
_PATH_PATTERN = (
    rf"artifacts/(?:{'|'.join(CATEGORIES)})"
    rf"/[a-zA-Z0-9][a-zA-Z0-9._-]{{0,{contract.LIMITS['artifact']['name_characters'] - 1}}}"
)
_AROUND = 200  # characters that a result may have around what is shown
_LEAST = 200  # characters shown at a time, however little room there is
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


def _is_path(rel: str) -> bool:
    return bool(re.fullmatch(_PATH_PATTERN, rel)) and ".." not in rel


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

    def update(self, rel: str, data: bytes, *, built: str = "") -> ArtifactEntry:
        """Replace an existing artifact at `rel`, only the version `built` when it is given."""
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


def _rights(target: Path, rel: str) -> int:
    """Return the rights that a file keeps when it is written, or those of a new one.

    Raises:
        OperationError: it has a second name on disk, which may stand for a file of somebody else.
    """
    try:
        found = target.lstat()
    except FileNotFoundError:
        return 0o600
    if found.st_nlink > 1:
        raise OperationError(SAID["linked"].format(path=rel))
    return found.st_mode & 0o666


def _version(target: Path) -> tuple[int, ...]:
    """Return what tells a file from another and from itself written again, nothing when none is."""
    try:
        found = target.lstat()
    except FileNotFoundError, NotADirectoryError:
        return ()
    return (found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


def _is_folder(path: Path) -> bool:
    """Return whether a folder is there, and no link to one; other errors are raised."""
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError, NotADirectoryError:
        return False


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
            raise OperationError(SAID["root_link"])
        for part in parts:
            current /= part
            if current.is_symlink():
                raise OperationError(SAID["folder_link"])
            if create:
                current.mkdir(exist_ok=True)
        return current

    @contextmanager
    def _alone_with(self, rel: str, found: tuple[int, ...]) -> Generator[None]:
        """Keep others out of the folder of the file whose version was `found`, or of none.

        Raises:
            OperationError: others held the folder, or put something else or a link there.
        """
        category, name = validate_artifact_path(rel)
        folder = self._workspace / ARTIFACTS_DIR / category
        try:
            with alone_in(folder):
                self._safe_dir(ARTIFACTS_DIR, category, create=False)
                if _version(folder / name) != found:
                    raise OperationError(CHANGED)
                yield
        except FolderBusyError as exc:
            raise OperationError(SAID["late"].format(path=rel)) from exc
        except FileNotFoundError as exc:
            raise OperationError(CHANGED) from exc

    def create(self, rel: str, data: bytes, *, overwrite: bool) -> ArtifactEntry:
        """Create an artifact under `artifacts/<category>/<name>`, refusing symlinks.

        Raises:
            OperationError: the path is invalid, already exists without `overwrite`, or is a link.
        """
        category, name = validate_artifact_path(rel)
        folder = self._safe_dir(ARTIFACTS_DIR, category, create=True)
        target = folder / name
        found = _version(target)
        if target.is_symlink():
            raise OperationError(SAID["link"])
        if target.exists() and not overwrite:
            raise OperationError(SAID["exists"].format(path=rel))
        if target.is_dir():
            raise OperationError(SAID["folder"].format(path=rel))
        with self._alone_with(rel, found):
            write_atomic_bytes(target, data, _rights(target, rel))
        return ArtifactEntry(rel, category, name, artifact_kind(rel), len(data))

    def update(self, rel: str, data: bytes, *, built: str = "") -> ArtifactEntry:
        """Replace an existing artifact file under `artifacts/`.

        Raises:
            OperationError: the artifact does not exist, is a symbolic link, or is no longer the
                version `built` that the new one was made from.
        """
        category, name = validate_artifact_path(rel)
        folder = self._safe_dir(ARTIFACTS_DIR, category, create=False)
        target = folder / name
        found = _version(target)
        if target.is_symlink() or not target.is_file():
            raise OperationError(SAID["missing"].format(path=rel))
        if built and stamp(self.read(rel)) != built:
            raise OperationError(CHANGED)
        with self._alone_with(rel, found):
            write_atomic_bytes(target, data, _rights(target, rel))
        return ArtifactEntry(rel, category, name, artifact_kind(rel), len(data))

    def read(self, rel: str) -> str:
        """Return the text of an artifact, refusing links.

        Raises:
            OperationError: there is no such artifact, or it is no text of an artifact's size.
        """
        category, name = validate_artifact_path(rel)
        target = self._safe_dir(ARTIFACTS_DIR, category, create=False) / name
        if not _version(target) or target.is_symlink() or not target.is_file():
            raise OperationError(SAID["missing"].format(path=rel))
        _rights(target, rel)
        with target.open("rb") as file:
            data = file.read(MAX_ARTIFACT_BYTES + 1)
        if len(data) > MAX_ARTIFACT_BYTES:
            raise OperationError(SAID["large"].format(path=rel))
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise OperationError(SAID["not_text"].format(path=rel)) from None

    def list_all(self, category: str | None = None) -> list[ArtifactEntry]:
        """List saved artifacts sorted by category and filename, skipping symlinks."""
        base = self._workspace / ARTIFACTS_DIR
        if not _is_folder(base):
            return []
        wanted = (category,) if category in CATEGORIES else CATEGORIES
        found: list[ArtifactEntry] = []
        for cat in wanted:
            folder = base / cat
            if not _is_folder(folder):
                continue
            for item in sorted(folder.iterdir(), key=lambda p: (p.name.lower(), p.name)):
                rel = f"{ARTIFACTS_DIR}/{cat}/{item.name}"
                if not _is_path(rel):
                    continue
                try:
                    there = item.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(there.st_mode):
                    continue
                found.append(ArtifactEntry(rel, cat, item.name, artifact_kind(rel), there.st_size))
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
        found = _version(target)
        if target.is_symlink() or not target.is_file():
            raise OperationError(SAID["gone"].format(path=rel))
        with self._alone_with(rel, found):
            target.unlink()
        return rel


_FIELDS = ("status", "facts", "sections", "sources")
CHANGED = SAID["changed"]
# It never quotes the report: its text is a file's, and only a result says so.
UNSEEN_SECTION, UNSEEN = SAID["unseen_section"], SAID["unseen"]
NOT_BUILT: str = contract.TEXTS["artifacts"]["not_built"]


def _why(exc: ValueError | OSError) -> str:
    """Return what the model is told of it: of the disk only why, not where."""
    if isinstance(exc, OSError):
        return SAID["disk"].format(why=exc.strerror or type(exc).__name__)
    return str(exc)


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


def _sections(fields: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {section["name"]: section for section in fields["sections"]}


@dataclass(slots=True)
class Known:
    """What the model got whole of one version: each a section ("": the rest) and its part.

    Part 0 is all of them.
    """

    version: str
    parts: set[tuple[str, int]] = field(default_factory=set[tuple[str, int]])

    def has(self, name: str, count: int) -> bool:
        """Whether the model got a section whole, which has `count` parts."""
        numbers = range(1, count + 1)
        return (name, 0) in self.parts or all((name, part) in self.parts for part in numbers)


class ArtifactOps:
    """Typed Jarvis operations for creating, updating, listing and deleting workspace artifacts."""

    def __init__(self, backend: ArtifactBackend, reports: Reports, room: int = MAX_SHOWN) -> None:
        """Bind operations to `backend`, with `reports` for the pages of reports and plans.

        `room` is how many characters of a result the model gets.
        """
        super().__init__()
        self._backend = backend
        self._reports = reports
        self._room = max(_LEAST, room - _AROUND)
        self.seen: dict[str, Known] = {}

    @classmethod
    def operations_for(
        cls, workspace: Path | None, reports: Reports, room: int = MAX_SHOWN
    ) -> list[Operation]:
        """Return artifact operations for `workspace`, or none when no workspace is set."""
        if workspace is None:
            return []
        return cls(LocalArtifactBackend(workspace), reports, room).operations()

    def operations(self) -> list[Operation]:
        """Return the four artifact operations."""
        return [
            Operation(
                name="artifact_create",
                description=(
                    "Save a new artifact: a report or plan, whose page Jarvis designs from your "
                    "sections, or Markdown notes or code in content. Findings or a comparison to "
                    "keep or pass on is a report. Any other page is a Site (site_manage)."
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
                        "content": {**_FILE, "minLength": 1},
                        "language": {"type": "string", "pattern": _LANG_PATTERN},
                        **_report_fields(new=True),
                        "overwrite": {"type": "boolean"},
                    },
                    "required": ["title", "category", "kind"],
                    "additionalProperties": False,
                },
                run=self.create,
                prepare=self.made,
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
                        "content": {**_FILE, "minLength": 1},
                        "title": {"type": "string", "maxLength": _TITLE_MAX},
                        **_report_fields(new=False),
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                run=self.update,
                prepare=self.changed,
                side_effect=True,
                contained=True,
                targets=("path",),
                audit_text=False,
                spoken_summary=lambda args: f"update artifact {args.get('path', '')}",
            ),
            Operation(
                name="artifact_list",
                description=(
                    "List saved artifacts, or show the one at path, or its section or part."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                        "path": {"type": "string", "pattern": _PATH_PATTERN},
                        "section": {"type": "string"},
                        "part": {"type": "integer", "minimum": 1},
                    },
                    "additionalProperties": False,
                },
                run=self.listed,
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
                run=self.delete,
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
            raise OperationError(SAID["nulls"])
        data = content.encode("utf-8")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise OperationError(SAID["size"].format(limit=MAX_ARTIFACT_BYTES // 1024))
        return data

    def made(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the page of a report or plan as their content.

        Raises:
            OperationError: the arguments of one kind were given for another, or none.
        """
        given = {name: args[name] for name in _FIELDS if name in args}
        if args["kind"] not in BUILT:
            if given or not args.get("content"):
                raise OperationError(SAID["only_content"].format(kind=args["kind"]))
            return args
        if {"part", "more"} & args.keys():
            raise OperationError(SAID["whole"])
        if "content" in args or not given.get("sections"):
            raise OperationError(SAID["only_sections"].format(kind=args["kind"]))
        page = self._reports.create({"kind": args["kind"], "title": args["title"], **given})
        known = set(self._pieces(self._reports.read(page), page))
        self.wrote(_new_path(args), stamp(page), known)
        kept = {name: value for name, value in args.items() if name not in given}
        return {**kept, "content": page}

    def changed(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments with the whole new page of a report or plan as their content.

        Raises:
            OperationError: the file or the arguments do not fit each other.
            OperationNudgeError: the model has not seen what it is about to change.
        """
        changes = {name: args[name] for name in ("title", *_FIELDS) if name in args}
        rel = str(args["path"])
        if artifact_kind(rel) != "html":
            if changes or not args.get("content"):
                raise OperationError(SAID["file_content"])
            return args
        page = self._opened(rel)
        fields = self._reports.read(page)
        pieces = self._pieces(fields, page)
        if "content" in args or not changes:
            raise OperationError(SAID["changes"])
        known = self.known(rel, stamp(page))
        seen = {one for one, parts in pieces.items() if known.has(one, len(parts))}
        # The same change may come again once the model has read what is missing.
        if "" not in seen:
            raise OperationNudgeError(UNSEEN, category="incomplete")
        changed = self._reports.update(page, changes)
        # What the change does is asked of the pages: only their builder knows which section a
        # name means, however it is written.
        before, after = _sections(fields), _sections(self._reports.read(changed))
        if any(after.get(name) != section for name, section in before.items() if name not in seen):
            raise OperationNudgeError(UNSEEN_SECTION, category="incomplete")
        written = {name for name, section in after.items() if before.get(name) != section}
        self.wrote(rel, stamp(changed), {"", *seen, *written})
        return {"path": rel, "content": changed, "built": stamp(page)}

    def wrote(self, rel: str, version: str, known: set[str]) -> None:
        """Note what the model knows of a page it wrote: what is new there, and what it had seen."""
        self.seen[rel] = Known(version, {(name, 0) for name in known})

    def _opened(self, rel: str) -> str:
        try:
            return self._backend.read(rel)
        except (ValueError, OSError) as exc:
            raise OperationError(_why(exc)) from exc

    def _shown(self, args: dict[str, Any]) -> Result:
        """Return what an artifact holds: the fields of a report or plan, or its text.

        What is too long for one result is shown in parts. Only what the model got whole may be
        changed.

        Raises:
            OperationError: it cannot be read, or there is no such section or part.
        """
        rel, name, part = str(args["path"]), str(args.get("section", "")), int(args.get("part", 1))
        text = self._opened(rel)
        fields: dict[str, Any] = {}
        if artifact_kind(rel) == "html":
            with suppress(NotBuiltError):
                fields = self._reports.read(text)
        pieces = self._pieces(fields, text)
        whole = json.dumps(fields, ensure_ascii=False) if fields else text
        if "section" not in args and "part" not in args and self._fits(whole):
            result, got = Result(whole, Origin.FILE), {(one, 0) for one in pieces}
        else:
            if name not in pieces:
                raise OperationError(SAID["no_section"])
            if part > len(pieces[name]):
                raise OperationError(SAID["parts"].format(count=len(pieces[name])))
            note = SAID["part"].format(part=part, count=len(pieces[name]))
            if fields and not name:
                note += " " + SAID["too_long"]
            result, got = Result(pieces[name][part - 1], Origin.FILE, note=note), {(name, part)}

        counts = {one: len(parts) for one, parts in pieces.items()}
        return self.told(rel, stamp(text), result, got, counts)

    def told(
        self,
        rel: str,
        version: str,
        result: Result,
        got: set[tuple[str, int]],
        counts: dict[str, int],
    ) -> Result:
        """Return `result` so that the model knows what it `got`, once that has reached it.

        `counts` is how many parts each section of this version has.
        """

        def delivered(body: str) -> bool:
            if not reached(result, body):
                return False
            known = self.known(rel, version)
            known.parts |= got
            return all(itertools.starmap(known.has, counts.items()))

        return replace(result, delivered=delivered)

    def _fits(self, text: str) -> bool:
        return inert_chars(text) <= self._room

    def _pieces(self, fields: dict[str, Any], text: str) -> dict[str, list[str]]:
        """Return an artifact in parts that fit a result: a report by section, "" its frame."""
        if not fields:
            return {"": self._cut(text)}
        sections = [
            {"name": one["name"], "icon": one["icon"], "characters": len(one["content"])}
            for one in fields["sections"]
        ]
        frame = json.dumps({**fields, "sections": sections}, ensure_ascii=False)
        named = {one["name"]: self._cut(one["content"]) for one in fields["sections"]}
        return {"": self._cut(frame), **named}

    def _cut(self, text: str) -> list[str]:
        pieces: list[str] = []
        while not pieces or text:
            pieces.append(cut_inert(text, self._room))
            text = text[len(pieces[-1]) :]
        return pieces

    def known(self, rel: str, version: str) -> Known:
        """Return what the model got of this version, nothing when it saw only another."""
        known = self.seen.get(rel)
        if known is None or known.version != version:
            known = self.seen[rel] = Known(version)
        return known

    def create(self, args: dict[str, Any]) -> Result:
        """Save a new artifact.

        Raises:
            OperationError: it cannot be saved there.
        """
        overwrite = bool(args.get("overwrite"))
        data = self._encode(str(args["content"]))
        try:
            entry = self._backend.create(_new_path(args), data, overwrite=overwrite)
        except (ValueError, OSError) as exc:
            raise OperationError(_why(exc)) from exc
        return Result(SAID["saved"].format(path=entry.path, size=f"{entry.size:,}"))

    def update(self, args: dict[str, Any]) -> Result:
        """Put new text in the place of an artifact's.

        Raises:
            OperationError: it is not there, or not what the page was made from any more.
        """
        rel = str(args["path"])
        data = self._encode(str(args["content"]))
        try:
            entry = self._backend.update(rel, data, built=str(args.get("built", "")))
        except (ValueError, OSError) as exc:
            raise OperationError(_why(exc)) from exc
        return Result(SAID["updated"].format(path=entry.path, size=f"{entry.size:,}"))

    def listed(self, args: dict[str, Any]) -> Result:
        """List the artifacts, or show one.

        Raises:
            OperationError: the disk refused it, or there is no such artifact or part.
        """
        if "path" in args:
            return self._shown(args)
        raw_cat = args.get("category")
        category = str(raw_cat) if isinstance(raw_cat, str) else None
        try:
            entries = self._backend.list_all(category)
        except OSError as exc:
            raise OperationError(_why(exc)) from exc
        if not entries:
            none = SAID["none_in"].format(category=category) if category else SAID["none"]
            return Result(none)
        lines = [
            SAID["row"].format(path=item.path, kind=self._kind(item), size=f"{item.size:,}")
            for item in entries
        ]
        return Result("\n".join(lines), origin=Origin.FILE)

    def _kind(self, item: ArtifactEntry) -> str:
        """Return what an artifact is to the model: HTML only if it is a report it can change."""
        if item.kind != "html":
            return item.kind
        try:
            page = self._backend.read(item.path)
        except OperationError, ValueError, OSError:
            return "code"
        try:
            self._reports.read(page)
        except NotBuiltError:
            return "code"
        except OperationError:  # what builds pages is not there
            pass
        return item.kind

    def delete(self, args: dict[str, Any]) -> Result:
        """Delete one artifact.

        Raises:
            OperationError: it is not there.
        """
        rel = str(args["path"])
        try:
            removed = self._backend.delete(rel)
        except (ValueError, OSError) as exc:
            raise OperationError(_why(exc)) from exc
        return Result(SAID["deleted"].format(path=removed))

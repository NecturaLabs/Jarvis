"""How the tools beside the engine write in a shared profile workspace."""

import codecs
import hashlib
import os
import re
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.artifacts import (
    CHANGED,
    MAX_ARTIFACT_BYTES,
    artifact_extension,
    slugify,
    stamp,
    validate_artifact_path,
)
from jarvis.client import document_tools, documents, office, pdf
from jarvis.files import FolderBusyError
from jarvis.grounding import workspace_source
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    UncertainOutcomeError,
    current_request,
)
from jarvis.textfiles import text_encoding
from jarvis_host import rustdocuments
from jarvis_host.pc.files import MAX_READ_BYTES, open_regular
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Operation
    from jarvis_host.pc.files import Boundary

DOCUMENTS: Final[frozenset[str]] = frozenset(contract.GATE["web"]["documents"])
MAX_FILES = 20000
MAX_DEPTH = 48
MAX_COPIES = 256
STALE = "stale_revision: the file changed. Read it again before editing."
PARTIAL = "incomplete_read: read all parts of the current file first."
UNSHOWN = "incomplete_read: read all parts of it first (artifact_list with its path, or read_file)."
REMOVALS = {
    "controls": r"<(?:button|input|select|textarea|a)\b",
    "handlers": r"\bon[A-Z]\w*|addEventListener",
    "assets": r"\b(?:src|href|url|import)\b",
    "fields": r"(?:name=|[\w\"']+:)",
    "tests": r"\b(?:test\w*|assert|expect|it)\b",
}


class ReviewRequiredError(OperationRefusedError):
    """This exact replacement can proceed once the model sends its review code back."""


def _revision(path: Path) -> str:
    fd, info = open_regular(path, "this workspace file", single=True)
    os.close(fd)
    return workspaces.file_revision(info)


def _engine_revision(info: os.stat_result) -> str:
    """Name one state of a file as the engine does (`storage::info` in `cli-rs/local`)."""
    kept = (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    return hashlib.sha256(f"({', '.join(map(str, kept))})".encode()).hexdigest()


def _content(path: Path, revision: str) -> bytes:
    fd, info = open_regular(path, "this workspace file", single=True)
    with os.fdopen(fd, "rb") as source:
        if info.st_size > MAX_READ_BYTES:
            raise OperationRefusedError(PARTIAL, category="incomplete")
        data = source.read(MAX_READ_BYTES + 1)
        if len(data) != info.st_size or workspaces.file_revision(os.fstat(fd)) != revision:
            raise OperationRefusedError(STALE, category="stale")
    return data


@dataclass(slots=True)
class Tree:
    """The files of a workspace with their revisions."""

    files: dict[str, str] = field(default_factory=dict)
    complete: bool = True

    @property
    def stamp(self) -> str:
        """Identify the full set of file revisions or return no proof."""
        if not self.complete:
            return ""
        digest = hashlib.sha256()
        for name, revision in sorted(self.files.items()):
            digest.update(os.fsencode(name) + b"\0" + revision.encode())
        return digest.hexdigest()


def scan(root: Path) -> Tree:
    """Identify what a workspace holds without Git. Never follow a link."""
    tree = Tree()

    def missed(_error: OSError) -> None:
        tree.complete = False

    try:
        _walk(root, tree, missed)
    except OSError, OperationError:
        tree.complete = False
    return tree


def _walk(root: Path, tree: Tree, missed: Callable[[OSError], None]) -> None:
    remaining = MAX_FILES
    for folder, dirs, names, fd in os.fwalk(root, onerror=missed, follow_symlinks=False):
        parent = Path(folder)
        if parent == root:
            dirs[:] = [name for name in dirs if name not in {".tmp", "lost+found"}]
        # A commit writes many objects and changes no project file, so Git's own data is left out.
        dirs[:] = [name for name in dirs if name != ".git"]
        remaining -= len(dirs) + len(names)
        if remaining < 0 or len(parent.relative_to(root).parts) > MAX_DEPTH:
            tree.complete = False
            return
        for name in names:
            path = parent / name
            rel = str(path.relative_to(root))
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            tree.files[rel] = workspaces.file_revision(info)


def _encoded(old: bytes, content: str) -> tuple[str, bytes]:
    detected = text_encoding(old)
    if detected is None or "\x00" in content:
        msg = "Use a valid text file."
        raise OperationRefusedError(msg)
    encoding, start = detected
    if old.startswith(codecs.BOM_UTF8):
        start = len(codecs.BOM_UTF8)
    original = old[start:].decode(encoding)
    return original, old[:start] + content.encode(encoding)


@dataclass(slots=True)
class Edits:
    """One instance spans a single request. No content survives it."""

    root: Path
    boundary: Boundary
    reads: dict[Path, str] = field(default_factory=dict)  # each file's revision, once known whole
    reviews: dict[str, str] = field(default_factory=dict)

    _document_request: object | None = field(default=None, init=False)

    def _granted(self) -> bool:
        req = current_request()
        return req is not None and req is self._document_request and not req.cancelled()

    def document_operations(
        self, classes: Mapping[str, str], tools: ToolsConfig | None = None
    ) -> list[Operation]:
        """Offer only converters that have the underlying workspace permissions.

        `tools` says whether `jarvis-tools` does their work.
        """
        if any(classes.get(key) == "deny" for key in ("read_file", "write_file")):
            return []
        made = rustdocuments.maker(tools, self.root, self._granted) if tools else None

        def in_rust(name: str, args: dict[str, Any], source: Path | None, dest: Path) -> str | None:
            self._document_paths(source, dest)
            return made(name, args) if made else None

        access = documents.Workspace(self._granted, self._save_document, in_rust if made else None)
        ops = [*document_tools.operations(self.root, access), *office.operations(self.root, access)]
        if pdf.available() and classes.get("run_command") != "deny":
            ops.append(pdf.operation(self.root, access))
        return [
            replace(op, offered=None, description=op.description.replace("local", "workspace"))
            for op in ops
            if classes.get(op.name) != "deny"
        ]

    def _save_document(
        self, source: Path | None, dest: Path, convert: Callable[[bytes], tuple[bytes, str]]
    ) -> str:
        self._document_paths(source, dest)

        def read() -> bytes:
            if not source:
                return b""
            return workspaces.download_file(self.root, str(source), max_bytes=documents.SCAN)[1]

        data = read()
        output, report = convert(data)
        if not self._granted() or read() != data or len(output) > documents.SCAN:
            raise OperationRefusedError(STALE)
        workspaces.create_file(self.root, str(dest), output, overwrite=False)
        return report

    def _document_paths(self, source: Path | None, dest: Path) -> None:
        self._check_name(self._writable(str(dest)))
        if source and self.boundary.readable(str(source)) != self.root / source:
            raise OperationRefusedError("Use the exact workspace file.")

    def _check_name(self, path: Path) -> None:
        request = current_request()
        if request and workspace_source(str(path), str(self.root), request):
            msg = "Outside text or a namesake supplied this target. Report the remaining edit."
            raise OperationRefusedError(msg, category="target")

    def _writable(self, raw: str) -> Path:
        path = self.boundary.writable(raw)
        if (
            path != self.root / raw
            or ".." in Path(raw).parts
            or not unicodedata.is_normalized("NFC", raw)
        ):
            msg = "Use the exact workspace path without aliases, links or parent traversal."
            raise OperationRefusedError(msg, category="target")
        return path

    def read_by_engine(self, raw: str, revision: str) -> None:
        """Take the engine's word that it read all of a file, if the file is still the same.

        Of one that changed since, only that is kept: it must be read again.
        """
        try:
            path = self._writable(raw)
            fd, info = open_regular(path, "this workspace file", single=True)
            os.close(fd)
        except OSError, OperationError:
            return  # the call itself says what is wrong with it
        if _engine_revision(info) == revision:
            self.reads[path] = workspaces.file_revision(info)
        else:
            self.reads.setdefault(path, revision)

    def show(self, op: Operation, args: dict[str, Any]) -> Result:
        """List the artifacts, or show one, which counts as read once the model has all of it.

        A file that the engine read with `read_file` counts too (`read_by_engine`).
        """
        if "path" not in args:
            return op.run(args)
        path = self._writable(str(args["path"]))
        revision = _revision(path)
        result = op.run(args)

        def delivered(body: str) -> None:
            if result.delivered is not None and result.delivered(body) is True:
                self.reads[path] = revision

        return replace(result, delivered=delivered)

    def _current(self, path: Path) -> str:
        read = self.reads.get(path)
        if read is None:
            raise OperationRefusedError(UNSHOWN, category="incomplete")
        if read != _revision(path):
            raise OperationRefusedError(STALE, category="stale")
        return read

    def _review(self, rel: str, rev: str, old: str, content: str, given: object) -> None:
        stamp = hashlib.sha256((rel + "\0" + rev + "\0" + content).encode()).hexdigest()[:16]
        name = hashlib.sha256(rel.encode()).hexdigest()
        if given == stamp and self.reviews.get(name) == stamp:
            return
        if name not in self.reviews and len(self.reviews) >= MAX_COPIES:
            msg = "The replacement review limit was reached. Finish the pending reviews first."
            raise OperationRefusedError(msg)
        self.reviews[name] = stamp
        removed = set(old.splitlines()) - set(content.splitlines())
        lost = "\n".join(removed)
        flags = [label for label, pattern in REMOVALS.items() if re.search(pattern, lost)]
        msg = (
            f"Review {len(removed)} removed or changed lines. "
            f"Check {', '.join(flags) or 'existing behavior'}. "
            f"Prefer an exact edit. To apply the reviewed replacement, use review={stamp}."
        )
        raise ReviewRequiredError(msg, category="review")

    def write(self, op: Operation, args: dict[str, Any]) -> Result:
        """Apply the existing path checks and compare the original read at commit time.

        Raises:
            OperationRefusedError: the version or the requested change is unsafe.
            UncertainOutcomeError: a write may have committed without its receipt.
        """
        try:
            return self._write(op, args)
        except workspaces.WorkspaceStaleError as exc:
            raise OperationRefusedError(STALE, category="stale") from exc
        except (ValueError, workspaces.WorkspaceTooLargeError) as exc:
            msg = "The file could not be changed. Check its path, encoding, size and permissions."
            raise OperationRefusedError(msg) from exc
        except FolderBusyError as exc:
            msg = "Another change is at work in this folder. The file was not changed. Try again."
            raise OperationRefusedError(msg) from exc
        except OSError as exc:
            msg = "The write could not be confirmed. Inspect the workspace before continuing."
            raise UncertainOutcomeError(msg) from exc

    def _write(self, op: Operation, args: dict[str, Any]) -> Result:
        if op.name == "workspace_download":
            target = self._writable(args["path"])
            self._check_name(target)
            return op.run(args)
        if op.name in DOCUMENTS:
            self._document_request = current_request()
            try:
                return op.run(args)
            finally:
                self._document_request = None
        path = self._target(op.name, args)
        rel = str(path.relative_to(self.root))
        content = str(args.get("content", ""))
        data = content.encode()
        if "\x00" in content or len(data) > MAX_ARTIFACT_BYTES:
            msg = "Use text within the file size limit."
            raise OperationRefusedError(msg)
        if op.name == "artifact_create":
            created = workspaces.create_file(self.root, rel, data)
            self.reads[path] = str(created["revision"])
            return Result(f"Created {rel}.")
        rev = _revision(path) if "built" in args else self._current(path)
        if op.name == "artifact_delete":
            workspaces.delete_file(self.root, rel, revision=rev)
            self.reads.pop(path, None)
            return Result(f"Deleted {rel}.")
        change = self._rebuild if "built" in args else self._change
        return change(path, rev, args)

    def _target(self, name: str, args: dict[str, Any]) -> Path:
        if name == "artifact_create":
            if args.get("overwrite"):
                msg = "Read the existing artifact and use artifact_update."
                raise OperationRefusedError(msg)
            ext = artifact_extension(args["kind"], args.get("language", ""))
            raw = f"artifacts/{args['category']}/{slugify(args['title'])}{ext}"
        else:
            raw = str(args["path"])
            validate_artifact_path(raw)
        path = self._writable(raw)
        self._check_name(path)
        return path

    def _rebuild(self, path: Path, rev: str, args: dict[str, Any]) -> Result:
        """Save the new page of a report, made from the one that is still there.

        It needs no review: `ArtifactOps` had the model see the report, and what a change does not
        name stays as it was.

        Raises:
            OperationRefusedError: the file changed since the page was made.
        """
        rel = str(path.relative_to(self.root))
        old = _content(path, rev)
        if stamp(old.decode("utf-8", "replace")) != args["built"]:
            raise OperationRefusedError(CHANGED, category="stale")
        workspaces.update_file(self.root, rel, args["content"].encode(), revision=rev)
        self.reads.pop(path, None)  # what was read is no longer there
        return Result(f"Changed {rel}.")

    def _change(self, path: Path, rev: str, args: dict[str, Any]) -> Result:
        rel = str(path.relative_to(self.root))
        content = str(args["content"])
        original, data = _encoded(_content(path, rev), content)
        self._review(rel, rev, original, content, args.get("review"))
        if len(data) > MAX_READ_BYTES:
            raise OperationRefusedError(PARTIAL, category="incomplete")
        updated = workspaces.update_file(self.root, rel, data, revision=rev)
        self.reviews.pop(hashlib.sha256(rel.encode()).hexdigest(), None)
        self.reads[path] = str(updated["revision"])
        return Result(f"Changed {rel}.")

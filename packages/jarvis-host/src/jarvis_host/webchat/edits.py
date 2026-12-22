"""Web-only read receipts and bounded, turn-private undo for a shared profile workspace."""

import codecs
import hashlib
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from jarvis.grounding import workspace_source
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    UncertainOutcomeError,
    current_request,
    inert,
)
from jarvis.textfiles import text_encoding
from jarvis_host.pc.files import MAX_READ_BYTES, PassageError, open_regular
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.operations import Operation
    from jarvis_host.pc.files import Boundary

DOCUMENTS = frozenset(
    {"create_document", "edit_document", "redact_docx", "redact_xlsx", "redact_pdf"}
)
NEXT = re.compile(r"from_line=(\d+)(?:, from_char=(\d+))?")
MAX_UNDO = 4 * 1024 * 1024
MAX_FILES = 20000
MAX_DEPTH = 48
MAX_COPIES = 256
MAX_EDIT_PAGES = 256
TARGETED = "incomplete_read: read the page containing the exact passage first."
STALE = "stale_revision: the file changed. Read it again before editing."
PARTIAL = "incomplete_read: read all parts of the current file first."
UNSHOWN = "incomplete_read: show what it holds with artifact_list and its path first."
REMOVALS = {
    "controls": r"<(?:button|input|select|textarea|a)\b",
    "handlers": r"\bon[A-Z]\w*|addEventListener",
    "assets": r"\b(?:src|href|url|import)\b",
    "fields": r"(?:name=|[\w\"']+:)",
    "tests": r"\b(?:test\w*|assert|expect|it)\b",
}


def fully_delivered(result: Result, body: str) -> bool:
    """Match the entire payload, never a copy of its prefix inside the wrapper or note."""
    data = inert(result.text)
    return body == data or body.startswith(f'<data origin="{result.origin.value}">{data}</data>')


def _passage(original: str, find: str) -> str:
    """Map a unique displayed passage back to whole source characters of the read revision.

    Raises:
        OperationRefusedError: ambiguous, absent or split escape.
    """
    display = inert(original)
    start = display.find(find)
    if not find or start < 0 or display.find(find, start + 1) >= 0:
        msg = "Give a longer unique passage, or use literal source without as_read."
        raise OperationRefusedError(msg, category="ambiguous")
    end = start + len(find)
    offset = 0
    first = None
    for index, char in enumerate(original):
        if offset == start:
            first = index
        offset += 4 if char in "<>" else 1
        if offset >= end:
            if first is not None and offset == end:
                return original[first : index + 1]
            break
    msg = "Copy whole characters including each displayed escape."
    raise OperationRefusedError(msg, category="invalid")


class ReviewRequiredError(OperationRefusedError):
    """This exact replacement can proceed once the worker sees its review code."""


def _revision(path: Path) -> str:
    fd, info = open_regular(path, "this workspace file", single=True)
    os.close(fd)
    return workspaces.file_revision(info)


def _content(path: Path, revision: str) -> bytes:
    fd, info = open_regular(path, "this workspace file", single=True)
    with os.fdopen(fd, "rb") as source:
        if info.st_size > MAX_READ_BYTES:
            raise OperationRefusedError(PARTIAL, category="incomplete")
        data = source.read(MAX_READ_BYTES + 1)
        if len(data) != info.st_size or workspaces.file_revision(os.fstat(fd)) != revision:
            raise OperationRefusedError(STALE, category="stale")
    return data


@dataclass(frozen=True, slots=True)
class Read:
    """A contiguous read, up to the next page or the end of one particular file."""

    revision: str
    next_page: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class EditPage:
    """Bounded attestation of a delivered body, never a report heading or note."""

    revision: str
    length: int
    digest: bytes


def _matches_page(
    original: str, start: int, end: int, pages: dict[int, list[tuple[int, EditPage]]]
) -> bool:
    """Reconstruct actual source ranges and compare them with the delivered body digests."""
    offset = 0
    for line_number, line in enumerate(original.splitlines(keepends=True), 1):
        if offset > start:
            break
        for column, page in pages.get(line_number, []):
            begin = offset + column - 1
            stop = begin + page.length
            if (
                0 < column <= len(line)
                and begin <= start
                and end <= stop <= len(original)
                and hashlib.sha256(original[begin:stop].encode()).digest() == page.digest
            ):
                return True
        offset += len(line)
    return False


@dataclass(slots=True)
class Tree:
    """File identities, plus only as many preimages as a single turn may keep."""

    files: dict[str, str] = field(default_factory=dict)
    copies: dict[str, bytes] = field(default_factory=dict)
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


def scan(root: Path, *, copy_for: Boundary | None = None) -> Tree:
    """Compare a sandbox command's effects without Git. Never follow a link."""
    tree = Tree()

    def missed(_error: OSError) -> None:
        tree.complete = False

    try:
        _walk(root, tree, copy_for, missed)
    except OSError, OperationError:
        tree.complete = False
    return tree


def _walk(
    root: Path, tree: Tree, boundary: Boundary | None, missed: Callable[[OSError], None]
) -> None:
    room = MAX_UNDO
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
            rev = workspaces.file_revision(info)
            tree.files[rel] = rev
            if boundary is None or room < info.st_size or len(tree.copies) >= MAX_COPIES:
                continue
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and not boundary.secret(path)
                and not boundary.hidden_closed(path, folder=False)
            ):
                tree.copies[rel] = _content(path, rev)
                room -= info.st_size


def _check_replacement(old: bytes, find: str, content: str) -> None:
    original, _ = _encoded(old, "", append=False)
    prefix, match, suffix = original.partition(find)
    if not match:
        return
    repeats_lines = (prefix.strip() and ("\n" in prefix or find.startswith("\n"))) or (
        suffix.strip() and ("\n" in suffix or find.endswith("\n"))
    )
    content = content.rstrip()
    suffix = suffix.rstrip()
    if (
        repeats_lines
        and content.startswith(prefix)
        and content.endswith(suffix)
        and len(content) >= len(prefix) + len(suffix)
    ):
        msg = contract.TEXTS["edit"]["repeats_file"]
        raise OperationRefusedError(msg, category="invalid")


def _encoded(old: bytes, content: str, *, append: bool) -> tuple[str, bytes]:
    detected = text_encoding(old)
    if detected is None or "\x00" in content:
        msg = "Use a valid text file."
        raise OperationRefusedError(msg)
    encoding, start = detected
    if old.startswith(codecs.BOM_UTF8):
        start = len(codecs.BOM_UTF8)
    original = old[start:].decode(encoding)
    return original, (old if append else old[:start]) + content.encode(encoding)


@dataclass(slots=True)
class Edits:
    """One instance spans a single worker request. No content survives the turn."""

    root: Path
    boundary: Boundary
    pages: dict[tuple[Path, int, int], str] = field(default_factory=dict)
    edit_pages: dict[tuple[Path, int, int], EditPage] = field(default_factory=dict)
    reads: dict[Path, Read] = field(default_factory=dict)
    undo: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    reviews: dict[str, str] = field(default_factory=dict)
    appended: set[tuple[str, bytes]] = field(default_factory=set)

    _document_request: object | None = field(default=None, init=False)

    def _granted(self) -> bool:
        req = current_request()
        return req is not None and req is self._document_request and not req.cancelled()

    def document_operations(self, classes: Mapping[str, str]) -> list[Operation]:
        """Offer only converters that have the underlying workspace permissions."""
        if any(classes.get(key) == "deny" for key in ("read_file", "write_file")):
            return []
        access = documents.Workspace(self._granted, self._save_document)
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
        target = self._writable(str(dest))
        self._check_name(target)
        if source and self.boundary.readable(str(source)) != self.root / source:
            raise OperationRefusedError("Use the exact workspace file.")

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

    def prepare(self, op: Operation, args: dict[str, Any]) -> dict[str, Any]:
        """Check mode and lexical identity before binding, including create collisions.

        Raises:
            OperationRefusedError: incompatible fields, alias or existing create target.
        """
        mode = args.get("mode", "create")
        incompatible = (mode != "edit" and {"find", "as_read"}.intersection(args)) or (
            mode != "replace" and {"review", "restore"}.intersection(args)
        )
        restore_conflict = args.get("restore") and ("review" in args or args["content"])
        if incompatible or restore_conflict or (mode == "edit") != bool(args.get("find")):
            msg = (
                "Use mode=edit with unique find and only its replacement in content. "
                "Whole-file mode=replace takes no find. Only replace takes review or restore."
            )
            raise OperationRefusedError(msg, category="invalid")
        raw = args["path"]
        path = self._writable(raw)
        if mode == "create" and path.exists():
            msg = "The file exists. Read its matching passage before using mode edit."
            raise OperationRefusedError(msg, category="exists")
        if mode == "edit":
            revision = _revision(path)
            old = _content(path, revision)
            find = args["find"]
            if args.get("as_read"):
                original, _ = _encoded(old, "", append=False)
                find = _passage(original, find)
            self._require_passage(path, revision, old, find)
            _check_replacement(old, find, args["content"])
            args = {**args, "find": find}
        try:
            bound = op.prepare(args) if op.prepare else args
        except PassageError as exc:
            msg = "No unique match. Include surrounding text. Use as_read for displayed escapes."
            raise OperationRefusedError(msg, category="ambiguous") from exc
        if self.root / bound["path"] != path:
            raise OperationRefusedError(STALE, category="stale")
        return bound

    def refresh(self, args: dict[str, Any]) -> bool:
        """Only a previously delivered page of a demonstrably different revision can repeat."""
        try:
            path = self.boundary.readable(args["path"])
            key = path, args.get("from_line", 1), args.get("from_char", 1)
            return key in self.pages and self.pages[key] != _revision(path)
        except OSError, OperationError:
            return False

    def read(self, op: Operation, args: dict[str, Any]) -> Result:
        """Confirm the actual page was delivered, including continuity after a long line.

        Raises:
            OperationRefusedError: the file changed during the read.
        """
        raw = str(args["path"])
        path = self.boundary.readable(raw)
        scratch_prefix = "/tmp/tool-results/"  # ruff: ignore[hardcoded-temp-file] - sandboxed path
        persisted_read = raw.strip().startswith(scratch_prefix) and path.is_relative_to(
            self.root / ".tmp" / "tool-results"
        )
        if (not persisted_read and path != self.root / raw) or ".." in Path(raw).parts:
            msg = "Use the exact file path without links or parent traversal."
            raise OperationRefusedError(msg, category="target")
        revision = _revision(path)
        result = op.run(args)
        if result.entries and result.entries[0].path != str(path):
            raise OperationRefusedError(STALE, category="stale")
        result = replace(
            result, entries=tuple(ref._replace(revision=revision) for ref in result.entries)
        )
        page = (int(args.get("from_line", 1)), int(args.get("from_char", 1)))
        prior = self.reads.get(path)
        follows = prior is not None and prior.revision == revision and page == prior.next_page
        if _revision(path) != revision:
            # A race permits a fresh read but never grants an edit.
            self.pages[path, *page] = revision
            raise OperationRefusedError(STALE, category="stale")

        def delivered(body: str) -> None:
            if result.delivered is not None:
                result.delivered(body)
            if not result.ok or result.look or not fully_delivered(result, body):
                return
            self._remember_read(path, page, revision, result, follows=follows)

        return replace(result, delivered=delivered)

    def show(self, op: Operation, args: dict[str, Any]) -> Result:
        """List the artifacts, or show one, which then counts as read.

        The engine reads files itself, so its `read_file` is not known here.
        """
        if "path" not in args:
            return op.run(args)
        path = self._writable(str(args["path"]))
        revision = _revision(path)
        result = op.run(args)

        def delivered(body: str) -> None:
            if result.ok and fully_delivered(result, body):
                self.reads[path] = Read(revision)

        return replace(result, delivered=delivered)

    def _remember_read(
        self, path: Path, page: tuple[int, int], revision: str, result: Result, *, follows: bool
    ) -> None:
        key = path, *page
        self._remember_page(key, revision, result)
        if page != (1, 1) and not follows:
            return
        self.pages[key] = revision
        more = NEXT.search(result.note)
        if more:
            self.reads[path] = Read(revision, (int(more[1]), int(more[2] or 1)))
        elif not result.note:
            self.reads[path] = Read(revision)
            if request := current_request():
                request.inspections[str(path)] = (revision, 0, 0)

    def _remember_page(self, key: tuple[Path, int, int], revision: str, result: Result) -> None:
        if key not in self.edit_pages and len(self.edit_pages) >= MAX_EDIT_PAGES:
            return
        if (
            result.file_report == str(key[0])
            and result.entries
            and result.entries[0].source == "read_file"
            and result.prose
            and result.text.partition("\n")[2] == result.prose
        ):
            digest = hashlib.sha256(result.prose.encode()).digest()
            self.edit_pages[key] = EditPage(revision, len(result.prose), digest)

    def _require_passage(self, path: Path, revision: str, old: bytes, find: str) -> bool:
        """Return whether the passage is backed by a full read rather than an individual page.

        Raises:
            OperationRefusedError: the revision is stale, or the passage not uniquely inspected.
        """
        read = self.reads.get(path)
        if read == Read(revision):
            return True
        pages: dict[int, list[tuple[int, EditPage]]] = {}
        was_read = read is not None
        for (known, line, column), page in self.edit_pages.items():
            if known == path:
                was_read = True
                if revision == page.revision:
                    pages.setdefault(line, []).append((column, page))
        if not pages:
            if was_read:
                raise OperationRefusedError(STALE, category="stale")
            raise OperationRefusedError(TARGETED, category="incomplete")
        try:
            original = old.removeprefix(codecs.BOM_UTF8).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OperationRefusedError(TARGETED, category="incomplete") from exc
        start = original.find(find)
        if not find or start < 0 or original.find(find, start + 1) >= 0:
            msg = "Give a longer unique passage from the current file."
            raise OperationRefusedError(msg, category="ambiguous")
        if _matches_page(original, start, start + len(find), pages):
            return False
        raise OperationRefusedError(TARGETED, category="incomplete")

    def _current(self, path: Path, unread: str) -> str:
        read = self.reads.get(path)
        if read is None or read.next_page is not None:
            raise OperationRefusedError(unread, category="incomplete")
        if read.revision != _revision(path):
            raise OperationRefusedError(STALE, category="stale")
        return read.revision

    def _keep(self, rel: str, revision: str, data: bytes) -> None:
        self.undo.pop(rel, None)
        while self.undo and (
            len(self.undo) >= MAX_COPIES
            or sum(len(v[1]) for v in self.undo.values()) + len(data) > MAX_UNDO
        ):
            self.undo.pop(next(iter(self.undo)))
        if len(data) <= MAX_UNDO:
            self.undo[rel] = revision, data

    def compared(self, before: Tree, after: Tree, *, include_names: bool = True) -> str:
        """Report net changes and optionally names; keep identified postimages for undo."""
        changed = [
            name
            for name in before.files.keys() | after.files.keys()
            if before.files.get(name) != after.files.get(name)
        ]
        for name in changed:
            self.reads.pop(self.root / name, None)
            if name in before.copies and name in after.files:
                self._keep(name, after.files[name], before.copies[name])
        count = str(len(changed)) if before.complete and after.complete else "unknown"
        summary = f"Workspace files changed: {count}."
        return summary + " " + ", ".join(sorted(changed)[:12])[:360] if include_names else summary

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
        path, mode = self._target(op.name, args)
        rel = str(path.relative_to(self.root))
        content = str(args.get("content", ""))
        data = content.encode()
        if "\x00" in content or (
            op.name.startswith("artifact_") and len(data) > MAX_ARTIFACT_BYTES
        ):
            msg = "Use text within the file size limit."
            raise OperationRefusedError(msg)
        if mode == "create":
            created = workspaces.create_file(self.root, rel, data)
            self.reads[path] = Read(str(created["revision"]))
            return Result(f"Created {rel}.")
        if mode == "edit":
            return self._edit(op, args, path, rel)
        unread = UNSHOWN if op.name.startswith("artifact_") else PARTIAL
        rev = _revision(path) if "built" in args else self._current(path, unread)
        if mode == "delete":
            workspaces.delete_file(self.root, rel, revision=rev)
            self.reads.pop(path, None)
            return Result(f"Deleted {rel}.")
        change = self._rebuild if "built" in args else self._change
        return change(path, rev, mode, args)

    def _edit(self, op: Operation, args: dict[str, Any], path: Path, rel: str) -> Result:
        rev = _revision(path)
        old = _content(path, rev)
        full = self._require_passage(path, rev, old, str(args["find"]))
        result = op.run(args)
        try:
            post = _revision(path)
        except OperationError as exc:
            msg = "The edit ran but its new revision could not be confirmed."
            raise UncertainOutcomeError(msg) from exc
        self._keep(rel, post, old)
        if full:
            self.reads[path] = Read(post)
        else:
            self.reads.pop(path, None)
        return result

    def _target(self, name: str, args: dict[str, Any]) -> tuple[Path, str]:
        artifact = name.startswith("artifact_")
        mode = str(args.get("mode", "create"))
        if name == "artifact_create":
            if args.get("overwrite"):
                msg = "Read the existing artifact and use artifact_update."
                raise OperationRefusedError(msg)
            ext = artifact_extension(args["kind"], args.get("language", ""))
            raw = f"artifacts/{args['category']}/{slugify(args['title'])}{ext}"
        else:
            raw = str(args["path"])
            if artifact:
                validate_artifact_path(raw)
                mode = "delete" if name == "artifact_delete" else "replace"
        path = self._writable(raw)
        replacing = "review" in args or args.get("restore")
        if name == "write_file" and (
            ("find" in args and mode != "edit") or (replacing and mode != "replace")
        ):
            msg = "Use only the arguments for the chosen write mode."
            raise OperationRefusedError(msg)
        self._check_name(path)
        return path, mode

    def _rebuild(self, path: Path, rev: str, _mode: str, args: dict[str, Any]) -> Result:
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
        updated = workspaces.update_file(self.root, rel, args["content"].encode(), revision=rev)
        self._keep(rel, str(updated["revision"]), old)
        self.reads.pop(path, None)  # what was read is no longer there
        return Result(f"Changed {rel}.")

    def _change(self, path: Path, rev: str, mode: str, args: dict[str, Any]) -> Result:
        rel = str(path.relative_to(self.root))
        content = str(args["content"])
        old = _content(path, rev)
        if args.get("restore"):
            saved = self.undo.get(rel)
            if not saved or saved[0] != rev or mode != "replace" or content:
                raise OperationRefusedError(STALE, category="stale")
            data = saved[1]
        else:
            original, data = _encoded(old, content, append=mode == "append")
            if mode == "replace":
                self._review(rel, rev, original, content, args.get("review"))
            elif (rel, content.encode()) in self.appended:
                msg = "This append already ran. Read the file before choosing a different edit."
                raise OperationRefusedError(msg)
        if len(data) > MAX_READ_BYTES:
            raise OperationRefusedError(PARTIAL, category="incomplete")
        updated = workspaces.update_file(self.root, rel, data, revision=rev)
        if mode == "replace" and not args.get("restore"):
            self.reviews.pop(hashlib.sha256(rel.encode()).hexdigest(), None)
        if mode == "append":
            self.appended.add((rel, content.encode()))
        post = str(updated["revision"])
        self._keep(rel, post, old)
        self.reads[path] = Read(post)
        return Result(f"Changed {rel}.")

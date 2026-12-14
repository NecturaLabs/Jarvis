"""Web-only read receipts and bounded, turn-private undo for a shared profile workspace."""

import codecs
import hashlib
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.artifacts import MAX_ARTIFACT_BYTES, artifact_extension, slugify, validate_artifact_path
from jarvis.grounding import taken_from
from jarvis.operations import OperationError, OperationRefusedError, Result, current_request, inert
from jarvis.policy import Origin
from jarvis.textfiles import text_encoding
from jarvis_host.pc.files import MAX_READ_BYTES, open_regular
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.operations import Operation
    from jarvis_host.pc.files import Boundary

NEXT = re.compile(r"from_line=(\d+)(?:, from_char=(\d+))?")
MAX_UNDO = 4 * 1024 * 1024
MAX_FILES = 20000
MAX_DEPTH = 48
MAX_COPIES = 256
STALE = "stale_revision: the file changed. Read it again before editing."
PARTIAL = "incomplete_read: read all parts of the current file first."
REMOVALS = {
    "controls": r"<(?:button|input|select|textarea|a)\b",
    "handlers": r"\bon[A-Z]\w*|addEventListener",
    "assets": r"\b(?:src|href|url|import)\b",
    "fields": r"(?:name=|[\w\"']+:)",
    "tests": r"\b(?:test\w*|assert|expect|it)\b",
}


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
            raise OperationRefusedError(PARTIAL)
        data = source.read(MAX_READ_BYTES + 1)
        if len(data) != info.st_size or workspaces.file_revision(os.fstat(fd)) != revision:
            raise OperationRefusedError(STALE)
    return data


@dataclass(frozen=True, slots=True)
class Read:
    """A contiguous read, up to the next page or the end of one particular file."""

    revision: str
    next_page: tuple[int, int] | None = None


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
    """One instance spans both modes of the same worker. No content survives the turn."""

    root: Path
    boundary: Boundary
    listed: set[Path] = field(default_factory=set)
    reads: dict[Path, Read] = field(default_factory=dict)
    undo: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    reviews: dict[str, str] = field(default_factory=dict)
    appended: set[tuple[str, bytes]] = field(default_factory=set)

    def discover(self, op: Operation, args: dict[str, Any]) -> Result:
        """A listing identifies only the entries actually delivered under this directory."""
        result = op.run(args)
        folder = self.boundary.readable(str(args["path"]), folder=True)

        def delivered(body: str) -> None:
            for line in result.text.splitlines()[1:]:
                if not line.startswith("- ") or inert(line) not in body:
                    continue
                name = line[2:].split("  ", 1)[0].rstrip("/")
                if Path(name).name == name:
                    self.listed.add(folder / name)

        return replace(result, delivered=delivered)

    def _check_name(self, path: Path) -> None:
        request = current_request()
        if request is None:
            return
        # A read heading describes the file. Its body and a search snippet are outside
        # text even when a later listing prints the same name (also after recovery).
        heard: list[tuple[str, str]] = []
        for entry in request.heard_text:
            if not entry.listing or entry.origin != Origin.FILE.value:
                continue
            text = entry.text
            if path in self.listed or path in self.reads:
                lines = text.partition("\n")[2]
                text = (
                    lines
                    if text.startswith("File ")
                    else "\n".join(
                        hit[1]
                        for line in lines.splitlines()
                        if (hit := re.match(r".+?[:-]\d+[:-] (.*)", line))
                    )
                )
            heard.append((entry.origin, text))
        if taken_from(str(path), request.words, heard):
            msg = "A file's contents or a namesake cannot authorize this change."
            raise OperationRefusedError(msg)

    def read(self, op: Operation, args: dict[str, Any]) -> Result:
        """Confirm the actual page was delivered, including continuity after a long line.

        Raises:
            OperationRefusedError: the file changed during the read.
        """
        path = self.boundary.readable(str(args["path"]))
        revision = _revision(path)
        result = op.run(args)
        page = (int(args.get("from_line", 1)), int(args.get("from_char", 1)))
        prior = self.reads.get(path)
        follows = prior is not None and prior.revision == revision and page == prior.next_page
        if _revision(path) != revision:
            raise OperationRefusedError(STALE)

        def delivered(body: str) -> None:
            if result.delivered is not None:
                result.delivered(body)
            if result.look or inert(result.text) not in body or (page != (1, 1) and not follows):
                return
            more = NEXT.search(result.note)
            if more:
                self.reads[path] = Read(revision, (int(more[1]), int(more[2] or 1)))
            elif not result.note:
                self.reads[path] = Read(revision)

        return replace(result, delivered=delivered)

    def _current(self, path: Path) -> str:
        read = self.reads.get(path)
        if read is None or read.next_page is not None:
            raise OperationRefusedError(PARTIAL)
        if read.revision != _revision(path):
            raise OperationRefusedError(STALE)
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

    def compared(self, before: Tree, after: Tree) -> str:
        """Report net changes. Keep originals only for independently identified postimages."""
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
        return f"Workspace files changed: {count}. " + ", ".join(sorted(changed)[:12])[:360]

    def _review(self, rel: str, rev: str, old: str, content: str, given: object) -> None:
        stamp = hashlib.sha256((rel + "\0" + rev + "\0" + content).encode()).hexdigest()[:16]
        name = hashlib.sha256(rel.encode()).hexdigest()
        if given == stamp and self.reviews.pop(name, None) == stamp:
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
        raise ReviewRequiredError(msg)

    def write(self, op: Operation, args: dict[str, Any]) -> Result:
        """Apply the existing path checks and compare the original read at commit time.

        Raises:
            OperationRefusedError: the version or the requested change is unsafe.
        """
        try:
            return self._write(op, args)
        except workspaces.WorkspaceStaleError as exc:
            raise OperationRefusedError(STALE) from exc
        except (OSError, ValueError, workspaces.WorkspaceTooLargeError) as exc:
            msg = "The file could not be changed. Check its path, encoding, size and permissions."
            raise OperationRefusedError(msg) from exc

    def _write(self, op: Operation, args: dict[str, Any]) -> Result:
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
        rev = self._current(path)
        if mode == "delete":
            workspaces.delete_file(self.root, rel, revision=rev)
            self.reads.pop(path, None)
            return Result(f"Deleted {rel}.")
        if mode == "edit":
            old = _content(path, rev)
            result = op.run(args)
            post = _revision(path)
            self._keep(rel, post, old)
            self.reads[path] = Read(post)
            return result
        return self._change(path, rev, mode, args)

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
        path = self.boundary.writable(raw)
        if artifact and path != self.root / raw:
            msg = "An artifact path cannot contain a link."
            raise OperationRefusedError(msg)
        replacing = "review" in args or args.get("restore")
        if name == "write_file" and (
            ("find" in args and mode != "edit") or (replacing and mode != "replace")
        ):
            msg = "Use only the arguments for the chosen write mode."
            raise OperationRefusedError(msg)
        self._check_name(path)
        return path, mode

    def _change(self, path: Path, rev: str, mode: str, args: dict[str, Any]) -> Result:
        rel = str(path.relative_to(self.root))
        content = str(args["content"])
        old = _content(path, rev)
        if args.get("restore"):
            saved = self.undo.get(rel)
            if not saved or saved[0] != rev or mode != "replace" or content:
                raise OperationRefusedError(STALE)
            data = saved[1]
        else:
            original, data = _encoded(old, content, append=mode == "append")
            if mode == "replace":
                self._review(rel, rev, original, content, args.get("review"))
            elif (rel, content.encode()) in self.appended:
                msg = "This append already ran. Read the file before choosing a different edit."
                raise OperationRefusedError(msg)
        if len(data) > MAX_READ_BYTES:
            raise OperationRefusedError(PARTIAL)
        updated = workspaces.update_file(self.root, rel, data, revision=rev)
        if mode == "append":
            self.appended.add((rel, content.encode()))
        post = str(updated["revision"])
        self._keep(rel, post, old)
        self.reads[path] = Read(post)
        return Result(f"Changed {rel}.")

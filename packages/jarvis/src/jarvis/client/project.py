"""Read and commit a local edit against the exact file the user reviewed."""

from __future__ import annotations

import contextlib
import difflib
import os
import secrets
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from jarvis.client.recovery import Journal, digest
from jarvis.operations import Operation, Result, current_request, inert
from jarvis.policy import Origin, action_hash
from jarvis.posixutil import (
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    flock_exclusive,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from jarvis.client.gate import CommandGate

CHUNK = 3000
_UTF8_CONTINUATION = 0x80
LIMIT = 256 * 1024
SCAN = 16 * 1024 * 1024
STALE = "File or folder changed. Read it again before editing."


class PathDeclinedError(ValueError):
    """The user declined access outside the initial folder."""


def file_error(error: OSError | ValueError) -> Result:
    """A declined path is a permission decision, so the agent must respect it."""
    if isinstance(error, PathDeclinedError):
        return Result(str(error), ok=False, category="denied")
    return Result(
        error_text(error),
        ok=False,
        category="stale" if str(error) == STALE else "invalid",
        origin=Origin.FILE,
    )


def error_text(error: OSError | ValueError) -> str:
    """Keep the absolute location of the project out of tool results."""
    if isinstance(error, FileNotFoundError):
        return "File or folder not found in this project."
    if isinstance(error, PermissionError):
        return "Permission denied for this file or folder."
    if isinstance(error, OSError):
        return "File or folder unavailable."
    return str(error)


class WriteFile(Operation):
    """Offer small chunks, accepting complete larger calls up to the file budget."""

    @override
    def tool_schema(self) -> dict[str, Any]:
        """Keep the generation target separate from the total validation ceiling."""
        schema = super().tool_schema()
        params = schema["function"]["parameters"]
        props = params["properties"].copy()
        # Accept the Boolean spelling without offering competing controls.
        props.pop("append", None)
        for key in ("content", "find"):
            props[key] = {**props[key], "maxLength": CHUNK}
        schema["function"]["parameters"] = {**params, "properties": props}
        return schema


def chunks(data: bytes) -> Generator[bytes]:
    """Split UTF-8 at newlines when possible, including long unbroken lines."""
    start = 0
    while start + CHUNK < len(data):
        end = data.rfind(b"\n", start, start + CHUNK) + 1
        if end <= start:
            end = start + CHUNK
            while data[end] & 0xC0 == _UTF8_CONTINUATION:
                end -= 1
        yield data[start:end]
        start = end
    if start < len(data):
        yield data[start:]


def label(root: Path, target: Path) -> Path:
    """Use a single spelling for inspection, approval and undo across drives."""
    return target.relative_to(root) if target.is_relative_to(root) else target


def local_target(
    root: Path, raw: str, gate: CommandGate, resolve: Callable[[Path, str], Path]
) -> Path:
    """Check a CLI path before reading it. Editor tools keep their workspace boundary.

    Raises:
        ValueError: the path is ambiguous.
        PathDeclinedError: access was declined.
    """
    path = Path(raw.strip())
    if not gate.pc_wide or (not path.anchor and ".." not in path.parts):
        return resolve(root, raw).relative_to(root)
    if (path.anchor and not path.is_absolute()) or path.drive.startswith("\\\\"):
        raise ValueError("Use a full local path with a drive letter.")
    absolute = Path(os.path.normpath(root / path))
    base = Path(absolute.anchor)
    relative = str(absolute.relative_to(base))
    target = resolve(base, relative)
    if target.is_relative_to(root):
        return target.relative_to(root)
    if not gate.yolo and not any(target.is_relative_to(d) for d in gate.directories):
        directory = target if target.is_dir() else target.parent
        message = f"Access {str(target)!r} outside the project? Session scope: {str(directory)!r}"
        try:
            answer = (
                gate.confirm_path(message)
                if gate.confirm_path
                else gate.prompt(message + " [y] once / [a] folder for session / [n] deny: ")
            )
        except EOFError, KeyboardInterrupt:
            answer = "n"
        if answer == "a":
            gate.directories.add(directory)
        elif answer != "y":
            raise PathDeclinedError("Local path access declined.")
        if not gate.allowed() or resolve(base, relative) != target:
            raise ValueError(STALE)
    return target


def identity(path: Path) -> tuple[int, int]:
    """Return the device and inode without resolving a final link."""
    info = path.stat(follow_symlinks=False)
    return info.st_dev, info.st_ino


def _chain(root: Path, rel: Path) -> tuple[tuple[int, int], ...]:
    result = [identity(root)]
    current = root
    for part in rel.parent.parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError(STALE)
        if not current.exists():
            break
        result.append(identity(current))
    return tuple(result)


@contextlib.contextmanager
def parent(root: Path, rel: Path, *, create: bool = False) -> Generator[int | None]:
    """Hold each component open while descending, never following a replacement link."""
    if os.name == "nt":
        if not create:
            yield None
            return
        # Windows releases this exclusive name on last close, including after a crash.
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY
        lock = os.open(root / ".jarvis-write.lock", flags, 0o600)
        try:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            yield None
        finally:
            os.close(lock)
        return
    with contextlib.ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        stack.callback(os.close, fd)
        if create:
            flock_exclusive(fd, nonblocking=True)
        if rel.is_absolute():
            fd = os.open(rel.anchor, os.O_RDONLY | O_DIRECTORY)
            stack.callback(os.close, fd)
            rel = rel.relative_to(rel.anchor)
        for part in rel.parent.parts:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
            fd = os.open(part, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def revision(info: os.stat_result) -> str:
    """Track file identity, size, permissions and nanosecond change stamps."""
    return digest(
        str(
            (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
        ).encode()
    )


@dataclass(frozen=True, slots=True)
class Image:
    """Bytes read from a held handle and the metadata checked on commit."""

    data: bytes
    revision: str
    mode: int


def image(path: Path, fd: int | None, limit: int = SCAN, *, binary: bool = False) -> Image:
    """Read a bounded single-link file and detect changes during the read.

    Raises:
        ValueError: the file cannot be safely read as a complete text preimage.
    """
    leaf = path.name if fd is not None else path
    with os.fdopen(os.open(leaf, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=fd), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise ValueError("Choose a single-link regular file within the size limit.")
        data = handle.read(limit + 1)
        if len(data) != before.st_size or revision(os.fstat(handle.fileno())) != revision(before):
            raise ValueError(STALE)
        if not binary:
            if b"\0" in data:
                raise ValueError("Binary files are unsupported.")
            data.decode()
        return Image(data, revision(before), before.st_mode & 0o777)


def _check_display_copy(before: bytes, after: bytes) -> None:
    """Catch a complete line copied from the displayed read into a replacement.

    Raises:
        ValueError: a replacement copies escaped markup from the displayed text.
    """
    if b"&lt;" not in after and b"&gt;" not in after:
        return
    original = Counter(before.decode().splitlines())
    proposed = Counter(after.decode().splitlines())
    added = proposed - original
    if any(inert(line) in added for line in original - proposed):
        raise ValueError(
            "A line matches the displayed text with escaped angle brackets. Use literal angle "
            "brackets in code. To convert them to HTML entities, use an exact edit."
        )


def _change(old: Image | None, args: dict[str, Any], journal: Journal, *, automatic: bool) -> bytes:
    mode = args.get("mode", "create")
    data = str(args["content"]).encode()
    if mode != "edit" and "find" in args:
        raise ValueError(
            "For mode=append omit find and send only the next section. "
            "For a replacement use mode=edit with one unique find."
        )
    if old is None:
        if mode in {"create", "write"}:
            return data
        raise ValueError("Read an existing file first.")
    if mode == "create":
        raise ValueError("File exists. Read it, then use mode=edit with one exact passage.")
    if not old.mode & 0o222:
        raise ValueError("File is read-only.")
    if mode == "restore" and not data:
        return journal.restore(str(args["path"]), old.data)
    if mode == "write" and (automatic or str(args.get("reason", "")).strip()):
        _check_display_copy(old.data, data)
        return data
    if mode == "append":
        return old.data + data
    return _exact_edit(old, args, data)


def _exact_edit(old: Image, args: dict[str, Any], data: bytes) -> bytes:
    find = str(args.get("find", "")).encode()
    if find == old.data and find:
        raise ValueError(
            "Choose a smaller passage. Replacement needs mode=write, a reason and review."
        )
    if (
        args.get("mode") != "edit"
        or not find
        or old.data.find(find) < 0
        or old.data.find(find) != old.data.rfind(find)
    ):
        raise ValueError(
            "Use mode=edit with one unique exact find from the current file. "
            "To continue at the end use mode=append without find."
        )
    return old.data.replace(find, data, 1)


def _preview(rel: Path, old: Image | None, data: bytes, reason: str) -> str:
    before = old.data if old else b""
    rows = difflib.unified_diff(
        before.decode().splitlines(keepends=True),
        data.decode().splitlines(keepends=True),
        fromfile="before",
        tofile="after",
        lineterm="",
    )
    return "\n".join(
        [f"Edit local {str(rel)!r} ({len(data)} bytes) {reason!r}", *(repr(row) for row in rows)]
    )


@dataclass(slots=True)
class Edit:
    """A proposed replacement bound to the original parent chain and file."""

    root: Path
    rel: Path
    gate: CommandGate
    before: Image | None
    chain: tuple[tuple[int, int], ...]
    data: bytes
    binary: bool = False

    def validate(self) -> None:
        """Recheck authority and the original directory chain.

        Raises:
            ValueError: the project changed or permission was withdrawn.
        """
        if not self.gate.allowed() or _chain(self.root, self.rel)[: len(self.chain)] != self.chain:
            raise ValueError(STALE)
        request = current_request()
        if request and request.cancelled():
            raise ValueError("Edit cancelled.")

    def _place(self, path: Path, fd: int | None, name: Path | str, target: Path | str) -> None:
        self.validate()
        if self.before:
            if image(path, fd, LIMIT) != self.before:
                raise ValueError(STALE)
            os.replace(name, target, src_dir_fd=fd, dst_dir_fd=fd)
        else:
            os.link(name, target, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)

    def commit(self, args: dict[str, Any]) -> None:
        """Publish through the held parent after the receipt intent is durable.

        Raises:
            OSError: the file could not be published.
            ValueError: the file changed while the proposed bytes were prepared.
        """
        self.validate()
        path = self.root / self.rel
        journal = self.gate.journal
        normalized = {**args, "path": self.rel.as_posix()}
        normalized.pop("reason", None)
        journal.begin(
            "write_file",
            action_hash("write_file", normalized),
            path=self.rel.as_posix(),
            before=self.before.data if self.before else None,
            after=self.data,
        )
        try:
            self._publish(path)
        except OSError, ValueError:
            journal.finish("failed")
            raise
        journal.finish("ok")

    def _publish(self, path: Path) -> None:
        with parent(self.root, self.rel, create=True) as fd:
            self.validate()
            target = path if fd is None else self.rel.name
            temp = path.with_name(".jarvis-" + secrets.token_hex(12))
            name = temp if fd is None else temp.name
            handle = os.open(
                name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | O_NOFOLLOW, 0o600, dir_fd=fd
            )
            try:
                with os.fdopen(handle, "wb") as stream:
                    for chunk in (self.data,) if self.binary else chunks(self.data):
                        self.validate()
                        stream.write(chunk)
                    fchmod_if_supported(stream.fileno(), self.before.mode if self.before else 0o600)
                    stream.flush()
                    os.fsync(stream.fileno())
                    written = revision(os.fstat(stream.fileno()))
                staged = image(temp, fd, SCAN if self.binary else LIMIT, binary=self.binary)
                if staged.revision != written or staged.data != self.data:
                    raise ValueError(STALE)
                self._place(path, fd, name, target)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=fd)


def document_edit(root: Path, rel: Path, gate: CommandGate) -> Edit:
    """Bind a new binary output to the parent chain before approval."""
    return Edit(root, rel, gate, None, _chain(root, rel), b"", binary=True)


def _check_entry(rel: Path, before: Image | None) -> None:
    request = current_request()
    if request:
        listed = next(
            (
                ref
                for heard in reversed(request.heard_text)
                for ref in heard.entries
                if ref.namespace == "local" and ref.path == rel.as_posix()
            ),
            None,
        )
        if listed and (not before or listed.revision != before.revision):
            raise ValueError(STALE)


def write(
    root: Path,
    rel: Path,
    args: dict[str, Any],
    gate: CommandGate,
    notify: Callable[[Path, int], None],
) -> Result:
    """Review the complete diff or require a current model-visible read for edits.

    Raises:
        ValueError: the target changed or the proposed text is unsupported.
    """
    path = root / rel
    request = current_request()
    # A new target after a refusal must never be auto-approved.
    reviewable = gate.editor_edit or (gate.confirm_edit and not gate.yolo)
    if request and "write_file" in request.blocked and not reviewable:
        return Result(
            "An edit was denied. Stop editing and report unfinished work.",
            ok=False,
            category="denied",
        )
    if request and rel.as_posix() in request.refused_files:
        return Result(
            "Local change refused. Leave this file unchanged.", ok=False, category="denied"
        )
    chain = _chain(root, rel)
    before = None
    if path.exists():
        with parent(root, rel) as fd:
            before = image(path, fd, LIMIT)
            if not os.access(path, os.W_OK):
                raise ValueError("File is read-only.")
    automatic = gate.pc_wide and (gate.yolo or gate.auto_edit)
    if (
        automatic
        and before
        and before.data
        and args.get("mode") == "edit"
        and str(args.get("find", "")).encode() == before.data
    ):
        args = {**args, "mode": "write"}
        del args["find"]
    data = _change(
        before,
        {**args, "path": rel.as_posix()},
        gate.journal,
        automatic=automatic,
    )
    if len(data) > LIMIT or b"\0" in data:
        raise ValueError("Choose UTF-8 text within the write limit.")
    if before and before.data == data:
        return Result("Already matches. No change.", ok=False, category="stale")
    if refusal := _review(rel, before, args, gate, data):
        return refusal
    edit = Edit(root, rel, gate, before, chain, data)
    edit.commit(args)
    if request and (not before or request.created_files.get(rel.as_posix()) == digest(before.data)):
        request.created_files[rel.as_posix()] = digest(data)
    notify(rel, len(data))
    return Result(
        f"Wrote local {rel.as_posix()} ({len(data)} bytes).",
        note=(
            'To continue use the same path, "mode":"append" and only the next content. '
            "Omit find and revision."
            if not before or args.get("mode") == "append"
            else ""
        ),
        acted=True,
        change=(before.data.decode() if before else "", data.decode()),
    )


def _has_baseline(rel: Path, before: Image | None, mode: str) -> bool:
    request = current_request()
    # Only a file authored in this request can use its committed bytes as a baseline.
    if (
        request
        and before
        and mode in {"append", "edit"}
        and request.created_files.get(rel.as_posix()) == digest(before.data)
    ):
        return True
    seen = request.inspections.get(rel.as_posix()) if request else None
    if not seen:
        _check_entry(rel, before)
        return False
    if not before or not request:
        return False
    if seen[0] != before.revision or (mode == "write" and seen[1] != len(before.data)):
        raise ValueError(STALE)
    return seen[1] == len(before.data) and request.message > seen[2]


def _review(
    rel: Path, before: Image | None, args: dict[str, Any], gate: CommandGate, data: bytes
) -> Result | None:
    request = current_request()
    ready = _has_baseline(rel, before, args.get("mode", "create"))
    replace = before is not None and args.get("mode") == "write"
    automatic = gate.yolo or (gate.auto_edit and ready)
    if gate.yolofr or (replace and gate.pc_wide and automatic):
        return None
    review = gate.review_edit or gate.confirm_edit if replace else gate.confirm_edit
    if gate.editor_edit:
        return _editor_review(rel, before, args, gate.editor_edit, data)
    if replace and not review:
        if request:
            request.refused_files.add(rel.as_posix())
        return Result(
            "Replacement needs interactive diff review. Stop editing this file. "
            "Commands and checks are blocked for this request.",
            ok=False,
            category="blocked",
            reason="review_required",
        )
    if review and (replace or not gate.yolo):
        if not review(_preview(rel, before, data, str(args.get("reason", "")))):
            if request:
                request.refused_files.add(rel.as_posix())
            return Result(
                "Local edit refused. Leave the file unchanged.", ok=False, category="denied"
            )
    elif before and request and not ready:
        return Result(
            "Read this whole file in the current request before editing.",
            ok=False,
            category="stale",
            reason="read_required",
        )
    return None


def _editor_review(
    rel: Path,
    before: Image | None,
    args: dict[str, Any],
    approve: Callable[[dict[str, Any], str | None, str], bool],
    data: bytes,
) -> Result | None:
    request = current_request()
    if before and args.get("mode") != "write" and request:
        seen = request.inspections.get(rel.as_posix())
        if not seen or seen[1] != len(before.data) or request.message <= seen[2]:
            raise ValueError(STALE)
    if approve(args, before.data.decode() if before else None, data.decode()):
        return None
    if request:
        request.refused_files.add(rel.as_posix())
    return Result("Local edit refused. Leave the file unchanged.", ok=False, category="denied")

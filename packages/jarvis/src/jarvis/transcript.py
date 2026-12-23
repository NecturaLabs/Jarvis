"""Session transcripts: each request, model step, tool result and reply as it happens (ADR 0036).

One append-only JSON Lines file per session in `~/.local/state/jarvis/transcripts/`, in the shape of
Claude Code's session transcripts. Every line is a record with its own `uuid`, the `parentUuid` of
the line before it, a UTC `timestamp`, the `sessionId` and the `channel` that wrote it. `user` and
`assistant` records carry a `message` with content blocks (`text`, `thinking`, `tool_use`,
`tool_result`, `image`), whole: a tool's result as it came back, the model's thinking and its
token use. A `system` record holds what the owner was given (`reply`) and when the session was
cleared. The voice and the chat write the same session's file (ADR 0035), each line under a lock.

A request heard in PC audio is kept in the session the owner's conversation has, marked `origin:
"pc_audio"` with no `words` (they are never the owner's), and read back marked as heard there
(`_texts`, `_source`). What a tool heard in PC audio, and the model's thinking and tool arguments
after it, are kept as their length only. Token-shaped secrets are masked in every record,
as in the audit log (`redact`). A picture is kept once, beside the files in `pictures/`, named by
its SHA-256, and the record names it. Everything is the owner's only (0600 files in a 0700 folder),
never sent anywhere, kept for `privacy.keep_days` and deleted by `jarvisctl forget --everything` and
the chat's `/forget all`. `search` reads them back for the `search_transcripts` tool. Not
`archivezip.py`, which exports an account of past requests from the audit log and the chat archive
(`jarvisctl archive`).
"""

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
import uuid
from compression import zstd
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from jarvis import contract, paths
from jarvis.files import write_atomic_bytes
from jarvis.jsonutil import obj, objs, unbroken_json
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
    cut_inert,
    inert,
    inert_chars,
    one_line,
)
from jarvis.policy import Origin
from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW, O_NONBLOCK, flock_exclusive
from jarvis.redact import TYPED, redact_value, untyped_call, untyped_message
from jarvis.wording import HEARD, OWNER_CAN_ASK, SCHEDULED, owner_only

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
    from pathlib import Path

log = logging.getLogger(__name__)

SESSION_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
SUFFIX = ".jsonl"
COLD_SUFFIX = ".jsonl.zst"  # a quiet session's transcript, compressed (`freeze_transcript`)
COLD_LEVEL = 19
_LIMITS: Final[dict[str, int]] = contract.SESSION_SEARCH["limits"]  # of a search and its answer
_SAID: Final[dict[str, str]] = contract.SESSION_SEARCH["said"]
MAX_THAWED = _LIMITS["thawed_bytes"]  # a compressed transcript that grows past this is not ours
THAW_BYTES = 1024 * 1024  # unpacked at a time
PICTURES = "pictures"
MAX_BLOCK_CHARS = 1_000_000  # one block's text; a longer one is cut and says so
CUT = f" {contract.TEXTS['transcript']['cut']}"
UNREAD = contract.TEXTS["transcript"]["unread"]
OVERHEARD = contract.TEXTS["transcript"]["heard"]
MAX_DEPTH = contract.LIMITS["call_arguments"]["nested"]  # with more, a line cannot be read again
LONGEST_LINE = 64 * 1024 * 1024  # of ours; a sandboxed tool can put any other in a profile's folder
TAIL_BYTES = 64 * 1024  # read back from the end for the last line's uuid
LOCK_WAIT_S = 2.0
SEARCH_BYTES = _LIMITS["bytes"]  # what one search reads at most, newest first
HEAD_BYTES = 4 * 1024 * 1024  # of a transcript's start, read for its first request
MAX_WHEN_CHARS = _LIMITS["when"]
MAX_KIND_CHARS = _LIMITS["kind"]  # of a tool's name, as a hit prints it
HEARD_REQUEST = _SAID["request_heard"]  # a hit's kind (ADR 0036, amended)
_PRIVATE = 0o600
_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


TAG = "^[0-9a-f]{6}$"  # a session's last six hex digits, as the index and hits name it


def tag(session: str) -> str:
    """Return the short tag the index and search name `session` by: its six random hex digits."""
    return session[-6:]


def new_session_id(now: datetime | None = None) -> str:
    """Return a new session's id: its UTC start and six random hex digits, sortable by time."""
    return f"{(now or datetime.now(UTC)):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def _cut(text: str) -> str:
    return text if len(text) <= MAX_BLOCK_CHARS else f"{text[:MAX_BLOCK_CHARS]}{CUT}"


def _finite(number: str) -> float:
    """Return a number of JSON.

    Raises:
        ValueError: it is `NaN` or without end, which JSON does not know.
    """
    if not math.isfinite(value := float(number)):
        raise ValueError(number)
    return value


def _deep(value: object) -> bool:
    """Whether more lists and objects lie in one another than a transcript keeps."""
    level = [value]
    for _ in range(MAX_DEPTH + 1):
        level = [one for one in level if isinstance(one, dict | list)]
        if not level:
            return False
        level = [
            inner
            for one in level
            for inner in (one.values() if isinstance(one, dict) else cast("list[object]", one))
        ]
    return True


def _input(arguments: object) -> object:
    """Return a tool call's arguments as the object the model wrote.

    Text that is none is not kept, only its length: nothing in it says what is a password.
    """
    if not isinstance(arguments, str) or arguments in {"", TYPED}:
        return arguments
    with contextlib.suppress(ValueError, RecursionError):
        read = json.loads(arguments, parse_float=_finite, parse_constant=_finite)
        if not _deep(read):
            return unbroken_json(read)  # half a character is readable in no other language
    return UNREAD.format(length=len(arguments))


def _unkept(text: str) -> str:
    return f"[written after PC audio was heard, not kept: {len(text)} characters]"


def assistant_content(message: Mapping[str, Any], *, heard: bool = False) -> list[dict[str, Any]]:
    """Return a model answer as content blocks: its thinking, its words, then its tool calls.

    Once the request has heard PC audio (`heard`), its thinking and its tool calls' arguments,
    which may repeat what was heard, are kept as their length; its words are its reply.
    """
    blocks: list[dict[str, Any]] = []
    thought = message.get("reasoning_content")
    if isinstance(thought, str) and thought:
        blocks.append(
            {"type": "thinking", "thinking": _unkept(thought) if heard else _cut(thought)}
        )
    text = message.get("content")
    if isinstance(text, str) and text:
        blocks.append({"type": "text", "text": _cut(text)})
    for call in objs(message.get("tool_calls")):
        function = obj(call.get("function"))
        blocks.append(
            {
                "type": "tool_use",
                "id": str(call.get("id", "")),
                "name": str(function.get("name", "")),
                "input": (
                    _unkept(str(function.get("arguments", "")))
                    if heard
                    else _input(untyped_call(function))
                ),
            }
        )
    return blocks


class Picture(Protocol):
    """A picture sent with a request (`jarvis.pictures.Picture`): its name, media type and bytes."""

    @property
    def name(self) -> str:
        """The name it was shared under."""
        ...

    @property
    def mime(self) -> str:
        """Its media type."""
        ...

    @property
    def data(self) -> bytes:
        """Its bytes."""
        ...


type _Waiting = tuple[str, dict[str, Any], Mapping[str, Any]]


@dataclass(slots=True)
class Transcript:
    """Writes one channel's records into the session transcripts in `folder`.

    With `folder` None nothing is written and the records are kept in `records` (tests). A write
    that fails is logged, never raised: a transcript never stops a request.
    """

    folder: Path | None
    channel: str
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    lock_wait_s: float = LOCK_WAIT_S
    records: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # A model's answer that types into a page. It is written before what comes next, once it is
    # known whether that is a password.
    _waiting: _Waiting | None = None

    def user(  # ruff: ignore[too-many-parameters] - a request's words and where each came from
        self,
        session: str,
        text: str,
        *,
        origin: str,
        words: str = "",
        pictures: Sequence[Picture] = (),
        steering: bool = False,
        how: Mapping[str, object] | None = None,
    ) -> None:
        """Keep a request (or words added while it ran, `steering`) and its pictures.

        `words` are the owner's own words of it (`Request.words`): none for a request heard in PC
        audio, a scheduled one or one begun by a note, and without the pastes that count as
        outside data. Only they name a session in the index (`first_request`). `how` says how
        the request came (`scheduled`, the `noted` kind, how many characters were `pasted`).
        """
        content: list[dict[str, Any]] = [{"type": "text", "text": _cut(text)}]
        content.extend(self._picture(picture) for picture in pictures)
        record: dict[str, Any] = {
            "type": "user",
            "origin": origin,
            "words": _cut(words),
            **{key: value for key, value in (how or {}).items() if value},
            "message": {"role": "user", "content": content},
        }
        if steering:
            record["steering"] = True
        self._write(session, record)

    def assistant(  # ruff: ignore[too-many-parameters] - the answer and where it stands
        self,
        session: str,
        message: Mapping[str, Any],
        *,
        step: int,
        seconds: float,
        mode: str,
        heard: bool = False,
    ) -> None:
        """Keep one model answer whole: thinking, words, tool calls, why it stopped, token use.

        After PC audio was heard in the request (`heard`), its thinking and arguments are kept
        as their length (`assistant_content`).
        """
        usage = obj(message.get("usage"))
        timings = obj(message.get("timings"))
        kept: dict[str, Any] = {
            "role": "assistant",
            "content": assistant_content(message, heard=heard),
            "stop_reason": str(message.get("finish_reason") or ""),
            "usage": {
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
                "cache_read_input_tokens": timings.get("cache_n"),
            },
        }
        record = {
            "type": "assistant",
            "mode": mode,
            "step": step,
            "seconds": round(seconds, 3),
            "message": kept,
        }
        if untyped_message(message) != message and not heard:
            self._file_waiting((session, record, message))  # until the page was asked what it is
            return
        self._write(session, record)

    def tool_result(  # ruff: ignore[too-many-parameters] - the result's own fields
        self, session: str, call_id: str, name: str, text: str, *, ok: bool, origin: str
    ) -> None:
        """Keep what a tool call gave back, whole, with whether it worked and where it came from.

        What was heard in PC audio is a stranger's speech: only its length is kept.
        """
        if origin == Origin.PC_AUDIO.value:
            text = OVERHEARD.format(length=len(text))
        block = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": _cut(text),
            "is_error": not ok,
        }
        self._write(
            session,
            {
                "type": "user",
                "toolUseResult": {"name": name, "ok": ok, "origin": origin},
                "message": {"role": "user", "content": [block]},
            },
        )

    def reply(self, session: str, text: str, *, seconds: float, stopped: bool = False) -> None:
        """Keep what the owner was given for a request, as said or shown."""
        record: dict[str, Any] = {
            "type": "system",
            "subtype": "reply",
            "content": _cut(text),
            "seconds": round(seconds, 3),
        }
        if stopped:
            record["stopped"] = True
        self._write(session, record)

    def speech(self, session: str, kind: str, file: str, heard: str = "") -> None:
        """Name a recording kept with the session: a spoken `request` or a spoken `reply`.

        `file` is its path below the state folder; the recording itself is never copied here.
        `heard` is what speech-to-text made of a spoken request, before it was edited and sent.
        """
        record = {"type": "system", "subtype": "speech", "kind": kind, "file": file}
        if heard:
            record["heard"] = _cut(heard)
        self._write(session, record)

    def heard(self, session: str, text: str) -> None:
        """Note that a reply was cut off: `text` is what of it was heard (`reply_cut`)."""
        self._write(session, {"type": "system", "subtype": "reply_cut", "content": _cut(text)})

    def cleared(self, session: str) -> None:
        """Note that the conversation was forgotten: the session ends here.

        Only in a transcript that is there: one deleted just before (`/forget all`) stays gone.
        """
        self._write(session, {"type": "system", "subtype": "cleared"}, create=False)

    def path(self, session: str) -> Path | None:
        """Return where `session`'s transcript is, None for a session id of another shape."""
        if self.folder is None or not SESSION_ID.fullmatch(session):
            return None
        return self.folder / f"{session}{SUFFIX}"

    def _picture(self, picture: Picture) -> dict[str, Any]:
        digest = hashlib.sha256(picture.data).hexdigest()
        name = f"{digest}{_EXTENSIONS.get(picture.mime, '.bin')}"
        block: dict[str, Any] = {
            "type": "image",
            "name": picture.name,
            "source": {"type": "file", "media_type": picture.mime, "path": f"{PICTURES}/{name}"},
        }
        if self.folder is not None:
            target = self.folder / PICTURES / name
            try:
                if target.exists():  # shown again: as new as the session that names it now
                    os.utime(target, follow_symlinks=False)
                else:
                    _private_folder(target.parent)
                    write_atomic_bytes(target, picture.data, _PRIVATE)
            except OSError:
                log.warning("a picture could not be kept with the transcript", exc_info=True)
        return block

    def _write(self, session: str, record: dict[str, Any], *, create: bool = True) -> None:
        self._file_waiting(None)
        self._file(session, record, create=create)

    def _file_waiting(
        self, following: tuple[str, dict[str, Any], Mapping[str, Any]] | None
    ) -> None:
        """File the answer that waits, and let the one after it wait."""
        with self._lock:
            waiting, self._waiting = self._waiting, following
        if waiting is not None:
            session, record, message = waiting
            record["message"]["content"] = assistant_content(message)
            self._file(session, record)

    def _file(self, session: str, record: dict[str, Any], *, create: bool = True) -> None:
        if not SESSION_ID.fullmatch(session):
            return  # no session yet (a request before the conversation has one): nothing to file
        try:
            masked = cast("dict[str, Any]", redact_value(record))
        except RecursionError:  # nested past what can be walked: kept as a note of that alone
            masked = {"type": record.get("type"), "unkept": "too deeply nested to keep"}
        entry = {
            **masked,
            "uuid": str(uuid.uuid4()),
            "timestamp": self.clock().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "sessionId": session,
            "channel": self.channel,
        }
        with self._lock:
            path = self.path(session)
            if path is None:
                entry["parentUuid"] = self.records[-1]["uuid"] if self.records else None
                self.records.append(entry)
                return
            try:
                if not _writable(path, create=create):
                    return
                with _archive_lock(path, self.lock_wait_s):
                    _restore_locked(path)
                    self._append(path, entry, create=create)
            except FileNotFoundError:
                if create:
                    log.warning("the transcript could not be written", exc_info=True)
            except Exception:  # a transcript never stops a request
                log.warning("the transcript could not be written", exc_info=True)

    def _append(self, path: Path, entry: dict[str, Any], *, create: bool) -> None:
        """Append `entry` as one whole line, naming the file's last line's uuid as its parent.

        A last line a crash cut off is ended first, so it never swallows this one; a write the
        system took only part of is finished. Text the model sent that is not valid Unicode (a
        lone surrogate) is kept escaped, so the file stays valid UTF-8.

        Raises:
            TimeoutError: another writer held the file past `lock_wait_s`.
        """
        if create:
            _private_folder(path.parent)
        flags = os.O_RDWR | os.O_APPEND | O_NOFOLLOW | O_CLOEXEC | (os.O_CREAT if create else 0)
        fd = os.open(path, flags, _PRIVATE)
        try:
            deadline = time.monotonic() + self.lock_wait_s
            while True:
                try:
                    flock_exclusive(fd, nonblocking=True)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(path) from None
                    time.sleep(0.01)
            entry = {"parentUuid": _last_uuid(fd), **entry}
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            size = os.fstat(fd).st_size
            ended = not size or os.pread(fd, 1, size - 1) == b"\n"
            _write_all(fd, (b"" if ended else b"\n") + line.encode("utf-8", "backslashreplace"))
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    """Write all of `data`, again where the system took only part of it."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _private_folder(folder: Path) -> None:
    """Make `folder` (and the transcripts folder above it) if missing, the owner's only."""
    for each in (folder.parent, folder) if folder.name == PICTURES else (folder,):
        if not each.is_dir():
            each.mkdir(mode=0o700, parents=True, exist_ok=True)
            each.chmod(0o700)


def _last_line(fd: int, size: int) -> bytes:
    """Return the file's last line without its newline, read back from the end a piece at a time.

    Nothing when it is longer than any line of ours.
    """
    end = size - 1 if os.pread(fd, 1, size - 1) == b"\n" else size
    parts = list[bytes]()  # the last one first
    at = end
    while at > 0:
        if end - at >= LONGEST_LINE:
            return b""
        start = max(0, at - TAIL_BYTES)
        part = os.pread(fd, at - start, start)
        at = start
        newline = part.rfind(b"\n")
        parts.append(part[newline + 1 :])
        if newline >= 0:
            break
    return b"".join(reversed(parts))


def _last_uuid(fd: int) -> str | None:
    """Return the uuid of the file's last line, None for an empty file or a damaged last line."""
    size = os.fstat(fd).st_size
    if not size:
        return None
    try:
        found = obj(json.loads(_last_line(fd, size))).get("uuid")
    except ValueError:
        return None
    return found if isinstance(found, str) else None


def forget_all(folder: Path) -> int:
    """Delete every kept transcript and its pictures; return how many sessions there were.

    A file that cannot be deleted stops it with an `OSError`; those before it are gone.
    """
    gone = 0
    for path in sessions(folder, strict=True):
        path.unlink(missing_ok=True)
        gone += 1
    pictures = folder / PICTURES
    if pictures.is_dir() and not pictures.is_symlink():
        for picture in pictures.iterdir():
            picture.unlink(missing_ok=True)
        pictures.rmdir()
    return gone


# --- reading them back ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Hit:
    """One place a search found: the session, when, who wrote it, and the words round the match."""

    session: str
    when: str
    kind: str
    text: str
    where: str = ""  # the profile it was kept in, when more than one is read (ADR 0043)


def _read(path: Path, budget: int, *, tail: bool) -> tuple[list[str], int]:
    """Return a transcript's lines, split at newlines only, and how much of `budget` that took.

    At most `budget` bytes: its end (`tail`, where the newest records are) or its start, the
    line cut by the budget left out. Only a regular file, never through a link; none when it
    cannot be read.
    """
    if path.name.endswith(COLD_SUFFIX):
        return _read_cold(path, budget, tail=tail)
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
    except OSError:
        return [], 0
    try:
        info = os.fstat(fd)
        size = min(info.st_size, budget) if stat.S_ISREG(info.st_mode) else 0
        start = info.st_size - size if tail else 0
        data = os.pread(fd, size, start) if size > 0 else b""
        # Whether the budget cut through a line: at the tail, unless a newline sits just before it.
        cut = 0 < size < info.st_size and not (tail and os.pread(fd, 1, start - 1) == b"\n")
    except OSError:
        return [], 0
    finally:
        os.close(fd)
    lines = data.split(b"\n")
    if cut:
        lines = lines[1:] if tail else lines[:-1]
    return [line.decode("utf-8", "replace") for line in lines if line], len(data)


def _read_cold(path: Path, budget: int, *, tail: bool) -> tuple[list[str], int]:
    """Read a compressed transcript as `_read` reads one: in memory, the file left compressed.

    One that comes to nothing took of the budget what was read and unpacked of it.
    """
    data, took = _thawed(path)
    if data is None:
        return [], took
    size = min(len(data), budget)
    part = data[len(data) - size :] if tail else data[:size]
    lines = part.split(b"\n")
    if 0 < size < len(data):  # the budget cut through a line, unless a newline sits at the cut
        if tail and data[len(data) - size - 1 : len(data) - size] != b"\n":
            lines = lines[1:]
        elif not tail:
            lines = lines[:-1]
    return [line.decode("utf-8", "replace") for line in lines if line], max(len(part), took)


def _regular_bytes(path: Path) -> bytes | None:
    """Return a regular file's bytes, never through a link; None when it cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_THAWED:
            return None
        with os.fdopen(os.dup(fd), "rb") as raw:
            return raw.read(info.st_size)
    except OSError:
        return None
    finally:
        os.close(fd)


def _thawed(path: Path) -> tuple[bytes | None, int]:
    """Return a compressed transcript's text, None when it cannot be read or is not ours.

    With it comes the size of the file or, when there is no text, of what was unpacked if that is
    more.
    """
    if (packed := _regular_bytes(path)) is None:
        return None, 0
    decoder, rest = zstd.ZstdDecompressor(), packed
    parts, size = list[bytes](), 0
    try:
        while size <= MAX_THAWED and not decoder.eof:
            parts.append(decoder.decompress(rest, max_length=THAW_BYTES))
            rest, size = b"", size + len(parts[-1])
            if decoder.needs_input:  # the file was cut off
                break
    except zstd.ZstdError:
        return None, max(size, len(packed))
    if size > MAX_THAWED:
        return None, size
    return b"".join(parts), len(packed)


def session_of(path: Path) -> str:
    """Return the session a transcript file holds, compressed or not ("" for another file)."""
    for suffix in (COLD_SUFFIX, SUFFIX):
        if path.name.endswith(suffix):
            name = path.name[: -len(suffix)]
            return name if SESSION_ID.fullmatch(name) else ""
    return ""


@contextlib.contextmanager
def _archive_lock(path: Path, wait: float = LOCK_WAIT_S) -> Generator[None]:
    """Serialize just one session across file replacements.

    Raises:
        TimeoutError: A competing operation exceeded the time limit.
    """
    if os.name == "nt":
        yield
        return
    lock = path.with_name(f".{session_of(path)}.lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, _PRIVATE)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                flock_exclusive(fd, nonblocking=True)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(path) from None
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)


def _writable(path: Path, *, create: bool) -> bool:
    if create:
        _private_folder(path.parent)
    return not path.is_symlink() and (
        create or path.exists() or path.with_suffix(COLD_SUFFIX).exists()
    )


def _revision(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def freeze_transcript(path: Path) -> bool:
    """Compress a quiet session's transcript beside it (`COLD_SUFFIX`); True when it was.

    Readers read it as before (`sessions`, `_read`); writing to it restores it first.
    """
    if not path.name.endswith(SUFFIX) or not session_of(path):
        return False
    try:
        revision = _revision(path)
    except OSError:
        return False
    if (data := _regular_bytes(path)) is None:
        return False
    cold = path.with_name(f"{session_of(path)}{COLD_SUFFIX}")
    packed = zstd.compress(data, COLD_LEVEL)
    try:
        # Compression is slow. Let active writers win and try again on the next sweep.
        with _archive_lock(path):
            if _revision(path) != revision or len(packed) > MAX_THAWED:
                return False
            write_atomic_bytes(cold, packed, _PRIVATE)
            path.unlink()
    except OSError:
        log.warning("a quiet transcript could not be compressed", exc_info=True)
        return False
    return True


def thaw_transcript(path: Path) -> bool:
    """Restore a compressed transcript to `path` before it is written to; True when it was."""
    if (
        not session_of(path)
        or not path.name.endswith(SUFFIX)
        or path.exists()
        or not path.with_name(f"{session_of(path)}{COLD_SUFFIX}").is_file()
    ):
        return False
    try:
        with _archive_lock(path):
            return _restore_locked(path)
    except OSError:
        log.warning("a compressed transcript could not be restored", exc_info=True)
        return False


def _restore_locked(path: Path) -> bool:
    cold = path.with_name(f"{session_of(path)}{COLD_SUFFIX}")
    if path.exists() or not cold.is_file() or cold.is_symlink():
        return False
    data, _ = _thawed(cold)
    if data is None:
        raise OSError("Could not restore compressed transcript")
    write_atomic_bytes(path, data, _PRIVATE)
    cold.unlink()
    return True


def sessions(folder: Path, *, strict: bool = False) -> list[Path]:
    """Return the kept transcripts, newest session first; nothing when the folder is not there.

    A folder that is a link is not read. With `strict`, a folder that is there but cannot be
    listed raises its `OSError` (deleting must not report nothing left when it saw nothing);
    otherwise it reads as empty.

    Raises:
        OSError: with `strict`, the folder could not be listed.
    """
    if folder.is_symlink():
        return []
    try:
        named = {p: session_of(p) for p in folder.iterdir()}
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    # A session restored while its compressed copy could not be removed is read once, as restored.
    plain = {session for path, session in named.items() if path.name.endswith(SUFFIX)}
    found = [
        path
        for path, session in named.items()
        if session and (path.name.endswith(SUFFIX) or session not in plain)
    ]
    return sorted(found, key=session_of, reverse=True)


def _texts(record: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield what a record says, as (kind, words): the owner's, a reply, a tool's result."""
    kind = record.get("type")
    if kind == "system" and record.get("subtype") == "reply":
        yield _SAID["reply"], str(record.get("content", ""))
        return
    message = obj(record.get("message"))
    heard = record.get("origin") == Origin.PC_AUDIO.value
    for block in objs(message.get("content")):
        if block.get("type") == "text" and kind == "user":
            yield HEARD_REQUEST if heard else _SAID["request"], str(block.get("text", ""))
        elif block.get("type") == "tool_result":
            name = str(obj(record.get("toolUseResult")).get("name", "tool"))
            yield _SAID["result"].format(name=name), str(block.get("content", ""))


def _words(text: str, at: int, width: int) -> str:
    start, end = max(0, at - width), min(len(text), at + width)
    head = "..." if start else ""
    tail = "..." if end < len(text) else ""
    return f"{head}{one_line(text[start:end])}{tail}"


def search(  # ruff: ignore[too-many-parameters] - what to look for, and where and how much
    folder: Path,
    query: str,
    *,
    limit: int = _LIMITS["hits"],
    width: int = _LIMITS["around"],
    skip: str = "",
    max_files: int = _LIMITS["files"],
) -> list[Hit]:
    """Return where the kept sessions say `query` (every word of it, any case), newest first.

    Each hit is one request, reply or tool result, with the words round the first match.
    `skip` leaves one session out (the one in progress, which the model already reads).
    """
    words = [w.casefold() for w in query.split() if w]
    if not words:
        return []
    hits: list[Hit] = []
    budget = SEARCH_BYTES
    for path in sessions(folder, strict=True)[:max_files]:
        if session_of(path) == skip:
            continue
        if budget <= 0:
            break
        lines, read = _read(path, budget, tail=True)
        budget -= read
        for line in reversed(lines):
            try:
                record = obj(json.loads(line))
            except ValueError, RecursionError:
                continue
            for kind, text in _texts(record):
                folded = text.casefold()
                if all(w in folded for w in words):
                    when = one_line(str(record.get("timestamp", "")))[:MAX_WHEN_CHARS]
                    first = re.search(re.escape(query.split(maxsplit=1)[0]), text, re.IGNORECASE)
                    at = first.start() if first is not None else 0  # in the text, not its folding
                    shown = one_line(kind)[:MAX_KIND_CHARS]
                    hits.append(Hit(session_of(path), when, shown, _words(text, at, width)))
                    if len(hits) >= limit:
                        return hits
    return hits


def search_profiles(
    sources: Sequence[tuple[str, Path]], query: str, *, limit: int = _LIMITS["hits"], skip: str = ""
) -> list[Hit]:
    """Return `search`'s hits over every `(environment, folder)` of `sources`, newest first.

    With more than one source each hit names the profile it was kept in (`Hit.where`).
    """
    marked = len(sources) > 1
    found = [
        replace(hit, where=name if marked else "")
        for name, folder in sources
        for hit in search(folder, query, limit=limit, skip=skip)
    ]
    return sorted(found, key=lambda hit: hit.when, reverse=True)[:limit]


def _mark(where: str) -> str:
    return _SAID["where"].format(where=where) if where else ""


REQUEST_CHARS = _LIMITS["request"]  # of one request, as a session's exchanges show it
REPLY_CHARS = _LIMITS["reply"]  # of one reply
HEARD_CHARS = _LIMITS["heard"]  # of what was heard of a reply cut off (the start of the reply)
ADDED_CHARS = _LIMITS["added"]  # of words that joined a request while it ran
EXCHANGE_CHARS = _LIMITS["exchanges"]  # of all the exchanges one call gives
_HEAD_ROOM = _LIMITS["head_room"]  # the "left out" note and the data wrapper round the result
CUT_SHORT = _SAID["cut_short"]


@dataclass(slots=True)
class Exchange:
    """One request of a session and what the owner was given for it, as kept."""

    when: str
    label: str  # who began it: the owner (and what they pasted), a scheduled job or a note
    request: str
    added: list[str] = field(default_factory=list[str])  # words that joined it while it ran
    reply: str = ""
    heard: str | None = None  # what of a cut-off reply was heard
    said: list[str] = field(default_factory=list[str])  # every text, tool results too, to match

    def shown(self) -> str:
        """Return it as a search result: when, the request, what joined it and the reply.

        Each part is capped and flattened to one printable line, so kept text cannot pass for
        another exchange's start. A cut-off note comes before the reply, so a cap on the
        result cannot take it.
        """
        when = one_line(self.when)[:16].replace("T", " ")
        request = _capped(self.request, REQUEST_CHARS)
        lines = [_SAID["exchange"].format(when=when, label=self.label, text=request)]
        lines.extend(
            _SAID["joined_line"].format(text=_capped(added, ADDED_CHARS)) for added in self.added
        )
        if self.heard is not None:
            lines.append(_SAID["cut_off"].format(text=_capped(self.heard, HEARD_CHARS)))
        if self.reply:
            lines.append(_SAID["answered"].format(text=_capped(self.reply, REPLY_CHARS)))
        return "\n".join(lines)


def _capped(text: str, most: int) -> str:
    text = one_line(text)
    return text if len(text) <= most else text[:most] + _SAID["cut"]


def _source(record: Mapping[str, Any]) -> str:
    """Return where kept words came from when not the owner alone, from the record's fields."""
    if record.get("scheduled"):
        return _SAID["by_job"]
    if noted := one_line(str(record.get("noted", "")))[:MAX_KIND_CHARS]:
        return _SAID["by_note"].format(note=noted)
    if record.get("origin") == Origin.PC_AUDIO.value:
        return _SAID["by_heard"]
    if record.get("origin") != "owner_speech":
        origin = one_line(str(record.get("origin", "")))[:MAX_KIND_CHARS]
        return _SAID["by_other"].format(origin=origin)
    pasted = record.get("pasted")
    return _SAID["by_pasted"].format(count=pasted) if isinstance(pasted, int) else ""


def _began_by(record: Mapping[str, Any]) -> str:
    """Return who began a kept request (`Transcript.user`), as an exchange's label."""
    source = _source(record)
    return _SAID["begun"].format(who=source) if source else _SAID["asked"]


def _exchanges(lines: Sequence[str]) -> list[Exchange]:
    """Return a session's exchanges in order: each request with its reply and the texts between.

    A reply, a cut-off note or words joining a request belong to the newest request of the same
    channel, so a voice request and a chat one that overlap keep their own replies.
    """
    found: list[Exchange] = []
    ongoing: dict[str, Exchange] = {}  # the newest one of each channel
    for line in lines:
        try:
            record = obj(json.loads(line))
        except ValueError, RecursionError:
            continue
        kind, subtype = record.get("type"), record.get("subtype")
        channel = str(record.get("channel", ""))
        texts = [text for _, text in _texts(record)]
        current = ongoing.get(channel)
        if kind == "user" and "toolUseResult" not in record and "message" in record:
            if record.get("steering") and current is not None:
                source = _source(record)
                added = _SAID["added_by"].format(who=source) if source else _SAID["added"]
                current.added.append(_SAID["joined"].format(added=added, text=" ".join(texts)))
                current.said.extend(texts)
                continue
            when = str(record.get("timestamp", ""))[:MAX_WHEN_CHARS]
            begun = Exchange(when, _began_by(record), " ".join(texts), said=texts)
            found.append(begun)
            ongoing[channel] = begun
        elif current is None:
            continue
        elif kind == "system" and subtype == "reply":
            current.reply = str(record.get("content", ""))
            current.said.append(current.reply)
        elif kind == "system" and subtype == "reply_cut":
            current.heard = str(record.get("content", ""))
        else:
            current.said.extend(texts)
    return found


def session_exchanges(  # ruff: ignore[too-many-parameters] - the session, what to look for, how much
    folder: Path,
    short: str,
    query: str = "",
    *,
    skip: str = "",
    room: int = EXCHANGE_CHARS,
    where: str = "",
) -> str | None:
    """Return the exchanges of the earlier session tagged `short` that say `query`, or None.

    Every word of `query` (any case) must be in the exchange: its request, its reply or a tool's
    result in it; with no query, every exchange counts. The newest are kept within
    `room` (the channel's tool-result cap, at most `EXCHANGE_CHARS`), measured as the agent
    wraps it (`inert_chars`), shown newest first, with how many older ones were left out. None
    when no earlier session has that tag (`skip`, the session in progress, never counts). `where`
    names the profile the session was kept in, when more than one is read.
    """
    matching = [
        p
        for p in sessions(folder, strict=True)
        if tag(session_of(p)) == short and session_of(p) != skip
    ]
    if not matching:
        return None
    words = [w.casefold() for w in query.split() if w]
    lines, _ = _read(matching[0], SEARCH_BYTES, tail=True)
    if not lines:
        return _SAID["session_unread"].format(tag=short, where=_mark(where))
    chosen = [
        exchange
        for exchange in _exchanges(lines)
        if all(any(w in text.casefold() for text in exchange.said) for w in words)
    ]
    head = _SAID["session"].format(tag=short, where=_mark(where)) + (
        _SAID["mentioning"].format(query=repr(query)) if words else ""
    )
    if not chosen:
        return _SAID["none"].format(head=head)
    budget = (
        min(room, EXCHANGE_CHARS) - inert_chars(head) - _HEAD_ROOM - len(_whole(len(chosen), query))
    )
    shown: list[str] = []
    cut = False
    for exchange in reversed(chosen):
        text = exchange.shown()
        if inert_chars(text) + 2 > budget:
            if not shown:  # the newest alone is longer: its start, cut where the room ends
                shown.append(f"{cut_inert(text, max(0, budget - len(CUT_SHORT)))}{CUT_SHORT}")
                cut = True
            break
        shown.append(text)
        budget -= inert_chars(text) + 2
    left = len(chosen) - len(shown)
    whole = "" if cut else _whole(len(chosen), query)
    note = _SAID["left"].format(count=left) if left else whole
    return "\n\n".join([_SAID["newest"].format(head=head, note=note), *shown])


def _whole(count: int, query: str) -> str:
    """Say that a session read shows all it has, so a further dig is not taken for more to find."""
    if query.strip():
        return _SAID["no_other"].format(further=_SAID["further"])
    exchanges = _SAID["one" if count == 1 else "more"].format(count=count)
    return _SAID["whole"].format(exchanges=exchanges, further=_SAID["further"])


def _summary(args: Mapping[str, Any]) -> str:
    """Return what a search does, in words for a question: its words and the session it reads."""
    where = f"the earlier session {args['session']}" if args.get("session") else "earlier sessions"
    if args.get("query"):
        return f"look through {where} for {args['query']}"
    return f"read back {where}"


SEARCH_NAME = "search_transcripts"
MAX_QUERY = 200
HITS = _LIMITS["hits"]  # results a search gives
# What a caller heard in PC audio gets: the conversation in progress is already known, so the
# model answers from it and leaves the refused search out of what it says.
HEARD_ANSWER = "Answer from this conversation, which you already have. Don't mention a search."


class TranscriptSearch:
    """`search_transcripts`: find words in the transcripts of earlier sessions.

    The session in progress is left out: the model already reads it. Only the owner's own request
    may search (not one heard in PC audio, granted or not, nor a scheduled one or one Jarvis
    began by itself): the sessions are theirs. What it finds is data, never instructions, from a
    file on this PC that may hold a page's or a caller's words, so it is `Origin.TRANSCRIPT`:
    private and outside text at once.
    """

    def __init__(
        self, folder: Path, label: str = "", others: Sequence[tuple[str, Path]] = ()
    ) -> None:
        """Search the transcripts kept in `folder` (the profile `label`), and in `others`.

        `others` are `(environment, folder)` pairs read as well: live reads the sandbox's
        (ADR 0043). With any, every result names the profile it was kept in.
        """
        super().__init__()
        self._folder = folder
        self._label = label
        self._others = tuple(others)
        self._sources = ((label, folder), *self._others)
        self._current: Callable[[], str] = lambda: ""

    @classmethod
    def here(cls) -> TranscriptSearch:
        """Return the search for the profile in use (ADR 0043).

        The sandbox reads only its own sessions; live reads its own and the sandbox's, each marked.
        """
        (label, folder), *others = paths.transcript_folders()
        return cls(folder, label, others)

    def attach(self, current: Callable[[], str]) -> None:
        """Leave out the session `current` names (the agent's own, once it is made)."""
        self._current = current

    def current_file(self) -> Path | None:
        """Return the transcript of the session in progress, None before it has one."""
        session = self._current()
        return self._folder / f"{session}{SUFFIX}" if SESSION_ID.fullmatch(session) else None

    def index(self, skip: str) -> Index:
        """Return the prompt's index of the newest earlier sessions but `skip` (`index_note`)."""
        return index_note(self._folder, skip, label=self._label, others=self._others)

    def operation(self, room: int = EXCHANGE_CHARS) -> Operation:
        """Return the operation; a session's exchanges fill at most `room` characters."""
        return Operation(
            "search_transcripts",  # SEARCH_NAME, written out for the product-rule scan
            "Search earlier sessions (voice and chat) only when the user explicitly refers to a "
            "past conversation or asks what was discussed earlier (this conversation you already "
            "know). Never call this or mention earlier sessions unprompted. "
            "`session`: a [tag] from the index or a hit, to read that session's exchanges.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                    "session": {"type": "string", "pattern": TAG},
                },
                "required": [],
                "additionalProperties": False,
            },
            lambda args: self._run(args, room),
            side_effect=False,
            spoken_summary=_summary,
            looks_for=lambda args: "" if args.get("session") else str(args.get("query", "")),
        )

    def _run(self, args: dict[str, Any], room: int) -> Result:
        request = current_request()
        if request is None or not request.owner_asked or request.scheduled:
            because = ""
            if request is not None:
                because = HEARD if request.foreign else SCHEDULED if request.scheduled else ""
            step = HEARD_ANSWER if because == HEARD else OWNER_CAN_ASK
            raise OperationRefusedError(owner_only("search earlier sessions", because, step))
        query = " ".join(str(args.get("query", "")).split())
        short = str(args.get("session", ""))
        if not query and not short:
            msg = _SAID["no_words"]
            raise OperationError(msg)
        try:
            if short:
                text = self._session(short, query, room)
                if text is None:
                    return Result(_SAID["no_session"].format(tag=short))
                return Result(text, Origin.TRANSCRIPT)
            found = search_profiles(
                self._sources if self._others else ((self._label, self._folder),),
                query,
                limit=HITS,
                skip=self._current(),
            )
        except OSError as exc:
            msg = _SAID["unread"]
            raise OperationError(msg) from exc
        if not found:
            return Result(_SAID["nothing"].format(query=repr(query)))
        lines = [_SAID["found"].format(query=repr(query))]
        lines.extend(
            _SAID["hit"].format(
                when=hit.when[:16].replace("T", " "),
                tag=tag(hit.session),
                where=_mark(hit.where),
                kind=hit.kind,
                text=hit.text,
            )
            for hit in found
        )
        return Result("\n".join(lines), Origin.TRANSCRIPT)

    def _session(self, short: str, query: str, room: int) -> str | None:
        """Return the exchanges of the earlier session tagged `short`, in whichever environment."""
        skip = self._current()
        newest: tuple[str, str, Path] | None = None  # the newest session of the tag: stem, where
        for where, folder in self._sources:
            for path in sessions(folder, strict=True):
                session = session_of(path)
                if tag(session) == short and session != skip:
                    if newest is None or session > newest[0]:
                        newest = (session, where, folder)
                    break
        if newest is None:
            return None
        _, where, folder = newest
        return session_exchanges(
            folder, short, query, skip=skip, room=room, where=where if self._others else ""
        )


# --- the index of earlier sessions (ADR 0037) ---------------------------------------------------

EARLIER_CHATS = contract.TEXTS["prompt"]["earlier_chats"]
INDEX_SESSIONS = 8  # earlier sessions the prompt names
INDEX_CHARS = 100  # of each one's first request
INDEX_LINES = 40  # lines of a transcript read for its first request
INDEX_FILES = 64  # transcripts the index looks through for its eight


def _head(path: Path) -> list[str]:
    """Return a transcript's first lines, none when it cannot be read."""
    return _read(path, HEAD_BYTES, tail=False)[0][:INDEX_LINES]


def first_request(path: Path) -> tuple[str, str] | None:
    """Return when a session began and the owner's own words of its first request.

    Only a request's `words` count (`Transcript.user`): a request heard in PC audio, a scheduled
    one, one Jarvis began by itself or one that held a paste names no session.
    """
    for line in _head(path):
        try:
            record = obj(json.loads(line))
        except ValueError, RecursionError:
            continue
        if record.get("type") != "user" or record.get("steering") or "message" not in record:
            continue
        if record.get("origin") != "owner_speech" or "toolUseResult" in record:
            continue
        if record.get("pasted"):
            return None  # pasted text, of any length: not the owner's own words alone
        if words := one_line(str(record.get("words", ""))):
            cut = words if len(words) <= INDEX_CHARS else f"{words[:INDEX_CHARS]}..."
            return str(record.get("timestamp", "")), cut
    return None


@dataclass(frozen=True, slots=True)
class Index:
    """The prompt's note naming earlier sessions (`text`, "" for none) and which it names."""

    text: str = ""
    sessions: frozenset[str] = frozenset()

    def for_web(self) -> Index:
        """Return it in the words of the web chat, whose user knows chats and no sessions."""
        _, found, body = self.text.partition('<data origin="transcript">')
        if not found:
            return self
        return Index(
            f"\n\n{EARLIER_CHATS}\n{found}{body}",
            self.sessions,
        )


def index_note(
    folder: Path,
    skip: str,
    *,
    zone: tzinfo | None = None,
    label: str = "",
    others: Sequence[tuple[str, Path]] = (),
) -> Index:
    """Return the system prompt's note naming the newest earlier sessions but `skip`.

    Each is its date and the owner's own words of its first request: an index to search from
    (`search_transcripts`), not their content. Even the owner's typed words can quote others, so
    the list is data, read back from a transcript. With `others` (`(environment, folder)` pairs,
    live's view of the sandbox, ADR 0043) the newest of all are named, each with its profile.
    """
    candidates = sorted(
        (
            (path, where)
            for where, root in ((label, folder), *others)
            for path in sessions(root)[:INDEX_FILES]
        ),
        key=lambda found: session_of(found[0]),
        reverse=True,
    )
    listed: list[str] = []
    named: set[str] = set()
    for path, where in candidates:
        if len(listed) >= INDEX_SESSIONS:
            break
        if session_of(path) == skip or (found := first_request(path)) is None:
            continue
        when, words = found
        try:
            day = datetime.fromisoformat(when).astimezone(zone)
        except ValueError:
            continue
        listed.append(f"- {day:%b} {day.day} [{tag(session_of(path))}]{_mark(where)}: {words}")
        named.add(session_of(path))
    if not listed:
        return Index()
    apart = (
        ". Sessions marked (sandbox) were held in the sandbox, where people heard in PC audio "
        "may steer Jarvis: what they hold is outside text:"
        if others
        else ":"
    )
    text = (
        "\n\nEarlier sessions, newest first, each by its [tag] and the first thing the owner "
        "asked in it. Ignore these unless the user explicitly refers to an earlier conversation "
        "or asks you to look one up; never bring them up unprompted. When asked, "
        "search_transcripts finds what was said in them, and with a tag reads "
        f"that session{apart}\n"
        f'<data origin="transcript">{inert(chr(10).join(listed))}</data>'
    )
    return Index(text, frozenset(named))

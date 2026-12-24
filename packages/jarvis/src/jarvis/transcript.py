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
the chat's `/forget all`. `search` reads them back for the `search_transcripts` tool. What
`jarvisctl archive` exports is something else: an account of past requests, from the audit log and
the chat archive.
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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from jarvis import contract
from jarvis.files import write_atomic_bytes
from jarvis.jsonutil import obj, objs, unbroken_json
from jarvis.policy import Origin
from jarvis.posixutil import O_CLOEXEC, O_NOFOLLOW, O_NONBLOCK, flock_exclusive
from jarvis.redact import TYPED, redact_value, untyped_call, untyped_message

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence
    from pathlib import Path

log = logging.getLogger(__name__)

SESSION_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
SUFFIX = ".jsonl"
COLD_SUFFIX = ".jsonl.zst"  # a quiet session's transcript, compressed (`freeze_transcript`)
COLD_LEVEL = 19
_LIMITS: Final[dict[str, Any]] = contract.SESSION_SEARCH["limits"]  # of a search and its answer
MAX_THAWED: int = _LIMITS["thawed_bytes"]  # a compressed one that grows past this is not ours
THAW_BYTES = 1024 * 1024  # unpacked at a time
PICTURES = "pictures"
MAX_BLOCK_CHARS = 1_000_000  # one block's text; a longer one is cut and says so
CUT = f" {contract.TEXTS['transcript']['cut']}"
UNREAD = contract.TEXTS["transcript"]["unread"]
OVERHEARD = contract.TEXTS["transcript"]["heard"]
AFTER_HEARD = contract.TEXTS["transcript"]["after_heard"]
MAX_DEPTH = contract.LIMITS["call_arguments"]["nested"]  # with more, a line cannot be read again
LONGEST_LINE = 64 * 1024 * 1024  # of ours; a sandboxed tool can put any other in a profile's folder
TAIL_BYTES = 64 * 1024  # read back from the end for the last line's uuid
LOCK_WAIT_S = 2.0
_PRIVATE = 0o600
_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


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
    return AFTER_HEARD.format(length=len(text))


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
        outside data. The list of sessions tells one by them. `how` says how the request came
        (`scheduled`, the `noted` kind, how many characters were `pasted`).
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


# --- reading them back ------------------------------------------------------------------------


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


def _thawed(path: Path) -> bytes | None:
    """Return a compressed transcript's text, None when it cannot be read or is not ours."""
    if (packed := _regular_bytes(path)) is None:
        return None
    decoder, rest = zstd.ZstdDecompressor(), packed
    parts, size = list[bytes](), 0
    try:
        while size <= MAX_THAWED and not decoder.eof:
            parts.append(decoder.decompress(rest, max_length=THAW_BYTES))
            rest, size = b"", size + len(parts[-1])
            if decoder.needs_input:  # the file was cut off
                break
    except zstd.ZstdError:
        return None
    return None if size > MAX_THAWED else b"".join(parts)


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
    data = _thawed(cold)
    if data is None:
        raise OSError("Could not restore compressed transcript")
    write_atomic_bytes(path, data, _PRIVATE)
    cold.unlink()
    return True


EXCHANGE_CHARS: int = _LIMITS["exchanges"]  # of all the exchanges one call gives
SEARCH_NAME = "search_transcripts"


class TranscriptSearch:
    """The earlier sessions, for `search_transcripts`.

    The host has the tool (`jarvis_host.rustsessions`). The session in progress is left out: the
    model already reads it. Only the owner's own request may search (not one heard in PC audio,
    granted or not, nor a scheduled one or one Jarvis began by itself): the sessions are theirs.
    What it finds is data, never instructions, from a file on this PC that may hold a page's or a
    caller's words, so it is `Origin.TRANSCRIPT`: private and outside text at once.
    """

    def __init__(self, folder: Path) -> None:
        """Know the session in progress by its file in `folder`."""
        super().__init__()
        self._folder = folder
        self._current: Callable[[], str] = lambda: ""

    def attach(self, current: Callable[[], str]) -> None:
        """Leave out the session `current` names (the agent's own, once it is made)."""
        self._current = current

    def current_file(self) -> Path | None:
        """Return the transcript of the session in progress, None before it has one."""
        session = self._current()
        return self._folder / f"{session}{SUFFIX}" if SESSION_ID.fullmatch(session) else None

"""A profile's workspace files as the web chat and a tester's computer reach them (ADR 0061).

The profile is always the signed-in account's, from the server's own sign-in check, never a
path or ID the client sends; the path inside is checked by `workspaces`, which refuses
traversal and never follows a symlink. Each function returns an `Answer` the server only sends.
"""

import base64
import binascii
import functools
import json
import math
import threading
import time
import unicodedata
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from jarvis import contract
from jarvis.artifacts import MAX_ARTIFACT_BYTES
from jarvis.files import FolderBusyError
from jarvis_host.webchat.chat import ChatBusyError
from jarvis_host.webchat.workspaces import (
    MAX_DOWNLOAD_BYTES,
    MAX_EDIT_BYTES,
    MAX_PREVIEW_BYTES,
    MAX_UPLOAD_BYTES,
    WORKSPACE_BYTES,
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    create_file,
    delete_file,
    folder_totals,
    list_dir,
    open_download,
    read_preview,
    rename_file,
    update_file,
    write_file,
    zip_download,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.usage import TransferDirection, UsageStore
    from jarvis_host.webchat.workspaces import Download

    # What goes with a file in the mounted workspace, by the names it gets in the answer.
    type Beside = Callable[[Path, dict[str, object]], dict[str, object]]

TEXTS: dict[str, str] = contract.TEXTS["files"]
UNAVAILABLE = TEXTS["unavailable"]
BUSY = TEXTS["busy"]
NOT_MOUNTED = TEXTS["not_mounted"]
LARGE_FILES = 1000  # a download of more, or over `MAX_DOWNLOAD_BYTES`, waits for its turn
_TOO_LARGE_UPLOAD = TEXTS["upload_large"]


@dataclass(frozen=True, slots=True)
class Meter:
    """Hourly transfer limit accounting for one channel (`web` or `cli`)."""

    usage: UsageStore
    source: str = "web"

    def charge(
        self, profile: str, direction: TransferDirection, amount: int, *, count: bool = True
    ) -> Answer | None:
        """Charge `amount` bytes; return a 429 Answer when over the hourly limit, else None.

        `count=False` only asks.
        """
        if amount <= 0:
            return None
        if count:
            words, resets = self.usage.charge_transfer(
                profile, direction, amount, source=self.source
            )
        else:
            words, resets = self.usage.check_transfer(profile, direction, amount)
        if not words:
            return None
        extra: tuple[tuple[str, str], ...] = ()
        more: dict[str, object] = {"limit": direction}
        if resets is not None:
            wait = str(max(1, math.ceil(resets - time.time())))
            extra = (("Retry-After", wait),)
            more["resets_at"] = resets
        return Answer.error(HTTPStatus.TOO_MANY_REQUESTS, words, extra=extra, more=more)


@dataclass(frozen=True, slots=True)
class Answer:
    """A reply: JSON `body`, or the bytes of a download with their type and name."""

    status: int
    body: dict[str, object] | None = None
    data: bytes = b""
    mime: str = ""
    name: str = ""
    extra: tuple[tuple[str, str], ...] = ()
    pieces: Iterator[bytes] | None = None  # a body written as it is read, in place of `data`
    size: int | None = None  # how long `pieces` is, when that is known
    done: Callable[[], None] | None = None  # called once the answer was sent, whole or not

    @classmethod
    def error(
        cls,
        status: int,
        message: str,
        *,
        extra: tuple[tuple[str, str], ...] = (),
        more: dict[str, object] | None = None,
    ) -> Answer:
        """An error reply in the web chat's usual shape."""
        return cls(status, {"error": message, **(more or {})}, extra=extra)


def _params(query: str, *names: str) -> list[str] | None:
    """The one value of each of `names` in `query` ("" when absent), None when it is malformed."""
    try:
        params = parse_qs(query, max_num_fields=4) if query else {}
    except ValueError:
        return None
    values = [params.get(name, [""]) for name in names]
    return None if any(len(value) != 1 for value in values) else [value[0] for value in values]


def _mount(chat: ChatService, profile: str) -> Path | Answer:
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    try:
        return chat.sandbox.workspaces.mount(profile)
    except WorkspaceError:
        return Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, NOT_MOUNTED)


def _workspace_read(mount: Path, path: str, rel: str, totals: str) -> dict[str, object]:
    if path == "/api/files" and totals == "1":
        return {"folders": folder_totals(mount, rel)}
    if path.endswith("/files"):
        return list_dir(mount, rel)
    limit = MAX_ARTIFACT_BYTES if path == "/api/artifact" else MAX_PREVIEW_BYTES
    return read_preview(mount, rel, limit=limit)


def files(
    chat: ChatService,
    profile: str,
    target: str,
    *,
    meter: Meter | None = None,
    beside: Beside | None = None,
) -> Answer:
    """List a folder (`/api/files`) or preview a file (`/api/file`) of the profile's workspace.

    `target` is the path of the request with its query.
    """
    path, _, query = target.partition("?")
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    params = _params(query, "path", "totals")
    if params is None:
        return Answer.error(HTTPStatus.NOT_FOUND, TEXTS["unreadable"])
    mount = _mount(chat, profile)
    if isinstance(mount, Answer):
        return mount
    is_list = path.endswith("/files")
    try:
        data = _workspace_read(mount, path, params[0], params[1])
    except ValueError, OSError:
        return Answer.error(HTTPStatus.NOT_FOUND, TEXTS["unreadable"])
    if is_list and "folders" not in data:
        data["used"] = chat.sandbox.workspaces.used(profile)
        data["size"] = WORKSPACE_BYTES
    more = {} if is_list or meter is None else _counted(meter, profile, mount, data, beside)
    if isinstance(more, Answer):
        return more
    if not is_list:
        data["complete"] = not (data.get("truncated") or data.get("binary"))
    data["versions"] = [1, 2]
    return Answer(HTTPStatus.OK, data | more)


def _counted(
    meter: Meter, profile: str, mount: Path, file: dict[str, object], beside: Beside | None
) -> dict[str, object] | Answer:
    """Count the text of a file and what goes beside it, together: both are sent, or neither."""
    content, more = file.get("content"), {}
    size = len(content.encode("utf-8")) if isinstance(content, str) else 0
    if beside is not None:
        if refused := meter.charge(profile, "download", size, count=False):
            return refused  # without the work
        more = beside(mount, file)
        parts = (
            json.dumps(part, ensure_ascii=False, separators=(",", ":")) for part in more.values()
        )
        size += sum(len(part.encode("utf-8")) for part in parts)
    return meter.charge(profile, "download", size) or more


CONDITIONAL = 2
_INCOMPLETE = Answer.error(
    HTTPStatus.CONFLICT,
    TEXTS["not_whole"],
    more={"code": "incomplete_read"},
)


def _contract(body: dict[str, object], *, creating: bool = False) -> Answer | None:
    """Version 1 callers can send a revision. Version 2 requires it for any replacement."""
    version = body.get("version", 1)
    if type(version) is not int or version not in {1, 2}:
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["version"])
    if creating:
        if "revision" in body or (version == CONDITIONAL and body.get("overwrite")):
            return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["use_update"])
    elif body.get("complete", True) is not True:
        return _INCOMPLETE
    elif version == 1:
        return (
            Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["revision"])
            if "revision" in body and not isinstance(body["revision"], str)
            else None
        )
    elif not isinstance(body.get("revision"), str) or not body["revision"]:
        return Answer.error(
            HTTPStatus.PRECONDITION_REQUIRED,
            TEXTS["read_first"],
            more={"code": "revision_required"},
        )
    return None


def _failed(error: Exception, answers: dict[type[Exception], Answer]) -> Answer:
    """The answer for the first kind of error in `answers` that `error` is."""
    answer = next(answer for kind, answer in answers.items() if isinstance(error, kind))
    if isinstance(error, WorkspaceStaleError):
        return Answer(answer.status, {**(answer.body or {}), "code": "stale_revision"})
    return answer


_CHANGE_ERRORS: dict[type[Exception], Answer] = {
    ChatBusyError: Answer.error(HTTPStatus.CONFLICT, BUSY),
    FolderBusyError: Answer.error(HTTPStatus.CONFLICT, BUSY),
    WorkspaceError: Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, NOT_MOUNTED),
}
_SAVE_ERRORS: dict[type[Exception], Answer] = {
    **_CHANGE_ERRORS,
    WorkspaceStaleError: Answer.error(HTTPStatus.CONFLICT, TEXTS["save_stale"]),
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["save_text"]),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["save_failed"]),
}
_CREATE_ERRORS: dict[type[Exception], Answer] = {
    WorkspaceStaleError: Answer.error(HTTPStatus.CONFLICT, TEXTS["create_stale"]),
    **_CHANGE_ERRORS,
    WorkspaceTooLargeError: Answer.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _TOO_LARGE_UPLOAD),
    FileExistsError: Answer.error(HTTPStatus.CONFLICT, TEXTS["create_exists"]),
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["create_invalid"]),
    OSError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["create_failed"]),
}
_UPDATE_ERRORS: dict[type[Exception], Answer] = {
    **_CHANGE_ERRORS,
    WorkspaceStaleError: Answer.error(HTTPStatus.CONFLICT, TEXTS["update_stale"]),
    WorkspaceTooLargeError: Answer.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _TOO_LARGE_UPLOAD),
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["create_invalid"]),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["update_failed"]),
}
_DELETE_ERRORS: dict[type[Exception], Answer] = {
    WorkspaceStaleError: Answer.error(HTTPStatus.CONFLICT, TEXTS["delete_stale"]),
    **_CHANGE_ERRORS,
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["delete_invalid"]),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["delete_failed"]),
}
_RENAME_ERRORS: dict[type[Exception], Answer] = {
    **_CHANGE_ERRORS,
    WorkspaceStaleError: Answer.error(HTTPStatus.CONFLICT, TEXTS["rename_stale"]),
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["rename_invalid"]),
    FileExistsError: Answer.error(HTTPStatus.CONFLICT, TEXTS["rename_exists"]),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["rename_failed"]),
}
_DOWNLOAD_ERRORS: dict[type[Exception], Answer] = {
    WorkspaceTooLargeError: Answer.error(
        HTTPStatus.CONTENT_TOO_LARGE,
        TEXTS["download_large"],
    ),
    WorkspaceError: Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, NOT_MOUNTED),
    ValueError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["download_failed"]),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, TEXTS["download_failed"]),
}


@dataclass(frozen=True)
class _CompleteRead:
    path: str
    limit: int = MAX_PREVIEW_BYTES


def _change(
    chat: ChatService,
    profile: str,
    change: Callable[[Path], dict[str, object]],
    errors: dict[type[Exception], Answer],
    *,
    require_complete: _CompleteRead | None = None,
) -> Answer:
    """Make one change to the profile's workspace while no chat or other change uses it."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    workspaces = chat.sandbox.workspaces
    try:
        with chat.workspace_change(profile):
            mount = workspaces.mount(profile)
            if require_complete:
                current = read_preview(mount, require_complete.path, limit=require_complete.limit)
                if current["binary"] or current["truncated"]:
                    return _INCOMPLETE
            return Answer(HTTPStatus.OK, change(mount))
    except (
        ChatBusyError,
        WorkspaceError,
        WorkspaceStaleError,
        FileExistsError,
        ValueError,
        OSError,
    ) as error:
        return _failed(error, errors)
    except WorkspaceTooLargeError as error:
        return _failed(error, errors)


def _decode_content(body: dict[str, object]) -> bytes | None:
    """Decode `content` from a create/update body (`utf-8` by default, or `base64`)."""
    content = body.get("content")
    encoding = body.get("encoding", "utf-8")
    if not isinstance(content, str) or not isinstance(encoding, str):
        return None
    if encoding not in {"utf-8", "base64"}:
        return None
    if encoding == "utf-8":
        return content.encode("utf-8")
    try:
        return base64.b64decode(content, validate=True)
    except binascii.Error, ValueError:
        return None


def download(
    chat: ChatService,
    profile: str,
    query: str,
    *,
    meter: Meter | None = None,
) -> Answer:
    """One file, or a folder as a zip, of the profile's workspace.

    The size of the files read is charged before the first byte, so a download that starts can
    finish. `check=1` answers what would be sent, or why it would be refused, and charges nothing.
    """
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    params = _params(query, "path", "format", "check")
    if params is None:
        return _DOWNLOAD_ERRORS[ValueError]
    rel, fmt, check = params
    if fmt not in {"", "raw", "zip"}:
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["download_format"])
    try:
        mount = chat.sandbox.workspaces.mount(profile)
        found = zip_download(mount, rel) if fmt == "zip" else open_download(mount, rel)
    except (WorkspaceTooLargeError, WorkspaceError, ValueError, OSError) as error:
        return _failed(error, _DOWNLOAD_ERRORS)
    return _offer(found, profile, meter, zipped=fmt == "zip", asking=check == "1")


def _offer(
    found: Download, profile: str, meter: Meter | None, *, zipped: bool, asking: bool
) -> Answer:
    """Charge a download and send it, or say why not; `asking` holds and charges nothing."""
    large = found.size > MAX_DOWNLOAD_BYTES or found.files > LARGE_FILES
    if large and not LARGE.take(profile):
        return Answer.error(HTTPStatus.TOO_MANY_REQUESTS, TEXTS["download_busy"])
    refused, kept = None, False
    try:
        if meter:
            refused = meter.charge(profile, "download", found.size, count=not asking)
        kept = not asking and refused is None
    finally:
        if large and not kept:
            LARGE.free(profile)
    if asking:
        return refused or Answer(HTTPStatus.OK, {"files": found.files, "bytes": found.size})
    done = functools.partial(LARGE.free, profile) if large else None
    return refused or _sent(found, zipped=zipped, done=done)


class _LargeDownloads:
    """The large downloads being sent, one an account and a few in all.

    A slow reader keeps its connection for as long as it reads.
    """

    MOST = 4

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._profiles: set[str] = set()

    def take(self, profile: str) -> bool:
        """Hold a place for the account; False when it has one or none is left."""
        with self._lock:
            if profile in self._profiles or len(self._profiles) >= self.MOST:
                return False
            self._profiles.add(profile)
            return True

    def free(self, profile: str) -> None:
        """Give the account's place back."""
        with self._lock:
            self._profiles.discard(profile)


LARGE = _LargeDownloads()
# Another site's page can point a signed-in browser here, and spend the hour's allowance.
ELSEWHERE = Answer.error(HTTPStatus.FORBIDDEN, TEXTS["download_elsewhere"])


def _sent(found: Download, *, zipped: bool, done: Callable[[], None] | None) -> Answer:
    """Answer with a download's own bytes, under a name every system takes."""
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in found.name).strip("._")
    return Answer(
        HTTPStatus.OK,
        mime="application/zip" if zipped else "application/octet-stream",
        name=safe or ("workspace.zip" if zipped else "file"),
        pieces=found.pieces(),
        size=None if zipped else found.size,
        done=done,
    )


def save(
    chat: ChatService,
    profile: str,
    body: dict[str, object],
    *,
    edit_limit: int = MAX_EDIT_BYTES,
    meter: Meter | None = None,
) -> Answer:
    """Save edited text over a workspace file whose revision still matches."""
    if problem := _contract(body):
        return problem
    rel, content, revision = body.get("path"), body.get("content"), body.get("revision")
    if not isinstance(rel, str) or not isinstance(content, str) or not isinstance(revision, str):
        if chat.sandbox is None:
            return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["save"])
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    if meter is not None and (refused := meter.charge(profile, "upload", len(content.encode()))):
        return refused
    return _change(
        chat,
        profile,
        lambda mount: write_file(mount, rel, content, revision, limit=edit_limit),
        {
            WorkspaceTooLargeError: Answer.error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"This file is too large to edit here ({edit_limit // 1024} KB limit).",
            ),
            **_SAVE_ERRORS,
        },
        require_complete=_CompleteRead(rel, edit_limit),
    )


def refused_early(
    profile: str, body: dict[str, object], meter: Meter, *, creating: bool = False
) -> Answer | None:
    """Return why a change is refused whatever it brings, None when that is still to be seen.

    For content that takes work to make: `create` and `update` look at it all again.
    """
    return _contract(body, creating=creating) or meter.charge(profile, "upload", 1, count=False)


def create(
    chat: ChatService,
    profile: str,
    body: dict[str, object],
    *,
    meter: Meter | None = None,
) -> Answer:
    """Create a new workspace file (creating missing folders), enforcing the hourly upload limit."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    rel = body.get("path")
    if problem := _contract(body, creating=True):
        return problem
    overwrite = body.get("overwrite", False)
    data = _decode_content(body)
    if not isinstance(rel, str) or not isinstance(overwrite, bool) or data is None:
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["content"])
    if len(data) > MAX_UPLOAD_BYTES:
        return Answer.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _TOO_LARGE_UPLOAD)
    if meter is not None and (refused := meter.charge(profile, "upload", len(data))):
        return refused
    return _change(
        chat,
        profile,
        lambda mount: create_file(mount, rel, data, overwrite=overwrite),
        _CREATE_ERRORS,
    )


def update(
    chat: ChatService,
    profile: str,
    body: dict[str, object],
    *,
    meter: Meter | None = None,
) -> Answer:
    """Update an existing workspace file, enforcing the hourly upload limit."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    rel = body.get("path")
    if problem := _contract(body):
        return problem
    revision = body.get("revision")
    data = _decode_content(body)
    if (
        not isinstance(rel, str)
        or (revision is not None and not isinstance(revision, str))
        or data is None
    ):
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["content"])
    if len(data) > MAX_UPLOAD_BYTES:
        return Answer.error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _TOO_LARGE_UPLOAD)
    if meter is not None and (refused := meter.charge(profile, "upload", len(data))):
        return refused
    return _change(
        chat,
        profile,
        lambda mount: update_file(mount, rel, data, revision=revision),
        _UPDATE_ERRORS,
        require_complete=_CompleteRead(unicodedata.normalize("NFC", rel))
        if body.get("version") == CONDITIONAL
        else None,
    )


def delete(
    chat: ChatService, profile: str, body: dict[str, object], *, conditional: bool = False
) -> Answer:
    """Delete a file or folder in the profile's workspace."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    rel = body.get("path")
    if problem := _contract(body):
        return problem
    recursive = body.get("recursive", False)
    revision = body.get("revision")
    if (conditional or revision is not None) and not isinstance(revision, str):
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["revision_missing"])
    if not isinstance(rel, str) or not isinstance(recursive, bool):
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["delete"])
    return _change(
        chat,
        profile,
        lambda mount: delete_file(mount, rel, recursive=recursive, revision=revision),
        _DELETE_ERRORS,
        require_complete=_CompleteRead(unicodedata.normalize("NFC", rel))
        if body.get("version") == CONDITIONAL
        else None,
    )


def rename(chat: ChatService, profile: str, body: dict[str, object]) -> Answer:
    """Rename a workspace file in its folder, when its revision still matches."""
    rel, name, revision = body.get("path"), body.get("name"), body.get("revision")
    if not isinstance(rel, str) or not isinstance(name, str) or not isinstance(revision, str):
        if chat.sandbox is None:
            return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
        return Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["rename"])
    return _change(
        chat,
        profile,
        lambda mount: {"path": rename_file(mount, rel, name, revision)},
        _RENAME_ERRORS,
    )

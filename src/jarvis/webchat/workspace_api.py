"""A profile's workspace files as the web chat and a tester's computer reach them (ADR 0060).

The profile is always the signed-in account's, from the server's own sign-in check, never a
path or ID the client sends; the path inside is checked by `workspaces`, which refuses
traversal and never follows a symlink. Each function returns an `Answer` the server only sends.
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from jarvis.webchat.chat import ChatBusyError
from jarvis.webchat.workspaces import (
    WORKSPACE_BYTES,
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    download_file,
    download_zip,
    list_dir,
    read_preview,
    rename_file,
    write_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.webchat.chat import ChatService

UNAVAILABLE = "Workspace files are unavailable here."
BUSY = "Wait for the current chat or file change to finish."
NOT_MOUNTED = "This workspace is unavailable."


@dataclass(frozen=True, slots=True)
class Answer:
    """A reply: JSON `body`, or the bytes of a download with their type and name."""

    status: int
    body: dict[str, object] | None = None
    data: bytes = b""
    mime: str = ""
    name: str = ""

    @classmethod
    def error(cls, status: int, message: str) -> Answer:
        """An error reply in the web chat's usual shape."""
        return cls(status, {"error": message})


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


def files(chat: ChatService, profile: str, path: str, query: str) -> Answer:
    """List a folder (`/api/files`) or preview a file (`/api/file`) of the profile's workspace."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    params = _params(query, "path")
    if params is None:
        return Answer.error(HTTPStatus.NOT_FOUND, "This path could not be read.")
    mount = _mount(chat, profile)
    if isinstance(mount, Answer):
        return mount
    try:
        data = (
            list_dir(mount, params[0]) if path == "/api/files" else read_preview(mount, params[0])
        )
    except ValueError, OSError:
        return Answer.error(HTTPStatus.NOT_FOUND, "This path could not be read.")
    if path == "/api/files":
        data["used"] = chat.sandbox.workspaces.used(profile)
        data["size"] = WORKSPACE_BYTES
    return Answer(HTTPStatus.OK, data)


def _failed(error: Exception, answers: dict[type[Exception], Answer]) -> Answer:
    """The answer for the first kind of error in `answers` that `error` is."""
    return next(answer for kind, answer in answers.items() if isinstance(error, kind))


_CHANGE_ERRORS: dict[type[Exception], Answer] = {
    ChatBusyError: Answer.error(HTTPStatus.CONFLICT, BUSY),
    WorkspaceError: Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, NOT_MOUNTED),
}
_SAVE_ERRORS: dict[type[Exception], Answer] = {
    **_CHANGE_ERRORS,
    WorkspaceStaleError: Answer.error(
        HTTPStatus.CONFLICT, "This file changed. Refresh its preview before saving."
    ),
    WorkspaceTooLargeError: Answer.error(
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "This file is too large to edit here (128 KB limit)."
    ),
    ValueError: Answer.error(HTTPStatus.BAD_REQUEST, "Enter valid text without null bytes."),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, "This file could not be saved."),
}
_RENAME_ERRORS: dict[type[Exception], Answer] = {
    **_CHANGE_ERRORS,
    WorkspaceStaleError: Answer.error(
        HTTPStatus.CONFLICT, "This file changed. Refresh its preview before renaming."
    ),
    ValueError: Answer.error(
        HTTPStatus.BAD_REQUEST, "Use a valid visible filename in the same folder."
    ),
    FileExistsError: Answer.error(HTTPStatus.CONFLICT, "An entry with that name already exists."),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, "This file could not be renamed."),
}
_DOWNLOAD_ERRORS: dict[type[Exception], Answer] = {
    WorkspaceTooLargeError: Answer.error(
        HTTPStatus.CONTENT_TOO_LARGE, "This download is too large (limit is 50 MB or 1,000 files)."
    ),
    WorkspaceError: Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, NOT_MOUNTED),
    ValueError: Answer.error(HTTPStatus.NOT_FOUND, "This path could not be downloaded."),
    OSError: Answer.error(HTTPStatus.NOT_FOUND, "This path could not be downloaded."),
}


def _change(
    chat: ChatService,
    profile: str,
    change: Callable[[Path], dict[str, object]],
    errors: dict[type[Exception], Answer],
) -> Answer:
    """Make one change to the profile's workspace while no chat or other change uses it."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    workspaces = chat.sandbox.workspaces
    try:
        with chat.workspace_change(profile):
            return Answer(HTTPStatus.OK, change(workspaces.mount(profile)))
    except (ChatBusyError, WorkspaceError, WorkspaceStaleError, ValueError, OSError) as error:
        return _failed(error, errors)
    except WorkspaceTooLargeError as error:
        return _failed(error, errors)


def download(chat: ChatService, profile: str, query: str) -> Answer:
    """One file, or a folder as a zip, of the profile's workspace."""
    if chat.sandbox is None:
        return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
    params = _params(query, "path", "format")
    if params is None:
        return _DOWNLOAD_ERRORS[ValueError]
    rel, fmt = params
    if fmt not in {"", "raw", "zip"}:
        return Answer.error(HTTPStatus.BAD_REQUEST, "Unsupported download format.")
    try:
        mount = chat.sandbox.workspaces.mount(profile)
        name, data = download_zip(mount, rel) if fmt == "zip" else download_file(mount, rel)
    except (WorkspaceTooLargeError, WorkspaceError, ValueError, OSError) as error:
        return _failed(error, _DOWNLOAD_ERRORS)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name).strip("._")
    zipped = fmt == "zip"
    return Answer(
        HTTPStatus.OK,
        data=data,
        mime="application/zip" if zipped else "application/octet-stream",
        name=safe or ("workspace.zip" if zipped else "file"),
    )


def save(chat: ChatService, profile: str, body: dict[str, object]) -> Answer:
    """Save edited text over a workspace file whose revision still matches."""
    rel, content, revision = body.get("path"), body.get("content"), body.get("revision")
    if not isinstance(rel, str) or not isinstance(content, str) or not isinstance(revision, str):
        if chat.sandbox is None:
            return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
        return Answer.error(
            HTTPStatus.BAD_REQUEST, "Choose a file and provide text content to save."
        )
    return _change(
        chat, profile, lambda mount: write_file(mount, rel, content, revision), _SAVE_ERRORS
    )


def rename(chat: ChatService, profile: str, body: dict[str, object]) -> Answer:
    """Rename a workspace file in its folder, when its revision still matches."""
    rel, name, revision = body.get("path"), body.get("name"), body.get("revision")
    if not isinstance(rel, str) or not isinstance(name, str) or not isinstance(revision, str):
        if chat.sandbox is None:
            return Answer.error(HTTPStatus.NOT_FOUND, UNAVAILABLE)
        return Answer.error(HTTPStatus.BAD_REQUEST, "Choose a file and enter its new name.")
    return _change(
        chat,
        profile,
        lambda mount: {"path": rename_file(mount, rel, name, revision)},
        _RENAME_ERRORS,
    )

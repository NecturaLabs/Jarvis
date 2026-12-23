"""The reports and plans of the terminal client, whose page is built here (ADR 0085).

The client sends what a page is made from, so a client of any age gets the design of today.
`host-rs/web/src/api/gateway/reports.rs` is the same in Rust.
"""

import json
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis.artifacts import (
    ARTIFACTS_DIR,
    MAX_ARTIFACT_BYTES,
    NotBuiltError,
    artifact_kind,
    validate_artifact_path,
)
from jarvis.contract import TEXTS
from jarvis.operations import OperationError
from jarvis_host.reports import MISSING
from jarvis_host.webchat import artifact_api, workspace_api
from jarvis_host.webchat.workspaces import (
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    download_file,
    renamed_path,
    saved_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.engine import EngineSandbox
    from jarvis_host.webchat.sandbox import Sandbox

FIELD: Final = "report"


class _NoPageError(Exception):
    """There is no page to save, for the reason in the answer."""

    def __init__(self, status: HTTPStatus, words: str) -> None:
        super().__init__(words)
        self.answer = workspace_api.Answer.error(status, words)


def _is_page(path: str, name: str | None = None) -> bool:
    """Whether a file at `path`, or with another name there, is a web page among the artifacts.

    What saves the file says where it is kept: a path can be sent in many ways. One where no file
    can be is no page, and is refused as any other.
    """
    try:
        kept = saved_path(path) if name is None else renamed_path(path, name)
    except ValueError:
        return False
    return kept.startswith(f"{ARTIFACTS_DIR}/") and artifact_kind(kept) == "html"


def _is_artifact(path: str) -> bool:
    try:
        validate_artifact_path(path)
    except ValueError:
        return False
    return artifact_kind(path) == "html"


def _bad(name: str) -> workspace_api.Answer:
    return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["artifacts"][name])


def _read(mount: Path, path: str, revision: str) -> str:
    """Return the page at `path` as it is at `revision`, or raise what a read of a file does."""
    _, raw = download_file(mount, path, max_bytes=MAX_ARTIFACT_BYTES, revision=revision)
    return raw.decode("utf-8")


def with_page(
    chat: ChatService,
    profile: str,
    body: dict[str, object],
    *,
    new: bool,
    meter: workspace_api.Meter,
) -> dict[str, object] | workspace_api.Answer:
    """Return the body with the page that its report makes, or as it is when it brings content."""
    path = str(body.get("path") or "")
    if FIELD not in body:
        # A client of today sends what the page is made from.
        return _bad("old_client") if _is_page(path) else body
    if chat.sandbox is None:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, workspace_api.UNAVAILABLE)
    if refused := (
        _bad("path_shape")
        if not _is_artifact(path) or "content" in body
        else workspace_api.refused_early(profile, body, meter, creating=new)
    ):
        return refused
    try:
        page = _created(body) if new else _changed(chat.sandbox, profile, path, body)
    except NotBuiltError:
        return _bad("not_built")
    except _NoPageError as exc:
        return exc.answer
    kept = {name: value for name, value in body.items() if name not in {FIELD, "encoding"}}
    return {**kept, "content": page}


def rename(chat: ChatService, profile: str, body: dict[str, object]) -> workspace_api.Answer:
    """Rename a file, but to no web page among the artifacts: its content could be anything."""
    path, name = str(body.get("path") or ""), str(body.get("name") or "")
    if not _is_page(path) and _is_page(path, name):
        return _bad("page")
    return workspace_api.rename(chat, profile, body)


def _built(build: Callable[[dict[str, Any]], str], fields: object) -> str:
    try:
        return build(cast("dict[str, Any]", fields))
    except NotBuiltError:
        raise
    except OperationError as exc:
        missing = str(exc) == MISSING
        status = HTTPStatus.SERVICE_UNAVAILABLE if missing else HTTPStatus.BAD_REQUEST
        raise _NoPageError(status, str(exc)) from exc


def _created(body: dict[str, object]) -> str:
    return _built(artifact_api.builder().create, body[FIELD])


def _changed(
    sandbox: Sandbox | EngineSandbox, profile: str, path: str, body: dict[str, object]
) -> str:
    """Return the page of a revision with the changes in it.

    What saves it looks once more whether that is still the newest.

    Raises:
        _NoPageError: there is no such revision, or the changes cannot be made to it.
    """
    texts, revision = TEXTS["files"], body.get("revision")
    if not isinstance(revision, str):
        raise _NoPageError(HTTPStatus.BAD_REQUEST, texts["revision_missing"])
    try:
        page = _read(sandbox.workspaces.mount(profile), path, revision)
    except WorkspaceError as exc:
        unmounted = HTTPStatus.SERVICE_UNAVAILABLE
        raise _NoPageError(unmounted, workspace_api.NOT_MOUNTED) from exc
    except WorkspaceStaleError as exc:
        raise _NoPageError(HTTPStatus.CONFLICT, texts["update_stale"]) from exc
    except (WorkspaceTooLargeError, ValueError, OSError) as exc:
        raise _NoPageError(HTTPStatus.NOT_FOUND, texts["update_failed"]) from exc
    return _built(partial(artifact_api.builder().update, page), body[FIELD])


def with_report(
    chat: ChatService, profile: str, answer: workspace_api.Answer, *, meter: workspace_api.Meter
) -> workspace_api.Answer:
    """Return a file as before, and beside the page of a report what that was made from.

    Both count as sent. A file that is shown as no text has none.
    """
    body = answer.body or {}
    path = None if body.get("binary") else body.get("path")
    revision = body.get("revision")
    if (
        answer.status != HTTPStatus.OK
        or chat.sandbox is None
        or not isinstance(path, str)
        or not isinstance(revision, str)
        or not _is_artifact(path)
    ):
        return answer
    try:
        page = _read(chat.sandbox.workspaces.mount(profile), path, revision)
        report = artifact_api.builder().read(page)
    except (
        OperationError,
        WorkspaceError,
        WorkspaceStaleError,
        WorkspaceTooLargeError,
        ValueError,
        OSError,
    ):
        return answer  # it is shown as the file it is
    size = len(json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if refused := meter.charge(profile, "download", size):
        return refused
    body[FIELD] = report
    return answer

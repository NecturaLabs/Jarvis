"""One public GET into a new workspace file. No workspace bytes reach the server."""

from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.web.page import PageError, public_download
from jarvis_host.web.found import NotSentError
from jarvis_host.web.ops import written_addresses
from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.operations import Request
    from jarvis_host.web.found import Found

_SAID: Final = contract.TEXTS["download"]


def _fetch(url: str, request: Request, found: Found) -> bytes:
    try:
        return public_download(
            url,
            workspaces.MAX_DOWNLOAD_BYTES,
            cancelled=lambda: request.cancelled() or request.time_left() <= 0,
            refuse=found.followed(url, lambda _url: False),
        )
    except NotSentError as exc:
        raise OperationRefusedError(str(exc), category="blocked") from exc
    except PageError as exc:
        raise OperationError(_SAID["failed"]) from exc


def operation(root: Path, found: Found) -> Operation:
    """Download only from a supplied address or a numbered public result."""

    def run(args: dict[str, Any]) -> Result:
        request = current_request()
        url = args.get("url")
        if not request or not request.owner_asked or request.scheduled:
            raise OperationRefusedError(_SAID["not_asked"])
        if "result" in args and url is None:
            with found.lock:
                url = found.listed.items.get(args["result"])
        elif "result" in args or url not in written_addresses(request):
            raise OperationRefusedError(_SAID["not_given"])
        if not url:
            raise OperationRefusedError(_SAID["no_result"])
        data = _fetch(url, request, found)
        if request.cancelled() or request.time_left() <= 0:
            raise OperationRefusedError(_SAID["stopped"], category="cancelled")
        path = str((root / args["path"]).relative_to(root))
        workspaces.create_file(root, path, data)
        return Result(_SAID["saved"].format(size=len(data), path=args["path"]))

    return Operation(
        "workspace_download",
        "Download a user URL or search result to a new file, even after research.",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "maxLength": 2048},
                "result": {"type": "integer", "minimum": 1, "maximum": 1000000},
                "path": {"type": "string", "minLength": 1, "maxLength": 512},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        run,
        side_effect=True,
        targets=("path",),
        hashed=frozenset({"url"}),
        audit_text=False,
    )

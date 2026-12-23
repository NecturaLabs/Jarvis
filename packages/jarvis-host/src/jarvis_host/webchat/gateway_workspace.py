"""Workspace file and hosted site routes for a tester's signed-in computer (ADR 0061).

A signed-in computer reaches only its own account's workspace, through a Bearer access token
(never a web chat cookie), after the server checks the account's standing. All path validation,
symlink checks and hourly transfer limits run on the server in `workspace_api` and `workspaces`.
"""

import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from jarvis_host.webchat import gateway_reports, maintenance, site_api, workspace_api
from jarvis_host.webchat.gateway import STANDING_REFUSALS, TEXTS, bearer, error

if TYPE_CHECKING:
    from collections.abc import Callable
    from email.message import Message

    from jarvis_host.webchat.device_api import Standing
    from jarvis_host.webchat.devices import DeviceStore
    from jarvis_host.webchat.server import Site

GET_ROUTES: Final = frozenset(
    {
        "/gateway/v1/workspace/files",
        "/gateway/v1/workspace/file",
        "/gateway/v1/workspace/download",
        "/gateway/v1/sites",
    }
)
POST_ROUTES: Final = frozenset(
    {
        "/gateway/v1/workspace/create",
        "/gateway/v1/workspace/update",
        "/gateway/v1/workspace/rename",
        "/gateway/v1/workspace/delete",
        "/gateway/v1/workspace/delete-if-current",
        "/gateway/v1/sites/create",
        "/gateway/v1/sites/update",
        "/gateway/v1/sites/delete",
    }
)
ROUTES: Final = GET_ROUTES | POST_ROUTES
# Room for a 50 MB file encoded as base64 in JSON, plus metadata.
MAX_BODY: Final = 68 * 1024 * 1024


def account_standing(site: Site, profile: str) -> Standing:
    """Say whether an account may use the gateway now (ADR 0061)."""
    store = site.auth_store
    if store is not None and not store.approved(profile):
        return "revoked"
    if not site.terms().accepted(profile):
        return "terms"
    if maintenance.turns_away(site, profile):
        return "maintenance"
    return "paused" if site.usage_store().paused(profile) else "ok"


def json_body_length(headers: Message, max_bytes: int) -> int:
    """Return validated Content-Length for a JSON request body.

    Raises:
        ValueError: headers are missing, chunked, non-JSON, or out of range.
    """
    lengths = headers.get_all("Content-Length", [])
    if (
        len(lengths) != 1
        or headers.get("Transfer-Encoding")
        or headers.get_content_type() != "application/json"
        or not lengths[0].isdigit()
        or not 0 < int(lengths[0]) <= max_bytes
    ):
        raise ValueError
    return int(lengths[0])


def authenticate(
    devices: DeviceStore,
    headers: Message,
    standing: Callable[[str], Standing],
) -> str | workspace_api.Answer:
    """Check the Bearer access token and account standing; return `profile` or an error Answer."""
    computer = devices.check(bearer(headers))
    if computer is None:
        return workspace_api.Answer(
            HTTPStatus.UNAUTHORIZED,
            error(TEXTS["sign_in"], "invalid_token"),
            extra=(("WWW-Authenticate", 'Bearer error="invalid_token"'),),
        )
    state = standing(computer.profile)
    if state != "ok":
        if state == "revoked":
            devices.revoke(computer.id)
        status, kind, words = STANDING_REFUSALS[state]
        return workspace_api.Answer(status, error(words, kind))
    return computer.profile


@dataclass(frozen=True, slots=True)
class WorkspaceGateway:
    """Serves a signed-in computer's own files and sites (`/gateway/v1/workspace/`, `…/sites`)."""

    site: Site

    def _meter(self) -> workspace_api.Meter:
        return workspace_api.Meter(self.site.usage_store(), source="cli")

    def _saved(self, profile: str, body: dict[str, object], *, new: bool) -> workspace_api.Answer:
        """Save a file that brings its content, or the page of a report."""
        meter = self._meter()
        filled = gateway_reports.with_page(self.site.chat, profile, body, new=new, meter=meter)
        if isinstance(filled, workspace_api.Answer):
            return filled
        save = workspace_api.create if new else workspace_api.update
        return save(self.site.chat, profile, filled, meter=meter)

    def _linked(self, answer: workspace_api.Answer) -> workspace_api.Answer:
        """Give each site its whole address: a computer has no page the link could belong to."""
        body = answer.body or {}
        listed = body.get("sites")
        for entry in [*(listed if isinstance(listed, list) else ()), body.get("site")]:
            if isinstance(entry, dict):
                entry["url"] = f"{self.site.origin.rstrip('/')}{entry['url']}"
        return answer

    def serve_get(
        self, headers: Message, raw_path: str, standing: Callable[[str], Standing]
    ) -> workspace_api.Answer:
        """Answer one GET workspace route for a signed-in computer (own workspace only)."""
        auth = authenticate(self.site.computers(), headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        url = urlsplit(raw_path)
        if url.path == "/gateway/v1/sites":
            return self._linked(site_api.list_sites(self.site, auth))
        if url.path == "/gateway/v1/workspace/download":
            return workspace_api.download(self.site.chat, auth, url.query, meter=self._meter())
        if url.path in {"/gateway/v1/workspace/files", "/gateway/v1/workspace/file"}:
            answer = workspace_api.files(
                self.site.chat, auth, url.path, url.query, meter=self._meter()
            )
            if answer.status == HTTPStatus.OK and answer.body and "revision" in answer.body:
                answer.body["conditional_delete"] = True
            if url.path.endswith("/file"):
                return gateway_reports.with_report(
                    self.site.chat, auth, answer, meter=self._meter()
                )
            return answer
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")

    def serve_post(
        self,
        headers: Message,
        path: str,
        read_body: Callable[[int], bytes],
        standing: Callable[[str], Standing],
    ) -> workspace_api.Answer:
        """Answer one POST workspace route for a signed-in computer (own workspace only)."""
        auth = authenticate(self.site.computers(), headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        try:
            body = json.loads(read_body(MAX_BODY))
        except ValueError, TimeoutError:
            return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
        if not isinstance(body, dict):
            return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
        handlers: dict[str, Callable[[], workspace_api.Answer]] = {
            "/gateway/v1/workspace/create": lambda: self._saved(auth, body, new=True),
            "/gateway/v1/workspace/update": lambda: self._saved(auth, body, new=False),
            "/gateway/v1/workspace/rename": lambda: gateway_reports.rename(
                self.site.chat, auth, body
            ),
            "/gateway/v1/workspace/delete-if-current": lambda: workspace_api.delete(
                self.site.chat, auth, body, conditional=True
            ),
            "/gateway/v1/workspace/delete": lambda: workspace_api.delete(
                self.site.chat, auth, body
            ),
            "/gateway/v1/sites/create": lambda: self._linked(
                site_api.create_site(self.site, auth, body)
            ),
            "/gateway/v1/sites/update": lambda: self._linked(
                site_api.update_site(self.site, auth, body)
            ),
            "/gateway/v1/sites/delete": lambda: site_api.delete_site(self.site, auth, body),
        }
        handler = handlers.get(path)
        # The upload can span an account change or a device revocation.
        current = authenticate(self.site.computers(), headers, standing)
        if isinstance(current, workspace_api.Answer):
            return current
        if auth != current:
            return workspace_api.Answer.error(HTTPStatus.FORBIDDEN, "Account changed.")
        return (
            handler()
            if handler
            else workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")
        )

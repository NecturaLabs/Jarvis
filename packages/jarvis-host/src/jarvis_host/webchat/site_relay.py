"""Trusted end of the Sites protocol, bound to the signed-in server profile."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.web_state import WebTurn

SAID: Final[dict[str, str]] = contract.TEXTS["site_receipt"]


@dataclass(frozen=True, slots=True)
class SiteRelay:
    """Give the worker a snapshot and accept one final change."""

    server: Callable[[], Site]

    def inventory(self, profile: str, turn: WebTurn | None = None) -> list[dict[str, object]]:
        """Read starting revisions before opening the worker."""
        from jarvis_host.webchat import site_api  # ruff: ignore[import-outside-top-level] - server cycle

        site = self.server()
        rows = [] if turn and turn.recovering else site_api.inventory(site, profile)
        if not turn or not turn.run_id:
            return rows
        store = site.site_store()
        turn.site_begun = turn.recovering and store.claimed(profile, turn.run_id)
        return store.start(profile, turn.run_id, rows, recovering=turn.recovering)

    def finish(
        self,
        turn: WebTurn,
        profile: str,
        reply: str,
        cancelled: Callable[[], bool],
        *,
        steering: Steering | None = None,
    ) -> str:
        """Apply only a complete turn, preserving independent work in its reply."""
        from jarvis_host.webchat import site_api  # ruff: ignore[import-outside-top-level] - server cycle

        if turn.site_begun:
            return reply + "\n\n" + SAID["unconfirmed"]
        if steering:
            steering.close()
            if steering.left():
                return reply + "\n\n" + SAID["waiting"]
        if any(t["status"] != "completed" for t in turn.todos or ()):
            return reply + "\n\n" + SAID["tasks"]
        if turn.run_id and not self.server().site_store().claim(profile, turn.run_id):
            return reply + "\n\n" + SAID["unconfirmed"]
        receipt = site_api.finish_chat(
            self.server(), profile, turn.sites, turn.site_change, cancelled, delivery=turn.site
        )
        return reply + "\n\n" + receipt

"""A stand-in for the engine as it sums a chat up, for the tests of the server around it."""

from typing import TYPE_CHECKING, Any

from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from jarvis.model import StrataModel
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn


class Sums:
    """Sums up all but the newest exchange with one call of the model."""

    @staticmethod
    def compact(
        _profile: object,
        model: StrataModel,
        history: list[Message],
        focus: str,
        *,
        web_turn: WebTurn,
        stats: dict[str, object],
        **_more: Any,  # ruff: ignore[any-type] - what a sandbox is called with
    ) -> None:
        """Do what `FrontTurn.compact` does."""
        folded = len(history) // 2 - 1
        if folded <= (web_turn.prior_summary or {}).get("folded", 0):
            return
        said = model.chat([{"role": "user", "content": f"Sum it up. {focus}"}], [])
        web_turn.summary = {
            "summary": str(said["content"]),
            "outside": True,
            "private": True,
            "folded": folded,
        }
        stats |= {"before": 900, "after": 90, "spent": Spent(prompt=200, completion=30)}

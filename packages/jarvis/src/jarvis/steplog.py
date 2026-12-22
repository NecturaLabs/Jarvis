"""What a request does, step by step, as log events: its model calls and what the agent notes.

The audit log holds the same steps with what was said. Here are only names, numbers and how each
step ended, so a slow or failed request can be followed without anybody's words.
"""

import logging
import time
from typing import TYPE_CHECKING, Any, Final

from jarvis.logline import CODE, event, ms_since

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

log = logging.getLogger(__name__)

# The reasons of a refusal that are constants of the code. Others may repeat what was asked.
_REASONS: Final = frozenset(
    {
        "arguments are not JSON",
        "environment changed",
        "heard without the owner's grant",
        "no sound on this channel",
        "not available in the sandbox",
        "not available to PC audio in the sandbox",
        "private text, heard in PC audio",
        "serious, PC audio just played",
        "serious, heard in PC audio",
        "serious, scheduled",
        "volume, heard in PC audio",
    }
)
_NAMES: Final = {"tool_call": "tool.call.started", "tool_rejected": "tool.call.refused"}
_SAID: Final = ("op", "ok", "verdict", "seconds", "chars", "calls", "steps", "count")


def noted(name: str, fields: Mapping[str, object]) -> None:
    """Log that the agent noted `name` in the audit log, with those `fields` that are no words."""
    if not log.isEnabledFor(logging.INFO):
        return
    kept: dict[str, object] = {
        key: fields[key] for key in _SAID if isinstance(fields.get(key), str | int | float)
    }
    kept = {k: v for k, v in kept.items() if not isinstance(v, str) or CODE.fullmatch(v)}
    if "reason" in fields:
        reason = str(fields["reason"])
        plain = reason.replace(",", "").replace("'", "").replace(" ", "-")
        kept["reason"] = plain if reason in _REASONS or CODE.fullmatch(reason) else "other"
    if name == "tool_rejected":
        kept["outcome"] = "refused"
    known = _NAMES.get(name)
    if known is None:
        kept["what"] = name
    name = known or "agent.noted"
    event(log, name, "The agent noted a step", level=logging.INFO, **kept)


class ModelCall:
    """One call to the model server, from its start to its one line in the log."""

    def __init__(self) -> None:
        """Begin now."""
        self._began = time.perf_counter()
        self._first: int | None = None

    def hearing[T](self, on_delta: Callable[[T], None] | None) -> Callable[[T], None] | None:
        """Return `on_delta`, noting when the first piece of the reply comes."""
        if on_delta is None:
            return None

        def heard(delta: T) -> None:
            if self._first is None:
                self._first = ms_since(self._began)
            on_delta(delta)

        return heard

    def ended(self, answer: Mapping[str, Any]) -> None:
        """Log an answer that came: how long it took, and its tokens as the server counted them."""
        usage = answer.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        details = usage.get("prompt_tokens_details")
        details = details if isinstance(details, dict) else {}
        calls = answer.get("tool_calls")
        event(
            log,
            "model.call.ended",
            "A model call ended",
            outcome="ok",
            duration_ms=ms_since(self._began),
            first_ms=self._first,
            prompt_tokens=usage.get("prompt_tokens"),
            cached_tokens=details.get("cached_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            tool_calls=len(calls) if isinstance(calls, list) else 0,
            finish=answer.get("finish_reason"),
        )

    def failed(self, exc: BaseException, outcome: str = "failed") -> None:
        """Log a call that brought no answer; one the user stopped is no trouble."""
        event(
            log,
            "model.call.ended",
            "A model call ended",
            level=logging.INFO if outcome == "stopped" else logging.WARNING,
            outcome=outcome,
            duration_ms=ms_since(self._began),
            first_ms=self._first,
            error=exc,
            cause=exc.__cause__,
        )

"""What every program that has the Rust engine answer requests shares (ADR 0071).

Which program the engine is, how a call it asks the model for is made and told, and how one of
Jarvis's own operations is described to it. The messages are in `contracts/engine.json`. What a
request may do is not decided here: Jarvis Web and the voice service each keep their own checks.
"""

from __future__ import annotations

import base64
import contextlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import contract
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.jsonutil import obj, objs
from jarvis.model import (
    ModelCancelledError,
    ModelContextError,
    ModelError,
    ModelMemoryError,
    ModelMissingError,
    ModelOffError,
    Thinking,
)
from jarvis.policy import Origin
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.model import Delta, StrataModel
    from jarvis.operations import Operation, Result
    from jarvis.pictures import Picture

TEXTS: Final = contract.TEXTS["model"]
NAME: Final = "jarvis-engine"
PROTOCOL: Final[int] = contract.doctor()["programs"][
    NAME
]  # `VERSION` in cli-rs/process/src/messages.rs
BUILT = hostprogram.BUILT / NAME
LONGEST_LINE: Final = 34 * 1024 * 1024  # a checkpoint may be 32 MiB
MAX_TOKENS: Final = 65_536 + 32_768  # the engine's own limits for a reply and for thinking


def program(named: str) -> Path:
    """Return the engine to start: the one `named` in the settings, or the checkout's own build."""
    return Path(named).expanduser() if named else BUILT


def problem(path: Path) -> str:
    """Return why the engine at `path` cannot be used, or "" when it can."""
    return hostprogram.problem(path, NAME, PROTOCOL)


def timezone() -> str:
    """Return the name of this PC's time zone: a sandbox's own clock is in UTC."""
    with contextlib.suppress(OSError, ValueError):
        return str(Path("/etc/localtime").resolve().relative_to("/usr/share/zoneinfo"))
    return "UTC"


# A call to the model


def ask_model(  # ruff: ignore[too-many-parameters] - one call's settings, keyword-only
    model: StrataModel,
    body: Mapping[str, object],
    *,
    seconds: float,
    cancelled: Callable[[], bool],
    on_delta: Callable[[Delta], None] | None = None,
    load_s: float = 0.0,
) -> dict[str, Any]:
    """Make the call a `model_call` asks for and return the model's answer.

    Of the body only the messages, the tools and the limits are read: the server, its key, the
    sampling and the reasoning effort's name are `model`'s own.
    """
    thinking = _thinking(body)
    most = _count(body.get("max_tokens"), MAX_TOKENS) or MAX_TOKENS
    if body.get("temperature") == 0:  # a question with a fixed choice of answers
        model = model.with_mode_settings(model.config.model_copy(update={"temperature": 0.0}))
    return model.chat(
        _messages(body.get("messages")),
        objs(body.get("tools")),
        require_tool=_required(body.get("tool_choice")),
        timeout_s=seconds,
        on_delta=on_delta,
        # `chat` adds the thinking to the answer's own room; the engine has it included.
        max_tokens=max(1, most - (thinking.tokens if thinking else 0)),
        thinking=thinking,
        cancelled=cancelled,
        **({"load_s": load_s} if load_s else {}),
    )


def _messages(raw: object) -> list[dict[str, Any]]:
    """Return the messages of a call. Of a picture only its own bytes pass, never an address."""
    asked = objs(raw)
    for message in asked:
        if not isinstance(parts := message.get("content"), str | None):
            message["content"] = [part for part in objs(parts) if _shown(part)]
    return asked


def _shown(part: Mapping[str, object]) -> bool:
    if part.get("type") == "image_url":
        return str(obj(part.get("image_url")).get("url")).startswith("data:image/")
    return part.get("type") == "text" and isinstance(part.get("text"), str)


def _count(raw: object, most: int) -> int:
    return min(raw, most) if type(raw) is int and raw > 0 else 0


def _thinking(body: Mapping[str, object]) -> Thinking | None:
    effort, tokens = (
        body.get("reasoning_effort"),
        _count(body.get("reasoning_budget_tokens"), 32768),
    )
    if effort in {"low", "medium", "high"} and tokens:
        return Thinking(cast("Any", effort), tokens)
    return None


def _required(choice: object) -> bool | str:
    if choice == "required":
        return True
    name = obj(obj(choice).get("function")).get("name")
    return name if isinstance(name, str) else False


def completion(answer: Mapping[str, Any]) -> dict[str, object]:
    """Return an answer of `StrataModel.chat` in the shape the server sent it in."""
    beside = {"finish_reason", "usage", "timings"}
    message = {key: value for key, value in answer.items() if key not in beside}
    for call in objs(message.get("tool_calls")):
        function = obj(call.get("function"))
        if isinstance(function.get("arguments"), dict):  # some servers send them read already
            function["arguments"] = json.dumps(function["arguments"])
    finish = answer.get("finish_reason") or ("tool_calls" if answer.get("tool_calls") else "stop")
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": answer.get("usage") or {},
    }


def delta(piece: Delta) -> dict[str, object]:
    """Return a piece of an answer as the server sends it, for `model_delta`.

    Of thinking the piece holds only how long it is, so as many spaces stand for it: the engine
    counts them and shows none.
    """
    if piece.thinking:
        return {"reasoning_content": " " * piece.thought}
    if piece.call is None:
        return {"content": piece.text}
    function = {"arguments": piece.arguments, **({"name": piece.name} if piece.name else {})}
    return {"tool_calls": [{"index": piece.call, "function": function}]}


def failure(exc: ModelError) -> dict[str, object]:
    """Return why there is no answer. The line of the call in the log (`steplog`) has the error."""
    if isinstance(exc, ModelCancelledError):
        return {"text": "Stopped.", "code": "stopped"}
    if isinstance(exc, ModelContextError):
        return {"text": TEXTS["too_long"], "code": "context"}
    off = isinstance(exc, ModelMemoryError | ModelMissingError | ModelOffError)
    lasting = exc.refused or off
    return {"text": TEXTS["no_answer"], "code": "model", "passing": not lasting}


# What the engine decides by itself, for the audit log

_CALLS: Final = """version attempt op environment phase source outcome reason mode changes
incomplete started exit_code certain elapsed_ms truncated"""
# Each decision the engine may have kept, with what of it. Everything else in the audit log is
# written by the program around the engine, about what it did itself: no engine may write that.
DECISIONS: Final[Mapping[str, tuple[str, ...]]] = {
    "answer_replaced": (),
    "answer_sent_back": ("why",),
    "answer_went_on": ("part",),
    "lookups_capped": ("lookups",),
    "narration_dropped": ("op", "reason"),
    "no_progress": ("calls", "made"),
    "quiet_overruled": (),
    "reply_trimmed": (),
    "steer_refused": ("origin",),
    "tool_outcome": tuple(_CALLS.split()),
}


def decision(event: Mapping[str, object]) -> tuple[str, dict[str, object]] | None:
    """Return the name and the fields to keep of an `audit` event, or None if it is not one's own.

    What a field holds is cut to `MAX_AUDIT_TEXT`; a list or an object in one is left out.
    """
    name = event.get("event")
    if not isinstance(name, str) or name not in DECISIONS:
        return None
    kept: dict[str, object] = {}
    for key in DECISIONS[name]:
        value = event.get(key)
        if isinstance(value, str):
            kept[key] = value[:MAX_AUDIT_TEXT]
        elif isinstance(value, int | float):
            kept[key] = value
    return name, kept


# Jarvis's own operations as tools of the engine


def definition(op: Operation, origin: str, group: str = "core") -> dict[str, object]:
    """Return what the engine must know of an operation: the fields of its own catalogue."""
    return {
        "schema": {
            "type": "function",
            "function": {
                "name": op.name,
                "description": op.description,
                "parameters": op.parameters,
            },
        },
        "group": group,
        "effect": op.side_effect,
        "targets": sorted(op.target_args),
        "verbatim": sorted(op.verbatim),
        "origin": origin,
    }


def told(result: Result, op: Operation | None, notes: Sequence[str]) -> dict[str, object]:
    """Return an operation's result as `tool_result` holds it, with Jarvis's own `notes` on it."""
    looks = (*((result.look,) if result.look is not None else ()), *result.looks)
    return {
        "ok": result.ok,
        "text": result.text,
        "origin": "own" if result.origin is Origin.TOOL_STATUS else result.origin.value,
        "note": "\n".join(notes),
        **({"reason": result.category} if result.category and not result.ok else {}),
        "acted": result.acted or (result.ok and op is not None and op.side_effect),
        "uncertain": result.uncertain,
        "truncated": result.truncated,
        **({"effort": result.effort} if result.effort else {}),
        "pictures": [data_url(look) for look in looks],
    }


def data_url(picture: Picture) -> str:
    """Return a picture as the engine and the model take it."""
    return f"data:{picture.mime};base64,{base64.b64encode(picture.data).decode('ascii')}"

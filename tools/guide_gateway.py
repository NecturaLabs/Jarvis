"""What `jarvis-web` makes of a terminal client's call, for a benchmark that has no such server.

`host-rs/web/src/api/gateway/calls.rs` does it for people; `contracts/limits.json` says what a call
may hold.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.config_testers import TestersConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.model import StrataModel

MODELS: Final = "/gateway/v1/models"
COMPLETIONS: Final = "/gateway/v1/chat/completions"
_CALL: Final = contract.LIMITS["model_call"]
_PICTURE: Final = re.compile(rf"data:image/(?:{'|'.join(_CALL['pictures'])});base64,")


def _messages(raw: object) -> list[dict[str, Any]] | None:
    """The messages of a call made anew from what each may hold, or None when one holds more.

    The model server may open a path or an address in a message by itself, on the owner's PC and
    network. So a picture is here as its own bytes, and nothing unknown goes on.
    """
    if not isinstance(raw, list) or not raw:
        return None
    messages = [known for message in raw if (known := _message(message)) is not None]
    return messages if len(messages) == len(raw) else None


def _message(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    message = {name: raw[name] for name in _CALL["message_fields"] if name in raw}
    for name, value in message.items():
        parts = {"content": _is_part, "tool_calls": _is_object}.get(name)
        if isinstance(value, list) and parts is not None:
            if not all(map(parts, value)):
                return None
        elif not (value is None or (isinstance(value, str) and name != "tool_calls")):
            return None
    return message


def _is_object(value: object) -> bool:
    return isinstance(value, dict)


def _is_word(value: object) -> bool:
    return isinstance(value, str)


def _is_integer(value: object) -> bool:
    return type(value) is int and -(2**63) <= value < 2**63


# What each field of a call may be. A model server may take another type for something else: it
# streams for `"stream": 1`, which this server would not count as a stream.
_IS: Final[dict[str, Callable[[Any], bool]]] = {
    "messages": lambda value: isinstance(value, list),
    "yes_no": lambda value: isinstance(value, bool),
    "integer": _is_integer,
    "number": lambda value: isinstance(value, float) or _is_integer(value),
    "word": _is_word,
    "words": lambda value: (
        _is_word(value) or (isinstance(value, list) and all(map(_is_word, value)))
    ),
    "choice": lambda value: _is_word(value) or _is_object(value),
    "object": _is_object,
    "objects": lambda value: isinstance(value, list) and all(map(_is_object, value)),
}
_FIELDS: Final = {name: _IS[kind] for kind, names in _CALL["fields"].items() for name in names}


def _can_be_sent(call: dict[str, Any]) -> bool:
    """Whether each number of it is finite and each letter whole."""
    try:
        json.dumps(call, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        return False
    return True


def _is_part(part: object) -> bool:
    """Whether it is a text, or a picture that is here itself."""
    match part:
        case {"type": "text", "text": str(), **more}:
            return not more
        case {"type": "image_url", "image_url": {"url": str(url), **beside}, **more}:
            return bool(_PICTURE.match(url)) and not beside and not more
        case _:
            return False


def prepared(body: dict[str, Any], model: StrataModel) -> dict[str, Any] | None:
    """Return the call as it goes to Strata: the served model and a capped reply.

    None when it is no chat completion at all, or holds what the model server might open or
    take for something else.
    """
    sent = {name: body[name] for name in _FIELDS if body.get(name) is not None}
    messages = _messages(sent.get("messages"))
    if messages is None or not all(_FIELDS[name](value) for name, value in sent.items()):
        return None
    sent["messages"] = messages
    if (known := sent.get("chat_template_kwargs")) is not None:
        fields = _CALL["template_fields"]
        sent["chat_template_kwargs"] = {
            name: known[name] for name in fields if isinstance(known.get(name), bool)
        }
    sent["model"] = model.config.model
    if isinstance(effort := sent.get("reasoning_effort"), str):
        sent["reasoning_effort"] = model.route_effort(effort)
    cap = TestersConfig().reply_tokens
    for key in ("max_tokens", "max_completion_tokens"):
        asked = sent.get(key)
        if type(asked) is int and 0 < asked < cap:
            continue
        if key == "max_tokens" or key in sent:
            sent[key] = cap
    if sent.get("stream") is True:
        sent["stream_options"] = {"include_usage": True}
    return sent if _can_be_sent(sent) else None

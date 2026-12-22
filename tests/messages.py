"""Checks a message against its shape in `contracts/messages.json`."""

import json
from pathlib import Path
from typing import Any

MESSAGES: dict[str, dict[str, dict[str, dict[str, Any]]]] = json.loads(
    (Path(__file__).resolve().parent.parent / "contracts/messages.json").read_text("utf-8")
)
# The channel each part of the server sends on; a run's events are read where they are written.
SENDERS = {
    "jarvis_host.webchat.listen": "listen_down",
    "jarvis_host.webchat.wake_listen": "wake_listen_down",
    "jarvis_host.webchat.gateway_socket": "chat_socket_down",
}


def _fits(value: object, example: object) -> bool:
    """Whether `value` is the kind of thing `example` is; an example of null may be a number."""
    if isinstance(value, bool) or isinstance(example, bool):
        return isinstance(value, bool) and isinstance(example, bool)
    if example is None:
        return value is None or isinstance(value, int | float)
    if isinstance(example, float):
        return isinstance(value, int | float)
    if isinstance(example, dict) and isinstance(value, dict):
        return not example or all(
            key in example and _fits(value[key], example[key]) for key in value
        )
    if isinstance(example, list) and isinstance(value, list):
        return not example or all(_fits(item, example[0]) for item in value)
    return isinstance(value, type(example))


def problem(channel: str, kind: str, message: dict[str, Any]) -> str:
    """Say how a message differs from the shape the contract gives it, or ""."""
    shape = MESSAGES[channel].get(kind)
    if shape is None:
        return f"{channel} has no {kind!r}"
    known = shape["required"] | shape["optional"]
    if missing := shape["required"].keys() - message.keys():
        return f"{channel} {kind}: no {sorted(missing)}"
    for name, value in message.items():
        if name not in known:
            return f"{channel} {kind}: {name!r} is not in the contract"
        if not _fits(value, known[name]):
            return f"{channel} {kind}: {name} is {value!r:.60}, unlike {known[name]!r:.60}"
    return ""

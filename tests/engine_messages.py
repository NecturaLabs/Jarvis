"""Helper: the messages of a request as the tests of the Python agent look at them."""

import re
from typing import Any

# The engine puts messages of the user that follow each other into one; the tests look at each.
APART = re.compile(r"\n+(?=\((?:The owner adds|Jarvis's note)|System check:)")


def apart(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the messages that the engine put into this one."""
    content = message["content"] if message["role"] == "user" else None
    if not isinstance(content, str):
        return [message]
    return [{**message, "content": part} for part in APART.split(content)]

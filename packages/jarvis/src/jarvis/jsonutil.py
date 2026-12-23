"""Typed access to JSON from outside (Spotify, the model server), and text JSON can carry."""

import json
import logging
import re
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

LOG = logging.getLogger(__name__)
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def obj(value: object) -> dict[str, Any]:
    """Return `value` as a JSON object, or an empty one when it is anything else."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def objs(value: object) -> list[dict[str, Any]]:
    """Return the JSON objects in a list, dropping anything else."""
    if not isinstance(value, list):
        return []
    return [
        cast("dict[str, Any]", item)
        for item in cast("list[object]", value)
        if isinstance(item, dict)
    ]


def strings(value: object) -> list[str]:
    """Return the texts in `value`, or nothing when it is not a list."""
    if not isinstance(value, list):
        return []
    return [text for text in cast("list[object]", value) if isinstance(text, str)]


def answered[T](
    said: dict[str, Any],
    done: Callable[[dict[str, Any]], T],
    failed: Callable[[dict[str, Any]], Exception],
) -> T | None:
    """Return what `done` makes of what a program did, or None when its answer does not say.

    That is one with nothing in it, or one in a form that this version does not know: whether the
    program did it is not known then, and nobody may say that it did not. What it could not do is
    raised as `failed` makes it.
    """
    try:
        if (no := said.get("failed")) is None:
            return done(said["done"])
        refusal = failed(no)
    except LookupError, TypeError, ValueError:
        if said:  # its words may be anybody's
            LOG.warning("a program gave an answer in another form")
        return None
    raise refusal


def unbroken(text: str) -> str:
    """Return `text` with each lone surrogate replaced by U+FFFD, so it can be written as UTF-8.

    A file name whose bytes are not UTF-8 reaches Python as one (`caf` and U+DCE9); sent to the
    model, saved or logged as UTF-8, it raises.
    """
    return _LONE_SURROGATE.sub("\ufffd", text)


def unbroken_json(value: object) -> object:
    """Return a JSON value with every string in it `unbroken`, keys included."""
    if isinstance(value, str):
        return unbroken(value)
    if isinstance(value, dict):
        items = cast("dict[object, object]", value).items()
        return {unbroken_json(k): unbroken_json(v) for k, v in items}
    if isinstance(value, list | tuple):
        return [unbroken_json(item) for item in cast("list[object]", value)]
    return value


def read_json(line: bytes) -> object:
    """Return the JSON in `line`, with every string in it `unbroken`.

    Raises:
        ValueError: it is no JSON, or nested deeper than anything sent here.
    """
    try:
        message: object = json.loads(line)
        # Only an escape can name half a character: UTF-8 has none.
        return unbroken_json(message) if b"\\u" in line else message
    except RecursionError as exc:
        raise ValueError(str(exc)) from exc


def json_line(message: Mapping[str, object]) -> bytes:
    """Return `message` as a line of JSON in UTF-8, `unbroken` where it has to be."""
    try:
        return json.dumps(message, ensure_ascii=False).encode() + b"\n"
    except UnicodeEncodeError:
        return json.dumps(unbroken_json(message), ensure_ascii=False).encode() + b"\n"

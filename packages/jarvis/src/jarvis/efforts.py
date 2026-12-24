"""Jarvis's thinking efforts, routed to the ones the served model takes (#158).

The owner picks an effort with Jarvis's own words, the same for every model: none, low, medium
and high (`config.EFFORTS`). A model takes its own. A chat template that checks
`reasoning_effort` against a list of words names them (one may know off, low, high and xhigh:
no medium, and one above high). Sent as they are, two of Jarvis's words could run as one effort
and the model's highest could never be asked for. So the client sends, for each of Jarvis's
thinking efforts, one of the model's, least to most: with three of each, the first to the first;
with another number, spread from the model's least to its most (`Routing.route`). None stays none:
the client turns thinking off by itself.

Nothing model-specific is written here: the words come from the template in the tokenizer folder
the Strata run config names. Without one to read (no run config, a remote Strata, a template that
names no thinking efforts) Jarvis's words are sent as they are.
"""

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from jarvis import contract

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import Effort, RequestConfig

log = logging.getLogger(__name__)

# Jarvis's thinking efforts, least first: `config.EFFORTS` without none.
LEVELS: tuple[str, ...] = tuple(contract.CHOICES["effort"])[1:]
# The words a template may use for thinking efforts, least to most; others are not known.
KNOWN: tuple[str, ...] = tuple(contract.doctor()["efforts"])
# `reasoning_effort in (...)` or `not in [...]`: the template checks the effort against its words.
_CHECKED = re.compile(r"reasoning_effort\s+(?:not\s+)?in\s+[(\[]([^)\]]*)[)\]]")
_WORD = re.compile(r"""['"]([A-Za-z_]+)['"]""")
TEMPLATE_FILE = "chat_template.jinja"
TOKENIZER_CONFIG = "tokenizer_config.json"


@dataclass(frozen=True, slots=True)
class Routing:
    """The model's thinking efforts, least first, and which one each of Jarvis's is sent as."""

    words: tuple[str, ...] = LEVELS

    def route(self, level: str) -> str:
        """Return the model's effort for Jarvis's `level`; a word not of `LEVELS` as it is."""
        if level not in LEVELS or not self.words:
            return level
        if len(self.words) == 1:
            return self.words[0]
        at = LEVELS.index(level) * (len(self.words) - 1) / (len(LEVELS) - 1)
        return self.words[math.floor(at + 0.5)]

    def table(self) -> dict[str, str]:
        """Return each of Jarvis's thinking efforts with the model's effort it is sent as."""
        return {level: self.route(level) for level in LEVELS}


CLASSIC = Routing()  # a model that takes Jarvis's words: each is sent as it is


def template_efforts(source: str) -> tuple[str, ...] | None:
    """Return the thinking efforts a chat template checks `reasoning_effort` against, least first.

    None when it checks none, or names no thinking effort Jarvis knows (`KNOWN`); off is no
    thinking effort.
    """
    found = _CHECKED.search(source)
    if found is None:
        return None
    words = {word.lower() for word in _WORD.findall(found.group(1))}
    known = tuple(word for word in KNOWN if word in words)
    return known or None


def _template(tokenizer: Path) -> str:
    """Return the chat template a tokenizer folder holds, or "" when it holds none."""
    file = tokenizer / TEMPLATE_FILE
    if file.is_file():
        return file.read_text(encoding="utf-8")
    settings = tokenizer / TOKENIZER_CONFIG
    if not settings.is_file():
        return ""
    loaded: object = json.loads(settings.read_text(encoding="utf-8"))
    held = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    template = held.get("chat_template")
    if isinstance(template, list):  # named templates: the default one
        named = [cast("dict[str, object]", t) for t in template if isinstance(t, dict)]
        template = next((t.get("template") for t in named if t.get("name") == "default"), None)
    return template if isinstance(template, str) else ""


_read: dict[tuple[str, int, int], Routing] = {}  # a template's routing, by its path, time and size


def routing_in(tokenizer: Path | None) -> Routing:
    """Return the routing the chat template in a tokenizer folder sets; Jarvis's words without."""
    if tokenizer is None:
        return CLASSIC
    file = next(
        (f for f in (tokenizer / TEMPLATE_FILE, tokenizer / TOKENIZER_CONFIG) if f.is_file()), None
    )
    if file is None:
        return CLASSIC
    try:
        info = file.stat()
        key = (str(file), info.st_mtime_ns, info.st_size)
        if key not in _read:
            found = template_efforts(_template(tokenizer))
            _read[key] = CLASSIC if found is None else Routing(found)
    except (OSError, ValueError, RecursionError) as exc:
        log.debug("thinking efforts: Jarvis's own words, the template is unreadable: %s", exc)
        return CLASSIC
    return _read[key]


def thinking_budget(section: RequestConfig, effort: Effort) -> int:
    """Return the thinking-token cap for `effort` under `section`.

    `thinking_tokens` sets the cap for `low` and `thinking_raised_tokens` the cap for `high`,
    with `medium` midway between them. A raised effort never thinks less than the starting one,
    and a lower effort never thinks more than a higher one.
    """
    if effort == "none":
        return 0
    if section.thinking == "none":
        high = section.thinking_raised_tokens
        low = min(section.thinking_tokens, high)
    else:
        low = section.thinking_tokens
        high = max(section.thinking_raised_tokens, low)
    if effort == "low":
        return low
    if effort == "high":
        return high
    return (low + high) // 2

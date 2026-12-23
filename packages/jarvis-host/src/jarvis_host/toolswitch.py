"""Switching Jarvis's tools on and off (`boundaries.classes`).

Each tool's setting is its class: on (`safe`) or off (`deny`), which is not even offered to the
model; nothing asks first (ADR 0041). Its shipped class is written as no entry at all, so a later
release's default still reaches it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import contract, offers
from jarvis.config import ConfigError
from jarvis.policy import OpClass, effective_class
from jarvis_host.app import CHANNEL_VIEWS, channel_limits, channel_registry
from jarvis_host.choices import TOOL_SWITCHES
from jarvis_host.voices import SET_VOICE, VoiceControl

if TYPE_CHECKING:
    from jarvis.config import Config
    from jarvis.operations import Operation

LABELS = {OpClass.SAFE: "on", OpClass.DENY: "off"}
# The words `jarvisctl tools <name> <word>` takes; `default` goes back to the shipped class.
WORDS = dict(zip(TOOL_SWITCHES, (OpClass.SAFE, OpClass.DENY), strict=True))
# Characters of a tool's description shown beside it.
_SUMMARY: int = contract.jarvisctl()["shown"]["tool_characters"]


@dataclass(frozen=True, slots=True)
class ToolSetting:
    """One tool: its name, what it does, its class now and shipped, and the classes it allows."""

    name: str
    summary: str
    state: OpClass
    shipped: OpClass
    choices: tuple[OpClass, ...]
    description: str = ""  # what the model is told it does, whole (`summary` is its start)

    @property
    def label(self) -> str:
        """The setting as it is shown: "on" or "off"."""
        return LABELS[self.state]

    @property
    def shipped_label(self) -> str:
        """How the tool ships, as `label` says it."""
        return LABELS[self.shipped]

    def following(self) -> OpClass:
        """Return the next class for a menu that cycles: on, off, then back."""
        return self._step(1)

    def preceding(self) -> OpClass:
        """Return the class `following` came from: the same ring, the other way round."""
        return self._step(-1)

    def _step(self, by: int) -> OpClass:
        ring = list(self.choices)
        if self.state not in ring:
            return ring[0]
        return ring[(ring.index(self.state) + by) % len(ring)]


def _summary(op: Operation) -> str:
    first = op.description.split(". ", 1)[0].rstrip(".")
    return first if len(first) <= _SUMMARY else f"{first[: _SUMMARY - 1].rstrip()}…"


def tool_settings(config: Config, spotify: list[Operation]) -> list[ToolSetting]:
    """Return every tool of the voice service and the chat with its setting, by name."""
    ops = {
        SET_VOICE: VoiceControl(
            config.audio.voice,
            rvc=config.audio.rvc,
            bluetts=config.audio.bluetts,
            pockettts=config.audio.pockettts,
        ).operation()
    }
    for channel, coding in CHANNEL_VIEWS:
        registry = channel_registry(
            config, spotify, channel_limits(config, channel), channel, coding=coding
        )
        for name in registry.names():
            op = registry.get(name)
            if op is not None and name not in offers.ALWAYS:
                ops.setdefault(name, op)
    return [
        ToolSetting(
            name,
            _summary(op),
            effective_class(op, config.boundaries.classes),
            effective_class(op, {}),
            tuple(c for c in OpClass if effective_class(op, {name: c.value}) is c),
            op.description,
        )
        for name, op in sorted(ops.items())
    ]


def with_class(config: Config, setting: ToolSetting, cls: OpClass) -> Config:
    """Return the config with the tool set to `cls`: no entry for its shipped class.

    Raises:
        ConfigError: the tool does not allow that class.
    """
    if cls not in setting.choices:
        allowed = ", ".join(LABELS[c] for c in setting.choices)
        msg = f"{setting.name} can only be {allowed}"
        raise ConfigError(msg)
    classes = dict(config.boundaries.classes)
    if cls is setting.shipped:
        classes.pop(setting.name, None)
    else:
        classes[setting.name] = cls.value
    boundaries = config.boundaries.model_copy(update={"classes": classes})
    return config.model_copy(update={"boundaries": boundaries})

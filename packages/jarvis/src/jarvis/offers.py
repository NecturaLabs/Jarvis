"""Who is offered which tool, and in which order: `contracts/operations/` (ADR 0068).

A rule says where a tool belongs and which `flags` of `index.json` must hold there. The user's own
switches (`boundaries.classes`) come on top of it.
"""

import functools
import operator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis import operationdata

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# Every front end and the channel it uses: its limits, and what it can show.
FRONTS: Final[dict[str, str]] = operationdata.INDEX["fronts"]
FLAGS: Final = frozenset[str](operationdata.INDEX["flags"])


@dataclass(frozen=True, slots=True)
class Rule:
    """Who is offered one tool: everyone, unless it says otherwise."""

    channel: str = ""  # the only one that has it
    only_to: tuple[str, ...] = ()
    not_to: tuple[str, ...] = ()
    when: frozenset[str] = frozenset()  # flags that must all hold
    always: bool = False  # it is how Jarvis answers, so nobody can switch it off

    @classmethod
    def of(cls, said: Mapping[str, Any]) -> Rule:
        """Read a rule as a contract file has it."""
        return cls(
            said.get("channel", ""),
            tuple(said.get("only_to", ())),
            tuple(said.get("not_to", ())),
            frozenset(said.get("when", ())),
            said.get("always", False),
        )

    def holds(self, front: str | None, channel: str, off: frozenset[str]) -> bool:
        """Whether `front` is offered it on `channel` while the flags in `off` do not hold.

        `front` is None for the tools of a channel as such, whoever uses it.
        """
        return (
            self.channel in {"", channel}
            and (not self.only_to or front in self.only_to)
            and front not in self.not_to
            and self.when.isdisjoint(off)
        )


def _rules() -> dict[str, Rule]:
    rules: dict[str, Rule] = {}
    for group in operationdata.GROUPS.values():
        whole = group.get("offered", {})
        for name, raw in group["operations"].items():
            rules[name] = Rule.of(raw.get("offered", whole))
    return rules


# By definition: `run_command@web` has a rule of its own.
RULES: Final = _rules()
_ORDER: Final[dict[str, int]] = {n: at for at, n in enumerate(operationdata.INDEX["order"])}
ALWAYS: Final = frozenset(name for name, rule in RULES.items() if rule.always)


@dataclass(frozen=True, slots=True)
class Offer:
    """The tools a front end is offered, by name, each with its place in the list."""

    places: Mapping[str, int] = field(default_factory=dict[str, int])

    def __contains__(self, name: str) -> bool:
        """Whether the tool `name` is offered."""
        return name in self.places

    def kept[T](self, tools: Iterable[tuple[str, T]]) -> list[T]:
        """Return those of `tools` (each with its name) that are offered, in the contract's order.

        One the contract does not know, of a test or an extension, stays behind the one before it.
        """
        placed: list[tuple[int, T]] = []
        at = -1
        for name, tool in tools:
            if name in self.places:
                at = self.places[name]
            elif name in _TOOLS:
                continue
            placed.append((at, tool))
        return [tool for _, tool in sorted(placed, key=operator.itemgetter(0))]


_CLASSES: Final = operationdata.INDEX["classes"]
_TOOLS: Final = frozenset(name.partition("@")[0] for name in RULES)


@functools.lru_cache(maxsize=32)
def offer(front: str | None, channel: str, off: frozenset[str] = frozenset()) -> Offer:
    """Return what `front` is offered on `channel`; `off` are the flags that do not hold."""
    held = (name for name, rule in RULES.items() if rule.holds(front, channel, off))
    return Offer({name.partition("@")[0]: _ORDER[name] for name in held})


def shut_out(front: str) -> frozenset[str]:
    """Return the tools that `front` never has, whatever the settings say."""
    return frozenset(name for name, rule in RULES.items() if front in rule.not_to)


def needing(flags: Iterable[str]) -> frozenset[str]:
    """Return the tools that are there only while one of `flags` holds."""
    wanted = frozenset(flags)
    names = (name for name, rule in RULES.items() if rule.when & wanted)
    return frozenset(name.partition("@")[0] for name in names)


# What `boundaries.classes` may name although no channel here offers it.
CLASSES: Final = needing(_CLASSES["flags"]) | frozenset(_CLASSES["names"])

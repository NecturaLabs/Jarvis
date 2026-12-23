"""Tool groups: every operation belongs to one group, which says what its tools are for.

The system prompt's toolbox lists the groups, so the model knows what it can do and plans from
that. With `tools = "routed"` the model is first offered only the core tools; `use_tools` adds a
group's tools for the rest of the request (`jarvis_host.router`). Membership is by operation
name, one
list in one place: a test fails for an operation that no group names, so a new tool cannot be
left out. A group's summary says what its tools do, for the model to read; it is never matched
against what the owner says.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import operationdata

if TYPE_CHECKING:
    from collections.abc import Collection

USE_TOOLS = "use_tools"
CORE_NAME = "core"


@dataclass(frozen=True, slots=True)
class ToolGroup:
    """A named set of operations with a one-line summary of what they do.

    With `parts`, `summary` is only the lead and each part is a phrase with the tools it needs:
    `offering` names a phrase only when one of its tools is offered, so a channel without a tool
    is never told it can do what that tool does.
    """

    name: str
    summary: str
    tools: tuple[str, ...]
    parts: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def offering(self, tools: Collection[str]) -> ToolGroup:
        """Return this group as a registry has it: only `tools`, its summary naming only them."""
        kept = tuple(tool for tool in tools if tool in self.tools)  # in the registry's order
        if not self.parts:
            return ToolGroup(self.name, self.summary, kept)
        said = [phrase for phrase, needs in self.parts if any(tool in kept for tool in needs)]
        listed = f"{', '.join(said[:-1])} and {said[-1]}" if len(said) > 1 else "".join(said)
        return ToolGroup(self.name, f"{self.summary}: {listed}.", kept)


def _group(name: str) -> ToolGroup:
    said = operationdata.GROUPS[name]
    names = dict.fromkeys(tool.partition("@")[0] for tool in said["operations"])
    parts = tuple((phrase, tuple(needs)) for phrase, needs in said.get("parts", {}).items())
    return ToolGroup(name, said["summary"], tuple(names), parts)


# What every request may need, so it is always offered: the ways to answer and to go on (answer
# with no tool, stay silent, keep the chat's todo list, think harder, move to coding mode, load a
# group). `switch_model` must be the first and only call of its reply, so a detour through
# `use_tools` would only cost a call.
CORE = _group(CORE_NAME)
# Those of a file without a summary are in no group: only the web has them, which sends every tool.
GROUPS = tuple(
    _group(name)
    for name, said in operationdata.GROUPS.items()
    if name != CORE_NAME and "summary" in said
)

_GROUP_OF = {name: group.name for group in (CORE, *GROUPS) for name in group.tools}


def group_name(op_name: str) -> str | None:
    """Return the name of the group an operation belongs to, or None when no group names it."""
    return _GROUP_OF.get(op_name)


def declared(name: str) -> ToolGroup | None:
    """Return the declared group of that name, the core one included."""
    return next((g for g in (CORE, *GROUPS) if g.name == name), None)

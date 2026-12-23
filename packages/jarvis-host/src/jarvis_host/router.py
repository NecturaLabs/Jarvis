"""The tool router: the toolbox in the prompt, and `use_tools`, which offers a group's tools.

There is no separate router. The same model, in the same loop, reads the toolbox (each group of
tools and what it is for, generated from the registry) and decides which groups a request needs.
With `tools = "routed"` it is first offered only the core tools; `use_tools` names the groups it
wants and the agent offers them for the rest of that request (`Agent._load_groups`). Nothing
here matches the owner's words: the model decides, and the system only enforces what is offered.
"""

from typing import TYPE_CHECKING

from jarvis.contract import PROMPT
from jarvis.operations import Operation, Registry, Result

if TYPE_CHECKING:
    from collections.abc import Sequence


def use_tools_operation(groups: Sequence[str]) -> Operation:
    """Return `use_tools`, with which of the toolbox's `groups` it may ask for.

    It changes nothing by itself: the agent offers the groups' tools from the next model call on
    and tells the model which tools it got.
    """
    return Operation.of(
        "use_tools",
        lambda args: Result("Getting the tools.", groups=tuple(map(str, args["groups"]))),
        {"groups": list(groups), "most": max(1, len(groups))},
    )


def toolbox_section(registry: Registry) -> str:
    """Return the system prompt's toolbox: each tool group, what it is for and its tools.

    Routed, the model sees only the core tools until it asks, so this is where it learns what it
    has: each group's summary and tool names, and how to ask. "" when there are no groups.
    Where every tool is offered on every call the toolbox is left out: the tools are all in
    front of the model, and its words would take room the conversation needs.
    """
    groups = registry.groups()
    if not groups:
        return ""
    said = PROMPT["toolbox"]
    lines = "\n".join(
        said["group"].format(name=group.name, summary=group.summary, tools=", ".join(group.tools))
        for group in groups
    )
    names = registry.core_names()
    core = ", ".join(names)
    reading = [
        *([said["skills"]] if "read_skill" in names else []),
        *([said["guides"]] if registry.get("os_skill") else []),
    ]
    read = f" {'; '.join(reading)}." if reading else ""
    return said["said"].format(core=core, read=read, lines=lines)

"""Shared generation budgets for interactive, one-shot and editor clients."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jarvis.operations import Operation, Registry, Result
from jarvis.toolgroups import CORE_NAME, ToolGroup

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis import config


def temperature(cfg: config.Config) -> float | None:
    """Leave sampling to the model unless a numeric override was configured."""
    value = cfg.coding.temperature
    return None if value == "model" else value


def settings(cfg: config.Config, effort: config.Effort) -> config.ChatConfig:
    """Use coding output and reasoning allowances without raising tool or time limits."""
    coding = cfg.coding.chat
    return cfg.chat.model_copy(
        update={
            "thinking": effort,
            "thinking_max": effort,
            "thinking_raised_tokens": max(
                cfg.chat.thinking_raised_tokens,
                coding.thinking_raised_tokens or 0,
                cfg.coding.reasoning_budget_tokens,
            ),
            "reply_tokens": coding.reply_tokens or cfg.chat.reply_tokens,
            "tool_text_chars": coding.tool_text_chars or cfg.chat.tool_text_chars,
        }
    )


_SERVICES = {
    "music": ("spotify_", "Spotify"),
    "workspace": ("workspace_", "remote files"),
    "artifacts": ("artifact_", "remote documents"),
    "guides": ("read_guide", "design, UI checks, repairs, linting and documentation"),
    "preview": ("preview_", "isolated local browser"),
}


def available_tools(names: list[str], denied: frozenset[str]) -> list[str]:
    """Omit groups with no loader and controls that cannot open a browser."""
    if denied.intersection({"read_file", "write_file", "run_command"}):
        denied |= {
            "redact_pdf",
            "redact_docx",
            "redact_xlsx",
            "edit_document",
            "create_document",
        }
    optional = tuple(prefix for prefix, _ in _SERVICES.values())
    kept = [
        name
        for name in names
        if name not in denied
        and not ("use_tools" in denied and name.startswith(optional))
        and not ("preview_open" in denied and name.startswith("preview_"))
    ]
    if "use_tools" in kept and not any(n.startswith(optional) for n in kept):
        kept.remove("use_tools")
    return kept


class ProjectRegistry(Registry):
    """Switch the CLI's tool catalog between ordinary work and read-only planning."""

    def __init__(
        self, ops: list[Operation], *, cleanup: tuple[Callable[[], None], ...] = ()
    ) -> None:
        """Keep only tools enabled by this client's configuration."""
        self._enabled = ops
        self._planning = False
        active, groups = _catalog(ops)
        super().__init__(active, groups=groups, client=True, resets=cleanup, leaves=cleanup)

    @property
    def planning(self) -> bool:
        """Whether the local CLI is restricted to planning tools."""
        return self._planning

    @planning.setter
    def planning(self, enabled: bool) -> None:
        if not self.local_cli or enabled == self._planning:
            return
        active = read_only(self._enabled) if enabled else self._enabled
        self._index(*_catalog(active))
        self._planning = enabled


def read_only(ops: list[Operation]) -> list[Operation]:
    """Use the same inspection tools for Plan and fixed read-only sessions."""
    return [op for op in ops if not op.side_effect and not op.name.startswith("preview_")]


def _catalog(ops: list[Operation]) -> tuple[list[Operation], tuple[ToolGroup, ...]]:
    """List only the optional groups that can still be loaded in this mode."""
    services = {
        name: prefix
        for name, (prefix, _) in _SERVICES.items()
        if any(op.name.startswith(prefix) for op in ops)
    }
    if not services:
        core = ToolGroup(CORE_NAME, "Project tools", tuple(op.name for op in ops))
        return ops, (core,)
    load = Operation(
        "use_tools",
        "Load optional tools before calling them. "
        + ". ".join(f"{name} for {_SERVICES[name][1]}" for name in services)
        + ".",
        {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(services)},
                    "minItems": 1,
                    "maxItems": len(services),
                }
            },
            "required": ["groups"],
            "additionalProperties": False,
        },
        lambda args: Result("Loading tools.", groups=tuple(args["groups"])),
        side_effect=False,
    )
    groups = tuple(
        ToolGroup(group, group, tuple(op.name for op in ops if op.name.startswith(prefix)))
        for group, prefix in services.items()
    )
    deferred = {name for group in groups for name in group.tools}
    core = ToolGroup(
        CORE_NAME, "Project tools", tuple(op.name for op in [*ops, load] if op.name not in deferred)
    )
    return [*ops, load], (core, *groups)

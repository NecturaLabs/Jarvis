"""Shared generation budgets for interactive, one-shot and editor clients."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jarvis.operations import Operation, Registry, Result
from jarvis.toolgroups import CORE_NAME, ToolGroup

if TYPE_CHECKING:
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


def project_registry(ops: list[Operation]) -> Registry:
    """Keep project tools ready while loading optional service schemas on demand."""
    services = {"music": "spotify_", "workspace": "workspace_", "artifacts": "artifact_"}
    load = Operation(
        "use_tools",
        "Load optional tools before calling them: music for Spotify, workspace for remote "
        "files, artifacts for saved documents. Local project tools are already available.",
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
    return Registry([*ops, load], groups=(core, *groups))

"""Which agent works out a request: Python's, or the one on the Rust engine (ADR 0071)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jarvis.agent import Agent

if TYPE_CHECKING:
    from jarvis.config import AgentConfig


def agent_for(section: AgentConfig, *made_of: Any, **more: Any) -> Agent:  # ruff: ignore[any-type] - what `Agent` takes
    """Return the agent `[agent] engine` asks for.

    Python never answers in place of an engine that does not start. Each request then says so, and
    the first one after that is put right is answered.
    """
    if section.engine != "rust":
        return Agent(*made_of, **more)
    from jarvis_host import enginelink  # ruff: ignore[import-outside-top-level] - starting programs, kept out of a Jarvis that starts none
    from jarvis_host.engineagent import EngineAgent  # ruff: ignore[import-outside-top-level] - as above

    agent = EngineAgent(*made_of, **more)
    agent.use_engine(enginelink.program(section.engine_program))
    return agent

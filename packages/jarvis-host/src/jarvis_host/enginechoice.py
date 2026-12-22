"""Which agent works out a request: Python's, or the one on the Rust engine (ADR 0071)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from jarvis.agent import Agent

if TYPE_CHECKING:
    from jarvis.config import AgentConfig

log = logging.getLogger(__name__)


def agent_for(section: AgentConfig, *made_of: Any, **more: Any) -> Agent:  # ruff: ignore[any-type] - what `Agent` takes
    """Return the agent `[agent] engine` asks for, or Python's while the engine cannot be used."""
    if section.engine != "rust":
        return Agent(*made_of, **more)
    from jarvis_host import enginelink, hostprogram  # ruff: ignore[import-outside-top-level] - starting programs, kept out of a Jarvis that starts none
    from jarvis_host.engineagent import EngineAgent  # ruff: ignore[import-outside-top-level] - as above

    path = enginelink.program(section.engine_program)
    if why := enginelink.problem(path):
        why = hostprogram.nameless(why, path)
        log.error("The Rust engine does not answer: %s. The Python agent does.", why)
        return Agent(*made_of, **more)
    agent = EngineAgent(*made_of, **more)
    agent.use_engine(path)
    return agent

"""How an agent keeps its mode: Jarvis's shared one, or a conversation's own (`agent.Modes`)."""

import contextlib
from functools import lru_cache
from typing import TYPE_CHECKING

from jarvis_host import modes as mode_state

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from jarvis.agent import Setup
    from jarvis.config import ChatConfig


class AgentModes:
    """The modes as an agent uses them (`agent.Modes`): the state file, the switch, each setup."""

    def __init__(
        self,
        switcher: mode_state.Switcher | None,
        make: Callable[[mode_state.Mode, ChatConfig | None], Setup],
        *,
        fixed: mode_state.Mode | None = None,
        live_setup: bool = False,
    ) -> None:
        """Follow the shared mode through `switcher` or keep the agent in `fixed` mode.

        `make` builds each mode's setup with the settings changed through `restyle`. With
        `live_setup`, it also selects and caches its own variants for that mode.
        """
        super().__init__()
        self._switcher = switcher
        self._fixed = fixed
        self._make = make
        self._live_setup = live_setup
        self._made: dict[str, Setup] = {}
        self._chat: ChatConfig | None = None
        self._answering = mode_state.Answering()

    def restyle(self, chat: ChatConfig) -> None:
        """Build each mode's setup from `chat` from now on: what the chat's settings became.

        The agent already has the change for the mode it is in (`Agent.set_thinking`,
        `Agent.set_system`); this keeps it when the mode changes.
        """
        self._chat = chat
        self._made.clear()

    def current(self) -> str:
        """Return the agent's fixed mode or the shared mode it follows."""
        return self._fixed or mode_state.current()

    def rest(self, say: Callable[[str], None]) -> None:
        """Go back to normal when coding mode idled too long; `say` gets the line for the owner."""
        if self._switcher is None or not self._switcher.idle():
            return  # the request keeps its mark: no other switch slips in before it
        self._answering.release()
        try:
            self._switcher.back_if_idle(say, rehold=self._answering.hold)
        finally:
            self._answering.hold()

    def setup(self, mode: str) -> Setup:
        """Return what the agent works with in `mode` (the normal mode's for an unknown one)."""
        known: mode_state.Mode = "coding" if mode == "coding" else "normal"
        if self._live_setup:
            return self._make(known, self._chat)
        if known not in self._made:
            self._made[known] = self._make(known, self._chat)
        return self._made[known]

    def switch(self, to: str, say: Callable[[str], None]) -> str:
        """Switch to `to` for the model; return "" when done, else what to tell the owner."""
        if to not in mode_state.MODES:
            return f"There is no {to} mode."
        if self._switcher is None:
            return f"This Jarvis stays in {self.current()} mode."
        self._answering.release()  # this request's own mark would refuse its switch
        try:
            # Held again before another switch can begin: the request goes on in this mode.
            return self._switcher.switch(
                "coding" if to == "coding" else "normal", "model", say, rehold=self._answering.hold
            ).error
        finally:
            self._answering.hold()

    def answering(self) -> mode_state.Answering:
        """Return this process's mark that it answers a request (`mode_state.Answering`)."""
        return self._answering

    @staticmethod
    def used() -> None:
        """Note a request answered in coding mode, so its idle time starts again."""
        if mode_state.current() == "coding":
            mode_state.mark_used()


class ConversationModes:
    """One conversation's own mode, switched without a model server (`agent.Modes`).

    The web chat keeps each chat's mode with the chat: the agent starts in it, `switch_model` moves
    it and the request is answered again there. Nothing loads and nothing is held, since every mode
    uses the model client the agent was given; `changed` hears each switch.
    """

    def __init__(
        self,
        make: Callable[[mode_state.Mode], Setup],
        *,
        start: mode_state.Mode = "normal",
        changed: Callable[[str], None] = lambda _mode: None,
    ) -> None:
        """Start in `start`; `make` builds each mode's setup, once."""
        super().__init__()
        self._make = make
        self._mode: mode_state.Mode = start
        self._changed = changed
        self._made: dict[str, Setup] = {}

    def current(self) -> str:
        """Return the conversation's mode."""
        return self._mode

    def setup(self, mode: str) -> Setup:
        """Return what the agent works with in `mode` (the normal mode's for an unknown one)."""
        known: mode_state.Mode = "coding" if mode == "coding" else "normal"
        if known not in self._made:
            self._made[known] = self._make(known)
        return self._made[known]

    def switch(self, to: str, say: Callable[[str], None]) -> str:
        """Move the conversation to `to`; return "" when done, else what to tell the owner."""
        del say  # nothing loads, so there is nothing to say first
        if to not in mode_state.MODES:
            return f"There is no {to} mode."
        self._mode = "coding" if to == "coding" else "normal"
        self._changed(self._mode)
        return ""

    def used(self) -> None:
        """Note nothing: the mode is the conversation's and never goes back by idling."""

    def rest(self, say: Callable[[str], None]) -> None:
        """Leave nothing: no model is held while the conversation is idle."""

    @staticmethod
    def answering() -> AbstractContextManager[object]:
        """Return no mark: no other process switches this conversation's mode."""
        return contextlib.nullcontext()


def _pick_live_setup(
    enabled: Callable[[], bool], make: Callable[[mode_state.Mode, bool], Setup]
) -> Callable[[mode_state.Mode, ChatConfig | None], Setup]:
    """Cache each voice mode's setup with and without the PC listener."""

    @lru_cache(maxsize=4)
    def variant(mode: mode_state.Mode, *, pc_on: bool) -> Setup:
        return make(mode, pc_on)

    return lambda mode, _chat: variant(mode, pc_on=enabled())


def voice_modes(
    switcher: mode_state.Switcher | None,
    setup: Callable[[mode_state.Mode, ChatConfig | None], Setup],
    *,
    fixed: mode_state.Mode | None,
    pc_enabled: Callable[[], bool] | None,
    with_pc: Callable[[mode_state.Mode, bool], Setup],
) -> AgentModes | None:
    """Select the setup for each mode and the running voice service's PC input state."""
    if pc_enabled is not None:
        if switcher is None and fixed is None:
            fixed = "normal"
        return AgentModes(
            switcher, _pick_live_setup(pc_enabled, with_pc), fixed=fixed, live_setup=True
        )
    return AgentModes(switcher, setup, fixed=fixed) if switcher is not None or fixed else None

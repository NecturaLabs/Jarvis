"""What a request may use: `Limits` and `Setup`, the `Modes` it follows, and two helpers."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from jarvis.agent.constants import (
    CONTEXT_TOKENS,
    LONG_RUN_CEILING,
    MAX_CALLS_PER_TURN,
    MAX_SECONDS,
    MAX_STEPS,
    MAX_TOOL_TEXT,
    MEMORY_IDLE_S,
    MEMORY_TOKENS,
    NO_PROGRESS_CALLS,
    REPLY_TOKENS,
    THINKING,
)
from jarvis.config import EFFORTS, Effort, MemoryDetail, ToolMode
from jarvis.jsonutil import obj
from jarvis.model import Thinking

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from contextlib import AbstractContextManager

    from jarvis.agent.hooks import Hooks
    from jarvis.config import RequestConfig
    from jarvis.model import ChatModel
    from jarvis.operations import Registry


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


@dataclass(frozen=True, slots=True)
class Limits:
    """How much one request may do and how much of the conversation is remembered.

    `reply_tokens` caps each model call's answer, so replies are kept to length by the model, not
    cut afterwards; `context_tokens` is the model's whole window, which the prompt, the remembered
    conversation and the request's own work share. A reply that drew on outside text is remembered
    as data. `memory_detail` says what later
    requests keep of one: its request, reply, actions and look-ups (`condensed`), or also its tool
    calls and their results (`full`), within `memory_tokens`. With `thinking`, the model thinks
    before each answer, within its cap, and the window keeps room for that too (`answer_tokens`).
    `raised` are the efforts the model may raise itself to for the rest of a request
    (`think_harder`), least first, each with its own cap; the window keeps room for the largest cap
    of all. A request the model made thorough (`depth`, #120) may look up `thorough_lookups` (0: no
    cap) in `thorough_seconds`, with as many more steps and tool calls as it gets look-ups
    (`deeper`); with no look-up cap and more time than a quick request, time alone ends it. A
    request ends too once `no_progress_calls` model calls in a row bring no new successful call and
    no change to its todo list (the guard that replaces the caps for a long run).
    """

    max_steps: int = MAX_STEPS
    max_tool_calls: int = MAX_CALLS_PER_TURN
    max_seconds: float = MAX_SECONDS
    reply_tokens: int = REPLY_TOKENS
    tool_text_chars: int = MAX_TOOL_TEXT
    memory_tokens: int | None = MEMORY_TOKENS  # None: what the window leaves
    memory_idle_s: float = MEMORY_IDLE_S
    context_tokens: int = CONTEXT_TOKENS
    memory_detail: MemoryDetail = "condensed"
    thinking: Thinking | None = None
    raised: tuple[Thinking, ...] = ()
    tools: ToolMode = "all"
    max_lookups: int = 0  # look-ups before the model must answer; 0: no cap
    thorough_lookups: int = 0  # look-ups of a thorough request; 0: no cap
    thorough_seconds: float = MAX_SECONDS
    no_progress_calls: int = NO_PROGRESS_CALLS
    require_initial_tool: bool = True
    auto_compact_percent: int = 80

    @property
    def compact_at(self) -> int:
        """Configured occupancy of the complete window, in model tokens."""
        return self.context_tokens * self.auto_compact_percent // 100

    @property
    def deeper(self) -> int:
        """The steps and tool calls a thorough request gets on top of the others.

        With no look-up cap and more time than a quick request has, no step or call ceiling ends
        it before its time does: they are lifted (`LONG_RUN_CEILING`).
        """
        if not self.thorough_lookups:
            return LONG_RUN_CEILING if self.thorough_seconds > self.max_seconds else 0
        if not self.max_lookups:
            return 0
        return max(0, self.thorough_lookups - self.max_lookups)

    @property
    def answer_tokens(self) -> int:
        """The most one model call writes: its thinking, at any effort it may use, and its reply."""
        caps = [level.tokens for level in (self.thinking, *self.raised) if level is not None]
        return self.reply_tokens + max(caps, default=0)

    @classmethod
    def of(cls, section: RequestConfig, context_tokens: int) -> Limits:
        """Return the limits a config section sets, for a model with this context window.

        Each effort scales between `thinking_tokens` (`low`) and `thinking_raised_tokens` (`high`)
        via `thinking_budget`, so starting at a higher effort keeps that effort's cap and a raised
        effort never thinks less than the one each request starts at. A thorough request never
        looks up less or has less time than any other.
        """
        return cls(
            section.max_steps,
            section.max_tool_calls,
            section.max_seconds,
            section.reply_tokens,
            section.tool_text_chars,
            section.memory_tokens,
            section.memory_idle_s,
            context_tokens,
            section.memory_detail,
            None
            if section.thinking == "none"
            else Thinking(section.thinking, thinking_budget(section, section.thinking)),
            tuple(
                Thinking(effort, thinking_budget(section, effort))
                for effort in THINKING[
                    EFFORTS.index(section.thinking) : EFFORTS.index(section.thinking_max)
                ]
            ),
            section.tools,
            section.max_lookups,
            max(section.thorough_lookups, section.max_lookups)
            if section.thorough_lookups and section.max_lookups
            else 0,
            max(section.thorough_seconds, section.max_seconds),
            section.no_progress_calls,
            auto_compact_percent=getattr(section, "auto_compact_percent", 80),
        )


@dataclass(frozen=True, slots=True)
class Setup:
    """What an agent works with in one mode: its prompt, its operations and its limits."""

    system_prompt: str
    registry: Registry
    limits: Limits
    pictures: bool = False  # the mode's model can see pictures
    model: ChatModel | None = None  # the mode's own client (its sampling); None: the agent's


class Modes(Protocol):
    """The modes Jarvis can be in (normal, coding), as the agent uses them (`jarvis_host.modes`)."""

    def current(self) -> str:
        """Return the mode Jarvis is in now; another Jarvis process may have changed it."""
        ...

    def setup(self, mode: str) -> Setup:
        """Return what the agent works with in `mode`."""
        ...

    def switch(self, to: str, say: Callable[[str], None]) -> str:
        """Switch Jarvis to `to`, telling the owner through `say` first when it takes a while.

        Return "" once Jarvis is in that mode, else what to tell the owner instead.
        """
        ...

    def used(self) -> None:
        """Note that a request was just answered in the current mode."""
        ...

    def rest(self, say: Callable[[str], None]) -> None:
        """Go back to the normal mode when coding mode went unused too long, telling the owner."""
        ...

    def answering(self) -> AbstractContextManager[object]:
        """Return the mark held while a request is answered, so no switch cuts its model call."""
        ...


def tell_owner(hooks: Hooks, line: str) -> None:
    """Tell the owner a line while a request runs: said by voice, shown in a window."""
    if hooks.speak is not None:
        hooks.speak(line)
    elif hooks.draft is not None:
        hooks.draft(line)


def call_name(call: Mapping[str, Any]) -> str:
    """Return the name of the operation a call asks for."""
    return str(obj(call.get("function")).get("name", ""))

"""How much one request may do, and how much of a conversation is remembered (`Limits`)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from jarvis import contract
from jarvis.config import EFFORTS, MemoryDetail, ToolMode
from jarvis.efforts import thinking_budget
from jarvis.memory import CHARS_PER_TOKEN
from jarvis.model import Thinking

if TYPE_CHECKING:
    from jarvis.config import RequestConfig

CONTEXT_TOKENS = 24576
# A long run (coding mode in the chat, a thorough written look-up) is ended by its time, never by
# its step or call count: those ceilings are lifted to this (`Limits.deeper`).
LONG_RUN_CEILING = 1_000_000
MAX_CALLS_PER_TURN = 12
MAX_SECONDS = 90.0
MAX_STEPS = 8
MAX_TOOL_TEXT = 3000  # a read page or Reddit thread, with its title line
MEMORY_IDLE_S = 300.0
MEMORY_TOKENS = 3000  # `Limits`' own default; `[agent] memory_tokens` sets speech's (8,000)
# Model calls in a row with no new successful call and no change to the todo list end a request.
NO_PROGRESS_CALLS = 12
REPLY_TOKENS = 1024
THINKING: tuple[Literal["low", "medium", "high"], ...] = tuple(contract.CHOICES["effort"])[1:]


def answer_chars(reply_tokens: int) -> int:
    """Return about how many characters one answer of `reply_tokens` holds, in hundreds."""
    return int(reply_tokens * CHARS_PER_TOKEN) // 100 * 100


def part_chars(reply_tokens: int) -> int:
    """Return how much text one call may carry: half an answer, leaving room for the call."""
    return answer_chars(reply_tokens) // 2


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

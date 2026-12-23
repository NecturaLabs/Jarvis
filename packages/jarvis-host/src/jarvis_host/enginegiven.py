"""What the Rust engine is given for a request of the owner (`engineagent.EngineAgent`)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from jarvis.agent import Agent
from jarvis.agent.constants import (
    NO_ACTION,
    SWITCH_MODEL,
)
from jarvis.jsonutil import obj, objs
from jarvis.memory import NOTED, Conversation, plain_words, view_of
from jarvis.policy import Origin, Verdict, decide
from jarvis.speechlang import STATUS_LINES
from jarvis.toolgroups import CORE_NAME, USE_TOOLS
from jarvis_host import enginelink

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.memory import Turn
    from jarvis.operations import Operation

SESSION: Final = "voice"  # what the engine calls a conversation that no transcript names
MODE: Final = "yolo"  # nothing asks before an action (ADR 0041): `CallGate` decides each one
_ENGINES_OWN = frozenset({NO_ACTION, "todo_write", USE_TOOLS})
_ALONE: Final = (
    "Not run: switch_model must be the only call of a reply, as the request is answered again in "
    "the other mode. Call it alone, or go on without it."
)


@dataclass(slots=True)
class Work:
    """What one request of the engine has done so far."""

    turn: TurnState
    hooks: Hooks
    sent: tuple[Conversation, list[Turn]]  # the conversation the engine was given
    call: bool = False  # it is the one of a call heard in PC audio, not the owner's
    shown: list[tuple[str, str, object]] = field(default_factory=list[tuple[str, str, object]])
    here: list[str] = field(default_factory=list[str])  # calls decided here, still to be told of
    cut: str = ""  # the tool whose cut call runs next on the part that arrived
    answers: int = 0  # how often the model answered
    said: list[str] = field(default_factory=list[str])  # of the answer being written
    raw: str = ""  # that answer as the model wrote it, for a front end that shows it
    shows: tuple[str, int] = ("", -1)  # of a carried-on answer what came before, where `raw` begins
    wrote: str = ""  # the words of the model's last answer
    called: str = ""  # the tool it called last
    goes_on: bool = False  # the next answer carries on one that was cut
    again: dict[str, Any] | None = None  # the call that has its reply said more than once
    failure: Exception | None = None  # why the model did not answer, the last time


class EngineGiven(Agent):
    """An `Agent` that tells an engine of the conversation, the request and the tools."""

    def _conversation(self, *, call: bool = False) -> tuple[Conversation, list[Turn]]:
        """Return what the next request remembers, within its budget, and the turns it is made of.

        One that PC audio began (`call`) gets the call's own conversation, never the owner's.

        Nothing is summarized inside the request's time: the turns that fit go, and the rest wait
        for the summary after the reply (`_fit_memory`).
        """
        memory = self._given(call=call)
        if self._shared is not None and not call:
            seen = view_of(memory, self._shared.channel, self._memory_budget())
        else:
            seen = replace(memory, turns=[replace(turn) for turn in memory.turns])
        if seen.over_budget():
            seen.drop_to_fit()
        return seen, list(seen.turns)

    def _start(self, work: Work) -> dict[str, object]:
        """Return the `start` of a request, but for its name."""
        turn, hooks = work.turn, work.hooks
        for notice in hooks.notices():
            self._take_notice(turn, notice)
        return {
            **self._begins(turn.loaded, work.sent[0], turn.messages[0]["content"]),
            "session": turn.session or SESSION,
            "parts": self._parts(turn),
            "pictures": [
                str(obj(part.get("image_url")).get("url"))
                for part in objs(turn.messages[turn.first].get("content"))
                if part.get("type") == "image_url"
            ],
            "effort": turn.thinking.effort if turn.thinking is not None else "none",
            "abilities": self._abilities(hooks),
            "limits": {
                **self._engine_limits(work.sent[0]),
                "max_seconds": max(1, round(turn.limit_s - (self._clock() - turn.started))),
            },
            **({"ran": ran} if (ran := self._ran_before(turn)) else {}),
        }

    def _begins(
        self, groups: Sequence[str], memory: Conversation, system: str
    ) -> dict[str, object]:
        """Return the part of a `start` that says what the model reads before the request."""
        limits = self._limits
        return {
            "session": SESSION,
            "tools": self._engine_tools(groups),
            "mode": MODE,
            "effort": limits.thinking.effort if limits.thinking is not None else "none",
            "window": limits.context_tokens,
            "vision": self._pictures,
            "abilities": self._abilities(None),
            "limits": self._engine_limits(memory),
            # How the server counts this chat's text: what fitted here has to fit there as well.
            "chat": {"meta": {"token_ratio": self._ratio}, "data": self._chat(memory, groups)},
            "instructions": {"system": system},
            "timezone": enginelink.timezone(),
        }

    def _chat(self, memory: Conversation, groups: Sequence[str]) -> dict[str, object]:
        return {
            "turns": [self._turn_row(turn, memory.reader) for turn in memory.turns],
            "summary": memory.summary,
            "summary_outside": memory.summary_outside,
            "summary_private": memory.summary_private,
            **({"groups": list(groups)} if self._routed else {}),
        }

    @staticmethod
    def _turn_row(turn: Turn, reader: str) -> dict[str, object]:
        """Return a turn whose texts hold what `Turn.messages` makes of them for this channel."""
        row = {**asdict(turn), "request": turn.messages(work=False)[0]["content"]}
        if reader == "voice" and turn.answered == "chat":
            row["reply"] = plain_words(turn.reply)
        if turn.outside:
            row["thought"] = ""
        return row

    @staticmethod
    def _shows(hooks: Hooks) -> bool:
        """Whether anyone hears or sees an answer before it is whole."""
        return any(hook is not None for hook in (hooks.speak, hooks.draft, hooks.progress))

    def _abilities(self, hooks: Hooks | None) -> dict[str, object]:
        status = STATUS_LINES.get(self._language())
        return {
            "person": "the owner",
            "outside": Origin.WEB.value,
            "cites": False,
            "pictures": self._pictures,
            "strict_targets": True,
            "steps": True,
            "streams": hooks is not None,
            # A window gets each sentence once it was checked, as a voice does (`_speak`).
            "speaks": hooks is not None,
            "hears": hooks is not None and self._said() == "voice",
            **({"status": status} if status is not None else {}),
        }

    def _engine_limits(self, memory: Conversation) -> dict[str, object]:
        limits = self._limits
        levels = {
            level.effort: level.tokens for level in (limits.thinking, *limits.raised) if level
        }
        low = levels.get("low", min(levels.values(), default=0))
        high = levels.get("high", max(levels.values(), default=0))
        return {
            "reply_tokens": limits.reply_tokens,
            "max_seconds": round(limits.max_seconds),
            "max_steps": limits.max_steps,
            "max_tool_calls": limits.max_tool_calls,
            "max_lookups": limits.max_lookups,
            # The chat was fitted here and is summarized after the reply (`_fit_memory`), so nobody
            # waits for that before an answer. Only a window that is really full makes room.
            "compact_percent": 100,
            "memory_tokens": max(memory.budget, memory.cost()),
            "keep_work": limits.memory_detail == "full",
            **({"thinking_tokens": low, "thinking_raised_tokens": high} if high else {}),
        }

    def _engine_tools(self, groups: Sequence[str]) -> list[dict[str, object]]:
        """Return the tools of this mode as the engine is told of them; all of them run here.

        Without `use_tools` the engine offers whatever it is told of. So where the owner denied it,
        it is told of the core tools and those of `groups` alone.
        """
        tools: list[dict[str, object]] = []
        loads = self._registry.get(USE_TOOLS)
        told = {CORE_NAME, *groups}
        shut = self._routed and loads is not None and not self._may_run(loads)
        for schema in self._registry.tool_schemas():
            name = schema["function"]["name"]
            op = self._registry.get(name)
            if op is None or not (name != USE_TOOLS or self._routed):
                continue
            if name == NO_ACTION and not self._reply_allowed():
                continue  # switched off: the model answers in words
            if name in _ENGINES_OWN and not self._may_run(op):
                continue  # the engine would answer it by itself
            if shut and self._registry.group_for(name) not in told:
                continue
            offer: dict[str, object] = {"name": name, "runs": "there"}
            if name not in _ENGINES_OWN:
                offer["definition"] = self._definition(op, schema)
            tools.append(offer)
        return tools

    def _may_run(self, op: Operation) -> bool:
        return decide(op, op.name, self._overrides).verdict is Verdict.RUN

    def _definition(self, op: Operation, schema: Mapping[str, object]) -> dict[str, object]:
        group = self._registry.group_for(op.name) if self._routed else None
        return {
            **enginelink.definition(op, "own", group or CORE_NAME),
            "schema": schema,
            "concurrent": op.concurrent,
            "narrated": op.narrated,
            "partial": op.cut_args is not None,
            "checked": True,  # `CallGate` compares every call, and its refusals are the ones told
            "clamped": sorted(op.clamped),
            "cut": self._cut_note(op.name),
            **({"alone": _ALONE} if op.name == SWITCH_MODEL else {}),
        }

    def _parts(self, turn: TurnState) -> list[dict[str, object]]:
        """Return the request's words, and what stands beside them as Jarvis's own.

        That is what the owner's call just said and what long-term memory holds: both name whose
        words they are, and `CallGate` knows of them (`Request.saw`). Words heard in PC audio go
        with a note of whose they are, and are outside text without the owner's grant.
        """
        content = turn.messages[turn.first].get("content")
        rows = objs(content)
        text = str(rows[-1].get("text", "")) if rows else str(content)
        heard = [self._heard_part(turn, line) for line in turn.pc_words]
        beside = "" if heard or text == turn.words else text.removeprefix(turn.words)
        own = [str(message["content"]) for message in _said_between(turn)]
        own += [f"{NOTED} {note}" for note in turn.noted]
        # With words added before the request moved to this mode.
        words = turn.steered if heard else [turn.words, *turn.steered]
        texts = [(line, "user") for line in words]
        texts += [(line, "own") for line in (*own, beside.strip("\n")) if line.strip()]
        rest: list[dict[str, object]] = [{"text": line, "origin": origin} for line, origin in texts]
        return [*heard, *rest]

    def _heard_part(self, turn: TurnState, words: str) -> dict[str, object]:
        """Return words heard in PC audio as the engine takes them: whose they are goes along."""
        granted = turn.request is not None and turn.request.delegated
        note = self._audio_note(delegated=granted)
        return {"text": words, "origin": Origin.PC_AUDIO.value, "note": note, "granted": granted}

    def _ran_before(self, turn: TurnState) -> dict[str, object] | None:
        """Return the plain command that already ran for this request (`Agent._shortcut`)."""
        after = turn.messages[turn.first + 1 :]
        calls = [call for message in after for call in objs(message.get("tool_calls"))]
        results = [message for message in after if message.get("role") == "tool"]
        if not calls or not results:
            return None
        function = obj(calls[0].get("function"))
        return {
            "name": str(function.get("name")),
            "args": obj(self._arguments(function)),
            "result": {
                "ok": bool(turn.actions) and turn.actions[-1].endswith(" ok"),
                "text": str(results[0]["content"]),
                "origin": "own",
            },
        }


def _said_between(turn: TurnState) -> list[dict[str, Any]]:
    """Return the message before the request that is no remembered turn: what a call just said."""
    before = turn.messages[turn.first - 1] if turn.first > 1 else {}
    return [before] if before.get("role") == "user" else []

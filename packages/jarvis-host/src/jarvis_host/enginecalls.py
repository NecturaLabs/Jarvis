"""The tool calls of the Rust engine, each decided and run here (`engineagent.EngineAgent`)."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from jarvis.agent.claims import asked_args, call_outcome
from jarvis.agent.constants import (
    AFTER_ACTION_CALL_S,
    CALLS,
    CANT_SEE,
    MAX_LOOK_UPS_KEPT,
    MIN_CALL_S,
    NO_ACTION,
    QUIET_OVERRULED,
    SEEN_NEXT,
    SWITCH_MODEL,
    THINK_HARDER,
)
from jarvis.agent.content import picture_names
from jarvis.agent.endings import tally
from jarvis.agent.limits import tell_owner
from jarvis.callgate import ApprovedCall, Failed
from jarvis.contract import TEXTS
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.jsonutil import obj
from jarvis.operations import ArgumentError, Result, cut_inert, validate_args
from jarvis.policy import TRUSTED_ORIGINS, Origin, action_hash
from jarvis_host import enginelink
from jarvis_host.enginegiven import EngineGiven, Work

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.operations import Operation
    from jarvis_host.enginerequest import ToolCall

SHOWN: Final = CALLS["shown"]  # the pictures, which the engine shows without names
ANY: Final = 1_000_000  # look-ups of a request without a limit on them
_NOT_LOOK_UPS = frozenset({THINK_HARDER, SWITCH_MODEL, "stay_quiet"})
_STOPPED: Final = Result(CALLS["stopped"], ok=False, category="cancelled")
_NO_MORE_CALLS: Final = Result(TEXTS["request"]["no_more_calls"], ok=False)
_NO_TIME: Final = Result(CALLS["no_time"], ok=False, category="timeout")


class EngineCalls(EngineGiven):
    """Decides each call as `CallGate` does, runs it, and tells the engine what it brought."""

    def _admit_there(self, work: Work, asked: ToolCall) -> Callable[[], None] | None:
        """Decide a call as `CallGate` does. The engine counted it and checked its arguments."""
        turn, hooks = work.turn, work.hooks
        call = self._as_call(asked)
        asked.call = self._shown_id(work, asked) or asked.call
        work.here.append(asked.call)
        if (over := self._over_limits(asked.name, turn, hooks)) is not None:
            asked.outcome = (self._registry.get(asked.name), over)
            return None
        if asked.name == SWITCH_MODEL and (refused := self._no_switch(call, turn)) is not None:
            asked.outcome = (None, refused)
            return None
        ready = self._decided_there(call, hooks, turn)
        if isinstance(ready, Result):
            asked.outcome = (self._registry.get(asked.name), ready)
            return None
        if ready.op.slow:
            self._tell_slow(hooks, turn, ready.op.name)
        asked.outcome = (ready, _STOPPED)  # should the request end before it runs

        def run() -> None:
            asked.outcome = None
            if hooks.cancelled():  # stopped while it was decided or made ready
                asked.outcome = (ready, _STOPPED)
                return
            asked.outcome = (ready, self._checks.run_counted(ready.op, ready.args, ready.digest))

        return run

    def _over_limits(self, name: str, turn: TurnState, hooks: Hooks) -> Result | None:
        """Hold the request to its limits here too, whatever the engine counted (`_admit`)."""
        if hooks.cancelled():
            return _STOPPED
        if name == NO_ACTION:
            return None
        turn.calls += 1
        if turn.calls > self._call_cap(turn):
            self._audit.record("tool_budget", limit=self._limits.max_tool_calls)
            return _NO_MORE_CALLS
        return _NO_TIME if self._clock() - turn.started > turn.limit_s else None

    def _decided_there(
        self, call: dict[str, Any], hooks: Hooks, turn: TurnState
    ) -> Result | ApprovedCall:
        parsed = self._parse_call(call, hooks)
        if isinstance(parsed, Result):
            return parsed
        op, args = parsed
        if (hint := self._not_offered(op, turn)) is not None:  # or switched off since it began
            return hint
        asked_for = action_hash(op.name, args)
        again = self._remembered_read(op, args, asked_for, turn) or self._found_above(
            op, args, asked_for, turn
        )
        if again is not None:
            return again
        turn.seen.add(asked_for)
        serious = self._checks.weighed(op, args, turn)
        if isinstance(serious, Result):
            return serious
        return self._checks.decided(
            (op, args),
            (asked_for, serious),
            turn,
            bound=lambda args, digest: self._show_bound(turn, call, op, args, digest),
            unbound=lambda failed: self._unbind(turn, op, args, asked_for, failed),
        )

    @staticmethod
    def _as_call(asked: ToolCall) -> dict[str, Any]:
        return {"id": asked.call, "function": {"name": asked.name, "arguments": asked.args}}

    @staticmethod
    def _shown_id(work: Work, asked: ToolCall) -> str:
        """Return the model's own name for a call, as the engine showed it before asking for it."""
        same = [row for row in work.shown if row[1:] == (asked.name, asked.args)]
        found = next((row for row in same if row[0] == asked.call), same[0] if same else None)
        found = found or next((row for row in work.shown if row[1] == asked.name), None)
        if found is None:
            return ""
        work.shown.remove(found)
        return found[0]

    def _ran_there(self, work: Work, asked: ToolCall) -> dict[str, object] | None:
        """Note what a call did and return its result, or None when the request is to stop."""
        turn, hooks = work.turn, work.hooks
        result = self._came_of(asked, hooks)
        # Time spent waiting for the owner is theirs.
        waited = turn.request.take_waited() if turn.request is not None else 0.0
        turn.limit_s += waited
        if asked.name == SWITCH_MODEL and result.ok and result.mode:
            result = self._switch(result, hooks, turn)
            if turn.switch:
                return None
        more: dict[str, object] = {"sound": True} if result.sound is not None else {}
        result = self._play(result, hooks, turn)
        if asked.name == THINK_HARDER:
            before = turn.thinking
            result = self._think_harder(turn, result)
            if turn.thinking is not before and turn.thinking is not None:
                result = replace(result, effort=turn.thinking.effort)
        op = self._registry.get(asked.name)
        quick = not turn.thorough
        self._deepen(turn, op if result.ok else None, self._as_call(asked))
        note, result = self._note_there(work, op, result, asked), self._shown_there(result, turn)
        told = self._told_of(asked, op, result, note, turn)
        self._count(turn, op, result, asked)
        if self._goes_nowhere(work, asked, result):
            more["last"] = True
        if wants := self._more(turn, waited, deeper=quick and turn.thorough):
            more["more"] = wants
        if self._may_repeat(self._as_call(asked), turn):
            more["retry"] = True
        return {**told, **({"quiet": QUIET_OVERRULED} if result.quiet else {}), **more}

    def _goes_nowhere(self, work: Work, asked: ToolCall, result: Result) -> bool:
        """Whether too many answers in a row brought no call that is new and went well."""
        turn = work.turn
        key = action_hash(asked.name, asked.args)
        if result.ok and key not in turn.made:
            turn.made.add(key)
            turn.idle = 0
        if turn.idle < self._limits.no_progress_calls or turn.stalled:
            return False
        turn.stalled = True
        self._audit.record("no_progress", calls=turn.idle, steps=work.answers, made=len(turn.made))
        return True

    def _came_of(self, asked: ToolCall, hooks: Hooks) -> Result:
        """Return the result of a call that ran, or of one that was refused."""
        ready, outcome = asked.outcome or (None, None)
        if outcome is None:  # its thread died, which `CallGate` never lets happen
            ready, outcome = None, Result(CALLS["unknown"], ok=False, uncertain=True)
        if isinstance(ready, ApprovedCall):
            return self._finished(ready, outcome, hooks, seconds=asked.seconds)
        return outcome.result if isinstance(outcome, Failed) else outcome

    def _shown_there(self, result: Result, turn: TurnState) -> Result:
        """Think hard over the pictures a result brought: small text in one is easily misread."""
        if self._pictures and brought(result):
            self._look_hard(turn)
            if turn.thinking is not None:
                return replace(result, effort=turn.thinking.effort)
        return result

    def _told_of(
        self, asked: ToolCall, op: Operation | None, result: Result, note: str, turn: TurnState
    ) -> dict[str, object]:
        """Return a result as the engine takes it, noted for the checks to come."""
        call = self._as_call(asked)
        read = asked.read = self._tool_body(turn, call, op, result, note)
        text = result.text
        if brought(result):
            text = f"{text} {SEEN_NEXT if self._pictures else CANT_SEE}"
        if turn.looks:
            note = f"{note}\n{SHOWN.format(names=picture_names(turn.looks))}"
            self._show_looks(turn)
        shown = replace(result, text=text)
        body = self._kept_of(shown, self._limits.tool_text_chars - len(note))
        if result.delivered is not None:
            result.delivered(read)
        if self._transcript is not None:
            self._transcript.tool_result(
                turn.session,
                asked.call,
                asked.name,
                f"{result.text}{note}",
                ok=result.ok,
                origin=result.origin.value,
            )
        paths = self._printed(asked.name, call, body) if result.ok else None
        return {
            **enginelink.told(replace(result, text=body), op, [note.strip()] if note else []),
            **({"paths": sorted(paths)} if paths else {}),
        }

    @staticmethod
    def _kept_of(result: Result, room: int) -> str:
        """Return the start of a result that the model reads, as `wrapped_data` cuts it."""
        if result.origin in TRUSTED_ORIGINS:
            return result.text[: max(0, room)]
        around = len(f'<data origin="{result.origin.value}"></data>')
        return cut_inert(result.text, max(0, room - around))

    def _may_repeat(self, call: Mapping[str, Any], turn: TurnState) -> bool:
        """Whether a call that never ran may be made once more as it is (`TurnState.unbind`)."""
        if call["function"]["name"] == THINK_HARDER:
            return True  # asked again, it says that it thinks that hard already
        op = self._registry.get(call["function"]["name"])
        if op is None:
            return False
        try:
            args = validate_args(op, call["function"]["arguments"])
        except ArgumentError:
            return False
        return action_hash(op.name, args) not in turn.seen

    def _switch(self, result: Result, hooks: Hooks, turn: TurnState) -> Result:
        """Move Jarvis to the mode the call asked for: the request is answered again there."""
        refused = self._modes.switch(result.mode, lambda line: tell_owner(hooks, line))
        if refused:
            return Result(CALLS["not_switched"].format(why=refused, mode=self._mode), ok=False)
        self._switched = True
        turn.switch = result.mode
        return result

    def _note_there(self, work: Work, op: Operation | None, result: Result, asked: ToolCall) -> str:
        """Return Jarvis's own words on a result: its note, its rules, and what was cut."""
        cut = ""
        if work.cut == asked.name:
            work.cut = ""
            cut = self._part_note(asked.name, used=result.ok)
        lines = (result.note, self._essentials(op, result), cut)
        return "".join(f"\n{line}" for line in lines if line)

    def _count(
        self, turn: TurnState, op: Operation | None, result: Result, asked: ToolCall
    ) -> None:
        """Count what a call did toward how the request is remembered and how it ends."""
        if op is None or op.name in _NOT_LOOK_UPS:
            return
        turn.actions.append(f"{op.name} -> {call_outcome(result)}")
        if op.side_effect:
            turn.tried = True
            if turn.request is not None:
                turn.request.note_action()
            turn.uncertain = turn.uncertain or result.uncertain
            turn.spoiled = turn.spoiled or not result.ok
            tally(turn, op.name, result, known=True)
            turn.clean = not turn.spoiled
        elif result.ok:
            turn.lookups += result.origin is Origin.WEB
            if said := asked_args(obj(self._as_call(asked)["function"])):
                turn.looked.append(f"{op.name} {said}")
                del turn.looked[:-MAX_LOOK_UPS_KEPT]

    def _more(self, turn: TurnState, waited: float, *, deeper: bool) -> dict[str, float]:
        """Return how much more the request may do: a thorough one (#120), or only its answer.

        Once a call ran in time, the model gets the time to say how it went. The request's own time
        goes on meanwhile: once that is over, nothing more is lent, so that quick calls end with it.
        The engine has a clock of its own, so it is told of what the call `waited`, too.
        """
        limits = self._limits
        if not deeper:
            left = turn.limit_s - (self._clock() - turn.started)
            wants = (AFTER_ACTION_CALL_S if turn.succeeded else MIN_CALL_S) - left
            if left <= turn.lent_s or wants <= 0:
                return {"seconds": waited} if waited else {}
            turn.limit_s += wants
            turn.lent_s += wants
            return {"seconds": wants + waited}
        deep = limits.thorough_lookups
        return {
            "steps": limits.deeper,
            "calls": limits.deeper,
            "lookups": max(0, deep - limits.max_lookups) if deep else ANY,
            "seconds": max(0, round(limits.thorough_seconds - limits.max_seconds)) + waited,
        }

    def _cut_args(self, work: Work, name: str, arguments: str) -> dict[str, Any] | None:
        op = self._registry.get(name)
        kept = op.cut_args(arguments) if op is not None and op.cut_args is not None else None
        if kept is not None:
            work.cut = name
            self._audit.record("call_cut", op=name[:MAX_AUDIT_TEXT], kept=True)
        return kept


def brought(result: Result) -> bool:
    """Whether a result holds pictures."""
    return result.look is not None or bool(result.looks)

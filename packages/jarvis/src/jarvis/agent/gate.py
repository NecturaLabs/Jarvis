"""The `Agent` layer every tool call passes before it runs: policy, limits and audit."""

import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jarvis import contract, wording
from jarvis.agent.constants import (
    NO_ACTION,
    SWITCH_MODEL,
)
from jarvis.agent.hooks import CallShown, Hooks
from jarvis.agent.turn import (
    FOUND_ABOVE,
    REMEMBERED,
    REPEATED,
    TurnState,
    found_above,
)
from jarvis.agent.words import AgentWords
from jarvis.callgate import ApprovedCall, CallGate, Failed
from jarvis.contract import TEXTS
from jarvis.failures import MAX_AUDIT_TEXT, audit_args
from jarvis.jsonutil import obj
from jarvis.logline import event
from jarvis.operations import (
    ArgumentError,
    Result,
    validate_args,
)
from jarvis.policy import action_hash, decide
from jarvis.redact import BOUND, untyped
from jarvis.toolgroups import CORE_NAME

if TYPE_CHECKING:
    from jarvis.operations import Operation, Request

log = logging.getLogger(__name__)

_NO_SUCH_TOOL: str = TEXTS["request"]["no_such_tool"]


def _clamped(op: Operation, asked: object, args: dict[str, Any]) -> dict[str, list[object]]:
    """Return each amount `validate_args` moved to the end of its range: name, [asked, used]."""
    if not op.clamped or not isinstance(asked, dict):
        return {}
    given = cast("dict[str, object]", asked)
    return {
        key: [given[key], args[key]]
        for key in sorted(op.clamped)
        if key in given and key in args and given[key] != args[key]
    }


class AgentGate(AgentWords):
    """The checks every tool call passes before it runs."""

    @property
    def _checks(self) -> CallGate:
        """What may run at all, by the owner's settings and by who asked."""
        registry = self._registry
        rust = (registry.beside, registry.decides)
        return CallGate(self._audit, self._overrides, self._actions, registry.web_root, *rust)

    def outside_refused(
        self, op: Operation, args: dict[str, Any], request: Request | None
    ) -> Result | None:
        """Refuse a side effect that outside text steered (`CallGate.outside_refused`)."""
        return self._checks.outside_refused(op, args, request)

    def _asked_groups(self, call: dict[str, Any]) -> list[str]:
        """Return the groups a `use_tools` call names, as far as its arguments can be read."""
        try:
            args = self._arguments(obj(call.get("function")))
        except ValueError, TypeError, RecursionError:
            return []
        groups: object = obj(args).get("groups")
        if not isinstance(groups, list):
            return []
        return [g for g in cast("list[object]", groups) if isinstance(g, str)]

    def _unoffered(self, op: Operation, turn: TurnState) -> bool:
        """Whether `op` is a tool the model was not offered in its last call.

        One whose `offered` says no now is never offered.
        Routed, a tool runs when its group is core or was loaded before the model call that wrote
        the call. A plain command matched in code (`_shortcut`) is the owner's own and never
        refused for its group.
        """
        return (op.offered is not None and not op.offered()) or self._routed_away(op, turn)

    def _routed_away(self, op: Operation, turn: TurnState) -> bool:
        """Whether routing kept `op`'s group from the model's last call (see `_unoffered`)."""
        if not self._routed or turn.plain:
            return False
        group = self._registry.group_for(op.name)
        return group != CORE_NAME and group not in turn.offered

    def _made_before(
        self, op: Operation, args: dict[str, Any], asked_for: str, turn: TurnState
    ) -> Result | None:
        """Return what to say of a call made before, in this request or a remembered one."""
        if (pointed := self._remembered_read(op, args, asked_for, turn)) is not None:
            return pointed
        if (pointed := self._found_above(op, args, asked_for, turn)) is not None:
            return pointed
        # A reply call changes nothing, so saying it again is an answer, not a loop; an action
        # may be made again once another action ran since, as what it acts on may have changed.
        again = op.side_effect and turn.acted > turn.acted_by.get(asked_for, turn.acted)
        if asked_for in turn.seen and op.refresh:
            again = op.refresh(args)
        if asked_for in turn.stale and turn.request:
            path, seen = turn.stale[asked_for]
            again = turn.request.inspections.get(path) != seen
            if again and self._registry.web_root:
                del turn.stale[asked_for]
        if asked_for in turn.seen and op.name != NO_ACTION and not again:
            self._audit.record("tool_repeated", op=op.name, args=audit_args(op, args))
            return REPEATED
        return None

    def _remembered_read(
        self, op: Operation, args: dict[str, Any], asked_for: str, turn: TurnState
    ) -> Result | None:
        """Point the model to a result it remembers instead of making that exact call again.

        Only a call whose operation says its result stays true (`Operation.kept`), made by an
        earlier request whose work the conversation remembers (`TurnState.kept`), and only the
        first time in a request: made again, it runs (the owner may want a fresh look).
        """
        if op.kept is None or asked_for not in turn.kept or asked_for in turn.reminded:
            return None
        if not op.kept(args):
            return None
        turn.reminded.add(asked_for)
        self._audit.record("tool_remembered", op=op.name, args=audit_args(op, args))
        return REMEMBERED

    def _found_above(
        self, op: Operation, args: dict[str, Any], asked_for: str, turn: TurnState
    ) -> Result | None:
        """Point a search of other conversations to this one's results when they hold its words.

        Only for an operation that names the words it looks for (`Operation.looks_for`), when
        every one is in the results the remembered conversation keeps (`TurnState.kept_words`),
        and only the first time in a request: made again, it runs (the owner meant another talk).
        """
        if op.looks_for is None or asked_for in turn.reminded:
            return None
        if not found_above(op.looks_for(args), turn.kept_words):
            return None
        turn.reminded.add(asked_for)
        self._audit.record("tool_found_above", op=op.name, args=audit_args(op, args))
        return FOUND_ABOVE

    def _not_offered(self, op: Operation, turn: TurnState) -> Result | None:
        """Return what to tell the model for a call to a tool it was not offered, else None.

        Such a call is not run, and the model is told how to get the tool.
        """
        if not self._unoffered(op, turn):
            return None
        group = self._registry.group_for(op.name)
        self._audit.record("tool_not_offered", op=op.name, group=group or "none")
        if group is None or (op.offered is not None and not op.offered()):
            return Result(_NO_SUCH_TOOL, ok=False)
        return Result(
            f"Not run: {op.name} is in the {group} group, which you were not offered yet. Call "
            f'use_tools with groups ["{group}"] (with any other group the request needs), then '
            "call it again in your next reply.",
            ok=False,
        )

    def _offers_switch(self) -> bool:
        return self._registry.get(SWITCH_MODEL) is not None

    def _no_switch(self, call: dict[str, Any], turn: TurnState) -> Result | None:
        """Return why a `switch_model` call is not even decided, or None when it may be."""
        try:
            to = str(obj(self._arguments(obj(call.get("function")))).get("mode", ""))
        except ValueError, RecursionError:
            to = ""  # the arguments are refused where every call's are
        if (turn.foreign and not (turn.request and turn.request.delegated)) or (
            turn.request is not None and turn.request.scheduled
        ):
            # A scheduled request runs with nobody there to be told or to wait for the model.
            return Result(f"Refused: {contract.SERVICES['said']['switch_not_owner']}", ok=False)
        if self._switched or to == self._mode:
            return Result(f"You are in {self._mode} mode now; go on with the request.")
        if turn.tried:
            return Result(
                "An action of this request was already tried, so it finishes in this mode. "
                "Finish it, and say the owner can ask for the switch in their next request.",
                ok=False,
            )
        blind = self._shared_pictures and to in {"normal", "coding"}
        if blind and not self._modes.setup(to).pictures:
            return Result(
                f"Refused: the model of {to} mode cannot see the picture this request came "
                "with. Go on in this mode.",
                ok=False,
            )
        return None

    def _guarded(self, call: dict[str, Any], hooks: Hooks, turn: TurnState) -> Result:
        """Run one call unless the request is over its limits or Jarvis is stopping."""
        item = self._admit(call, hooks, turn)
        if isinstance(item, Result):
            return item
        if hooks.cancelled():  # stopped after admission, before the action started
            return self._finished(
                item,
                Result("Stopped: Jarvis is shutting down.", ok=False, category="cancelled"),
                hooks,
            )
        if item.op.slow:
            self._tell_slow(hooks, turn, item.op.name)
        began = time.monotonic()
        outcome = self._checks.run_counted(item.op, item.args, item.digest)
        seconds = time.monotonic() - began
        if turn.request is not None:
            turn.limit_s += turn.request.take_waited()  # time spent waiting for the owner is theirs
        if (
            self._registry.web_root
            and turn.request
            and isinstance(outcome, Failed)
            and outcome.result.category == "stale"
            and item.op.name == "write_file"
        ):
            path = str(item.args["path"])
            turn.stale[turn.asked[id(call)]] = (path, turn.request.inspections.get(path))
        return self._finished(item, outcome, hooks, seconds=seconds)

    @staticmethod
    def _tell_slow(hooks: Hooks, turn: TurnState, name: str) -> None:
        """Tell the front end a slow call starts, once a step, unless the model's line told it."""
        if not turn.told:
            turn.told = True
            hooks.started_slow(name)

    def _call_cap(self, turn: TurnState) -> int:
        """Return how many tool calls the request may make (`Limits.deeper` when thorough)."""
        deeper = self._limits.deeper if turn.thorough else 0
        return self._limits.max_tool_calls + turn.earned + deeper

    def _web_outcome(
        self, name: str, result: Result, action: str = "", *, cut: bool = False
    ) -> None:
        """One terminal classification, separate from all status and detail messages."""
        category = result.category
        if result is REPEATED:
            category = "repeat"
        elif result.uncertain:
            category = "uncertain"
        elif result.source and not result.ok:
            category = "target"
        elif result.ok and (cut or result.truncated):
            category = "cutoff"
        if not category:
            category = "ok" if result.ok else "failed" if result.dispatched else "denied"
        self._audit.record(
            "tool_outcome",
            op=name if self._registry.get(name) else "other",
            action=action,
            outcome=category,
            exit_code=result.exit_code,
        )

    def _admit(self, call: dict[str, Any], hooks: Hooks, turn: TurnState) -> Result | ApprovedCall:
        """Decide one call, unless the request is over its limits or Jarvis is stopping.

        Returns what to report for a call that may not run, or the call ready to run. The reply
        call is the answer, not an action: the cap on actions and the time do not refuse it, or a
        request that used them up would end with no answer, though the policy still decides it.
        """
        if hooks.cancelled():
            return Result("Stopped: Jarvis is shutting down.", ok=False, category="cancelled")
        name = str(obj(call.get("function")).get("name"))
        if name == NO_ACTION:
            return self._decided(call, hooks, turn)
        turn.calls += 1
        if turn.calls > self._call_cap(turn):
            self._audit.record("tool_budget", limit=self._limits.max_tool_calls)
            return Result(TEXTS["request"]["no_more_calls"], ok=False)
        if self._clock() - turn.started > turn.limit_s:
            return Result(
                "Not run: this request ran out of time. Report unfinished work.",
                ok=False,
                category="timeout",
            )
        return self._decided(call, hooks, turn)

    def _unique(self, calls: list[dict[str, Any]], *, only_answer: bool) -> list[dict[str, Any]]:
        """Drop exact copies of a call within one reply (the model sometimes sends ten at once).

        Copies that differ only in the agent's own arguments (`Operation.agent_args`) are copies.
        """
        unique: list[dict[str, Any]] = []
        keys: set[str] = set()
        for number, call in enumerate(calls):
            function = obj(call.get("function"))
            op = self._registry.get(str(function.get("name", "")))
            theirs = op.agent_args() if op is not None else frozenset[str]()
            try:
                raw = self._arguments(function)
                fields = obj(raw)  # a call is the same whatever line it carries
                args = (
                    {k: v for k, v in fields.items() if k not in theirs}
                    if theirs and isinstance(raw, dict)
                    else raw
                )
                key = json.dumps([function.get("name"), args], sort_keys=True, default=str)
            except ValueError, TypeError, RecursionError:
                key = f"unreadable {number}"
            if key not in keys:
                keys.add(key)
                unique.append(call)
            elif self._registry.web_root:
                self._web_outcome(str(function.get("name", "")), REPEATED)
        if len(unique) < len(calls):
            self._audit.record("tool_duplicates_dropped", dropped=len(calls) - len(unique))
        return self._answer_only(unique) if only_answer else unique

    def _answer_only(self, unique: list[dict[str, Any]]) -> list[dict[str, Any]]:
        reply = [c for c in unique if str(obj(c.get("function")).get("name")) == NO_ACTION][:1]
        for call in unique:
            if reply and call is reply[0]:
                continue
            name = str(obj(call.get("function")).get("name", ""))
            refused = Result(
                "No more tools available for this request.", ok=False, category="blocked"
            )
            if self._registry.web_root:
                self._web_outcome(name, refused)
        return reply

    def _parse_call(
        self, call: dict[str, Any], hooks: Hooks
    ) -> tuple[Operation, dict[str, Any]] | Result:
        """Return the call's operation and checked arguments, or the result of one refused.

        A call whose arguments do not fit is shown as the model wrote it (`Hooks.call_shown`,
        with no digest, as its `tool_rejected` event has none), so a front end that shows the
        work can say which arguments were wrong.
        """
        function = obj(call.get("function"))
        name = str(function.get("name", ""))
        op = self._registry.get(name)
        if op is None:
            reason = decide(None, name, self._overrides).reason
            self._audit.record(
                "tool_denied",
                op=name[:MAX_AUDIT_TEXT],
                reason=reason,
                **({"unavailable": True} if self._registry.web_root else {}),
            )
            return Result(_NO_SUCH_TOOL, ok=False)
        asked: object = None
        try:
            asked = self._arguments(function)
            args = validate_args(op, asked)
        except ArgumentError as exc:
            if hooks.call_shown is not None and isinstance(asked, dict):
                hooks.call_shown(CallShown(name, untyped(name, cast("dict[str, Any]", asked)), ""))
            self._audit.record("tool_rejected", op=name, reason=str(exc))
            return Result(
                wording.line(wording.NOT_RUN, str(exc), "Fix the arguments and call it again."),
                category="invalid",
                ok=False,
            )
        except ValueError, TypeError, RecursionError:
            self._audit.record("tool_rejected", op=name, reason="arguments are not JSON")
            return Result(
                "Not run: the arguments were not valid JSON. Call it again with valid JSON.",
                category="invalid",
                ok=False,
            )
        moved = _clamped(op, asked, args)
        if moved:
            self._audit.record("tool_clamped", op=name, args=moved)
        return op, args

    def _show_bound(
        self,
        turn: TurnState,
        call: dict[str, Any],
        op: Operation,
        args: dict[str, Any],
        digest: str,
    ) -> None:
        if self._registry.web_root:
            turn.web_actions[id(call)] = digest
        if turn.hooks and turn.hooks.call_shown is not None:
            args = args if BOUND in args else untyped(op.name, args)
            turn.hooks.call_shown(CallShown(op.name, args, digest))

    def _unbind(
        self, turn: TurnState, op: Operation, args: dict[str, Any], asked_for: str, failure: Failed
    ) -> None:
        if (
            self._registry.web_root
            and failure.result.category == "stale"
            and op.name == "write_file"
            and turn.request
        ):
            path = str(Path(self._registry.web_root) / args["path"])
            turn.stale[asked_for] = (path, turn.request.inspections.get(path))
        else:
            # A failed preparation gets one retry. A nudge decides its own limit.
            turn.unbind(asked_for, nudge=failure.nudge)

    def _decided(
        self, call: dict[str, Any], hooks: Hooks, turn: TurnState
    ) -> Result | ApprovedCall:
        """Decide one call as the policy says; nothing asks the owner (ADR 0041).

        Returns what to report for a call that may not run (switched off, heard in PC audio
        without the owner's grant, over the cap, failed to prepare), or the call ready to run,
        with its arguments bound and audited.
        """
        screened = self._screened(call, turn, hooks)
        if isinstance(screened, Result):
            return screened
        op, args, asked_for, serious = screened
        return self._checks.decided(
            (op, args),
            (asked_for, serious),
            turn,
            bound=lambda args, digest: self._show_bound(turn, call, op, args, digest),
            unbound=lambda failed: self._unbind(turn, op, args, asked_for, failed),
        )

    def _screened(
        self, call: dict[str, Any], turn: TurnState, hooks: Hooks
    ) -> Result | tuple[Operation, dict[str, Any], str, str]:
        """Parse one call and refuse it before the policy when it may not be weighed at all.

        Returns what to report (unknown, malformed, not offered, repeated, or serious and heard
        in PC audio), or the operation, its arguments, the call's hash and why it is serious.
        """
        parsed = self._parse_call(call, hooks)
        if isinstance(parsed, Result):
            return parsed
        op, args = parsed
        if (hint := self._not_offered(op, turn)) is not None:
            turn.hidden.add(id(call))
            return hint
        if self._registry.web_root and op.name == "read_skill" and args.get("part") == 1:
            # Page one and the reader default are the same validated request.
            args = {key: value for key, value in args.items() if key != "part"}
        asked_for = action_hash(op.name, args)
        if (again := self._made_before(op, args, asked_for, turn)) is not None:
            return again
        turn.seen.add(asked_for)
        if not op.side_effect:
            turn.reads.add(asked_for)
            turn.looking[id(call)] = asked_for
        else:
            turn.acted_by[asked_for] = turn.acted  # one more once it ran (`_note_tried`)
            turn.asked[id(call)] = asked_for
        serious = self._checks.weighed(op, args, turn)
        return serious if isinstance(serious, Result) else (op, args, asked_for, serious)

    def _finished(
        self,
        item: ApprovedCall,
        outcome: Result | Failed,
        hooks: Hooks,
        *,
        seconds: float | None = None,
    ) -> Result:
        """Audit what a call that ran returned, and give the result to report for it.

        `seconds` is how long it ran, for a front end that shows the work.
        """
        ran = outcome.result if isinstance(outcome, Failed) else outcome
        event(
            log,
            "tool.call.ended",
            "A tool call ended",
            tool=item.op.name,
            outcome="ok" if ran.ok else "failed",
            duration_ms=None if seconds is None else round(seconds * 1000),
            chars=len(ran.text),
        )
        if hooks.call_shown is not None:
            hooks.call_shown(
                CallShown(
                    item.op.name,
                    item.args,
                    item.digest,
                    ran.text,
                    ran.ok,
                    seconds,
                )
            )
        if isinstance(outcome, Failed):
            return outcome.result
        result, op, digest = outcome, item.op, item.digest
        if self._registry.web_root:
            result = replace(result, dispatched=True)
        self._checks.record(op, digest, result)
        return result

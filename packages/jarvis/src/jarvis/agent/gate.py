"""The `Agent` layer every tool call passes before it runs: policy, limits and audit."""

import hashlib
import json
import logging
import time
import uuid
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jarvis import paths, wording
from jarvis.agent.constants import (
    BY_EFFECT,
    HEARD_NEVER_CHANGES,
    HEARD_READS_BARE,
    INSPECTION_TOOLS,
    MAX_AUDIT_TEXT,
    NO_ACTION,
    PATH_ARG,
    SANDBOX_CALLER_READS,
    SANDBOX_NEVER,
    SANDBOX_PLAYBACK,
    SWITCH_MODEL,
)
from jarvis.agent.content import uncertain_note
from jarvis.agent.hooks import CallShown, Hooks, audit_args, blocked_action
from jarvis.agent.turn import (
    FOUND_ABOVE,
    REMEMBERED,
    REPEATED,
    ApprovedCall,
    TurnState,
    found_above,
)
from jarvis.agent.words import AgentWords
from jarvis.grounding import (
    listed,
    owned,
    owns_effect,
    repeats,
    taken_from,
    word_from,
    workspace_source,
)
from jarvis.jsonutil import obj
from jarvis.operations import (
    ArgumentError,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Result,
    UncertainOutcomeError,
    contained_call,
    validate_args,
)
from jarvis.policy import TRUSTED_ORIGINS, Origin, Verdict, action_hash, decide
from jarvis.redact import redact
from jarvis.toolgroups import CORE_NAME

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.operations import Operation, Request

log = logging.getLogger(__name__)

_NO_SUCH_TOOL = "Not run: there is no tool with that name. Use one of the tools offered."
_VOLUME_HEARD = Result(
    "Refused: the volume is the owner's alone to change, and this request was heard in PC audio. "
    "Say so in a few words.",
    ok=False,
)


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


def _span(seconds: float) -> str:
    """Return a stretch of time as it is said: "10 minutes", "45 seconds"."""
    minute = 60
    if seconds >= minute:
        count = round(seconds / minute)
        return f"{count} minute{'' if count == 1 else 's'}"
    count = round(seconds)
    return f"{count} second{'' if count == 1 else 's'}"


@dataclass(frozen=True, slots=True)
class _Failed:
    """An operation step that did not finish, as the result to report for it.

    `nudge` says it was only a nudge (`OperationNudgeError`): the call may be made again.
    """

    result: Result
    nudge: bool = False


_SWITCHED_OFF = Result(
    "Refused: the owner's boundaries do not allow this. Tell the owner it is switched off in "
    "their settings.",
    ok=False,
    spoken="That one is switched off in your settings.",
)
_SERIOUS_OVERLAP = Result(
    "Refused: this can be done only on the owner's own request, and PC audio played just before "
    "this one, so it may have been a caller's voice from the speakers. Say so, and that the owner "
    "can ask again once the PC is quiet, or in the chat window.",
    ok=False,
    spoken="Your PC was playing audio just then, so I can't be sure that was you. Ask again once "
    "it's quiet.",
)
_SERIOUS_SCHEDULED = Result(
    "Refused: a scheduled request cannot do this, since nobody is there to be sure it is wanted. "
    "Say what was not done, and that the owner can ask for it themselves.",
    ok=False,
    spoken="A scheduled request can't do that; ask me yourself.",
)
_SERIOUS_HEARD = Result(
    "Refused: only the owner's own request can do this, and this request was heard in PC audio. "
    "Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)
# Where outside text came from, as it is said ("That came from a web page"); an origin not here
# is "outside text".
_SOURCES = {
    Origin.WEB.value: "a web page",
    Origin.FILE.value: "a file",
    Origin.SHELL.value: "a command's output",
    Origin.PROCESS.value: "a program or window name",
    Origin.PICTURE.value: "a picture",
    Origin.PC_AUDIO.value: "PC audio",
    Origin.SPOTIFY.value: "Spotify",
    Origin.TRANSCRIPT.value: "an earlier session",
    Origin.OS_SKILL.value: "a guide",
    Origin.PLUGIN_SKILL.value: "a plugin's skill",
}
NOT_GROUNDED = "not grounded in the owner's words"
AFTER_OUTSIDE = "after outside text"


def _schedules_action(op: Operation, args: dict[str, Any]) -> bool:
    """Whether a call sets a request Jarvis carries out later (`do`), not a reminder it says."""
    return op.name == "schedule_add" and args.get("action") == "do"


def _schedule_refused(origin: str) -> Result:
    """Return the refusal of a request for later not in the owner's words (ADR 0042)."""
    source = _SOURCES.get(origin, "outside text")
    return Result(
        wording.line(
            wording.REFUSED,
            "this request to carry out later is not in the owner's own words, and text that came "
            f"from {source} is in this request",
            "Say that, and that the owner can ask for it in their own words.",
        ),
        ok=False,
        spoken=f"That isn't in your words, and text from {source} came in, so I won't set it. "
        "Ask me in your own words.",
    )


def _came_from(origin: str, *, target: bool, web: bool = False) -> Result:
    """Return the refusal of a call that outside text of `origin` steered (ADR 0042).

    With `target` what the call acts on was in that text; else it is an effect (power, a volume
    level) the owner's request did not run before the text came in. A statement, never a question.
    """
    source = _SOURCES.get(origin, "outside text")
    if web:
        return Result(
            "Refused: the requested target or effect came from outside data.",
            ok=False,
            source=origin,
            category="target",
            reason="outside_target" if target else "outside_effect",
        )
    what = "what this call acts on" if target else "this effect"
    return Result(
        wording.line(
            wording.REFUSED,
            f"{what} came from {source} this request read, not from the owner's own words",
            "Say that, and that the owner can say it themselves if they want it.",
        ),
        ok=False,
        source=origin,
        reason="outside_target" if target else "outside_effect",
        spoken=f"That came from {source}, not from you; say it yourself if you want it.",
    )


_SANDBOX_NEVER = Result(
    "Refused: this is not available in the sandbox. Say so in a few words.", ok=False
)
_SANDBOX_CALLER = Result(
    "Refused: PC audio can use only what stays inside the sandbox, and this tool reaches the PC. "
    "Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)
_PRIVATE_OUT = Result(
    "Refused: this request read private text from the PC, and what a caller heard in PC audio "
    "asked for may not go into a search that leaves the PC. Say that, and that the owner can "
    "ask in their own words.",
    ok=False,
    spoken="That would send something private off this PC, so I won't search for it.",
)
_HEARD_UNGRANTED = Result(
    "Refused: the owner has not let requests heard in PC audio act, and this one was heard "
    "there. Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)


class AgentGate(AgentWords):
    """The checks every tool call passes before it runs."""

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

        One whose `offered` says no now (`chat_hand_off` without a chat window) is never offered.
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
        if self._registry.unrestricted_local(op.name):
            return None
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
        if asked_for in turn.denied:
            target, previous = turn.denied[asked_for]
            request = turn.request
            again = bool(request and target and target in request.words and target not in previous)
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
        if self._registry.web_root and op.name == "run_command":
            return Result(
                "Bash did not start. The workspace decision still applies.",
                ok=False,
                category="scope",
            )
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
            return Result("Refused: only the owner's own request switches the model.", ok=False)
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
        item = self._admitted(call, hooks, turn)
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
        outcome = self._run_counted(item.op, item.args, item.digest)
        seconds = time.monotonic() - began
        if turn.request is not None:
            turn.limit_s += turn.request.take_waited()  # time spent waiting for the owner is theirs
        if (
            self._registry.web_root
            and turn.request
            and isinstance(outcome, _Failed)
            and outcome.result.category == "stale"
            and item.op.name == "write_file"
        ):
            path = str(item.args["path"])
            turn.stale[turn.asked[id(call)]] = (path, turn.request.inspections.get(path))
        if self._registry.client and turn.request:
            result = outcome.result if isinstance(outcome, _Failed) else outcome
            self._retry_state(item, result, turn)
        return self._finished(item, outcome, hooks, seconds=seconds)

    @staticmethod
    def _retry_state(item: ApprovedCall, result: Result, turn: TurnState) -> None:
        request = turn.request
        if not request:
            return
        key = item.digest
        if (
            result.uncertain
            or result.category == "denied"
            or (item.op.name == "write_file" and result.category == "blocked")
        ):
            request.blocked.add(item.op.name)
            turn.denied[key] = ("", "")
        elif result.category == "stale" and item.op.name.startswith(("workspace_", "artifact_")):
            turn.seen.difference_update(turn.reads | {key})
            turn.reads.clear()
        elif result.category == "stale" and item.op.name in {"read_file", "list_files"}:
            path = Path(item.args.get("path", ".")).as_posix()
            if item.op.name == "read_file":
                request.inspections.pop(path, None)
            turn.seen.difference_update(turn.pages.pop(path, set()))
        elif result.category == "stale" and item.op.name == "write_file":
            path = Path(item.args["path"]).as_posix()
            turn.stale[key] = (path, request.inspections.get(path))
            turn.seen.difference_update(turn.reads)
            turn.reads.clear()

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

    def _terminal(
        self, name: str, result: Result, hooks: Hooks, began: float, *, admitted: bool = False
    ) -> None:
        """Log one bounded terminal receipt per client attempt, even before dispatch."""
        op = name if self._registry.get(name) else "other"
        category = "repeated" if result is REPEATED else result.category
        if result.uncertain:
            category = "uncertain"
        if not category:
            category = ("ok" if result.ok else "failed") if admitted else "denied"
        launch_failed = result.reason == "launch_failed"
        started = result.dispatched or (
            admitted
            and not launch_failed
            and category
            not in {
                "denied",
                "stale",
                "ambiguous",
                "invalid",
                "cancelled",
                "blocked",
            }
        )
        elapsed = max(0.0, time.monotonic() - began)
        place = (
            "remote"
            if op.startswith(("workspace_", "artifact_", "spotify_", "web_", "reddit_"))
            else "local"
        )
        self._audit.record(
            "tool_outcome",
            version=1,
            attempt=uuid.uuid4().hex,
            op=op,
            environment=place,
            phase="run" if started else "gate",
            source=result.source or result.origin.value,
            reason=result.reason or result.category or category,
            mode=result.command_mode,
            changes=result.changes,
            incomplete=result.incomplete,
            authorization="allowed" if started or launch_failed else "withheld",
            started=started,
            outcome=category,
            exit_code=result.exit_code,
            certain=not result.uncertain,
            elapsed_ms=round(elapsed * 1000),
            truncated=result.truncated,
        )
        if not admitted and hooks.call_shown:
            safe = {"mode": result.command_mode} if op == "run_command" else {}
            hooks.call_shown(
                CallShown(
                    op,
                    safe,
                    "",
                    result.text,
                    ok=False,
                    seconds=elapsed,
                    reason=result.reason or category,
                    source=result.source,
                )
            )

    def _admitted(
        self, call: dict[str, Any], hooks: Hooks, turn: TurnState
    ) -> Result | ApprovedCall:
        began = time.monotonic()
        item = self._admit(call, hooks, turn)
        if not self._registry.client:
            return item
        if isinstance(item, ApprovedCall):
            if hooks.call_shown and not item.op.side_effect:
                hooks.call_shown(CallShown(item.op.name, item.args, item.digest))
            return replace(item, began=began)
        name = str(obj(call.get("function")).get("name", ""))
        if item.reason in {"outside_target", "outside_effect"}:
            text = blocked_action(item.reason, item.source)
            item = replace(
                item,
                text=text,
                spoken=text,
                note="Do not retry or redirect this action. Continue independent work.",
            )
        self._terminal(name, item, hooks, began)
        if item is not REPEATED and (key := turn.asked.get(id(call))) and turn.request:
            target = ""
            if item.source:
                args = obj(self._arguments(obj(call.get("function"))))
                target = str(args.get("path") or args.get("command") or "")
                turn.request.blocked.add(name)
            turn.denied[key] = (target, turn.request.words)
        return item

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
        local = self._registry.unrestricted_local(name)
        if not local:
            turn.calls += 1
        if not self._registry.local_cli and not local and turn.calls > self._call_cap(turn):
            turn.failed = turn.failed or turn.client
            self._audit.record("tool_budget", limit=self._limits.max_tool_calls)
            return Result(
                "Not run: this request already took as many actions as one may. "
                "Report unfinished work.",
                ok=False,
                reason="tool_budget",
            )
        if self._clock() - turn.started > turn.limit_s:
            return Result(
                "Not run: this request ran out of time. Report unfinished work.",
                ok=False,
                category="timeout",
            )
        if turn.inspection_only and name not in INSPECTION_TOOLS:
            return Result(
                "Only independent file inspection remains after the skipped check.",
                ok=False,
                category="blocked",
            )
        return self._decided(call, hooks, turn)

    def _unique(
        self, calls: list[dict[str, Any]], hooks: Hooks, *, only_answer: bool
    ) -> list[dict[str, Any]]:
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
            elif self._registry.client:
                self._terminal(str(function.get("name", "")), REPEATED, hooks, time.monotonic())
        if len(unique) < len(calls):
            self._audit.record("tool_duplicates_dropped", dropped=len(calls) - len(unique))
        return self._answer_only(unique, hooks) if only_answer else unique

    def _answer_only(self, unique: list[dict[str, Any]], hooks: Hooks) -> list[dict[str, Any]]:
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
            elif self._registry.client:
                self._terminal(name, refused, hooks, time.monotonic())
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
            if (
                not self._registry.client
                and hooks.call_shown is not None
                and isinstance(asked, dict)
            ):
                hooks.call_shown(CallShown(name, cast("dict[str, Any]", asked), ""))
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
        if turn.hooks and turn.hooks.call_shown is not None and not self._registry.client:
            turn.hooks.call_shown(CallShown(op.name, args, digest))

    def _unbind(
        self, turn: TurnState, op: Operation, args: dict[str, Any], asked_for: str, failure: _Failed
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
        said = dict(args)  # as the model called it, before `prepare` binds more into it
        decision = decide(op, op.name, self._overrides)
        acts = op.side_effect and not (op.name in HEARD_READS_BARE and not args)
        if decision.verdict is Verdict.RUN and acts and self._ungranted(op, turn):
            # A caller heard in PC audio may look things up, never act, unless the owner granted
            # PC audio their authority (ADR 0031).
            self._audit.record("tool_denied", op=op.name, reason="heard without the owner's grant")
            return _HEARD_UNGRANTED
        if decision.verdict is Verdict.RUN and (refused := self._sandbox_refused(op, turn)):
            return refused  # read-only or granted: the sandbox lets PC audio use only its own
        if op.sends_out and turn.private and self._caller_without_authority(turn):
            # What a caller asked for may not carry the owner's files or command output off the PC.
            self._audit.record("tool_denied", op=op.name, reason="private text, heard in PC audio")
            return _PRIVATE_OUT
        stopped = _SWITCHED_OFF if decision.verdict is Verdict.DENY else None
        if stopped is None and (refused := self._outside_refused(op, args, turn)) is not None:
            return refused  # after the grant and the switch, which are the owner's own say
        if stopped is None and op.prepare is not None:
            with self._contained_scope(op):
                bound = self._attempt(op.prepare, op, args, asked_for)
            if isinstance(bound, _Failed):
                stopped = bound.result
                self._unbind(turn, op, args, asked_for, bound)
            else:
                args = bound
        digest = action_hash(op.name, args)
        self._show_bound(turn, call, op, args, digest)
        self._audit.record(
            "tool_call",
            op=op.name,
            args=audit_args(op, args),
            action=digest,
            verdict=decision.verdict.value,
            reason=decision.reason,
            **({"not_run": True} if stopped is not None else {}),
            **({"serious": serious} if serious else {}),
            **({"contained": True} if turn.foreign and self._grants_contained(op) else {}),
        )
        held = stopped or self._over_limit(op, digest)
        if held is None and turn.request is not None and op.side_effect:
            turn.request.ran(op.name, said)  # before outside text: the owner's request asked
        return held or ApprovedCall(op, args, digest)

    @staticmethod
    def _grants_contained(op: Operation) -> bool:
        """Whether `op` is a contained operation in the sandbox (ADR 0043)."""
        return op.contained and paths.profile() == paths.SANDBOX

    def _contained_scope(self, op: Operation) -> AbstractContextManager[None]:
        """Return the scope `op`'s `prepare` and `run` go in: the sandbox's, for a contained one."""
        return contained_call() if self._grants_contained(op) else nullcontext()

    @staticmethod
    def _caller_without_authority(turn: TurnState) -> bool:
        """Whether the request was heard in PC audio with no live grant of the owner's authority.

        In the sandbox a grant counts for nothing: it opens no more than the contained
        operations (`_sandbox_refused`).
        """
        delegated = turn.request is not None and turn.request.delegated
        return turn.foreign and not (delegated and paths.profile() == paths.LIVE)

    def _sandbox_refused(self, op: Operation, turn: TurnState) -> Result | None:
        """Refuse a call of a caller heard in PC audio to what is not the sandbox's (ADR 0043).

        In the sandbox a request heard in PC audio, granted or not, may use only the contained
        operations and `SANDBOX_CALLER_READS`: read-only or not, nothing else reaches the PC's
        files, windows or programs. That is no question of a side effect or of a grant.
        """
        if paths.profile() == paths.SANDBOX and op.name in SANDBOX_NEVER:
            self._audit.record("tool_denied", op=op.name, reason="not available in the sandbox")
            return _SANDBOX_NEVER
        if (
            paths.profile() != paths.SANDBOX
            or not turn.foreign
            or op.contained
            or op.name in SANDBOX_CALLER_READS
            or op.name in SANDBOX_PLAYBACK
        ):
            return None
        self._audit.record(
            "tool_denied", op=op.name, reason="not available to PC audio in the sandbox"
        )
        return _SANDBOX_CALLER

    def _ungranted(self, op: Operation, turn: TurnState) -> bool:
        """Whether the request was heard in PC audio, and the owner has not granted PC audio.

        In the sandbox, a contained operation counts as granted: that is the one difference
        from live (ADR 0043), and `contained_call` lets the operation act on it. So does Spotify
        playback there (`SANDBOX_PLAYBACK`, the owner's choice): never its volume.
        """
        if self._grants_contained(op):
            return False
        if op.name in SANDBOX_PLAYBACK and paths.profile() == paths.SANDBOX:
            return False
        return turn.foreign and not (turn.request is not None and turn.request.delegated)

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
            if turn.client and op.name in {"read_file", "list_files"}:
                path = Path(args.get("path", ".")).as_posix()
                turn.pages.setdefault(path, set()).add(asked_for)
        else:
            turn.acted_by[asked_for] = turn.acted  # one more once it ran (`_note_tried`)
            turn.asked[id(call)] = asked_for
        if turn.foreign and op.name in HEARD_NEVER_CHANGES and args:
            self._audit.record("tool_rejected", op=op.name, reason="volume, heard in PC audio")
            return _VOLUME_HEARD
        serious = self._serious(op, args)
        if serious and (refused := self._serious_refused(op, turn)) is not None:
            return refused
        return op, args, asked_for, serious

    def _outside_refused(
        self, op: Operation, args: dict[str, Any], turn: TurnState
    ) -> Result | None:
        """Refuse a side effect that outside text steered; None when it may be weighed (ADR 0042).

        Once outside text came into the request, a call is refused when an argument naming what it
        acts on (`Operation.target_args`) was taken from that text and is not the owner's own, or
        when it is an effect with no target (`BY_EFFECT`) that the owner's request did not run
        before the text came in and that the owner did not say themselves (`owns_effect`). A
        request set for later (`schedule_add` with action `do`), which acts on its own later, is
        refused unless at least half its words are the owner's (`owned`), with any ending, so a
        model's rewording of a page's order is refused as well as a copy; a reminder keeps the
        target refusal alone. The owner's words win. Statements, never questions, for every
        channel; a scheduled job and PC audio keep their own refusals too.
        """
        request = turn.request
        if (
            request is None
            or not op.side_effect
            or not request.read_outside
            or self._registry.unrestricted_local(op.name)
        ):
            return None
        job = _schedules_action(op, args)
        if job and args in request.before.get(op.name, ()):
            return None  # the very call the request made before any outside text came in
        owner = request.words
        for key in op.target_args:
            value = args.get(key)
            if not isinstance(value, str):
                continue
            # A path a listing printed is not refused by the listing's own text, only by the rest.
            printed = key == PATH_ARG and listed(value, request.printed)
            heard = [(h.origin, h.text) for h in request.heard_text if not (printed and h.listing)]
            if self._registry.client and op.name == "run_command" and key == "command":
                # Local files and shell output go through normal command approval (ADR 0042).
                heard = [
                    (h.origin, h.text)
                    for h in request.heard_text
                    if h.origin != Origin.SHELL.value
                    and not (self._registry.local_cli and h.local_file)
                ]
            if self._registry.client and key == PATH_ARG:
                namespace = "remote" if op.name.startswith(("workspace_", "artifact_")) else "local"
                heard = [
                    (h.origin, h.target_evidence(namespace, value))
                    for h in request.heard_text
                    if not (
                        self._registry.local_cli
                        and op.name == "write_file"
                        and (h.local_file or h.origin == Origin.SHELL.value)
                    )
                ]
            origin = (
                workspace_source(value, self._registry.web_root, request)
                if self._registry.web_root and key == PATH_ARG
                else taken_from(value, owner, heard)
            )
            if origin:
                self._audit.record(
                    "tool_rejected", op=op.name, reason=NOT_GROUNDED, arg=key, origin=origin
                )
                return _came_from(origin, target=True, web=bool(self._registry.web_root))
        if job:
            return self._job_refused(op, str(args.get("text", "")), request)
        # A call that names no target to compare (power, a volume, a memory's number, a reminder's
        # number) is also refused after the text of an earlier session was read (live reading the
        # sandbox's): nobody's words there ordered it. A memory recalled as outside text is no
        # such reading, and a change after it still runs (ADR 0041).
        session = (
            not (self._registry.web_root and op.name == "run_command")
            and not op.target_args
            and any(heard.origin == Origin.TRANSCRIPT.value for heard in request.heard_text)
        )
        if (
            (op.name in BY_EFFECT or session)
            and not repeats(args, request.before.get(op.name, ()), owner)
            and not owns_effect(args, owner)
        ):
            origin = request.first_outside[0] if op.name in BY_EFFECT else Origin.TRANSCRIPT.value
            self._audit.record("tool_rejected", op=op.name, reason=AFTER_OUTSIDE, origin=origin)
            return _came_from(origin, target=False, web=bool(self._registry.web_root))
        return None

    def _job_refused(self, op: Operation, text: str, request: Request) -> Result | None:
        """Refuse a request for later whose words are not the owner's; None when they are.

        At least half its words are the owner's (`owned`) and it runs. Else it is the page's when a
        word the owner did not say is in the outside text the request read (`word_from`), and
        nobody's otherwise: refused either way, as it would act later on its own.
        """
        owner = request.words
        if owned(text, owner):
            return None
        if origin := word_from(text, owner, [(h.origin, h.text) for h in request.heard_text]):
            self._audit.record(
                "tool_rejected", op=op.name, reason=NOT_GROUNDED, arg="text", origin=origin
            )
            return _came_from(origin, target=True)
        origin = request.first_outside[0]
        self._audit.record("tool_rejected", op=op.name, reason=AFTER_OUTSIDE, origin=origin)
        return _schedule_refused(origin)

    def _serious_refused(self, op: Operation, turn: TurnState) -> Result | None:
        """Refuse a serious call that may not be the owner's own; None when it may be weighed."""
        if turn.foreign:
            self._audit.record("tool_rejected", op=op.name, reason="serious, heard in PC audio")
            return _SERIOUS_HEARD
        if turn.request and turn.request.pc_overlap:
            # A caller's voice from the speakers may be what the microphone heard (#86), and
            # nothing asks: refused, as heard in PC audio is.
            self._audit.record("tool_rejected", op=op.name, reason="serious, PC audio just played")
            return _SERIOUS_OVERLAP
        if turn.request and turn.request.scheduled:
            # Nobody may be there, and the words came from a request set earlier (ADR 0041).
            self._audit.record("tool_rejected", op=op.name, reason="serious, scheduled")
            return _SERIOUS_SCHEDULED
        return None

    def _finished(
        self,
        item: ApprovedCall,
        outcome: Result | _Failed,
        hooks: Hooks,
        *,
        seconds: float | None = None,
    ) -> Result:
        """Audit what a call that ran returned, and give the result to report for it.

        `seconds` is how long it ran, for a front end that shows the work.
        """
        ran = outcome.result if isinstance(outcome, _Failed) else outcome
        if self._registry.client:
            self._terminal(item.op.name, ran, hooks, item.began, admitted=True)
        if hooks.call_shown is not None:
            hooks.call_shown(
                CallShown(
                    item.op.name,
                    item.args,
                    item.digest,
                    ran.text,
                    ran.ok,
                    seconds,
                    change=ran.change,
                    cancelled=ran.category == "cancelled",
                    reason=ran.reason or ("" if ran.dispatched or ran.acted else ran.category),
                    source=ran.source,
                    check_exit=ran.exit_code if ran.command_mode == "check" else None,
                )
            )
        if isinstance(outcome, _Failed):
            return outcome.result
        result, op, digest = outcome, item.op, item.digest
        if self._registry.web_root:
            result = replace(result, dispatched=True)
        shown: dict[str, object] = (
            {"picture": result.picture, "caption": result.caption} if result.picture else {}
        )
        if result.acted:
            shown["acted"] = True
        kept = (
            {"text": redact(result.text)[:MAX_AUDIT_TEXT]}
            if op.audit_text
            else {
                "text_sha256": hashlib.sha256(result.text.encode()).hexdigest(),
                "chars": len(result.text),
            }
        )
        self._audit.record("tool_result", op=op.name, action=digest, ok=result.ok, **kept, **shown)
        return result

    def _over_limit(self, op: Operation, digest: str) -> Result | None:
        """Refuse a side effect early, before it is prepared, when the window is already full.

        It counts nothing: a place is taken only once the action may run (`_run_counted`).
        """
        if not op.side_effect or not self._actions.full():
            return None
        return self._limited(op, digest)

    def _run_counted(self, op: Operation, args: dict[str, Any], digest: str) -> Result | _Failed:
        """Take a side effect's place in the window right before it runs, then run it.

        Called once the action is allowed, so a refused action takes no place. The window can
        fill after the early check (another Jarvis process acts meanwhile); then the action is
        refused instead.
        """
        if op.side_effect and not self._actions.take():
            return _Failed(self._limited(op, digest))
        with self._contained_scope(op):
            return self._attempt(op.run, op, args, digest)

    def _limited(self, op: Operation, digest: str) -> Result:
        """Audit a side effect refused by the cap on actions in a window, and say why."""
        limit, window_s = self._actions.limit, self._actions.window_s
        self._audit.record(
            "action_limit", op=op.name, action=digest, limit=limit, window_s=window_s
        )
        span = _span(window_s)
        return Result(
            f"Refused: {limit} actions in {span} is the most the owner allows, so this was not "
            "run. Do not retry it now.",
            ok=False,
            spoken=f"That's {limit} actions in {span}, the most I take, so I didn't do that one. "
            "Ask again in a few minutes.",
        )

    @staticmethod
    def _serious(op: Operation, args: dict[str, Any]) -> str:
        """Return why this call is serious (`Operation.serious`), or "".

        The operation's check is code that may fail: a failure makes the call serious, so it is
        refused where a serious call is, never run on a guess.
        """
        if op.serious is None:
            return ""
        try:
            return op.serious(args)
        except Exception:
            log.exception("%s could not tell whether a call is serious; counted serious", op.name)
            return "its check failed"

    def _attempt[T](
        self, step: Callable[[dict[str, Any]], T], op: Operation, args: dict[str, Any], digest: str
    ) -> T | _Failed:
        """Run an operation's `prepare` or `run`; return its value, or the failure to report.

        Only an `OperationError` carries text meant for the model, with the origin of its words.
        Any other exception is a defect: its text stays in the service log.
        """
        try:
            return step(args)
        except UncertainOutcomeError as exc:
            self._audit.record("tool_uncertain", op=op.name, action=digest, error=str(exc))
            log.warning("%s may or may not have gone through: %s", op.name, exc)
            return _Failed(Result(uncertain_note(op, args), ok=False, uncertain=True))
        except OperationStoppedError as exc:
            self._audit.record(
                "tool_stopped", op=op.name, action=digest, reason=str(exc)[:MAX_AUDIT_TEXT]
            )
            log.info("%s was stopped: %s", op.name, exc)
            return _Failed(
                Result(wording.line(wording.STOPPED, str(exc)), ok=False, category="cancelled")
            )
        except OperationError as exc:
            self._audit.record(
                "tool_blocked"
                if self._registry.web_root
                and (isinstance(exc, OperationRefusedError) or exc.category == "blocked")
                else "tool_failed",
                op=op.name,
                action=digest,
                error=str(exc)[:MAX_AUDIT_TEXT],
            )
            log.warning("%s failed: %s", op.name, exc)
            prefix = wording.REFUSED if isinstance(exc, OperationRefusedError) else wording.FAILED
            # Outside words are passed on as they came; Jarvis's own get the one shape.
            reason = str(exc)
            text = (
                wording.line(prefix, reason)
                if exc.origin in TRUSTED_ORIGINS
                else f"{prefix}: {reason}"
            )
            return _Failed(
                Result(
                    text,
                    exc.origin,
                    ok=False,
                    note=exc.note,
                    category=exc.category
                    or ("denied" if isinstance(exc, OperationRefusedError) else "failed")
                    if self._registry.web_root
                    else "",
                ),
                nudge=isinstance(exc, OperationNudgeError),
            )
        except Exception as exc:
            self._audit.record("tool_failed", op=op.name, action=digest, error=type(exc).__name__)
            log.exception("%s raised an unexpected error", op.name)
            return _Failed(
                Result(
                    wording.line(
                        wording.FAILED,
                        "an internal error stopped it",
                        "" if self._registry.client else wording.TELL_OWNER,
                    ),
                    ok=False,
                    category="failed",
                )
            )

"""What the Rust engine tells of a request: said, shown and audited (`engineagent.EngineAgent`)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis.agent.constants import (
    NO_ACTION,
    STOPPED,
    SWITCH_MODEL,
    THINK_HARDER,
)
from jarvis.agent.hooks import CallShown
from jarvis.failures import MAX_AUDIT_TEXT, audit_args
from jarvis.jsonutil import obj, objs
from jarvis.memory import HEARD_STEERED
from jarvis.operations import OperationError, inert
from jarvis.policy import Origin, decide
from jarvis.redact import untyped
from jarvis.toolgroups import USE_TOOLS
from jarvis_host import enginelink
from jarvis_host.enginecalls import EngineCalls
from jarvis_host.engineprogram import EngineLostError
from jarvis_host.web.outgoing import masked

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent.hooks import Steer
    from jarvis_host.enginegiven import Work

log = logging.getLogger(__name__)

UNKNOWN: Final = "unknown operation"
_WAYS_TO_GO_ON = frozenset({THINK_HARDER, SWITCH_MODEL, USE_TOOLS})


class EngineTold(EngineCalls):
    """Passes on what the engine says of a request, and takes in what the owner adds to it."""

    def _engine_tells(self, work: Work, event: Mapping[str, Any]) -> None:
        """Say or show what the engine tells of the request."""
        hooks = work.hooks
        tells: dict[object, Callable[[Work, Mapping[str, Any]], None]] = {
            "say": self._speak,
            "answering": self._answer_begins,
            "hush": self._hush,
            "working": self._narrated,
            "call": self._call_shown,
            "result": self._answered_itself,
            "context": self._context_told,
            "compacted": self._compacted,
            "plan": self._plan_told,
        }
        if (tell := tells.get(event.get("type"))) is not None:
            tell(work, event)
        elif event.get("type") == "quiet":
            hooks.quiet()
        elif event.get("type") == "thinking" and hooks.thought is not None:
            hooks.thought(str(event["text"]))

    @staticmethod
    def _answer_begins(work: Work, _event: Mapping[str, Any]) -> None:
        work.said.clear()
        if not work.shows[0]:
            work.shows = "", -1
        work.hooks.answering()

    def _hush(self, work: Work, _event: Mapping[str, Any]) -> None:
        self._no_answer(work)
        work.hooks.hush()

    def _call_shown(self, work: Work, event: Mapping[str, Any]) -> None:
        work.shown.append((str(event["id"]), str(event["name"]), event["args"]))
        self._no_answer(work)

    def _context_told(self, work: Work, event: Mapping[str, Any]) -> None:
        self._tell_context(work.turn, used=int(event["used"]))

    def _plan_told(self, work: Work, event: Mapping[str, Any]) -> None:
        work.turn.idle = 0  # the list changed: the request is going somewhere
        if (op := self._registry.get("todo_write")) is not None and self._may_run(op):
            try:
                op.run({"todos": [_row(entry) for entry in objs(event["entries"])]})
            except OperationError as exc:  # the engine takes no such list from the model
                raise EngineLostError from exc

    def _compacted(self, work: Work, event: Mapping[str, Any]) -> None:
        """Keep that the engine summarized the request's work, or could not."""
        hooks = work.hooks
        before, after = int(event["before"]), int(event["after"])
        if event.get("failed"):
            self._audit.record("request_summary_failed", before=before)
            return
        self._audit.record("request_compacted", before=before, after=after, of=event.get("of"))
        if hooks.compacted is not None:
            hooks.compacted({"before": before, "after": after})

    def _no_answer(self, work: Work) -> None:
        """Keep what was said of an answer that was none after all."""
        if work.said:
            text = " ".join(work.said)[:MAX_AUDIT_TEXT]
            self._audit.record("spoken_before_tool_call", text=text)
            work.said.clear()
        work.shows = "", -1

    @staticmethod
    def _speak(work: Work, event: Mapping[str, Any]) -> None:
        """Have a sentence of the answer heard, or show the answer up to its end."""
        hooks = work.hooks
        text = (
            str(event["text"]).replace(STOPPED, "").strip()
        )  # memory's mark is never the model's to say
        if not text:
            return
        work.turn.cues.settle()
        work.said.append(text)
        if hooks.speak is not None:
            hooks.speak(text)
        if hooks.draft is not None and (at := work.raw.rfind(text)) >= 0:
            before, begins = work.shows
            begins = begins if begins >= 0 else at  # a mark it copied before its words stays out
            work.shows = before, begins
            hooks.draft(before + work.raw[begins : at + len(text)])

    def _narrated(self, work: Work, event: Mapping[str, Any]) -> None:
        """Say the line the model wrote beside its calls, in the owner's own request (#120)."""
        turn, hooks = work.turn, work.hooks
        request = turn.request
        if request is None or request.scheduled or not request.owner_asked:
            return
        line = str(event["line"])
        try:
            said = hooks.narrate(line)
        except Exception:
            log.exception("the model's line about its work could not be said")
            said = False
        turn.told = said
        outside = {"outside": turn.outside} if turn.outside else {}
        self._audit.record("narrated", op=str(event["name"]), text=line, said=said, **outside)

    def _answered_itself(self, work: Work, event: Mapping[str, Any]) -> None:
        """Keep the result of a call the engine answered without asking: refused, or its own."""
        if event["id"] in work.here:  # decided here, where `_ran_there` kept it
            work.here.remove(event["id"])
            return
        row = next((row for row in work.shown if row[0] == event["id"]), None)
        refused = row is None and event.get("outcome") == "blocked"
        if row is not None:
            work.shown.remove(row)
        elif not refused:
            return  # it ran here, and `_ran_there` kept it
        turn, name = work.turn, str(event["name"])
        known = self._registry.get(name) is not None
        if not event["ok"]:
            args = row[2] if row is not None else {}
            self._refused_there(event, args, work.hooks.call_shown)
        elif name == USE_TOOLS and row is not None:
            self._audit.record("tools_loaded", groups=obj(row[2]).get("groups"))
        tried = event.get("reason") != "denied" if known else not event["ok"]
        if tried and name not in _WAYS_TO_GO_ON and name != NO_ACTION:
            turn.actions.append(f"{name if known else UNKNOWN} -> not done")
        if self._transcript is not None:
            self._transcript.tool_result(
                turn.session,
                str(event["id"]),
                name,
                str(event["text"]),
                ok=bool(event["ok"]),
                origin=Origin.TOOL_STATUS.value,
            )

    def _refused_there(
        self,
        event: Mapping[str, Any],
        args: object,
        shown: Callable[[CallShown], None] | None,
    ) -> None:
        """Keep that the engine refused a call, under the names such calls always had."""
        name, reason = str(event["name"])[:MAX_AUDIT_TEXT], str(event.get("reason"))
        op = self._registry.get(name)
        if reason == "steered":  # not refused: the owner's words come first
            return
        if op is None:
            reason = decide(None, name, self._overrides).reason
            self._audit.record("tool_denied", op=name, reason=reason)
        elif reason == "invalid_arguments":
            text = masked(str(event["text"]))[:MAX_AUDIT_TEXT]
            if shown is not None and isinstance(args, dict):
                shown(CallShown(name, untyped(name, cast("dict[str, Any]", args)), ""))
            self._audit.record("tool_rejected", op=name, reason=text)
        elif reason == "duplicate":
            self._audit.record("tool_repeated", op=name, args=audit_args(op, obj(args)))
        elif reason == "limit":
            self._audit.record("tool_budget", limit=self._limits.max_tool_calls)
        elif reason == "denied" and not self._may_run(op):  # so the engine was not told of it
            reason = decide(op, name, self._overrides).reason
            self._audit.record("tool_denied", op=name, reason=reason)
        elif reason == "denied":
            group = self._registry.group_for(name)
            self._audit.record("tool_not_offered", op=name, group=group or "none")
        else:
            self._audit.record("tool_denied", op=name, reason=reason)

    def _engine_audit(self, work: Work, event: Mapping[str, Any]) -> None:
        """Keep what the engine decided by itself, with the words it was about.

        A call that ran is audited where it ran, and a refused one with its result.
        """
        name, words = str(event.get("event")), work.wrote[:MAX_AUDIT_TEXT]
        if name == "tool_outcome":
            if event.get("op") == NO_ACTION and event.get("outcome") == "denied":
                self._audit.record("tool_rejected", op=NO_ACTION, reason=event.get("reason"))
                self._no_answer(work)
            return
        if name == "answer_sent_back":
            why = event.get("why")
            if why == "claim":
                self._audit.record("claimed_without_action", text=words)
            elif why == "unlooked":
                self._audit.record("reply_unlooked", text=words)
            else:
                self._audit.record("call_cut", op=work.called[:MAX_AUDIT_TEXT], kept=False)
                work.turn.actions.append(f"{work.called} -> not done")
        elif name == "answer_replaced":
            self._audit.record("claim_replaced", text=words)
        elif name == "answer_went_on":
            self._audit.record("reply_went_on", part=event.get("part"), chars=len(work.wrote))
            work.goes_on = True
            before, begins = work.shows
            work.shows = (before + work.raw[begins:], 0) if begins >= 0 else work.shows
        elif (made := enginelink.decision(event)) is not None:
            self._audit.record(made[0], **made[1])
        else:
            log.warning("the engine told of a decision that is not its own")

    def _steered(self, work: Work, steer: Steer) -> dict[str, object]:
        """Note words said over the request, and return them for the engine; {} refuses them.

        The owner's join any request, and make one that PC audio began theirs. PC audio's join only
        such a request, and never the owner's (ADR 0008).
        """
        turn, words = work.turn, steer.text.strip()
        if not words:
            return {}
        owner = steer.origin is Origin.OWNER_SPEECH
        if not owner and not (steer.origin is Origin.PC_AUDIO and turn.foreign):
            origin, text = steer.origin.value, words[:MAX_AUDIT_TEXT]
            self._audit.record("steer_refused", origin=origin, text=text)
            return {}
        self._audit.record("steered", text=words[:MAX_AUDIT_TEXT], origin=steer.origin.value)
        if self._transcript is not None:
            self._transcript.user(turn.session, words, origin=steer.origin.value, steering=True)
        turn.lookups = turn.idle = 0
        turn.stalled = False
        if not owner:
            part = self._heard_part(turn, words)
            turn.pc_words.append(words)
            turn.overheard.append(f"{HEARD_STEERED} {part['note']} <heard>{inert(words)}</heard>")
            return part
        if turn.foreign:
            self._take_over(turn, steer)
        turn.steered.append(words)
        if turn.request is not None:
            turn.request.added(words)  # the owner's own: an address in them is theirs
        return {"text": words}

    def _heard_out(self, work: Work, seconds: float, *, more: bool) -> None:
        """Give the request back the time its answer played, and more for words said over it."""
        turn = work.turn
        turn.limit_s += seconds
        if more:
            anew = self._clock() - turn.started + self._limits.max_seconds
            if turn.limit_s < anew:
                turn.limit_s, turn.lent_s = anew, 0.0


def _row(entry: Mapping[str, Any]) -> dict[str, object]:
    return {key: entry[key] for key in ("content", "status") if key in entry}

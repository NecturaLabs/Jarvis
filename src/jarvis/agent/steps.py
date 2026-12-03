"""The `Agent` layer that takes one model call after another until the request has its reply."""

import itertools
import json
import logging
from typing import TYPE_CHECKING, Any

from jarvis.agent.calls import AgentCalls
from jarvis.agent.claims import call_markup, own_words
from jarvis.agent.constants import (
    AFTER_ACTION_CALL_S,
    CALL_AS_TEXT,
    CALL_TOO_LONG,
    COLD_LOAD_S,
    CUT_BEFORE_ARGUMENTS,
    CUT_SHORT,
    LAST_STEP_REMINDER,
    LOOKED_ENOUGH,
    MAX_AUDIT_TEXT,
    MAX_STREAMED_CHARS,
    MIN_CALL_S,
    NO_ACTION,
    WORDS_REMINDER,
)
from jarvis.agent.content import ON_THE_PC_VALUES, look_content, message_text
from jarvis.agent.endings import missed_actions, out_of_time, stopped_words, too_many_steps
from jarvis.agent.narration import narration_of
from jarvis.agent.stream import Meter, ReplyStream, StreamStopped, both_listeners
from jarvis.agent.turn import hold_outside
from jarvis.jsonutil import obj, objs
from jarvis.memory import NOTED, STEERED, tokens
from jarvis.operations import Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.model import Delta

log = logging.getLogger(__name__)


class AgentSteps(AgentCalls):
    """One model call after another until the request has its reply."""

    def _stream(self, turn: TurnState, hooks: Hooks) -> ReplyStream | None:
        """Return the stream that speaks the next answer as it is written, when it is spoken.

        None once a song plays in this request (`TurnState.played`): words written before the next
        call (the next verse) would be heard between the verses, so only the final reply is said.
        """
        if hooks.speak is None and hooks.draft is None:
            return None
        if turn.played and hooks.play is not None:
            return None
        op = self._registry.get(NO_ACTION)
        reply = obj(obj(op.parameters.get("properties")).get("reply")) if op else {}
        cap = reply.get("maxLength")
        return ReplyStream(
            hooks.speak,
            hooks,
            claims_allowed=0 if missed_actions(turn) or turn.uncertain else turn.wins,
            reply_allowed=self._reply_allowed(),
            before_first=turn.cues.settle,
            max_chars=cap if isinstance(cap, int) else MAX_STREAMED_CHARS,
        )

    def _listener(
        self, stream: ReplyStream | None, hooks: Hooks, turn: TurnState, step: int
    ) -> Callable[[Delta], None] | None:
        """Return what hears each piece of the next answer: its reply stream and its progress."""
        shown = None if stream is None else stream.feed
        if hooks.progress is None:
            return shown
        last = turn.done[-1] if turn.done else ""
        meter = Meter(hooks.progress, self._clock, step + 1, last).feed
        return meter if shown is None else both_listeners(shown, meter)

    def _step_cap(self, turn: TurnState) -> int:
        """Return how many model calls the request may make (`Limits.deeper` when thorough)."""
        deeper = self._limits.deeper if turn.thorough else 0
        return self._limits.max_steps + turn.earned + deeper

    def _last_step(self, turn: TurnState, step: int) -> bool:
        """Whether `step` is the request's last and something was done or refused before it."""
        return step == self._step_cap(turn) - 1 and step > 0 and bool(turn.actions or turn.refused)

    def _looked_enough(self, turn: TurnState) -> bool:
        """Whether the request looked up as much as one may (`agent.max_lookups`).

        A thorough request may look up `thorough_lookups` (0: no cap), never fewer.
        """
        cap = self._limits.max_lookups
        if cap and turn.thorough:
            deep = self._limits.thorough_lookups
            cap = max(cap, deep) if deep else 0
        return bool(cap) and turn.lookups >= cap

    def _converse(self, hooks: Hooks, turn: TurnState) -> str:
        """Let the model work through the request within the step and time limits."""
        if self._model.is_loaded() is False:
            turn.limit_s += COLD_LOAD_S
            turn.cold = True
            turn.cues.start()
        try:
            for step in itertools.count():
                if step >= self._step_cap(turn):
                    break
                if hooks.cancelled():
                    turn.stopped = True
                    return stopped_words(turn, hooks)
                if self._clock() - turn.started > turn.limit_s:
                    turn.failed = not turn.succeeded
                    return out_of_time(turn)
                self._take_steering(turn, hooks)
                if not turn.last and (self._looked_enough(turn) or self._last_step(turn, step)):
                    # Rather than stop with nothing, the last call answers from what was found.
                    turn.last = True
                    enough = self._looked_enough(turn) and not self._last_step(turn, step)
                    reminder = LOOKED_ENOUGH if enough else LAST_STEP_REMINDER
                    turn.messages.append({"role": "user", "content": reminder})
                    if enough:
                        self._audit.record("lookups_capped", lookups=turn.lookups)
                done = self._step(turn, hooks, step)
                if done is not None:
                    return done
            return too_many_steps(turn)
        finally:
            turn.cues.settle()

    def _take_steering(self, turn: TurnState, hooks: Hooks) -> None:
        """Add what the owner typed while the request ran, as their words, before the next call."""
        for text in hooks.steer():
            words = text.strip()
            if not words:
                continue
            self._audit.record("steered", text=words[:MAX_AUDIT_TEXT])
            if self._transcript is not None:
                origin = (Origin.PC_AUDIO if turn.foreign else Origin.OWNER_SPEECH).value
                self._transcript.user(turn.session, words, origin=origin, steering=True)
            turn.messages.append({"role": "user", "content": f"{STEERED} {words}"})
            turn.steered.append(words)
            if turn.request is not None and not turn.foreign:
                turn.request.added(words)  # typed by the owner: an address in them is theirs
            turn.stuck = False  # new words: the model may act on them, not only answer
        for notice in hooks.notices():
            if not notice.text.strip():
                continue
            self._audit.record(
                "notice",
                kind=notice.kind,
                origin=notice.origin.value,
                text=notice.text[:MAX_AUDIT_TEXT],
                **({"outside": sorted(notice.outside)} if notice.outside else {}),
            )
            hold_outside(turn, notice.outside)  # a question written after outside text
            turn.messages.append({"role": "user", "content": f"{NOTED} {notice.text}"})
            if self._transcript is not None:  # kept as the model read it; `words` are the owner's
                self._transcript.user(
                    turn.session,
                    f"{NOTED} {notice.text}",
                    origin=notice.origin.value,
                    words="" if turn.foreign else notice.words,
                    steering=True,
                    how={"noted": notice.kind},
                )
            turn.noted.append(notice.text)  # the note is not the owner's words, but `words` are
            if notice.words and turn.request is not None and not turn.foreign:
                turn.request.added(notice.words)
            turn.stuck = False

    def _step(self, turn: TurnState, hooks: Hooks, step: int) -> str | None:
        """Run one model call and its tool calls; return the final reply, or None to go on.

        After a repeated call, and on the last step, the model may only answer: it is made to call
        `no_action`, whose `reply` is the answer, with the tool list kept so the server reuses the
        prompt it pinned (dropping the tools changes the prompt and costs seconds to read it
        again). That list is the one an ordinary call would have at this point: every tool, or
        routed the core and the groups loaded so far, which may be more than the call before it
        had when that call was `use_tools`. Any other call it returns then is not run. Where
        `no_action` is refused, it is offered no tools instead.
        """
        only_answer = turn.stuck or turn.last
        forced = only_answer and self._reply_allowed()
        turn.offered = turn.loaded
        turn.told = False  # no line said about this step's work yet
        tools = [] if only_answer and not forced else self._offered(turn.loaded)
        self._make_room(turn, tokens(json.dumps(tools)) if self._routed else self._schemas)
        stream = turn.stream = self._stream(turn, hooks)
        on_delta = self._listener(stream, hooks, turn, step)
        began = turn.step_began = self._clock()
        try:
            message = self._model.chat(
                turn.messages,
                tools,
                require_tool=NO_ACTION if forced else not only_answer and not turn.actions,
                timeout_s=max(
                    AFTER_ACTION_CALL_S if turn.succeeded else MIN_CALL_S,
                    turn.limit_s - (began - turn.started),
                ),
                on_delta=on_delta,
                max_tokens=self._limits.reply_tokens,
                load_s=COLD_LOAD_S if turn.cold else 0.0,
                thinking=turn.thinking,
            )
        except StreamStopped:
            message = None
        except Exception as exc:  # ruff: ignore[blind-except] - any model failure becomes a spoken apology
            return self._failed(turn, exc)
        finally:
            turn.cues.settle()
            turn.cold = False  # the first call waited for the load; the model is in after it
        if message is None or hooks.cancelled():
            spoken = stream.spoken if stream is not None else ""
            turn.wrote = turn.wrote or bool(spoken)  # those words may repeat outside text too
            turn.stopped = True
            return spoken or stopped_words(turn, hooks)
        turn.answered = turn.wrote = True
        counts = self._note_usage(message)
        self._calibrate(counts.get("prompt_tokens"), turn.estimate)
        self._audit.record(
            "model_call", step=step, seconds=round(self._clock() - began, 2), **counts
        )
        if self._transcript is not None:
            self._transcript.assistant(
                turn.session,
                message,
                step=step,
                seconds=self._clock() - began,
                mode=str(self._mode),
                heard=turn.request is not None and Origin.PC_AUDIO.value in turn.request.outside,
            )
        calls = self._unique(objs(message.get("tool_calls")))
        if only_answer:
            calls = [c for c in calls if str(obj(c.get("function")).get("name")) == NO_ACTION][:1]
        cut = message.get("finish_reason") == "length"
        if cut:
            self._audit.record("reply_limit", tokens=self._limits.reply_tokens)
            salvaged = self._salvage(calls)
            if salvaged is not None:
                self._cut(stream)
                return self._final(turn, f"{salvaged} {CUT_SHORT}")
            if calls and not self._whole(calls[-1]):
                return self._cut_call(turn, hooks, message, calls)
        if not calls:
            return self._worded(turn, own_words(message_text(message).strip()).strip(), cut=cut)
        return self._act(turn, hooks, message, calls, cut=cut)

    def _worded(self, turn: TurnState, text: str, *, cut: bool) -> str | None:
        """Return the reply a message of words gives, or None after asking the model again.

        A tool call written into the text never ran: the words before it are the reply, and with
        none the model is asked once to make the call or answer.
        """
        if (markup := call_markup(text)) is not None:
            self._audit.record("call_in_text", text=text[markup:][:MAX_AUDIT_TEXT])
            text = text[:markup].strip()
            if not text:
                self._cut(turn.stream)
                turn.messages.append({"role": "assistant", "content": ""})
                return self._unworded(turn, CALL_AS_TEXT)
        if text and self._carry_on(turn, text):
            return None
        if cut and text:
            text = f"{text} {CUT_SHORT}"
        return self._final(turn, text) if text else self._wordless(turn)

    def _act(
        self,
        turn: TurnState,
        hooks: Hooks,
        message: Mapping[str, Any],
        calls: list[dict[str, Any]],
        *,
        cut: bool = False,
    ) -> str | None:
        """Run the tool calls of one message; return the final reply, or None to go on.

        `cut` says the length cap ended the message: a call may have been meant to follow.
        """
        stream = turn.stream
        lone_reply = len(calls) == 1 and str(obj(calls[0].get("function")).get("name")) == NO_ACTION
        if not lone_reply or (stream is not None and stream.cut):
            self._cut(stream)  # text before even a lone reply call was not the reply
        turn.messages.append(
            {"role": "assistant", "content": message_text(message), "tool_calls": calls}
        )
        turn.told = self._narrate(turn, hooks, calls)
        results = self._run_calls(calls, hooks, turn, cut=cut)
        if turn.switch:
            self._cut(stream)  # the request is answered again in the other mode
            return ""
        if self._silent(turn, results):
            hooks.quiet()
            self._cut(stream)  # the owner asked for silence: no reply, not even words before it
            if not turn.played:  # a song asked for in this request still plays, in full
                hooks.hush()
            turn.answered = True
            return ""
        if len(results) == 1 and results[0].ends and results[0].ok and results[0].spoken:
            self._cut(stream)  # the work went elsewhere: the operation's line is the whole reply
            return results[0].spoken
        answer = self._no_action_reply(calls, results)
        if answer is None:
            self._cut(stream)  # the model answers again; what it said here was not its reply
            self._show_looks(turn)
            if lone_reply and results[0].ok:
                return self._unworded(turn, WORDS_REMINDER)
            return None
        return self._replied(turn, answer, calls, lone=lone_reply)

    def _narrate(self, turn: TurnState, hooks: Hooks, calls: list[dict[str, Any]]) -> bool:
        """Hand the front end the line the model wrote beside these calls; whether it was said.

        Only for the owner's own request, not a scheduled one: the line goes before the calls
        run, so it is heard while they do (#120). The line is the model's words, written after
        whatever outside text the request read: the audit marks it with that origin, and it is
        only ever spoken (`narration_of`).
        """
        request = turn.request
        if turn.foreign or request is None or request.scheduled or not request.owner_asked:
            return False
        found = narration_of(calls, self._registry, deeds=turn.wins)
        if found is None:
            return False
        if not found.line:
            self._audit.record("narration_dropped", op=found.op, reason=found.dropped)
            return False
        try:
            said = hooks.narrate(found.line)
        except Exception:
            log.exception("the model's line about its work could not be said")
            said = False
        outside = {"outside": turn.outside} if turn.outside else {}
        self._audit.record("narrated", op=found.op, text=found.line, said=said, **outside)
        return said

    def _replied(
        self, turn: TurnState, answer: str, calls: list[dict[str, Any]], *, lone: bool
    ) -> str | None:
        """Return a reply call's answer, or None after sending the model back to its open tasks."""
        if lone and not turn.stuck and self._carry_on(turn, answer, written=True):
            self._cut(turn.stream)  # not the reply: the model goes back to its tasks
            return None
        return self._final(turn, answer, guard=not self._repeated(calls))

    def _show_looks(self, turn: TurnState) -> None:
        """Show the model the screenshots its calls took, as the next message after the results.

        What a screenshot shows was made by anyone, so it is outside data like a shared
        picture: the request counts as having read it.
        """
        if not turn.looks:
            return
        looks, turn.looks = turn.looks, []
        self._look_hard(turn)
        turn.messages.append({"role": "user", "content": look_content(looks)})
        if turn.outside in {"", Origin.PROCESS.value} or turn.outside in ON_THE_PC_VALUES:
            turn.outside = Origin.PICTURE.value
        if turn.request is not None:
            turn.request.saw(Origin.PICTURE.value)
        self._audit.record("picture_seen", pictures=[p.name for p in looks])

    def _cut_call(
        self, turn: TurnState, hooks: Hooks, message: Mapping[str, Any], calls: list[dict[str, Any]]
    ) -> str | None:
        """Answer a message whose last call the length cap cut off; return the reply, or None.

        The cut call never runs, since its arguments never arrived whole. The calls before it
        run as usual. The model is told how much one answer holds and to send long text in
        parts; the cut text is not kept, so it is not read again with every later call. A second
        such call in the request ends it with `CALL_TOO_LONG`. A screenshot among the calls that
        ran is shown after the results, as in `_act` (`_show_looks`), unless they end in silence.

        The exception is a call whose start stands alone (`Operation.cut_args`, a song's first
        notes): the message is then handled like any other, with that part as its last call,
        and the part's result tells the model the call was cut (`_part_note`).
        """
        self._cut(turn.stream)
        name = str(obj(calls[-1].get("function")).get("name", ""))
        part = self._whole_part(calls[-1])
        self._audit.record("call_cut", op=name[:MAX_AUDIT_TEXT], kept=part is not None)
        if part is not None:
            turn.part = part
            return self._act(turn, hooks, message, [*calls[:-1], part], cut=True)
        if turn.call_cut:
            return CALL_TOO_LONG
        turn.call_cut = True
        whole = calls[:-1]
        cut = {**calls[-1], "function": {"name": name, "arguments": "{}"}}
        turn.messages.append(
            {"role": "assistant", "content": message_text(message), "tool_calls": [*whole, cut]}
        )
        results = self._run_calls(whole, hooks, turn, cut=True) if whole else []
        raw = obj(calls[-1].get("function")).get("arguments")
        note = CUT_BEFORE_ARGUMENTS if not str(raw or "").strip() else self._cut_note(name)
        # It never ran, so it is no action tried: it blocks no `switch_model` or hand-off.
        self._record(cut, Result(note, ok=False), turn, tried=False)
        if self._silent(turn, results, after=1):
            hooks.quiet()
            hooks.hush()
            turn.answered = True
            return ""
        self._show_looks(turn)
        return None

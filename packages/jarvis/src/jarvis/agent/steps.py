"""The `Agent` layer that takes one model call after another until the request has its reply."""

import itertools
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from jarvis.agent.calls import AgentCalls
from jarvis.agent.claims import call_markup, own_words, partial_reply
from jarvis.agent.constants import (
    AFTER_ACTION_CALL_S,
    CALL_AS_TEXT,
    CALL_TOO_LONG,
    COLD_LOAD_S,
    CUT_BEFORE_ARGUMENTS,
    GO_ON,
    HEARD_BEFORE_STEER,
    INSPECTION_TOOLS,
    LAST_STEP_REMINDER,
    LOOKED_ENOUGH,
    MAX_AUDIT_TEXT,
    MAX_GO_ON,
    MAX_STREAMED_CHARS,
    MIN_CALL_S,
    MIN_OVERLAP,
    NO_ACTION,
    NO_PROGRESS_REMINDER,
    NOTHING_HEARD_BEFORE_STEER,
    WORDS_REMINDER,
)
from jarvis.agent.content import ON_THE_PC_VALUES, look_content, message_text
from jarvis.agent.endings import (
    missed_actions,
    out_of_time,
    stopped_words,
    too_many_steps,
)
from jarvis.agent.hooks import Progress, Steer
from jarvis.agent.narration import narration_of
from jarvis.agent.stream import Meter, ReplyStream, StreamStopped, both_listeners
from jarvis.agent.turn import hold_outside
from jarvis.jsonutil import obj, objs
from jarvis.memory import HEARD_STEERED, MAX_THOUGHT, NOTED, STEERED, tokens
from jarvis.model import ModelCancelledError
from jarvis.operations import Result, inert
from jarvis.policy import Origin
from jarvis.sentences import looped_at

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.model import Delta

log = logging.getLogger(__name__)


def _closing_reply(turn: TurnState, results: list[Result]) -> str:
    """Use the operation's own explanation for a terminal stop or a hand-off."""
    for result in results:
        if not result.ends or not result.spoken:
            continue
        if turn.client and not result.ok:
            turn.failed = True
            if result.reason == "shell_check" and turn.open_tasks and not turn.last:
                turn.inspection_only = True
                turn.messages.append(
                    {
                        "role": "user",
                        "content": "The check did not run. Do not retry. Finish independent "
                        "file inspection, then report what remains unverified.",
                    }
                )
                continue
            return result.spoken
        if len(results) == 1 and result.ok:
            return result.spoken
    return ""


def raw_reply(call: Mapping[str, Any]) -> str | None:
    """Return the `reply` of a `no_action` call as written, spaces and all, even when cut off."""
    arguments = obj(call.get("function")).get("arguments")
    if isinstance(arguments, dict):
        reply = cast("dict[str, object]", arguments).get("reply")
        return reply if isinstance(reply, str) else None
    if not isinstance(arguments, str):
        return None
    try:
        reply = obj(json.loads(arguments)).get("reply")
    except ValueError, RecursionError:
        return partial_reply(arguments)
    return reply if isinstance(reply, str) else None


def joined(before: str, part: str) -> str:
    """Return a reply carried on: `before`, then `part` without what it repeats of its end.

    A model asked to go on often starts again a little before the cut (the line it was writing);
    a start of at least `MIN_OVERLAP` characters that the reply so far already ends in is dropped.
    """
    if not before:
        return part
    longest = min(len(before), len(part), 400)
    for size in range(longest, MIN_OVERLAP - 1, -1):
        if before.endswith(part[:size]):
            return before + part[size:]
    return before + part


class AgentSteps(AgentCalls):
    """One model call after another until the request has its reply."""

    def _stream(self, turn: TurnState, hooks: Hooks) -> ReplyStream | None:
        """Return the stream that speaks the next answer as it is written, when it is spoken.

        None once a song plays in this request (`TurnState.played`): words written before the next
        call (the next verse) would be heard between the verses, so only the final reply is said.
        """
        if hooks.speak is None and hooks.draft is None and hooks.preview is None:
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
            worked=turn.worked,
            reply_allowed=self._reply_allowed(),
            before_first=turn.cues.settle,
            max_chars=cap if isinstance(cap, int) else MAX_STREAMED_CHARS,
            full_text_preview=self._registry.local_cli,
            carried=(turn.went_on, turn.went_on_spoken) if turn.went_on else ("", ""),
            unlooked=lambda piece: bool(self._guessed(turn, piece) or self._unlooked(turn, piece)),
        )

    def _listener(
        self, stream: ReplyStream | None, hooks: Hooks, turn: TurnState, step: int
    ) -> Callable[[Delta], None] | None:
        """Return what hears each piece of the next answer: its reply stream and its progress."""
        shown = None if stream is None else stream.feed
        if shown is None and hooks.progress is None:
            return None  # nothing streamed: the answer comes whole, unmeasured
        last = turn.done[-1] if turn.done else ""
        progress = hooks.progress

        def tell(now: Progress) -> None:
            if now.rate:
                turn.rate = now.rate  # kept for the reply's log line (the chat's TPS)
            if progress is not None:
                progress(now)

        meter = Meter(tell, self._clock, step + 1, last).feed
        return meter if shown is None else both_listeners(shown, meter)

    def _step_cap(self, turn: TurnState) -> int:
        """Return how many model calls the request may make (`Limits.deeper` when thorough)."""
        deeper = self._limits.deeper if turn.thorough else 0
        return self._limits.max_steps + turn.earned + deeper

    def _last_step(self, turn: TurnState, step: int) -> bool:
        """Whether `step` is the request's last and something was done or refused before it."""
        return step == self._step_cap(turn) - 1 and step > 0 and bool(turn.actions or turn.refused)

    def _converse(self, hooks: Hooks, turn: TurnState) -> str:
        """Let the model work through the request within the step and time limits."""
        if self._model.is_loaded() is False and not turn.client:
            turn.limit_s += COLD_LOAD_S
            turn.cold = True
            turn.cues.start()
        try:
            for step in itertools.count(turn.steps_used):
                turn.steps_used = step + 1
                if not self._registry.local_cli and step >= self._step_cap(turn):
                    break
                if hooks.cancelled():
                    turn.stopped = True
                    return stopped_words(turn, hooks)
                if self._clock() - turn.started > turn.limit_s:
                    return out_of_time(turn)
                self._take_steering(turn, hooks)
                at_lookup_cap = self._lookups_left(turn) == 0
                last_step = not self._registry.local_cli and self._last_step(turn, step)
                stalled = turn.idle >= self._limits.no_progress_calls
                if not turn.last and (at_lookup_cap or last_step or stalled):
                    # Rather than stop with nothing, the last call answers from what was found.
                    turn.last = True
                    if stalled:
                        turn.stalled = True
                        reminder = NO_PROGRESS_REMINDER.format(count=turn.idle)
                        self._audit.record(
                            "no_progress", calls=turn.idle, steps=step, made=len(turn.made)
                        )
                    else:
                        enough = at_lookup_cap and not last_step
                        reminder = LOOKED_ENOUGH if enough else LAST_STEP_REMINDER
                        if enough:
                            self._audit.record("lookups_capped", lookups=turn.lookups)
                    turn.messages.append({"role": "user", "content": reminder})
                done = self._step(turn, hooks, step)
                if done is not None:
                    return done
                self._after_step(turn, hooks)
            return too_many_steps(turn)
        finally:
            turn.cues.settle()

    def _audio_note(self, *, delegated: bool) -> str:
        source = inert(self._pc_audio_source)
        if delegated:
            return f"(Heard from {source}, under the owner's authority.)"
        return f"(Heard from {source}, not from the owner.)"

    def _take_steering(self, turn: TurnState, hooks: Hooks) -> None:
        """Add the words said or typed while the request ran, each as whose they are.

        The owner's words join as theirs, in any request; a request PC audio began becomes theirs
        (`_take_over`). Words heard in PC audio join only a request PC audio began and the owner
        has not taken over, as heard text like its own words; over the owner's request they are
        refused and audited (`steer_refused`), never shown to the model. Before words said over
        an answer being spoken, the model is told what of it was heard.
        """
        for item in hooks.steer():
            self._take_steer(turn, item if isinstance(item, Steer) else Steer(item))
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
            turn.repeated = turn.idle = 0

    def _take_steer(self, turn: TurnState, steer: Steer) -> None:
        """Add one `Steer` to the request as whose words they are, or refuse it."""
        words = steer.text.strip()
        if not words:
            return
        owner = steer.origin is Origin.OWNER_SPEECH
        if not owner and not (steer.origin is Origin.PC_AUDIO and turn.foreign):
            # Words heard in PC audio never steer the owner's request (owner, 2026-12-03).
            self._audit.record(
                "steer_refused", origin=steer.origin.value, text=words[:MAX_AUDIT_TEXT]
            )
            return
        self._note_heard(turn, steer)
        self._audit.record("steered", text=words[:MAX_AUDIT_TEXT], origin=steer.origin.value)
        if self._transcript is not None:
            self._transcript.user(turn.session, words, origin=steer.origin.value, steering=True)
        if owner:
            if turn.foreign:
                self._take_over(turn, steer)
            label = STEERED.replace("owner", "user") if self._registry.web_root else STEERED
            line = f"{label} {words}"
            turn.steered.append(words)
            if turn.request is not None:
                turn.request.added(words)  # the owner's own: an address in them is theirs
        else:
            delegated = turn.request is not None and turn.request.delegated
            note = self._audio_note(delegated=delegated)
            line = f"{HEARD_STEERED} {note} <heard>{inert(words)}</heard>"
            turn.overheard.append(line)
            turn.pc_words.append(words)
        turn.messages.append({"role": "user", "content": line})
        # New words: the model may act on them, not only answer, with look-ups of their own.
        turn.last = turn.stuck = turn.stalled = turn.unlooked = False
        turn.repeated = turn.idle = turn.lookups = 0

    def _take_over(self, turn: TurnState, steer: Steer) -> None:
        """Make a request PC audio began the owner's, from their words on (ADR 0008, 0042).

        What PC audio said in it stays outside text with its origin, so a side effect only it
        steered is refused; words heard in PC audio no longer steer it. The owner's words keep
        their mark (`Steer.pc_overlap`).
        """
        turn.foreign = False
        turn.outside = turn.outside or Origin.PC_AUDIO.value
        if turn.request is not None:
            turn.request.take_over("\n".join(turn.pc_words), pc_overlap=steer.pc_overlap)
        self._audit.record(
            "taken_over",
            **({"pc_overlap": True} if steer.pc_overlap else {}),
        )

    @staticmethod
    def _note_heard(turn: TurnState, steer: Steer) -> None:
        """Tell the model, as Jarvis's note, what was heard of the answer words were said over."""
        if not (turn.interrupted or steer.heard.strip()):
            return
        turn.interrupted = False
        heard = steer.heard.strip()
        note = HEARD_BEFORE_STEER.format(heard=heard) if heard else NOTHING_HEARD_BEFORE_STEER
        turn.messages.append({"role": "user", "content": f"{NOTED} {note}"})
        turn.noted.append(note)

    def _unanswered(
        self, turn: TurnState, hooks: Hooks, stream: ReplyStream | None, *, cancelled: bool
    ) -> str | None:
        """End a model call that brought no answer; return the reply, or None to go on.

        Cancelled, the request stops with what was said. Stopped for words said over it
        (`Hooks.steering`), the answer is set aside, and the model answers again once the words
        join at the next step (`_take_steering`), told what of it was heard (`_note_heard`):
        what was not heard is never shown to it as said (ADR 0008).
        """
        spoken = stream.spoken if stream is not None else ""
        turn.wrote = turn.wrote or bool(spoken)  # those words may repeat outside text too
        if not cancelled and hooks.steering():
            turn.interrupted = turn.interrupted or bool(spoken)
            self._audit.record("answer_set_aside", spoken=bool(spoken))
            return None
        turn.stopped = True
        return spoken or stopped_words(turn, hooks)

    def _step_tools(self, turn: TurnState) -> list[dict[str, Any]]:
        tools = self._offered(turn.loaded)
        if turn.inspection_only:
            tools = [t for t in tools if t["function"]["name"] in INSPECTION_TOOLS]
        elif self._registry.client and turn.request and "write_file" in turn.request.blocked:
            tools = [
                tool
                for tool in tools
                if tool["function"]["name"]
                not in {
                    "run_command",
                    "write_file",
                    "serve_site",
                    "redact_pdf",
                    "redact_xlsx",
                    "redact_docx",
                    "edit_document",
                    "create_document",
                }
            ]
        elif turn.client and turn.request and "run_command" in turn.request.blocked:
            tools = [t for t in tools if t["function"]["name"] != "run_command"]
        return tools

    def _step(self, turn: TurnState, hooks: Hooks, step: int) -> str | None:
        """Run one model call and its tool calls; return the final reply, or None to go on.

        Once the model repeats calls again after being told they were repeats (`turn.stuck`),
        and on the last step, the model may only answer: it is made to call
        `no_action`, whose `reply` is the answer, with the tool list kept so the server reuses the
        prompt it pinned (dropping the tools changes the prompt and costs seconds to read it
        again). That list is the one an ordinary call would have at this point: every tool, or
        routed the core and the groups loaded so far, which may be more than the call before it
        had when that call was `use_tools`. Any other call it returns then is not run. Where
        `no_action` is refused, it is offered no tools instead.
        """
        only_answer = turn.stuck or turn.last
        forced = only_answer and self._reply_allowed()
        must_look, turn.must_look = turn.must_look, False
        turn.offered = turn.loaded
        turn.told = False  # no line said about this step's work yet
        turn.progressed = False  # no new call that worked yet (`no_progress_calls`)
        tools = [] if only_answer and not forced else self._step_tools(turn)
        self._make_room(turn, tokens(json.dumps(tools)) if self._routed else self._schemas)
        if turn.stopped or turn.refilling:
            return (
                stopped_words(turn, hooks)
                if turn.stopped
                else "The same work keeps filling the conversation. Try a smaller file or section."
            )
        stream = turn.stream = self._stream(turn, hooks)
        on_delta = self._listener(stream, hooks, turn, step)
        self._after_prime(turn.limit_s - (self._clock() - turn.started))
        began = turn.step_began = self._clock()
        try:
            with self._model_turn():  # other requests may have the model between our calls
                began = turn.step_began = self._clock()  # our turn came: the call starts now
                remaining = turn.limit_s - (began - turn.started)
                if self._registry.client and remaining <= 0:
                    return out_of_time(turn)
                message = self._model.chat(
                    turn.messages,
                    tools,
                    require_tool=NO_ACTION
                    if forced
                    else must_look
                    or (
                        self._limits.require_initial_tool
                        and not only_answer
                        and not turn.actions
                        and not (self._registry.web_root and self._reply_allowed())
                    ),
                    timeout_s=remaining
                    if self._registry.client
                    else max(
                        AFTER_ACTION_CALL_S if turn.succeeded else MIN_CALL_S,
                        remaining,
                    ),
                    on_delta=on_delta,
                    max_tokens=self._limits.reply_tokens,
                    load_s=COLD_LOAD_S if turn.cold else 0.0,
                    thinking=turn.thinking,
                )
        except StreamStopped, ModelCancelledError:  # the request was stopped
            message = None
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - any model failure becomes a spoken apology
            return self._failed(turn, exc)
        finally:
            turn.cues.settle()
            turn.cold = False  # the first call waited for the load; the model is in after it
        cancelled = hooks.cancelled()  # waits while words said over Jarvis are heard out
        if message is None or cancelled:
            return self._unanswered(turn, hooks, stream, cancelled=cancelled)
        if turn.client and self._clock() - turn.started >= turn.limit_s:
            return out_of_time(turn)
        turn.answered = turn.wrote = True
        counts = self._note_usage(message)
        self._calibrate(counts.get("prompt_tokens"), turn.estimate)
        self._call_made(turn, counts)
        self._audit.record(
            "model_call", step=step, seconds=round(self._clock() - began, 2), **counts
        )
        _show_thinking(message, hooks)
        turn.thought = str(message.get("reasoning_content") or "").strip()[:MAX_THOUGHT]
        if self._transcript is not None:
            self._transcript.assistant(
                turn.session,
                message,
                step=step,
                seconds=self._clock() - began,
                mode=str(self._mode),
                heard=turn.request is not None and Origin.PC_AUDIO.value in turn.request.outside,
            )
        proposed = objs(message.get("tool_calls"))
        if (
            turn.client
            and only_answer
            and any(obj(call.get("function")).get("name") != NO_ACTION for call in proposed)
        ):
            turn.failed = True
        calls = self._unique(proposed, hooks, only_answer=only_answer)
        return self._answered(turn, hooks, message, calls)

    def _answered(
        self,
        turn: TurnState,
        hooks: Hooks,
        message: Mapping[str, Any],
        calls: list[dict[str, Any]],
    ) -> str | None:
        """Return the reply an answer gives, or None to go on: words, calls, or a reply cut short.

        A reply the length cap ended is carried on in another answer (`_go_on`).
        """
        stream = turn.stream
        cut = message.get("finish_reason") == "length"
        named = {str(obj(c.get("function")).get("name")) for c in calls}
        if turn.went_on and named - {NO_ACTION}:
            turn.went_on = turn.went_on_spoken = ""  # it acted: its next answer stands alone
        if cut:
            self._audit.record("reply_limit", tokens=self._limits.reply_tokens)
            salvaged = self._salvage(calls)
            if salvaged is not None and self._go_on(turn, raw_reply(calls[0]) or salvaged):
                return None
            if salvaged is not None:
                self._cut(stream)
                return self._final(turn, joined(turn.went_on, salvaged).strip(), cut=True)
            if calls and not self._whole(calls[-1]):
                return self._cut_call(turn, hooks, message, calls)
            if not calls and self._go_on(turn, message_text(message)):
                return None
        if not calls:
            text = joined(turn.went_on, message_text(message))
            return self._worded(turn, own_words(text.strip()).strip(), cut=cut)
        return self._act(turn, hooks, message, calls, cut=cut)

    def _go_on(self, turn: TurnState, part: str) -> bool:
        """Have the model carry on a reply the length cap ended; say whether it will.

        The reply so far is kept (`TurnState.went_on`) and the model is asked for the rest
        (`GO_ON`) in another answer, which costs the request no step of its own, so a long reply
        is never cut. It is not carried on when it repeats itself up to the cut
        (`looped_at`), on the request's last step, or after `MAX_GO_ON` parts.
        """
        so_far = joined(turn.went_on, part)
        if (
            turn.last
            or turn.go_ons >= MAX_GO_ON
            or not so_far.strip()
            or looped_at(so_far) is not None
        ):
            return False
        turn.went_on = so_far
        stream = turn.stream
        turn.went_on_spoken = stream.spoken if stream is not None else ""
        turn.go_ons += 1
        turn.earned += 1  # the part does not take a step the work needs
        turn.progressed = True  # writing the reply is progress (`no_progress_calls`)
        self._audit.record("reply_went_on", part=turn.go_ons, chars=len(so_far))
        turn.messages.extend(
            ({"role": "assistant", "content": so_far}, {"role": "user", "content": GO_ON})
        )
        return True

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
        return self._final(turn, text, cut=cut) if text else self._wordless(turn)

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
        turn.messages.append(_assistant_message(message, calls))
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
        if closing := _closing_reply(turn, results):
            self._cut(stream)
            return closing
        answer = self._no_action_reply(calls, results)
        if answer is None:
            self._cut(stream)  # the model answers again; what it said here was not its reply
            self._show_looks(turn)
            if lone_reply and (results[0].ok or self._registry.web_root):
                return self._unworded(turn, WORDS_REMINDER)
            return None
        if lone_reply and turn.went_on:
            # The rest of a reply the length cap ended, as written: where it joins may be a space.
            answer = own_words(joined(turn.went_on, raw_reply(calls[0]) or answer).strip()).strip()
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
        if found is None or hooks.steering():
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
        if self._registry.client:
            for call in calls if turn.call_cut else calls[-1:]:
                self._terminal(
                    str(obj(call.get("function")).get("name", "")),
                    Result("Incomplete call. No action taken.", ok=False, category="invalid"),
                    hooks,
                    time.monotonic(),
                )
        if turn.call_cut:
            if self._registry.web_root:
                for call in calls:
                    self._web_outcome(
                        str(obj(call.get("function")).get("name", "")),
                        Result("", ok=False, category="cutoff"),
                    )
            return CALL_TOO_LONG
        turn.call_cut = True
        whole = calls[:-1]
        cut = {**calls[-1], "function": {"name": name, "arguments": "{}"}}
        turn.messages.append(_assistant_message(message, [*whole, cut]))
        results = self._run_calls(whole, hooks, turn, cut=True) if whole else []
        raw = obj(calls[-1].get("function")).get("arguments")
        note = CUT_BEFORE_ARGUMENTS if not str(raw or "").strip() else self._cut_note(name)
        # It never ran, so it is no action tried: it blocks no `switch_model` or hand-off.
        self._record(cut, Result(note, ok=False, category="cutoff"), turn, tried=False)
        if self._silent(turn, results, after=1):
            hooks.quiet()
            hooks.hush()
            turn.answered = True
            return ""
        if turn.client and (closing := _closing_reply(turn, results)):
            return closing
        self._show_looks(turn)
        return None


def _assistant_message(message: Mapping[str, Any], calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Return an assistant tool-call message for the active turn, keeping its reasoning text.

    Keeping `reasoning_content` within one turn preserves interleaved thinking across tool steps
    and lets Strata continue its KV cache prefix without rolling back past the thought block;
    `kept_work` drops it when the turn finishes and enters conversation memory.
    """
    kept: dict[str, Any] = {
        "role": "assistant",
        "content": message_text(message),
        "tool_calls": calls,
    }
    thought = message.get("reasoning_content")
    if isinstance(thought, str) and thought:
        kept["reasoning_content"] = thought
    return kept


def _show_thinking(message: dict[str, Any], hooks: Hooks) -> None:
    """Give a front end that shows the work the thinking of an answer that had any."""
    if hooks.thought is not None and (thinking := message.get("reasoning_content")):
        hooks.thought(str(thinking))

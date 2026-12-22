"""The agent whose requests the Rust engine works out (`[agent] engine = "rust"`, ADR 0071).

The engine asks the model, decides the next step and checks what an answer claims. All that touches
the PC or the owner stays here: each tool runs in this process, let through by `CallGate` as ever,
with its audit events, and the conversation, the transcripts and long-term memory are kept as the
Python agent keeps them. A request heard in PC audio is still answered by the Python agent.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import weakref
from functools import partial
from typing import TYPE_CHECKING, Any, Final, cast, override

from jarvis.agent.claims import partial_reply
from jarvis.agent.constants import (
    CALL_TOO_LONG,
    COLD_LOAD_S,
    LOST,
    LOST_AFTER,
    NO_ACTION,
    NO_ENGINE,
    PRIME_S,
    STOPPED,
    TOO_LONG_ALONE,
    TOO_LONG_ALONE_AFTER,
    TOO_LONG_WORK,
)
from jarvis.agent.content import message_cost, message_text
from jarvis.agent.endings import after_acting, nothing_said, out_of_time, stopped_words
from jarvis.agent.hooks import Hooks
from jarvis.agent.steps import raw_reply
from jarvis.agent.stream import Meter
from jarvis.jsonutil import obj, objs
from jarvis.memory import MAX_THOUGHT, Conversation, fold_view, tokens
from jarvis.model import Delta, ModelCancelledError, ModelError, Thinking
from jarvis.operations import ArgumentError, validate_args
from jarvis.policy import Origin
from jarvis_host import enginelink
from jarvis_host.enginegiven import Work
from jarvis_host.engineprogram import EngineLostError, EngineProgram, NoEngineError
from jarvis_host.enginerequest import LOOK_S, EngineRequest, Side
from jarvis_host.enginetold import EngineTold

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from jarvis.agent.hooks import Progress
    from jarvis.agent.turn import TurnState
    from jarvis.memory import Turn
    from jarvis.model import StrataModel
    from jarvis_host.enginerequest import ToolCall

log = logging.getLogger(__name__)

LATE_S: Final = 5.0  # past a request's time, for the engine to end it by itself


class EngineAgent(EngineTold):
    """An `Agent` whose requests an engine works out; everything around a request is `Agent`'s."""

    engine: EngineProgram
    _busy: threading.Lock  # one request at a time is all an engine takes
    _read: Sequence[dict[str, Any]] = ()  # the tools the model last read in a request
    _left: TurnState | None = None  # the request that no engine has ended

    def use_engine(self, path: Path) -> None:
        """Have the engine at `path` answer from now on. It starts at once and stays."""
        self.engine, self._busy = EngineProgram(path), threading.Lock()
        weakref.finalize(self, self.engine.close)
        starts = partial(_begins, self.engine)
        threading.Thread(target=starts, name="jarvis-engine-start", daemon=True).start()

    # One request

    @override
    def _converse(self, hooks: Hooks, turn: TurnState) -> str:
        if turn.foreign or turn.pc_words:  # the engine knows no words of another than the owner
            return super()._converse(hooks, turn)
        self._left = turn
        if hooks.cancelled():
            turn.stopped = True
            return stopped_words(turn, hooks)
        self._after_prime(turn.limit_s - (self._clock() - turn.started))
        if self._model.is_loaded() is False:
            turn.limit_s += COLD_LOAD_S
            turn.cold = True
            turn.cues.start()
        if not self._free(hooks, turn):
            return stopped_words(turn, hooks) if turn.stopped else out_of_time(turn)
        work = Work(turn, hooks, self._conversation())
        request = EngineRequest(self.engine.line, self._side(work), hooks, cold=turn.cold)
        try:
            finish = request.run(self._start(work))
        except EngineLostError as lost:
            started = not isinstance(lost, NoEngineError)
            what = "the engine was lost during a request" if started else "no engine for a request"
            log.error(what)  # ruff: ignore[logging-error-instead-of-exception] - the audit has it
            self._audit.record("engine_lost", started=started)
            return self._lost(turn, hooks, late=request.late, started=started)
        finally:
            self._busy.release()
            turn.cues.settle()
        if turn.switch:
            return ""
        _tell_ends(objs(obj(finish.get("turn")).get("work")), request.ended_after)
        reply = self._ended(finish, work)
        self._left = turn if request.late else None
        return self._lost(turn, hooks, late=True) if request.late else reply

    @staticmethod
    def _lost(turn: TurnState, hooks: Hooks, *, late: bool, started: bool = True) -> str:
        """Say what became of a request that the engine did not end, or not in time.

        One that never `started` is told as that: asking again would change nothing.
        """
        if turn.switch:
            return ""  # it is answered again in the mode it asked for
        if hooks.cancelled():
            turn.stopped = True
            return stopped_words(turn, hooks)
        if late:
            turn.stopped = False
            return out_of_time(turn)
        turn.failed = True
        if not started:
            return NO_ENGINE
        return after_acting(turn, LOST_AFTER if turn.succeeded or turn.uncertain else LOST)

    def _free(self, hooks: Hooks, turn: TurnState) -> bool:
        """Take the engine once it is done reading ahead, or return that the request ended first."""
        while not self._busy.acquire(timeout=LOOK_S):
            if hooks.cancelled():
                turn.stopped = True
                return False
            if self._clock() - turn.started > turn.limit_s:
                return False
        return True

    @override
    def _steered_over(self, reply: str, hooks: Hooks, turn: TurnState) -> bool:
        # The engine asked whether its answer was heard (`_heard_out`) before it ended. Words said
        # over a request that no engine ended are the next request: this one, begun again, might
        # find no engine for ever, and would do again what it had done.
        over = not turn.said and super()._steered_over(reply, hooks, turn)
        return over and turn is not self._left

    # Reading ahead

    @override
    def _reading(
        self, remembered: Sequence[dict[str, Any]] | None = None, groups: Sequence[str] = ()
    ) -> Callable[[], object]:
        thinking = self._limits.thinking
        failure: list[Exception] = []

        def ask(
            body: Mapping[str, Any],
            seconds: float,
            cancelled: Callable[[], bool],
            on_delta: Callable[[Delta], None],
        ) -> dict[str, Any]:
            del on_delta
            try:
                return self._chat_model().chat(
                    objs(body.get("messages")),
                    self._as_ever(body),
                    timeout_s=min(seconds, PRIME_S),
                    max_tokens=1,
                    thinking=None if thinking is None else Thinking(thinking.effort, 1),
                    cancelled=cancelled,
                )
            except ModelError as exc:
                failure.append(exc)
                raise

        memory = Conversation(0) if remembered is None else self._conversation()[0]
        start = {**self._begins(groups, memory, self._instructions()), "parts": [], "prime": True}

        def reads() -> None:
            with self._busy:
                request = EngineRequest(self.engine.line, Side(ask=ask), Hooks())
                finish = request.run(start)
            if finish["outcome"] != "completed":
                raise failure[0] if failure else EngineLostError
            # Else it was read, or the chat will be summarized before the next request reads it.

        return reads

    def _chat_model(self) -> StrataModel:
        return cast("StrataModel", self._model)

    def _side(self, work: Work) -> Side:
        return Side(
            ask=partial(self._ask, work),
            admit=partial(self._admit_there, work),
            ran=partial(self._ran_there, work),
            cut_args=partial(self._cut_args, work),
            event=partial(self._engine_tells, work),
            audit=partial(self._engine_audit, work),
            steered=partial(self._steered, work),
            noticed=partial(self._take_notice, work.turn),
            heard_out=partial(self._heard_out, work),
            overdue=partial(self._overdue, work.turn),
        )

    def _overdue(self, turn: TurnState) -> bool:
        return self._clock() - turn.started > turn.limit_s + LATE_S

    # What the engine asks for

    def _ask(
        self,
        work: Work,
        body: Mapping[str, Any],
        seconds: float,
        cancelled: Callable[[], bool],
        on_delta: Callable[[Delta], None],
    ) -> dict[str, Any]:
        """Ask the model, and keep what it answered to the request itself (not to a summary).

        Raises:
            ModelCancelledError: the answer is no longer wanted.
        """
        turn, hooks = work.turn, work.hooks
        asked, takes = body.get("stream") is True, _longest_reply(body)
        body = {**body, "tools": self._as_ever(body)}
        only_answers = False
        if asked:
            only_answers, body = self._as_it_may_answer(work, self._thinks_as_set(body))
            work.goes_on = False
            tools = self._read = objs(body.get("tools"))
            groups = {self._registry.group_for(tool["function"]["name"]) for tool in tools}
            turn.offered = tuple(group for group in groups if group is not None)
            turn.estimate = tokens(json.dumps(tools)) + sum(
                message_cost(message) for message in objs(body.get("messages"))
            )
        progress = hooks.progress

        def tell(now: Progress) -> None:
            turn.rate = now.rate or turn.rate
            if progress is not None:
                progress(now)

        meter = Meter(tell, self._clock, work.answers + 1, turn.done[-1] if turn.done else "")

        written, work.raw = _Written(), ""

        def heard(piece: Delta) -> None:
            before, work.raw = work.raw, written.feed(piece)
            meter.feed(piece)
            if only_answers and piece.call is not None:  # the engine offered no tool to answer with
                piece = Delta(work.raw.removeprefix(before))
            on_delta(piece)

        try:
            with self._model_turn():
                began = turn.step_began = self._clock()
                message = enginelink.ask_model(
                    self._chat_model(),
                    body,
                    seconds=seconds,
                    cancelled=cancelled,
                    on_delta=heard if asked and self._shows(hooks) else None,
                    load_s=COLD_LOAD_S if turn.cold else 0.0,
                )
        except ModelCancelledError:
            raise  # nobody waits for it any more
        except Exception as exc:
            work.failure = exc
            raise
        finally:
            turn.cues.settle()
            turn.cold = False
        work.failure = None
        if asked:
            self._answered_by_model(work, message, self._clock() - began)
        if not asked:
            return message
        calls = calls_of(message)
        words = only_answers or self._beyond(calls, takes)
        work.again = message if words and self._repeated(calls) else None
        return _in_words(message) if words else message

    def _thinks_as_set(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """Give an effort the tokens the settings give it: of a middle one the engine guesses."""
        levels = (self._limits.thinking, *self._limits.raised)
        effort, tokens = body.get("reasoning_effort"), body.get("reasoning_budget_tokens")
        level = next((level for level in levels if level and level.effort == effort), None)
        if level is None or not isinstance(tokens, int):
            return body
        most = int(body.get("max_tokens") or 0) - tokens + level.tokens
        return {**body, "reasoning_budget_tokens": level.tokens, "max_tokens": most}

    def _as_it_may_answer(
        self, work: Work, body: Mapping[str, Any]
    ) -> tuple[bool, Mapping[str, Any]]:
        """Return whether the model may only answer now, and the call that has it do so."""
        may_reply = work.goes_on or self._reply_allowed()
        if work.answers > 0 and may_reply and not body["tools"]:
            return True, self._answers_now(body, forced=not work.goes_on)
        return False, self._acts_first(body, work.turn)

    def _beyond(self, calls: Sequence[dict[str, Any]], takes: int) -> bool:
        """Whether a lone reply call is one that the engine would refuse, though Jarvis takes it.

        The engine knows no count of how often to say it, and takes `takes` characters.
        """
        op = self._registry.get(NO_ACTION)
        if len(calls) != 1 or op is None or not self._reply_allowed():
            return False
        function = obj(calls[0].get("function"))
        if function.get("name") != NO_ACTION:
            return False
        try:
            args = validate_args(op, self._arguments(function))
        except ArgumentError, ValueError, RecursionError:
            return False
        return bool(args.keys() - {"reply"}) or len(str(args.get("reply", ""))) > takes

    def _as_ever(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Return the tools of a model call in the order and words Jarvis has always had for them.

        The engine lists its own first, and has other words for the three it answers itself.
        """
        offered = {tool["function"]["name"] for tool in objs(body.get("tools"))}
        schemas = self._registry.tool_schemas()
        return [schema for schema in schemas if schema["function"]["name"] in offered]

    def _answers_now(self, body: Mapping[str, Any], *, forced: bool) -> Mapping[str, Any]:
        """Have the model answer in a `no_action` call where the engine offers it no tools.

        The list of tools stays, so the server goes on from the prompt it holds. Without it the
        whole prompt would be read again.
        """
        tools = list(self._read)
        choice = {"type": "function", "function": {"name": NO_ACTION}} if forced else "auto"
        return {**body, "tools": tools, "tool_choice": choice} if tools else body

    def _acts_first(self, body: Mapping[str, Any], turn: TurnState) -> Mapping[str, Any]:
        """Have the model call a tool before it answers, `no_action` among them."""
        first = self._limits.require_initial_tool and not turn.actions
        if first and body.get("tool_choice") == "auto":
            return {**body, "tool_choice": "required"}
        return body

    def _answered_by_model(self, work: Work, message: Mapping[str, Any], seconds: float) -> None:
        turn = work.turn
        turn.answered = turn.wrote = True
        turn.told = False  # no line said about this answer's calls yet
        counts = self._note_usage(message)
        self._calibrate(counts.get("prompt_tokens"), turn.estimate)
        self._call_made(turn, counts)
        self._audit.record("model_call", step=work.answers, seconds=round(seconds, 2), **counts)
        if message.get("finish_reason") == "length":
            self._audit.record("reply_limit", tokens=self._limits.reply_tokens)
        calls = objs(message.get("tool_calls"))
        work.wrote = message_text(message) or (raw_reply(calls[0]) or "" if calls else "")
        work.called = str(obj(calls[-1].get("function")).get("name")) if calls else ""
        turn.thought = str(message.get("reasoning_content") or "").strip()[:MAX_THOUGHT]
        request = turn.request
        if self._transcript is not None:
            self._transcript.assistant(
                turn.session,
                message,
                step=work.answers,
                seconds=seconds,
                mode=str(self._mode),
                heard=request is not None and Origin.PC_AUDIO.value in request.outside,
            )
        work.answers += 1
        turn.idle += 1  # until a call of it brings something new (`_goes_nowhere`)
        if calls and request is not None:
            request.next_message(len(calls))

    # How it ends

    def _ended(self, finish: Mapping[str, Any], work: Work) -> str:
        """Take over what the engine kept of the request, and return its reply."""
        turn, hooks = work.turn, work.hooks
        kept, outcome = obj(finish.get("turn")), finish.get("outcome")
        turn.messages[turn.first + 1 :] = objs(kept.get("work"))
        work_of_it = turn.messages[turn.first + 1 :]
        said = "\n".join(message_text(row) for row in work_of_it if row.get("role") == "user")
        turn.steered = [line for line in turn.steered if line not in said]
        chat = obj(obj(finish.get("chat")).get("data"))
        if self._routed:
            turn.loaded = tuple(str(name) for name in chat.get("groups") or ())
        self._fold(chat, work.sent)
        if outcome == "completed":
            turn.said = True
            reply = str(finish.get("reply") or "")
            work.said = [line for line in work.said if line not in reply]
            self._no_answer(work)
            reply = reply.replace(STOPPED, "").strip() or reply
            return reply if work.again is None else self._said_again(work.again, reply, hooks)
        if outcome == "stopped" or finish.get("code") == "stopped" or hooks.cancelled():
            turn.stopped = True
            heard = str(kept.get("reply") or "") if kept.get("spoken") else ""
            turn.wrote = turn.wrote or bool(heard)  # those words may repeat outside text too
            return heard or stopped_words(turn, hooks)
        return self._without_answer(finish, work)

    def _said_again(self, asked: Mapping[str, Any], reply: str, hooks: Hooks) -> str:
        """Say an answer as often as the owner asked for: the model wrote it once, with a count."""
        if (op := self._registry.get(NO_ACTION)) is None:
            return reply
        args = obj(self._arguments(obj(calls_of(asked)[0].get("function"))))
        every = op.run({**args, "reply": reply}).spoken
        if hooks.speak is not None and (rest := every.removeprefix(reply).strip()):
            hooks.speak(rest)
        return every

    def _without_answer(self, finish: Mapping[str, Any], work: Work) -> str:
        """Say why the request has no answer, and what it did first."""
        turn, code = work.turn, finish.get("code")
        if work.failure is not None:
            said = self._failed(turn, work.failure)
            # What its calls brought is the bulk then, not the owner's words.
            return TOO_LONG_WORK if said == TOO_LONG_ALONE and turn.actions else said
        ends: dict[object, Callable[[TurnState], str]] = {
            "timed_out": out_of_time,
            "no_answer": out_of_time,  # the model was still writing
            "no_words": nothing_said,
            "call_cut": lambda _turn: CALL_TOO_LONG,
            "context_full": self._too_long,
        }
        if code in ends:
            return ends[code](turn)
        log.error("the engine gave no answer (%s)", code or "no code")
        turn.failed = True
        return after_acting(turn, LOST_AFTER if turn.succeeded or turn.uncertain else LOST)

    def _too_long(self, turn: TurnState) -> str:
        """Say that the request and its work do not fit the model's window by themselves."""
        turn.failed = True
        self._audit.record("request_too_long", tokens=turn.estimate)
        if turn.succeeded or turn.uncertain:
            return after_acting(turn, TOO_LONG_ALONE_AFTER)
        return TOO_LONG_WORK if turn.actions else TOO_LONG_ALONE

    def _fold(self, chat: Mapping[str, Any], sent: tuple[Conversation, list[Turn]]) -> None:
        """Take over a summary the engine wrote to make room in the middle of the request."""
        upto, summary = chat.get("summary_upto"), chat.get("summary")
        if type(upto) is not int or upto <= 0 or not isinstance(summary, str) or not summary:
            return
        seen, turns = sent
        names = {turn.uid for turn in turns[:upto]}
        if self._shared is not None and seen.budget < self._memory.budget:
            fold_view(self._memory, self._shared.channel, seen, (turns[:upto], summary))
            return
        kept = self._memory.turns
        last = max((at for at, turn in enumerate(kept, 1) if turn.uid in names), default=0)
        self._memory.fold(kept[:last], summary)


def _begins(engine: EngineProgram) -> None:
    with contextlib.suppress(EngineLostError):  # the log says why, and a request tries again
        engine.line()


class _Written:
    """An answer as the model writes it: its words, or the reply in its `no_action` call."""

    def __init__(self) -> None:
        super().__init__()
        self._words = self._arguments = ""
        self._replies = False

    def feed(self, piece: Delta) -> str:
        """Take a piece in, and return the answer so far."""
        if piece.call is None:
            self._words += "" if piece.thinking else piece.text
        elif piece.call == 0:
            self._replies = self._replies or piece.name == NO_ACTION
            self._arguments += piece.arguments
        reply = partial_reply(self._arguments) if self._replies else None
        return self._words if reply is None else reply


def _tell_ends(work: Sequence[dict[str, Any]], calls: Sequence[ToolCall]) -> None:
    """Put what tools did after the engine's end where it says that nobody knows."""
    for call in calls:
        rows = [row for row in work if row.get("tool_call_id") == call.call]
        if rows:
            rows[-1]["content"] = call.read


def _in_words(message: dict[str, Any]) -> dict[str, Any]:
    """Return an answer that came in a lone `no_action` call as the words it is."""
    calls = objs(message.get("tool_calls"))
    reply = raw_reply(calls[0]) if len(calls) == 1 else None
    if reply is None or obj(calls[0].get("function")).get("name") != NO_ACTION:
        return message
    kept = {key: value for key, value in message.items() if key != "tool_calls"}
    cut = message.get("finish_reason") == "length"
    return {**kept, "content": reply, "finish_reason": "length" if cut else "stop"}


def _longest_reply(body: Mapping[str, Any]) -> int:
    """Return how many characters the engine takes in a reply call, 0 where it offers none."""
    for tool in objs(body.get("tools")):
        function = obj(tool.get("function"))
        if function.get("name") == NO_ACTION:
            fields = obj(obj(function.get("parameters")).get("properties"))
            return int(obj(fields.get("reply")).get("maxLength") or 0)
    return 0


def calls_of(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the tool calls of the model's answer."""
    return objs(message.get("tool_calls"))

"""The `Agent` layer for what a model call cost, how it failed, and a glance at a picture."""

import logging
import re
from typing import TYPE_CHECKING, Any

from jarvis.agent.claims import model_failure
from jarvis.agent.constants import (
    CALIBRATION_CUSHION,
    CONTEXT_FULL,
    CONTEXT_FULL_AFTER,
    CONTEXT_MARGIN,
    MAX_TOKEN_RATIO,
    MIN_TOKEN_RATIO,
    NO_ACTION,
    RATIO_STEP,
    TOO_LONG_ALONE,
    TOO_LONG_ALONE_AFTER,
    TOO_LONG_WORK,
    WATCH_ANSWER_TOKENS,
    WATCH_CHECK_S,
    WATCH_NOTE,
)
from jarvis.agent.content import message_cost
from jarvis.agent.endings import after_acting
from jarvis.agent.memory import AgentMemory
from jarvis.failures import MAX_AUDIT_TEXT
from jarvis.jsonutil import obj, objs
from jarvis.memory import message_text
from jarvis.model import ModelContextError
from jarvis.policy import Verdict, decide

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.agent.turn import TurnState
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)

_YES = re.compile(  # quotes, bold or italics around it: still a yes
    r"[\s\"'*_`]*yes(?![a-z0-9])", re.IGNORECASE
)


class AgentUsage(AgentMemory):
    """What a model call cost and how it failed, and a glance at a picture."""

    def _reply_allowed(self) -> bool:
        """Whether `no_action`, the call that carries a reply, runs even with outside text in."""
        op = self._registry.get(NO_ACTION)
        return op is not None and (decide(op, NO_ACTION, self._overrides).verdict is Verdict.RUN)

    def sees(self) -> bool:
        """Whether the model of the mode Jarvis is in can see pictures."""
        return self._pictures

    def glance(self, picture: Picture, condition: str) -> bool:
        """Return whether `picture` shows `condition`, from one model call.

        This is one check by the same model, not another agent: no conversation, no memory,
        nothing kept, and no call it returns is ever run. The call starts like a request's own
        (the same prompt and tool list, so the server's pinned prompt is reused) and makes the
        model answer through `no_action`; only that call's `reply` is read, and only a leading
        YES counts. The picture is outside data. A model that does not answer is an error the
        caller counts as a failed check.
        """
        content: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": picture.data_url()}},
            {"type": "text", "text": WATCH_NOTE.replace("{condition}", condition)},
        ]
        forced = self._reply_allowed()
        self._primed = ""  # the server's cache now holds this check's prompt
        with self._modes.answering():  # no mode switch restarts the model under this call
            message = self._model.chat(
                [
                    {"role": "system", "content": self._instructions(owner=False)},
                    {"role": "user", "content": content},
                ],
                self._registry.tool_schemas() if forced else [],
                require_tool=NO_ACTION if forced else False,
                max_tokens=WATCH_ANSWER_TOKENS,
                timeout_s=WATCH_CHECK_S,
            )
        return _YES.match(self._glanced(message, forced=forced)) is not None

    def _glanced(self, message: Mapping[str, Any], *, forced: bool) -> str:
        """Return the words of a check's answer: the `reply` of its `no_action` call, never run."""
        if not forced:
            return message_text(message)
        for call in objs(message.get("tool_calls")):
            function = obj(call.get("function"))
            if function.get("name") != NO_ACTION:
                continue
            try:
                arguments = obj(self._arguments(function))
            except ValueError, RecursionError:
                return ""
            return str(arguments.get("reply", ""))
        return ""

    def _note_usage(self, message: Mapping[str, Any]) -> dict[str, int]:
        """Update context use and writing rate, and return token counts for the audit."""
        usage = obj(message.get("usage"))
        timings = obj(message.get("timings"))
        counts = {
            key: count
            for key, count in (
                ("prompt_tokens", usage.get("prompt_tokens")),
                ("completion_tokens", usage.get("completion_tokens")),
                ("reused_tokens", timings.get("cache_n")),
            )
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0
        }
        if "prompt_tokens" in counts and "completion_tokens" in counts:
            self._last_used = counts["prompt_tokens"] + counts["completion_tokens"]
        made, spent = timings.get("predicted_n"), timings.get("predicted_ms")
        if isinstance(made, int) and isinstance(spent, int | float) and spent > 0:
            self._written[0] += made
            self._written[1] += float(spent)
        return counts

    def _failed(self, turn: TurnState, exc: Exception) -> str:
        """Audit a model call that failed and return what the owner hears.

        A request too long for the window first makes room (`_overflowed`).
        """
        self._audit.record("model_error", error=str(exc)[:MAX_AUDIT_TEXT])
        turn.failed = True
        if isinstance(exc, ModelContextError):
            log.warning("the request did not fit the model's context: %s", exc)
            made_room = self._overflowed(turn, exc.prompt_tokens)
            # After an action, "ask again" would have it done twice.
            if turn.succeeded or turn.uncertain:
                return after_acting(turn, CONTEXT_FULL_AFTER if made_room else TOO_LONG_ALONE_AFTER)
            if made_room:
                return CONTEXT_FULL
            # Past the request's own words come what its calls brought: then that is the bulk.
            return TOO_LONG_WORK if len(turn.messages) > turn.first + 1 else TOO_LONG_ALONE
        log.warning("the model did not answer: %s", exc)
        return after_acting(turn, model_failure(exc))

    def _calibrate(self, counted: int | None, estimated: int) -> None:
        """Take the server's count of a call's prompt as how dense the text is against the estimate.

        Text the tokenizer reads at fewer characters a token than `CHARS_PER_TOKEN` (another
        script, code) raises the ratio so the window shrinks before a request overflows it; text
        read at more characters a token lowers it (with `CALIBRATION_CUSHION`, never below
        `MIN_TOKEN_RATIO`) so the full context window is usable instead of compacting early.
        """
        if counted is None or estimated <= 0:
            return
        raw = counted / estimated
        target = raw if raw >= 1.0 else min(1.0, raw * CALIBRATION_CUSHION)
        ratio = min(MAX_TOKEN_RATIO, max(MIN_TOKEN_RATIO, target))
        if abs(ratio - self._ratio) < RATIO_STEP:
            return
        self._ratio = ratio
        self._set_budgets()

    def _overflowed(self, turn: TurnState, counted: int | None) -> bool:
        """Make room after the server refused a request too long for its window; return if it did.

        The server's count corrects the estimate, then the oldest of the conversation the request
        was given (the owner's, or a call's) goes until it fits; the refused request is not
        remembered (`_close`). When the request is too long on its own, so that forgetting the
        whole conversation would not make it fit, the conversation is kept and False returned.
        """
        self._calibrate(counted, turn.estimate)
        memory = self._given(call=turn.foreign)
        memory.budget = min(memory.budget, self._memory_budget())
        if counted is not None and turn.estimate:
            limits = self._limits
            room_real = max(0, limits.context_tokens - limits.answer_tokens - CONTEXT_MARGIN)
            remembered = sum(message_cost(message) for message in turn.messages[1 : turn.first])
            # Judged in the server's count, of which the request has its share of the estimate:
            # the estimate alone misses what the server reads denser (a long result, say).
            alone = counted * (turn.estimate - remembered) / turn.estimate
            if alone > room_real:
                self._set_budgets()
                self._audit.record("request_too_long", tokens=counted)
                return False
            over = max(0, int((counted - room_real) / self._ratio))
            memory.budget = max(0, min(memory.budget, memory.cost() - over))
        dropped = memory.drop_to_fit()
        self._set_budgets()
        self._audit.record("memory_trimmed", turns=dropped)
        if not turn.foreign and self._shared is None:
            # The shared conversation is written once the request is done: written now, the
            # other side's newer one could take the trimmed one's place under the retry.
            self._save_memory()
        return True

    def last_rate(self) -> float | None:
        """Return how fast the model wrote in the last request, in tokens per second."""
        made, spent = self._written
        return made / (spent / 1000) if made and spent else None

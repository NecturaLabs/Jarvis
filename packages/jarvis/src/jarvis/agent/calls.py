"""The `Agent` layer that runs the calls of one model message and records what each did."""

import contextvars
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from jarvis import wording
from jarvis.agent.claims import asked_args, call_outcome
from jarvis.agent.constants import (
    CANT_SEE,
    LOOKED_ENOUGH,
    MAX_AUDIT_TEXT,
    MAX_LOOK_UPS_KEPT,
    MAX_SIDE_BY_SIDE,
    MAX_SOUND_PARTS,
    NO_ACTION,
    NO_SOUND,
    NOT_RUN_STEERED,
    PART_SECONDS,
    PATH_ARG,
    PRINTS_PATHS,
    READ_FILE,
    SEEN_NEXT,
    SWITCH_MODEL,
    THINK_HARDER,
    THINKING,
)
from jarvis.agent.content import ON_THE_PC_VALUES, handed_body, wrapped_data
from jarvis.agent.endings import tally
from jarvis.agent.gate import AgentGate
from jarvis.agent.limits import call_name, tell_owner
from jarvis.agent.narration import asks_thorough
from jarvis.agent.turn import REPEATED, ApprovedCall, TurnState
from jarvis.grounding import printed_paths, read_path
from jarvis.jsonutil import obj
from jarvis.memory import PRIVATE_ORIGINS
from jarvis.operations import (
    CITATION_CHARS,
    DATA_WRAP_CHARS,
    OperationError,
    OperationStoppedError,
    Result,
    cut_inert,
    inert_chars,
)
from jarvis.policy import ON_THE_PC, TRUSTED_ORIGINS, Origin
from jarvis.todos import NAME as TODO_WRITE
from jarvis.todos import Status
from jarvis.toolgroups import USE_TOOLS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.agent.hooks import Hooks
    from jarvis.operations import Operation, Request

_UNKNOWN = "unknown operation"
_NOT_LOOK_UPS = frozenset(
    {NO_ACTION, THINK_HARDER, SWITCH_MODEL, USE_TOOLS, "stay_quiet", TODO_WRITE, "ask_owner"}
)
_WAYS_TO_GO_ON = frozenset({THINK_HARDER, SWITCH_MODEL, USE_TOOLS})
_WEB_LOOKUPS = frozenset({"web_search", "web_read", "reddit_search", "reddit_read"})
MAX_DISCOVERIES = 8
MAX_REPEATED_MESSAGES = 2  # messages in a row of repeated calls alone before the model must answer


def _normalized_url(raw: str) -> str:
    stripped = raw.strip()
    try:
        parts = urlsplit(stripped)
        if parts.scheme and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    except ValueError:
        pass
    return stripped


def _web_failed_stagnant(turn: TurnState, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    hint = ""
    if name == "web_read" and isinstance(url_raw := args.get("url"), str) and url_raw.strip():
        target = _normalized_url(url_raw)
        turn.opened_urls.add(target)
        if target not in turn.search_urls and (turn.search_urls - turn.opened_urls):
            hint = (
                "Note: that URL was not in the search results. "
                "Open a returned URL from web_search with web_read instead of guessing links."
            )
    err_key = hashlib.sha256(
        f"{name}\0err\0{json.dumps(args, sort_keys=True, ensure_ascii=False)}".encode()
    ).hexdigest()
    stagnant = err_key in turn.web_evidence
    turn.web_evidence.add(err_key)
    return stagnant, hint


def web_stagnant_and_hint(
    turn: TurnState, name: str, args: dict[str, Any], result: Result
) -> tuple[bool, str]:
    """Track web lookup evidence, detect repeated search results, and hint unread result URLs."""
    if name not in _WEB_LOOKUPS:
        return False, ""
    if not result.ok:
        return _web_failed_stagnant(turn, name, args)
    if name in {"web_search", "reddit_search"}:
        text = result.text
        if name == "web_search":
            for line in text.splitlines():
                candidate = line.strip()
                if candidate.startswith(("http://", "https://")):
                    turn.search_urls.add(_normalized_url(candidate))
        body = text.split("\n", 1)[1] if text.startswith("Results for ") and "\n" in text else text
        key = hashlib.sha256(f"{name}\0{body}".encode()).hexdigest()
        stagnant = key in turn.web_evidence
        turn.web_evidence.add(key)
        if stagnant and name == "web_search" and (turn.search_urls - turn.opened_urls):
            return (
                True,
                (
                    "Note: this search returned the same results as before. "
                    "Open an unread URL from the search results with web_read "
                    "instead of repeating web_search."
                ),
            )
        return stagnant, ""
    if name == "web_read" and isinstance(url_raw := args.get("url"), str) and url_raw.strip():
        turn.opened_urls.add(_normalized_url(url_raw))
    key = hashlib.sha256(f"{name}\0{result.text}".encode()).hexdigest()
    stagnant = key in turn.web_evidence
    turn.web_evidence.add(key)
    return stagnant, ""


@dataclass(frozen=True, slots=True)
class _Caught:
    """What an operation run in a worker thread returned or raised, to report in order."""

    outcome: Result | Exception
    seconds: float = 0.0  # how long the run took

    def get(self, _args: dict[str, Any]) -> Result:
        """Return the result; what the run raised is raised again here, in the agent's thread."""
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _citation_hook(turn: TurnState, result: Result, cap: int) -> Callable[[str, str], str] | None:
    if not turn.hooks or not result.ok or not result.reference or cap <= CITATION_CHARS:
        return None
    return turn.hooks.cite if result.origin in {Origin.FILE, Origin.WEB} else None


def _replies(calls: list[dict[str, Any]]) -> bool:
    """Whether a message's calls are the reply call alone: the answer, not an action."""
    return len(calls) == 1 and call_name(calls[0]) == NO_ACTION


def _caught(
    run: Callable[[dict[str, Any]], Result],
    args: dict[str, Any],
    cancelled: Callable[[], bool] = lambda: False,
) -> _Caught:
    """Run an operation in a worker thread and keep its outcome for the agent's own thread.

    A look-up still waiting for a worker when the request is stopped does not start.
    """
    if cancelled():
        return _Caught(Result("Stopped: Jarvis is shutting down.", ok=False, category="cancelled"))
    began = time.monotonic()
    try:
        outcome: Result | Exception = run(args)
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised again in the agent's thread
        outcome = exc
    return _Caught(outcome, time.monotonic() - began)


class AgentCalls(AgentGate):
    """Running the calls of one model message and recording what each did."""

    def _skipped_mode(self, call: dict[str, Any]) -> str:
        try:
            args = self._arguments(obj(call.get("function")))
        except ValueError, RecursionError:
            return ""
        if not isinstance(args, dict):
            return ""
        mode = args.get("mode", "shell")
        return mode if isinstance(mode, str) and mode in {"check", "shell"} else ""

    def _run_calls(
        self, calls: list[dict[str, Any]], hooks: Hooks, turn: TurnState, *, cut: bool = False
    ) -> list[Result]:
        """Run the calls of one assistant message and add their results to the conversation.

        `cut` says the length cap ended the message, so these may not be all it was to hold.
        """
        if turn.request is not None:
            turn.request.next_message(
                len(calls)
            )  # these calls were written before any of their results
        results: list[Result] = []
        if any(call_name(call) == SWITCH_MODEL for call in calls) and self._offers_switch():
            ran = self._run_switch(calls, hooks, turn, cut=cut)
            alone = len(calls) == 1 and not cut  # beside other calls, none of them was tried
            return [
                self._record(call, result, turn, tried=alone)
                for call, result in zip(calls, ran, strict=True)
            ]
        for group in self._side_by_side(calls, turn):
            if turn.client and any(r.ends and not r.ok and r.spoken for r in results):
                waits = Result("Request ended before this call.", ok=False, category="blocked")
            elif hooks.steering() and (hooks.steer_cuts_answer or not _replies(calls)):
                # Words were said while an earlier call ran: these wait for the model to read
                # them (`Hooks.steering`). They never ran, so they are no actions tried. A typed
                # steer leaves the reply call alone: its answer is already on the page, and the
                # words go out as the next request (`Hooks.steer_cuts_answer`).
                waits = Result(NOT_RUN_STEERED, ok=False)
            elif self._lookups_left(turn) == 0 and call_name(group[0]) != NO_ACTION:
                waits = Result(LOOKED_ENOUGH, ok=False)
            else:
                ran = self._run_group(group, hooks, turn)
                results += (
                    self._record(call, self._play(result, hooks, turn), turn)
                    for call, result in zip(group, ran, strict=True)
                )
                continue
            for call in group:
                if self._registry.client:
                    if call_name(call) == "run_command":
                        waits = replace(waits, command_mode=self._skipped_mode(call))
                    self._terminal(call_name(call), waits, hooks, time.monotonic())
                results.append(self._record(call, waits, turn, tried=False))
        # A repeat is told to use the result it already has, and the request goes on; a model that
        # only repeats calls again after reading that is stuck, and may only answer.
        no_change = bool(results) and all(
            r is REPEATED
            or id(call) in turn.web_stagnant_calls
            or (turn.client and r.reason in {"outside_target", "outside_effect"})
            for call, r in zip(calls, results, strict=False)
        )
        turn.repeated = turn.repeated + 1 if no_change else 0
        turn.stuck = turn.repeated >= MAX_REPEATED_MESSAGES
        return results

    def _play(self, result: Result, hooks: Hooks, turn: TurnState) -> Result:
        """Play the sound a result carries; a channel that cannot play it gets a failure instead.

        A `play` hook that hands the sound to another process (the chat window gives a song to the
        voice service) may refuse it with an `OperationError`, or `OperationStoppedError` when the
        owner stopped the singing: the model is told that, and the request goes on.
        """
        if result.sound is None:
            return result
        if hooks.play is None:
            self._audit.record("sound_not_played", reason="no sound on this channel")
            return Result(NO_SOUND, ok=False)
        if not hooks.cancelled():
            try:
                hooks.play(result.sound)
            except OperationStoppedError as exc:
                self._audit.record(
                    "sound_not_played", reason=str(exc)[:MAX_AUDIT_TEXT], stopped=True
                )
                return Result(wording.line(wording.STOPPED, str(exc)), ok=False)
            except OperationError as exc:  # the voice service refused it, or none is there
                self._audit.record("sound_not_played", reason=str(exc)[:MAX_AUDIT_TEXT])
                return Result(wording.line(wording.FAILED, str(exc), wording.TELL_OWNER), ok=False)
            turn.played = True
            if turn.earned < MAX_SOUND_PARTS:
                # A part of a longer piece is being heard: the request goes on to the next one.
                turn.earned += 1
                turn.limit_s += min(PART_SECONDS, max(0.0, self._clock() - turn.step_began))
        return replace(result, sound=None)  # played: the conversation keeps only its words

    @staticmethod
    def _note_tried(turn: TurnState, call: dict[str, Any], *, ran: bool) -> None:
        """Note that a call that could change something was tried, in the turn and the request.

        When it `ran`, what a look-up read may have changed, so it may be made again: reading,
        acting and reading again to check is no loop. A call that never ran frees nothing.
        """
        turn.tried = True
        if ran:
            turn.acted += 1
            if (asked_for := turn.asked.get(id(call))) is not None:
                turn.acted_by[asked_for] = turn.acted
            turn.seen -= turn.reads
            turn.reads.clear()
            turn.guide_pages.clear()  # only copies delivered after this action can free a read
        if turn.request is not None:
            turn.request.note_action()

    def _with_look(self, result: Result, turn: TurnState) -> str:
        """Return a result's text, saying whether the model sees the screenshot it brought.

        A model that can see pictures gets it in the next message (`_show_looks`).
        """
        pictures = ([] if result.look is None else [result.look]) + list(result.looks)
        if not pictures:
            return result.text
        if self._pictures:
            turn.looks.extend(pictures)
        return f"{result.text} {SEEN_NEXT if self._pictures else CANT_SEE}"

    def _printed(self, name: str, call: dict[str, Any], body: str) -> set[str] | None:
        """Return the paths Jarvis itself printed with a result: a listing's, a read file's own."""
        if name in PRINTS_PATHS:
            return printed_paths(name, body)
        if name != READ_FILE:
            return None
        try:
            args = self._arguments(obj(call.get("function")))
        except ValueError, TypeError, RecursionError:
            return None
        return read_path(obj(args).get(PATH_ARG))

    def _remember_source(
        self, request: Request, call: dict[str, Any], result: Result, body: str, cap: int
    ) -> None:
        name = call_name(call)
        # What the model read (`body` below is cut to the same room), listings included: a
        # file's line, a window title or a process name is for anyone to write.
        if self._registry.web_root:
            overhead = len(f'<data origin="{result.origin.value}"></data>')
            visible = wrapped_data(result.origin.value, body, cap)
            delivered = cut_inert(body, max(0, len(visible) - overhead))
            structural = (
                result.ok
                and result.file_report
                and result.origin is Origin.FILE
                and name in {"list_dir", "search_files", READ_FILE, "site_manage"}
                and delivered == result.text
                and result.look is None
            )
            request.saw(
                result.origin.value,
                delivered,
                printed=() if structural else None,
                entries=result.entries if structural else (),
                prose=result.prose if structural else "",
            )
        elif self._registry.client:
            complete = result.ok and inert_chars(result.text) + DATA_WRAP_CHARS <= cap
            request.saw(
                result.origin.value,
                body,
                entries=result.entries if complete else (),
                prose=result.prose,
                local_file=self._registry.local_cli
                and result.origin is Origin.FILE
                and name in {READ_FILE, "list_files", "search_files"},
            )
        else:
            request.saw(result.origin.value, body, printed=self._printed(name, call, body))

    def _delivered_outcome(
        self, turn: TurnState, call: dict[str, Any], result: Result, text: str, body: str
    ) -> None:
        if self._registry.web_root:
            required = len(text)
            if result.origin not in TRUSTED_ORIGINS:
                required = inert_chars(text) + len(f'<data origin="{result.origin.value}"></data>')
            action = turn.web_actions.pop(id(call), "")
            if result.ok and result.file_report and action and required <= len(body):
                name = result.file_report.removeprefix(self._registry.web_root + "/")
                turn.discoveries[action] = f"{name}\n{result.note}\n{result.text}"
                if len(turn.discoveries) > MAX_DISCOVERIES:
                    del turn.discoveries[next(iter(turn.discoveries))]
            self._web_outcome(call_name(call), result, action, cut=required > len(body))

    def _outside_body(
        self, turn: TurnState, call: dict[str, Any], result: Result, text: str, cap: int
    ) -> str:
        """Keep the provenance and the visible data within the same budget."""
        # A process listing is remembered as such only when nothing else outside came in,
        # and text from the PC itself only when nothing came in from off it.
        if turn.outside in {"", Origin.PROCESS.value} or (
            turn.outside in ON_THE_PC_VALUES and result.origin not in ON_THE_PC
        ):
            turn.outside = result.origin.value
        if turn.request is not None:
            self._remember_source(turn.request, call, result, text[:cap], cap)
        turn.private = turn.private or result.origin in PRIVATE_ORIGINS
        return wrapped_data(result.origin.value, text, cap)

    def _tool_body(
        self, turn: TurnState, call: dict[str, Any], op: Operation | None, result: Result, note: str
    ) -> str:
        """Make a reference only for outside text that the next model call receives."""
        text = self._with_look(result, turn)
        cap = max(0, self._limits.tool_text_chars - len(note))
        cite = _citation_hook(turn, result, cap)
        if cite:
            cap -= CITATION_CHARS
        body = text[:cap]
        if result.origin not in TRUSTED_ORIGINS:
            body = self._outside_body(turn, call, result, text, cap)
        self._delivered_outcome(turn, call, result, text, body)
        body += note  # Jarvis's own word about the call, after the data wrapper
        if result.ok and turn.request is not None:  # a failure may echo the model's own arguments
            given = op.answer_of(body) if op is not None and op.answer_of is not None else body
            turn.request.sources.stage(given)  # read by the model's next message, not this one
        if cite:
            overhead = len(f'<data origin="{result.origin.value}"></data>')
            page = cut_inert(text, max(0, cap - overhead))
            if page and (key := cite(result.reference, page)):
                body += f"\n[{key}]"
        return body

    def _record(
        self, call: dict[str, Any], result: Result, turn: TurnState, *, tried: bool = True
    ) -> Result:
        """Note what one call did in the request, add its result to the conversation, return it.

        Without `tried` the call was not even decided, so it is not an action that was tried.
        """
        name = str(obj(call.get("function")).get("name", ""))
        op = self._registry.get(name)
        # A call refused as not offered did nothing and is no action tried: the model may still
        # ask for the group and call it, or switch modes. Whether it was offered is what the
        # screen found before it ran: one that ran stays an action if hidden by now (chat closed).
        refused = op is not None and (id(call) in turn.hidden or self._routed_away(op, turn))
        going_on = op is not None and (name in _WAYS_TO_GO_ON or refused)
        turn.refused += refused
        self._note_tasks(turn, name, call, result)
        self._note_call(turn, call, op, result)
        if going_on:
            # How hard to think, and in which mode, is not an action: the request still needs
            # its own tools.
            result = self._think_harder(turn, result) if name == THINK_HARDER else result
            result = self._load_groups(turn, result, call) if name == USE_TOOLS else result
        else:
            turn.actions.append(f"{name if op is not None else _UNKNOWN} -> {call_outcome(result)}")
        self._deepen(turn, op if result.ok else None, call)
        if op is not None and not op.side_effect and result.ok and name not in _NOT_LOOK_UPS:
            asked = asked_args(obj(call.get("function")))
            turn.lookups += result.origin is Origin.WEB  # a search or a page: off the PC
            if asked:
                turn.looked.append(f"{name} {asked}")
                del turn.looked[:-MAX_LOOK_UPS_KEPT]  # the newest are what a follow-up asks about
        if tried and not going_on and (op is None or op.side_effect):
            self._note_tried(turn, call, ran=result.ok or result.acted or result.uncertain)
            turn.uncertain = turn.uncertain or result.uncertain
            # A call refused as a repeat ran nothing: what the first one did stands. A failure
            # stands for the rest of the request (decided 2026-12-01): a later call that worked
            # does not show that what failed got done, so a wordless answer is not called "Done."
            # over it.
            turn.spoiled = turn.spoiled or (
                op is not None and not result.ok and result is not REPEATED
            )
            tally(turn, name if op is not None else _UNKNOWN, result, known=op is not None)
            turn.clean = not turn.spoiled and (turn.clean or (op is not None and result.ok))
        cut = self._part_note(name, used=result.ok) if call is turn.part else ""
        web_hint = ""
        if self._registry.web_root and name in _WEB_LOOKUPS and result is not REPEATED:
            try:
                parsed = self._arguments(obj(call.get("function")))
            except ValueError, RecursionError:
                parsed = {}
            stagnant, web_hint = web_stagnant_and_hint(
                turn, name, parsed if isinstance(parsed, dict) else {}, result
            )
            if stagnant:
                turn.web_stagnant_calls.add(id(call))
        note = "".join(
            f"\n{line}"
            for line in (result.note, self._essentials(op, result), cut, web_hint)
            if line
        )
        guide = turn.web_actions.get(id(call)) if name == "read_skill" and result.ok else None
        body = self._tool_body(turn, call, op, result, note)
        answer = {
            "role": "tool",
            "tool_call_id": str(call.get("id", "")),
            "content": handed_body(result, body),
        }
        if guide and guide not in turn.evicted_guides:
            turn.guide_pages[id(answer)] = guide
        turn.messages.append(answer)
        self._tool_result_added(turn, answer)
        if self._transcript is not None:
            self._transcript.tool_result(
                turn.session,
                str(call.get("id", "")),
                name,
                f"{result.text}{note}",
                ok=result.ok,
                origin=result.origin.value,
            )
        return result

    def _lookups_left(self, turn: TurnState) -> int | None:
        """Return the remaining look-ups, or None when the request has no cap."""
        cap = self._limits.max_lookups
        if cap and turn.thorough:
            deep = self._limits.thorough_lookups
            cap = max(cap, deep) if deep else 0
        return max(0, cap - turn.lookups) if cap else None

    def _side_by_side(
        self, calls: list[dict[str, Any]], turn: TurnState
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield batches in message order.

        Neighbouring calls of `concurrent` (read-only) operations form one group; every other
        call runs alone. A batch fits within the remaining look-ups, since the results tell
        us which calls count. At the cap, yield the rest of each group for refusal.
        """
        groups: list[list[dict[str, Any]]] = []
        together = False
        for call in calls:
            op = self._registry.get(str(obj(call.get("function")).get("name", "")))
            joins = op is not None and op.concurrent
            if joins and together:
                groups[-1].append(call)
            else:
                groups.append([call])
            together = joins
        for group in groups:
            start = 0
            while start < len(group):
                size = self._lookups_left(turn) or len(group)
                yield group[start : start + size]
                start += size

    def _run_group(
        self, group: list[dict[str, Any]], hooks: Hooks, turn: TurnState
    ) -> list[Result]:
        """Run one group of calls and return their results in the order of the calls.

        The gate decides each call before any run. The allowed calls then run side by side and
        are audited in the order they were issued.
        """
        if len(group) == 1:
            return [self._guarded(group[0], hooks, turn)]
        admitted = [self._admitted(call, hooks, turn) for call in group]
        ready = {n: item for n, item in enumerate(admitted) if isinstance(item, ApprovedCall)}
        caught: dict[int, _Caught] = {}
        if ready and hooks.cancelled():  # stopped before the group started
            stopped = Result("Stopped: Jarvis is shutting down.", ok=False, category="cancelled")
            return [
                item if isinstance(item, Result) else self._finished(item, stopped, hooks)
                for item in admitted
            ]
        if ready:
            slow = next((item.op.name for item in ready.values() if item.op.slow), None)
            if slow is not None:
                self._tell_slow(hooks, turn, slow)
            workers = min(len(ready), MAX_SIDE_BY_SIDE)
            with ThreadPoolExecutor(workers, thread_name_prefix="jarvis-lookup") as pool:
                # Each run gets its own copy of the request's context (`current_request`).
                futures = {
                    n: pool.submit(
                        contextvars.copy_context().run,
                        _caught,
                        item.op.run,
                        item.args,
                        hooks.cancelled,
                    )
                    for n, item in ready.items()
                }
                caught = {n: future.result() for n, future in futures.items()}
        return [
            item
            if isinstance(item, Result)
            else self._finished(
                item,
                self._attempt(caught[n].get, item.op, item.args, item.digest),
                hooks,
                seconds=caught[n].seconds if n in caught else None,
            )
            for n, item in enumerate(admitted)
        ]

    def _think_harder(self, turn: TurnState, result: Result) -> Result:
        """Raise how hard the model thinks for the rest of the request; never lower it.

        `result` is what the `think_harder` call returned. Only the efforts the limits offer are
        taken; asking again is answered, not treated as a stuck loop; a refused or rejected call
        is reported as it is. The next request starts again at the configured effort.
        """
        now = turn.thinking
        if result is REPEATED:
            if now is None:
                return Result("Thinking was not raised; go on with the request.", ok=False)
            return Result(f"Already thinking at {now.effort} effort; go on with the request.")
        if not result.effort:
            return result
        wanted = next((t for t in self._limits.raised if t.effort == result.effort), None)
        if wanted is None:
            offered = ", ".join(level.effort for level in self._limits.raised) or "none"
            return Result(
                f"Not run: effort must be one of {offered}. Call it again with one of them.",
                ok=False,
            )
        if now is not None and THINKING.index(now.effort) >= THINKING.index(wanted.effort):
            return Result(f"Already thinking at {now.effort} effort; go on with the request.")
        turn.thinking = wanted
        self._audit.record("thinking_raised", effort=wanted.effort, tokens=wanted.tokens)
        return Result(
            f"From now on in this request you think at {wanted.effort} effort. Work the request "
            "out again, then call the tools it needs or answer."
        )

    def _deepen(self, turn: TurnState, op: Operation | None, call: dict[str, Any]) -> None:
        """Give the rest of the request the thorough ceilings `call` asked `op` for (#120).

        More look-ups, steps, tool calls and time, each still capped by `Limits`, once the call
        ran (`op` is None for one that did not). Only the owner's own request: one heard in PC
        audio keeps the quick ceilings.
        """
        if op is None or turn.foreign or turn.thorough or not asks_thorough(op, call):
            return
        turn.thorough = True
        turn.limit_s += max(0.0, self._limits.thorough_seconds - self._limits.max_seconds)
        self._audit.record(
            "research_deepened",
            lookups=self._limits.thorough_lookups,
            seconds=self._limits.thorough_seconds,
        )

    def _look_hard(self, turn: TurnState) -> None:
        """Think at the highest effort the limits offer for the rest of a request with a picture.

        Small text in a screenshot was misread with confidence until the model thought harder, so
        a picture is never read at less. Without a raise offered (`thinking_max` is `thinking`),
        the request thinks as configured.
        """
        if not self._limits.raised:
            return
        top = self._limits.raised[-1]
        now = turn.thinking
        if now is not None and THINKING.index(now.effort) >= THINKING.index(top.effort):
            return
        turn.thinking = top
        self._audit.record(
            "thinking_raised", effort=top.effort, tokens=top.tokens, reason="picture"
        )

    def _load_groups(self, turn: TurnState, result: Result, call: dict[str, Any]) -> Result:
        """Offer the tool groups a `use_tools` call asked for from the next model call on.

        `result` is what the call returned: a refused or rejected call is reported as it is. A
        group this registry has no tools in is said not to exist; one already offered is said so.
        The model is told the names of the tools it got, as it has not seen their definitions.
        """
        if result is REPEATED:
            # The same call again: told so only when what it asks for is offered; one the owner
            # declined stays a repeat, which is how every repeated call is treated.
            asked = self._asked_groups(call)
            if asked and set(asked) <= set(turn.loaded):
                return Result("Those tools are already offered; go on with the request.")
            return result
        if not result.groups:
            return result
        have = {group.name: group for group in self._registry.groups()}
        new = [name for name in dict.fromkeys(result.groups) if name in have]
        fresh = [name for name in new if name not in turn.loaded]
        missing = [name for name in result.groups if name not in have]
        turn.loaded = (*turn.loaded, *fresh)
        if fresh:
            self._audit.record("tools_loaded", groups=fresh)
        got = "; ".join(f"{name}: {', '.join(have[name].tools)}" for name in fresh)
        parts = [
            f"Offered from your next reply, to the end of this request: {got}." if fresh else ""
        ]
        if kept := [name for name in new if name not in fresh]:
            parts.append(f"Already offered: {', '.join(kept)}.")
        if missing:
            parts.append(
                f"No tools here in: {', '.join(missing)}. Groups: {', '.join(have) or 'none'}."
            )
        return Result(" ".join(part for part in parts if part), ok=bool(fresh or new))

    def _run_switch(
        self,
        calls: list[dict[str, Any]],
        hooks: Hooks,
        turn: TurnState,
        *,
        cut: bool = False,
    ) -> list[Result]:
        """Decide a reply that holds a `switch_model` call, and make the switch it may make.

        The request is answered again in the new mode, so nothing else of it may have run or run
        with it: a switch is made only when its call stands alone in the reply, and then no call
        of that reply runs. Only the owner's own request switches, once, before any of its
        actions was tried, and never to a mode that cannot see the pictures it came with. A call the
        length cap cut off the reply (`cut`) stood beside it, so the switch is not made then. A
        switch that is refused or cannot be made is the call's result, and the request goes on
        in the mode it is in.
        """
        if len(calls) > 1 or cut:
            alone = Result(
                "Not run: switch_model must be the only call of a reply, as the request is "
                "answered again in the other mode. Call it alone, or go on without it.",
                ok=False,
            )
            return [alone] * len(calls)
        call = calls[0]
        refusal = self._no_switch(call, turn)
        if refusal is not None:
            return [refusal]
        result = self._guarded(call, hooks, turn)
        if not (result.ok and result.mode):
            return [result]
        if hooks.cancelled():
            return [Result("Stopped: Jarvis is shutting down.", ok=False, category="cancelled")]
        refused = self._modes.switch(result.mode, lambda line: tell_owner(hooks, line))
        if refused:
            return [
                Result(
                    f"The switch was not made: {refused} Go on with the request in "
                    f"{self._mode} mode, and tell the owner the switch was not made and why.",
                    ok=False,
                )
            ]
        self._switched = True
        turn.switch = result.mode
        return [result]

    def _note_tasks(self, turn: TurnState, name: str, call: dict[str, Any], result: Result) -> None:
        """Note what a call means for the open tasks (`_carry_on`) and the run's progress."""
        if name != NO_ACTION:
            turn.carrying_on = False  # work was done: an answer alone may be sent back again
        if name == TODO_WRITE and result.ok:
            rows = self._todo_rows(call)
            if rows != turn.todo_rows:
                turn.progressed = True  # the list changed: the run is going somewhere
                turn.todo_rows = rows
            turn.open_tasks = sum(1 for row in rows if row.get("status") != Status.COMPLETED.value)

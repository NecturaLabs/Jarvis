"""The single agent: one model, typed tools, policy before every call, capped steps and time.

A request that is nothing but a plain command ("pause", "volume 40") takes the same road as a
call the model writes (validation, policy, audit) without waiting for the model.
"""

import contextvars
import itertools
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from jarvis import shortcuts
from jarvis.agent.claims import (
    asked_args,
    call_markup,
    call_outcome,
    copied_head,
    own_words,
)
from jarvis.agent.constants import (
    AFTER_ACTION_CALL_S,
    CALL_AS_TEXT,
    CALL_TOO_LONG,
    CANT_SEE,
    COLD_LOAD_S,
    CUT_BEFORE_ARGUMENTS,
    CUT_SHORT,
    LAST_STEP_REMINDER,
    LOOKED_ENOUGH,
    MAX_AUDIT_TEXT,
    MAX_LOOK_UPS_KEPT,
    MAX_SIDE_BY_SIDE,
    MAX_SOUND_PARTS,
    MAX_STREAMED_CHARS,
    MIN_CALL_S,
    NO_ACTION,
    NO_SOUND,
    PART_SECONDS,
    SEEN_NEXT,
    STOPPED,
    SWITCH_MODEL,
    THINK_HARDER,
    THINKING,
    WORDS_REMINDER,
)
from jarvis.agent.content import (
    ON_THE_PC_VALUES,
    failed_note,
    handed_body,
    look_content,
    message_text,
    picture_content,
    with_pictures,
    wrapped_data,
)
from jarvis.agent.endings import (
    missed_actions,
    out_of_time,
    outcome_of,
    stopped_words,
    tally,
    too_many_steps,
)
from jarvis.agent.gate import AgentGate
from jarvis.agent.hooks import Hooks, audit_args
from jarvis.agent.limits import call_name, tell_owner
from jarvis.agent.stream import Meter, ReplyStream, StreamStopped, both_listeners
from jarvis.agent.turn import REPEATED, ApprovedCall, Cues, TurnState, count_steered, kept_work
from jarvis.jsonutil import obj, objs
from jarvis.longterm.ops import SEARCH_NAME as MEMORY_SEARCH
from jarvis.memory import (
    NOTED,
    PRIVATE_ORIGINS,
    STEERED,
    Turn,
    tokens,
)
from jarvis.operations import (
    REMEMBERED,
    REMEMBERED_LISTING,
    REMEMBERED_OWN,
    REMEMBERED_PRIVATE,
    Result,
    inert,
    request_scope,
)
from jarvis.policy import (
    ON_THE_PC,
    TRUSTED_ORIGINS,
    Origin,
)
from jarvis.todos import NAME as TODO_WRITE
from jarvis.todos import Status
from jarvis.toolgroups import USE_TOOLS

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from jarvis.model import (
        Delta,
    )
    from jarvis.operations import Request
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)

_UNKNOWN = "unknown operation"
_NOT_LOOK_UPS = frozenset(
    {NO_ACTION, THINK_HARDER, SWITCH_MODEL, USE_TOOLS, "stay_quiet", TODO_WRITE, "ask_owner"}
)
_WAYS_TO_GO_ON = frozenset({THINK_HARDER, SWITCH_MODEL, USE_TOOLS})


def _carried(turn: TurnState, before: TurnState | None) -> None:
    """Carry what a request held before a mode switch into the request begun anew (`before`).

    What it read stays read: outside text or the owner's own data seen before the switch still
    puts the actions after it behind a yes. The words typed into it come along; they were
    audited and counted as the owner's own the first time. What it called and looked up is
    remembered with the request, though the new mode's model starts its own calls afresh.
    """
    if before is None:
        return
    turn.earlier = [*before.earlier, *before.actions]
    turn.looked = [*before.looked, *turn.looked][-MAX_LOOK_UPS_KEPT:]
    turn.private = turn.private or before.private
    turn.outside = turn.outside or before.outside
    for words in before.steered:
        turn.messages.append({"role": "user", "content": f"{STEERED} {words}"})
        turn.steered.append(words)
    for note in before.noted:
        turn.messages.append({"role": "user", "content": f"{NOTED} {note}"})
        turn.noted.append(note)


@dataclass(frozen=True, slots=True)
class _Caught:
    """What an operation run in a worker thread returned or raised, to report in order."""

    outcome: Result | Exception

    def get(self, _args: dict[str, Any]) -> Result:
        """Return the result; what the run raised is raised again here, in the agent's thread."""
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _caught(
    run: Callable[[dict[str, Any]], Result],
    args: dict[str, Any],
    cancelled: Callable[[], bool] = lambda: False,
) -> _Caught:
    """Run an operation in a worker thread and keep its outcome for the agent's own thread.

    A look-up still waiting for a worker when the request is stopped does not start.
    """
    if cancelled():
        return _Caught(Result("Stopped: Jarvis is shutting down.", ok=False))
    try:
        return _Caught(run(args))
    except Exception as exc:  # ruff: ignore[blind-except] - raised again in the agent's thread
        return _Caught(exc)


@dataclass(frozen=True, slots=True)
class _Closed:
    """A request remembered as answered, until `Agent._settle` knows what was heard of it."""

    reply: str
    kept: Turn | None  # the remembered turn; None for a request heard in PC audio
    call: Turn | None = None  # the turn a request heard in PC audio left in the call's conversation


class Agent(AgentGate):
    """Turns one owner request into tool calls and a short spoken reply."""

    def handle(  # ruff: ignore[too-many-arguments] - a request's words and where each part came from
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
        spoken: bool = False,
        noted: str = "",
        typed: str = "",
    ) -> str:
        """Answer one spoken request and return the reply.

        With `spoken`, the words are the owner's spoken ones, handed over by the voice service
        (`chat_hand_off`): the request is audited with that source. `noted` names the note that
        starts the request when none ran, an answer to a question of the model's or that none
        came ("answer", "timed_out", "closed"): the words are shown to the model as Jarvis's
        own note and are none of the owner's own words (`Request.words`), but for `typed`, what
        the owner typed under Other. One begun by "timed_out" or "closed" is not the owner's own
        request (`Request.owner_asked`).

        With `hooks.speak` the reply is also spoken through it, the first sentences while the
        model still writes the rest. A request cut short (`hooks.cancelled`) returns only what
        was already spoken, often "".

        A request whose `origin` is not the owner (speech heard from PC audio) is marked as
        someone else's: it changes nothing unless the owner granted PC audio their authority
        (ADR 0031), and it stays out of the owner's conversation history.

        `pictures` the owner shared go to the model with the words, when it can see them (else
        the reply says it cannot, and the model is not called). What a picture shows was made by
        anyone, so it counts as outside data. The conversation keeps the pictures' names, not
        the pictures.

        `pasted` are the parts of `text` the owner pasted (the chat), once for each paste: they
        are the owner's own words, and the transcript notes how much was pasted.

        `steered_by` names the origins of outside text that could have steered the request before
        it was handed over: a request scheduled while web text was in the conversation runs as
        if that text still were, as the guards that read outside text see it. A `scheduled`
        request's words are the model's, written when the job was added, so none count as the
        owner's own (`Request.words`): an address in them is not one the owner typed.

        Operations run inside the request's scope (`request_scope`), so one can tell this
        request from the next and a request heard in PC audio from the owner's.
        """
        foreign = origin not in TRUSTED_ORIGINS
        self._spoken = spoken
        self._noted = noted
        self._scheduled = scheduled
        text = f"{NOTED} {text}" if noted else text
        handed_over = foreign or bool(steered_by) or scheduled or noted
        if noted and not (foreign or steered_by or scheduled):
            own = typed  # what the owner typed under Other is theirs; the note around it is not
        elif handed_over:
            own = ""
        else:
            own = text
        self._switched = False
        self._ends = self._clock() + self._limits.max_seconds
        turns: list[
            TurnState
        ] = []  # the request's turns as `_answer` makes them: the last keeps the time

        def time_left() -> float:
            if turns:  # the turn's own limit: it grows by the time the owner was waited for
                return turns[-1].started + turns[-1].limit_s - self._clock()
            return self._ends - self._clock()

        with (
            self._modes.answering(),
            request_scope(
                foreign=foreign,
                delegated=(
                    origin is Origin.PC_AUDIO
                    and not scheduled
                    and self._audio_authorized(hooks.pc_audio_at)
                ),
                words=own,
                time_left=time_left,
                cancelled=hooks.cancelled,
                scheduled=scheduled,
                noted=noted,
                hushed=hooks.hushed,
                making_sound=hooks.making_sound,
                pc_overlap=bool(hooks.pc_overlap) and not foreign,
            ) as request,
            self._audit.watching(hooks.recorded),
        ):
            for seen in sorted(steered_by):
                request.saw(seen)
            source = (origin, request, frozenset(steered_by), turns)
            with self._answering:
                return self._answer(text, hooks, source, (pictures, pasted))

    def prime_if_changed(self) -> bool:
        """Have the model read the prompt when it changed since it last did (`_prompt_digest`).

        A style, a note, the tools of another mode or a new day: the next request would read it
        all again at its start, while the owner waits; one in ten did, for 5 to 8 s (practices
        audit V-04, 2026-12-01). The voice service calls this at the wake word, while the
        request is being said. Return whether it primed.
        """
        if not self._answering.acquire(blocking=False):
            return False  # a request runs (a wake word spoken over it): it reads them itself
        try:
            self._follow_mode()  # another process may have switched the mode since
            self._follow_index()
            if self._prompt_digest() == self._read_digest:
                return False
            return self.prime()
        finally:
            self._answering.release()

    def _answer(
        self,
        text: str,
        hooks: Hooks,
        source: tuple[Origin, Request, frozenset[str], list[TurnState]],
        shared: tuple[Sequence[Picture], Sequence[str]],
        before: TurnState | None = None,
    ) -> str:
        """Answer the request; `before` is its turn up to the mode switch that began it anew."""
        origin, request = source[0], source[1]
        pictures = shared[0]
        started = self._begin(hooks, pictures=bool(pictures))
        foreign = origin not in TRUSTED_ORIGINS
        shown: dict[str, object] = {"pictures": [p.name for p in pictures]} if pictures else {}
        self._audit.record(
            "request",
            text=text,
            origin=origin.value,
            **({"delegated": True} if request.delegated else {}),
            **shown,
            **({"input_recording": hooks.input_recording} if hooks.input_recording else {}),
            **({"source": "spoken"} if self._spoken else {}),
            **({"source": "note", "note": self._noted} if self._noted else {}),
            **(
                {
                    "pc_overlap": hooks.pc_overlap,
                    "pc_wake_gap_s": hooks.pc_wake_gap_s,
                    "pc_echo": hooks.pc_echo,
                }
                if hooks.pc_overlap is not None
                else {}
            ),
        )
        session = self._open(started, (text, origin, request), shared, before)
        if pictures and not self._pictures:
            return self._unseen(session)
        words = (
            f"{self._audio_note(delegated=request.delegated)} <heard>{inert(text)}</heard>"
            if foreign
            else text
        )
        content: str | list[dict[str, Any]] = (
            picture_content(words, pictures) if pictures else words
        )
        hit = (
            None
            if pictures
            else shortcuts.match(
                text, self._registry.shortcuts(), self._names, reach=hooks.commands
            )
        )
        remembered = self._remembered(plain=hit is not None, call=foreign)
        if remembered:
            self._note_remembered(request, call=foreign)
        self._note_numbers(request, remembered, text)
        turn = TurnState(
            [
                {
                    "role": "system",
                    "content": self._instructions(
                        owner=request.owner_asked and not request.scheduled
                    ),
                },
                *remembered,
                {"role": "user", "content": content},
            ],
            started,
            Cues(hooks, self._still_waiting_s),
            limit_s=self._limits.max_seconds,
            first=1 + len(remembered),
            foreign=foreign,
            request=request,
            thinking=self._limits.thinking,
            loaded=self._kept_groups(call=foreign) if remembered else (),
            session=session,
            when=before.when if before is not None else self._wall(),
        )
        source[3].append(turn)  # the request's time left is now the turn's (`handle`)
        if pictures:
            turn.outside = Origin.PICTURE.value
            request.saw(Origin.PICTURE.value)
            self._look_hard(turn)
        count_steered(turn, source[2])
        _carried(turn, before)
        reply = self._shortcut(hit, hooks, turn) if hit is not None else None
        if reply is None:
            if hit is not None and remembered and self._given(call=foreign).over_budget():
                # The plain command needs the model after all: fit what it remembers first.
                remembered = self._remembered(plain=False, call=foreign)
                turn.messages[1 : turn.first] = remembered
                turn.first = 1 + len(remembered)
                if remembered:
                    self._note_remembered(request, call=foreign)
            turn.private = turn.private or (
                bool(remembered) and self._given(call=foreign).holds_private_text
            )
            self._recall(turn, request)
            reply = self._converse(hooks, turn)
        if turn.switch:
            # The request starts again in the new mode: its prompt, tools, limits and time.
            return self._answer(text, hooks, source, shared, turn)
        self._deliver(reply, hooks, turn)
        return self._finish(with_pictures(words if foreign else text, pictures), reply, turn, hooks)

    def _recall(self, turn: TurnState, request: Request) -> None:
        """Add what long-term memory holds on the owner's own words to the request (ADR 0040).

        Only for the owner's own request, never one heard in PC audio (granted or not), a
        scheduled one or one Jarvis began itself, and only while `memory_search` is offered: with
        the tool switched off, memory is off. Only the owner's own words are looked up, pastes
        included (ADR 0041). What is found follows the request for this request alone, as data
        under a note of Jarvis's own: the conversation and the transcript keep the request without
        it, and the audit log the memories' numbers. A memory saved beside outside text makes the
        request hold outside text again, private as transcript text is. A lookup that fails is
        logged and the request goes on without it.
        """
        if self._look_up is None or not request.owner_asked or request.scheduled:
            return
        if not request.words.strip() or self._registry.get(MEMORY_SEARCH) is None:
            return
        try:
            found = self._look_up(request.words)
        except Exception:  # memory never fails a request
            log.exception("the lookup in long-term memory failed")
            return
        if not found.text:
            return
        asked = turn.messages[turn.first]
        parts = objs(asked.get("content"))
        if parts:  # with pictures: the words are the last part
            last = {**parts[-1], "text": f"{parts[-1].get('text', '')}{found.text}"}
            asked["content"] = [*parts[:-1], last]
        else:
            asked["content"] = f"{asked.get('content', '')}{found.text}"
        flag = {"outside": True} if found.outside else {}
        self._audit.record("memory_recall", ids=list(found.ids), **flag)
        if found.outside:
            turn.private = True
            turn.outside = turn.outside or Origin.TRANSCRIPT.value
            request.saw(Origin.TRANSCRIPT.value)

    def _finish(self, asked: str, reply: str, turn: TurnState, hooks: Hooks) -> str:
        """Remember the request, condense the conversation while the reply plays, then settle it."""
        # The shared conversation gets the request once what was heard of its reply is known.
        self._settling = True
        try:
            closed = self._close(asked, reply, turn)
            self._fit_memory(turn, hooks)  # a summary is a model call: it overlaps the playing
            reply = self._settle(closed, turn, hooks)
        finally:
            self._settling = False
            if self._shared is not None:
                self._save_memory()
        hooks.finished(outcome_of(turn))
        self._modes.used()
        return reply

    def _audio_note(self, *, delegated: bool) -> str:
        source = inert(self._pc_audio_source)
        if delegated:
            return f"(Heard from {source}, under the owner's authority.)"
        return f"(Heard from {source}, not from the owner.)"

    def _begin(self, hooks: Hooks, *, pictures: bool) -> float:
        """Start answering in the mode Jarvis is in; return the time the answer began.

        Coding mode left unused too long is left first, and the owner told. The request's time
        runs from here, by the mode's own limit: a request moved to another mode begins anew.
        """
        if not self._switched:
            self._modes.rest(lambda line: tell_owner(hooks, line))
        self._follow_mode()
        self._follow_style()
        self._read_digest = self._prompt_digest()
        started = self._clock()
        self._ends = started + self._limits.max_seconds
        self._shared_pictures = pictures
        self._written = [0, 0.0]
        return started

    def _close(self, asked: str, reply: str, turn: TurnState) -> _Closed:
        """Remember a request as answered; `_settle` cuts it to what was heard and shares it.

        A stopped request is kept too, with what it looked up and a note that it was stopped, so
        a follow-up need not look it all up again. The owner's requests answered in silence are
        kept too. A request heard in PC audio is excluded.
        """
        seconds = round(self._clock() - turn.started, 2)  # the answer, not its playing
        full = self._limits.memory_detail == "full"
        work = kept_work(turn.messages[turn.first + 1 :]) if full else []
        # Typed words the kept work holds stay there, so the request reads as the model read it.
        held = {str(m["content"]) for m in work if m.get("role") == "user"}
        steered = [line for words in turn.steered if (line := f"{STEERED} {words}") not in held]
        noted = [line for note in turn.noted if (line := f"{NOTED} {note}") not in held]
        asked = "\n".join([asked, *steered, *noted])
        said = f"{reply} {STOPPED}".strip() if turn.stopped else reply
        kept = call = None
        if not turn.foreign and (turn.answered or not turn.failed):
            kept = self._remember(
                asked, said, turn, work
            )  # never an apology for a model that failed
            self._groups = turn.loaded
        elif turn.foreign and turn.answered:
            call = self._remember_call(asked, said, turn)
            self._call_groups = turn.loaded
        flag = {"stopped": True} if turn.stopped else {}
        self._audit.record("reply", text=reply, seconds=seconds, **flag)
        if self._transcript is not None:
            self._transcript.reply(turn.session, reply, seconds=seconds, stopped=turn.stopped)
        return _Closed(reply, kept, call)

    def _settle(self, closed: _Closed, turn: TurnState, hooks: Hooks) -> str:
        """Wait for the reply to play, keep only what was heard of it, then share it.

        A reply a new request cut off is remembered as the sentences that began to play and a
        note that the owner stopped it there, without the work behind the rest, unless the
        conversation was condensed past it meanwhile; the audit's `reply_cut` says what was
        heard. A call's conversation keeps only what was heard as well, so a question the cut
        left unheard is not answered by the caller's next words. Return the reply as it stands.
        """
        reply, kept = closed.reply, closed.kept
        heard = hooks.heard_reply()
        if heard is not None:
            reply = heard
            turn.stopped = True
        said = f"{reply} {STOPPED}".strip() if turn.stopped else reply
        if heard is not None:
            self._audit.record("reply_cut", heard=heard[:MAX_AUDIT_TEXT])
            if self._transcript is not None:
                self._transcript.heard(turn.session, heard)
            if kept is not None and any(t is kept for t in self._memory.turns):
                kept.reply, kept.work = said, []
                self._save_memory()
            if closed.call is not None and any(t is closed.call for t in self._call.turns):
                closed.call.reply = said
        if kept is not None:
            self._leave_hand_off(kept, turn)
        if self._forget_next:
            self._forget_next = False
            self.forget()  # asked for in this request: it is forgotten with the rest
        return reply

    def _kept_groups(self, *, call: bool = False) -> tuple[str, ...]:
        """Return the tool groups a request continuing the conversation starts with (routed).

        They are the groups the last remembered request had loaded, so a follow-up ("keep going")
        is offered the tools the conversation was using without asking for them again: the
        owner's, or with `call` the call's own. Groups only decide what is offered: every call is
        still classified as it would be without them.
        """
        groups = self._call_groups if call else self._groups
        if not self._routed or not groups:
            return ()
        have = {group.name for group in self._registry.groups()}
        kept = tuple(name for name in groups if name in have)
        if kept:
            self._audit.record("tools_kept", groups=list(kept))
        return kept

    def _note_numbers(
        self, request: Request, remembered: Sequence[dict[str, Any]], text: str
    ) -> None:
        """Note in `request` the numbers the model was given: in `text` and the remembered messages.

        The request's `text` is the owner's own, pasted or attached text in it too (the request
        noted its typed words itself), unless the request was heard in PC audio, scheduled or
        begun by Jarvis's own note, whose words are not the owner's. Of the remembered messages
        the newest come first, as the room is short. Not a source: a call's
        arguments (the model's own), the notes memory puts before a reply (`[looked up: ...]`
        repeats them), a result that failed (it may repeat them too) and the part of a result
        that repeats them (`Operation.answer_of`).
        """
        names = {
            str(call.get("id", "")): call_name(call)
            for message in remembered
            for call in objs(message.get("tool_calls"))
        }
        if text != request.typed and not (request.foreign or self._scheduled or self._noted):
            request.sources.give(text)  # the request has its own typed words already
        for message in reversed(remembered):
            words = message_text(message)
            if message.get("role") == "assistant":
                words = words[copied_head(words, whole=True)[0] :]
            elif message.get("role") == "tool":
                op = self._registry.get(names.get(str(message.get("tool_call_id", "")), ""))
                if failed_note(words):
                    continue
                if op is not None and op.answer_of is not None:
                    words = op.answer_of(words)
            request.sources.remember(words)

    def _note_remembered(self, request: Request, *, call: bool = False) -> None:
        """Note in `request` the outside text the conversation it is given holds.

        Process listings alone are noted apart (`REMEMBERED_LISTING`), so a program listed earlier
        can still be stopped; a summary of outside text counts in full, whatever its origin.
        """
        memory = self._given(call=call)
        if memory.holds_outside_text_but(*ON_THE_PC_VALUES):
            request.saw(REMEMBERED)
        elif memory.holds_outside_text_but(Origin.PROCESS.value):
            # Only the PC's own text (files, command output, skills): marked apart, so a command
            # is not asked about for it (`coding_shell.serious`); every other guard counts it.
            request.saw(REMEMBERED_OWN)
        elif memory.holds_outside_text:
            request.saw(REMEMBERED_LISTING)
        if memory.holds_private_text:
            # Kept apart, so a job it sets up still treats what it carries as private (ADR 0011).
            request.saw(REMEMBERED_PRIVATE)

    @staticmethod
    def _deliver(reply: str, hooks: Hooks, turn: TurnState) -> None:
        """Speak what the owner has not heard yet of the final reply."""
        if hooks.speak is None or hooks.cancelled():
            return
        rest = turn.stream.rest(reply) if turn.stream is not None else reply
        if rest.strip():
            hooks.speak(rest.strip())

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

    def _shortcut(self, hit: shortcuts.Matched, hooks: Hooks, turn: TurnState) -> str | None:
        """Run a plain command without the model; return its ready answer, or None to go on.

        The call is put in the conversation like one the model wrote, so when its result needs
        wording (a failure, or an operation with no ready sentence) the model continues from it.
        A window that shows the reply (`hooks.draft` without `speak`) gets the answer as the
        operation laid it out to be read (`Result.written`), when it has one.
        """
        operation = self._registry.get(hit.operation)
        self._audit.record("shortcut", op=hit.operation, args=audit_args(operation, hit.arguments))
        call = {
            "id": "shortcut",
            "type": "function",
            "function": {"name": hit.operation, "arguments": json.dumps(hit.arguments)},
        }
        turn.messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
        turn.plain = True  # matched in code from the owner's words: no group has to be asked for
        try:
            (result,) = self._run_calls([call], hooks, turn)
        finally:
            turn.plain = False
        shown = hooks.draft is not None and hooks.speak is None
        return (result.written if shown and result.spoken else "") or result.spoken or None

    def _last_step(self, turn: TurnState, step: int) -> bool:
        """Whether `step` is the request's last and something was done or refused before it."""
        return (
            step == self._limits.max_steps + turn.earned - 1
            and step > 0
            and bool(turn.actions or turn.refused)
        )

    def _looked_enough(self, turn: TurnState) -> bool:
        """Whether the request looked up as much as one may (`agent.max_lookups`)."""
        cap = self._limits.max_lookups
        return bool(cap) and turn.lookups >= cap

    def _converse(self, hooks: Hooks, turn: TurnState) -> str:
        """Let the model work through the request within the step and time limits."""
        if self._model.is_loaded() is False:
            turn.limit_s += COLD_LOAD_S
            turn.cold = True
            turn.cues.start()
        try:
            for step in itertools.count():
                if step >= self._limits.max_steps + turn.earned:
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
            )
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

    # --- one question about a picture, for a screen watch ---------------------------------------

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
        for group in self._side_by_side(calls):
            ran = self._run_group(group, hooks, turn)
            results += (
                self._record(call, self._play(result, hooks, turn), turn)
                for call, result in zip(group, ran, strict=True)
            )
        turn.stuck = any(result is REPEATED for result in results)
        return results

    def _play(self, result: Result, hooks: Hooks, turn: TurnState) -> Result:
        """Play the sound a result carries; a channel that cannot play it gets a failure instead."""
        if result.sound is None:
            return result
        if hooks.play is None:
            self._audit.record("sound_not_played", reason="no sound on this channel")
            return Result(NO_SOUND, ok=False)
        if not hooks.cancelled():
            hooks.play(result.sound)
            turn.played = True
            if turn.earned < MAX_SOUND_PARTS:
                # A part of a longer piece is being heard: the request goes on to the next one.
                turn.earned += 1
                turn.limit_s += min(PART_SECONDS, max(0.0, self._clock() - turn.step_began))
        return replace(result, sound=None)  # played: the conversation keeps only its words

    @staticmethod
    def _note_tried(turn: TurnState, *, ran: bool) -> None:
        """Note that a call that could change something was tried, in the turn and the request.

        When it `ran`, what a look-up read may have changed, so it may be made again: reading,
        acting and reading again to check is no loop. A call that never ran frees nothing.
        """
        turn.tried = True
        if ran:
            turn.acted += 1
            turn.seen -= turn.reads
            turn.reads.clear()
        if turn.request is not None:
            turn.request.note_action()

    def _with_look(self, result: Result, turn: TurnState) -> str:
        """Return a result's text, saying whether the model sees the screenshot it brought.

        A model that can see pictures gets it in the next message (`_show_looks`).
        """
        if result.look is None:
            return result.text
        if self._pictures:
            turn.looks.append(result.look)
        return f"{result.text} {SEEN_NEXT if self._pictures else CANT_SEE}"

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
        if going_on:
            # How hard to think, and in which mode, is not an action: the request still needs
            # its own tools.
            result = self._think_harder(turn, result) if name == THINK_HARDER else result
            result = self._load_groups(turn, result, call) if name == USE_TOOLS else result
        else:
            turn.actions.append(f"{name if op is not None else _UNKNOWN} -> {call_outcome(result)}")
        if op is not None and not op.side_effect and result.ok and name not in _NOT_LOOK_UPS:
            asked = asked_args(obj(call.get("function")))
            turn.lookups += result.origin is Origin.WEB  # a search or a page: off the PC
            if asked:
                turn.looked.append(f"{name} {asked}")
                del turn.looked[:-MAX_LOOK_UPS_KEPT]  # the newest are what a follow-up asks about
        if tried and not going_on and (op is None or op.side_effect):
            self._note_tried(turn, ran=result.ok or result.acted or result.uncertain)
            turn.uncertain = turn.uncertain or result.uncertain
            # A call refused as a repeat ran nothing: what the first one did stands. A failure
            # stands for the rest of the request (decided 2026-12-01): the exact call cannot run
            # again (`REPEATED`), and one with other arguments that worked does not show that
            # what failed got done, so a wordless answer is not called "Done." over it.
            turn.spoiled = turn.spoiled or (
                op is not None and not result.ok and result is not REPEATED
            )
            tally(turn, name if op is not None else _UNKNOWN, result, known=op is not None)
            turn.clean = not turn.spoiled and (turn.clean or (op is not None and result.ok))
        text = self._with_look(result, turn)
        cut = self._part_note(name, used=result.ok) if call is turn.part else ""
        note = "".join(
            f"\n{line}" for line in (result.note, self._essentials(op, result), cut) if line
        )
        cap = max(0, self._limits.tool_text_chars - len(note))
        body = text[:cap]
        if result.origin not in TRUSTED_ORIGINS:
            # A process listing is remembered as such only when nothing else outside came in,
            # and text from the PC itself only when nothing came in from off it.
            if turn.outside in {"", Origin.PROCESS.value} or (
                turn.outside in ON_THE_PC_VALUES and result.origin not in ON_THE_PC
            ):
                turn.outside = result.origin.value
            if turn.request is not None:
                turn.request.saw(result.origin.value)
            turn.private = turn.private or result.origin in PRIVATE_ORIGINS
            body = wrapped_data(result.origin.value, text, cap)
        body += note  # Jarvis's own word about the call, after the data wrapper
        if result.ok and turn.request is not None:  # a failure may echo the model's own arguments
            given = op.answer_of(body) if op is not None and op.answer_of is not None else body
            turn.request.sources.stage(given)  # read by the model's next message, not this one
        turn.messages.append(
            {
                "role": "tool",
                "tool_call_id": str(call.get("id", "")),
                "content": handed_body(result, body),
            }
        )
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

    def _side_by_side(self, calls: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Split one message's calls, in order, into the groups that run together.

        Neighbouring calls of `concurrent` (read-only) operations form one group; every other
        call is a group of its own, so an action never runs beside anything.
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
        return groups

    def _run_group(
        self, group: list[dict[str, Any]], hooks: Hooks, turn: TurnState
    ) -> list[Result]:
        """Run one group of calls and return their results in the order of the calls.

        Every call of the group is decided (and asked about, where the policy says so) before any
        of them runs; the allowed ones then run side by side, and their outcomes are audited in
        the order of the calls, not the order they finished in.
        """
        if len(group) == 1:
            return [self._guarded(group[0], hooks, turn)]
        admitted = [self._admitted(call, hooks, turn) for call in group]
        ready = {n: item for n, item in enumerate(admitted) if isinstance(item, ApprovedCall)}
        caught: dict[int, _Caught] = {}
        if ready and hooks.cancelled():  # stopped while a later call of the group was asked about
            stopped = Result("Stopped: Jarvis is shutting down.", ok=False)
            return [
                item if isinstance(item, Result) else self._finished(item, stopped)
                for item in admitted
            ]
        if ready:
            slow = next((item.op.name for item in ready.values() if item.op.slow), None)
            if slow is not None:
                hooks.started_slow(slow)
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
            else self._finished(item, self._attempt(caught[n].get, item.op, item.args, item.digest))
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
            return [Result("Stopped: Jarvis is shutting down.", ok=False)]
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
        """Note what a call means for the open tasks (`_carry_on`)."""
        if name != NO_ACTION:
            turn.carrying_on = False  # work was done: an answer alone may be sent back again
        if name == TODO_WRITE and result.ok:
            turn.open_tasks = self._open_tasks(call)

    def _open_tasks(self, call: dict[str, Any]) -> int:
        """Return how many tasks a `todo_write` call that succeeded leaves not completed."""
        try:
            rows = objs(obj(self._arguments(obj(call.get("function")))).get("todos"))
        except ValueError, TypeError, RecursionError:
            return 0
        return sum(1 for row in rows if row.get("status") != Status.COMPLETED.value)

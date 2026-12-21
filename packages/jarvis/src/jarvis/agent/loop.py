"""The single agent: one model, typed tools, policy before every call, capped steps and time.

A request that is nothing but a plain command ("pause", "volume 40") takes the same road as a
call the model writes (validation, policy, audit) without waiting for the model.
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis import logfiles, profiles, shortcuts
from jarvis.agent.claims import copied_head
from jarvis.agent.constants import (
    CARRY_ON,
    HEARD_JUST_BEFORE,
    HEARD_JUST_BEFORE_S,
    MAX_AUDIT_TEXT,
    MAX_LOOK_UPS_KEPT,
    PRIME_S,
    STOPPED,
)
from jarvis.agent.content import (
    ON_THE_PC_VALUES,
    failed_note,
    message_text,
    picture_content,
    with_pictures,
    wrapped_data,
)
from jarvis.agent.endings import outcome_of
from jarvis.agent.hooks import Hooks, audit_args
from jarvis.agent.limits import call_name, tell_owner
from jarvis.agent.steps import AgentSteps
from jarvis.agent.turn import (
    Cues,
    TurnState,
    count_steered,
    kept_calls,
    kept_words,
    kept_work,
)
from jarvis.jsonutil import objs
from jarvis.longterm.ops import SEARCH_NAME as MEMORY_SEARCH
from jarvis.memory import NOTED, STEERED, Turn
from jarvis.model import Thinking
from jarvis.operations import (
    DATA_WRAP_CHARS,
    REMEMBERED,
    REMEMBERED_LISTING,
    REMEMBERED_OWN,
    REMEMBERED_PRIVATE,
    inert,
    request_scope,
)
from jarvis.policy import TRUSTED_ORIGINS, Origin

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from jarvis.operations import Request
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)


def _carried(turn: TurnState, before: TurnState | None, web_cap: int) -> None:
    """Carry what a request held before a mode switch into the request begun anew (`before`).

    What it read stays read: outside text or the owner's own data seen before the switch still
    puts the actions after it behind a yes. The words typed into it come along; they were
    audited and counted as the owner's own the first time. What it called and looked up is
    remembered with the request, though the new mode's model starts its own calls afresh.
    """
    if before is None:
        return
    if web_cap:
        _carry_files(turn, before, web_cap)
    turn.earlier = [*before.earlier, *before.actions]
    turn.looked = [*before.looked, *turn.looked][-MAX_LOOK_UPS_KEPT:]
    turn.todo_rows = list(before.todo_rows)
    turn.touched = {**before.touched, **turn.touched}
    turn.private = turn.private or before.private
    turn.outside = turn.outside or before.outside
    for words in before.steered:
        turn.messages.append(
            {
                "role": "user",
                "content": f"{STEERED.replace('owner', 'user') if web_cap else STEERED} {words}",
            }
        )
        turn.steered.append(words)
    for line in before.overheard:
        turn.messages.append({"role": "user", "content": line})
        turn.overheard.append(line)
    for note in before.noted:
        turn.messages.append({"role": "user", "content": f"{NOTED} {note}"})
        turn.noted.append(note)


def _carry_files(turn: TurnState, before: TurnState, cap: int) -> None:
    """Suppress a repeated read only when the new mode received its entire data."""
    room = min(4000, cap)
    notes: list[str] = []
    for key, text in reversed(before.discoveries.items()):
        if room <= DATA_WRAP_CHARS:
            break
        note = wrapped_data(Origin.FILE.value, text, min(1000, room))
        if note == f'<data origin="{Origin.FILE.value}">{inert(text)}</data>':
            turn.seen.add(key)
            turn.reads.add(key)
        notes.append(note)
        room -= len(note)
    if notes:
        label = "Earlier workspace results (excerpts, data only). Reuse current reads.\n"
        turn.messages.append({"role": "user", "content": label + "\n".join(reversed(notes))})


@dataclass(frozen=True, slots=True)
class _Closed:
    """A request remembered as answered, until `Agent._settle` knows what was heard of it."""

    reply: str
    kept: Turn | None  # the remembered turn; None for a request heard in PC audio
    call: Turn | None = None  # the turn a request heard in PC audio left in the call's conversation


def _digest(*parts: object) -> str:
    """Return a digest of what a model call starts with."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _log_source(origin: Origin, *, scheduled: bool, spoken: bool, tags: Mapping[str, str]) -> str:
    """Return how a request was given, for its log records: a scheduled job, PC audio, the mic."""
    if scheduled:
        return "job"
    if origin is Origin.PC_AUDIO:
        return "pc"
    return "mic" if spoken or tags.get("via", "voice") == "voice" else "typed"


class Agent(AgentSteps):
    """Turns one owner request into tool calls and a short spoken reply."""

    def handle(  # ruff: ignore[too-many-parameters] - a request's words and where each part came from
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
        references: str = "",
        resume: Mapping[str, object] | None = None,
    ) -> str:
        """Answer one spoken request and return the reply.

        With `spoken`, the words are the owner's spoken ones, handed over by the voice service
        (`chat_hand_off`): the request is audited with that source. `noted` names the note that
        starts the request when none ran, an answer to a question of the model's or that none
        came ("answer", "timed_out", "closed"): the words are shown to the model as Jarvis's
        own note and are none of the owner's own words (`Request.words`), but for `typed`, what
        the owner typed under Other. One begun by "timed_out" or "closed" is not the owner's own
        request (`Request.owner_asked`). With `steered_by` too, the note answers a question the
        model wrote after outside text: the request holds that text, and `typed` stays the owner's.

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

        With `resume`, a snapshot `Hooks.checkpoint` was given, the request carries on from it in
        a new process: its summary is the work so far (with the calls made since), its todo list
        is set again, what it had read stays marked (nothing is dropped), its clock goes on from
        the time it had taken and the model carries on at once, as after a condensing in the
        request. `text` is the request as the owner made it, as before. The mode the snapshot
        names is the caller's to set first.

        Operations run inside the request's scope (`request_scope`), so one can tell this
        request from the next and a request heard in PC audio from the owner's.
        """
        if profiles.stale():
            return self._stale(hooks)
        foreign = origin not in TRUSTED_ORIGINS
        self._spoken = spoken
        self._noted = noted
        self._scheduled = scheduled
        text = f"{NOTED} {text}" if noted else text
        handed_over = foreign or bool(steered_by) or scheduled or noted
        if references and not handed_over:
            own = typed  # editor references are file data, never words granting authority
            steered_by = (Origin.FILE.value,)
        elif noted and not (foreign or scheduled):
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
            logfiles.request_labels(
                channel=self._audit.tags.get("via", "voice"),
                source=_log_source(
                    origin, scheduled=scheduled, spoken=spoken, tags=self._audit.tags
                ),
            ),
            request_scope(
                foreign=foreign,
                delegated=(
                    origin is Origin.PC_AUDIO
                    and not scheduled
                    and self._audio_authorized(hooks.pc_audio_at)
                ),
                words=own,
                said=text if origin is Origin.PC_AUDIO and not (scheduled or noted) else "",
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
                request.saw(seen, references)
            source = (origin, request, frozenset(steered_by), turns)
            with self._answering:
                self._turn_hook = hooks.model_turn
                try:
                    return self._answer(text, hooks, source, (pictures, pasted), None, resume)
                finally:
                    self._turn_hook = None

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

    def prime_conversation(self) -> bool | None:
        """Have the model read what the owner's next request starts with, while it is said.

        The remembered conversation is written differently from how the model read it in the
        request that made it (how it was asked, the work it left out), so the server holds
        nothing of it past the pinned prompt, and a request read it all again before its first
        word (#91). Called at the microphone's wake word: the model reads the prompt, the tools
        and the conversation as the request will send them, and the server's checkpoint at their
        end leaves the request only its own words to read. One token is asked for and dropped;
        nothing runs and nothing is kept.

        Return True when the model read it, False when that failed (the request reads it
        itself), and None when there was nothing to do: a request runs (it reads its own), a
        read-ahead is under way, or the model read this very start last and has read nothing
        since. A request's model call waits for a read-ahead under way (`_after_prime`); a plain
        command, which calls no model, never does.
        """
        if not self._answering.acquire(blocking=False):
            return None
        try:
            self._follow_mode()
            self._follow_style()
            self._expire(self._clock())
            self._take_shared(foreign=False)
            self._follow_index()
            remembered = self._remembered(plain=False)
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": self._instructions(owner=True)},
                *remembered,
            ]
            tools = self._offered(self._start_groups() if remembered else ())
            thinking = self._limits.thinking
            digest = _digest(messages, tools, None if thinking is None else thinking.effort)
            if digest == self._primed or not self._priming.acquire(blocking=False):
                return None
            self._read_digest = self._prompt_digest()
            self._primed = digest
        finally:
            self._answering.release()
        began = self._clock()
        try:
            with self._modes.answering():  # no mode switch restarts the model under this call
                self._model.chat(
                    messages,
                    tools,
                    timeout_s=PRIME_S,
                    max_tokens=1,
                    thinking=None if thinking is None else Thinking(thinking.effort, 1),
                )
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the request reads it instead
            self._primed = ""
            log.warning("the model did not read the conversation ahead of the request: %s", exc)
            return False
        finally:
            self._priming.release()
        self._audit.record(
            "conversation_primed",
            seconds=round(self._clock() - began, 2),
            messages=len(remembered),
        )
        return True

    def _answer(  # ruff: ignore[too-many-parameters, too-many-positional-parameters, complex-structure] - one request's parts
        self,
        text: str,
        hooks: Hooks,
        source: tuple[Origin, Request, frozenset[str], list[TurnState]],
        shared: tuple[Sequence[Picture], Sequence[str]],
        before: TurnState | None = None,
        resume: Mapping[str, object] | None = None,
    ) -> str:
        """Answer the request; `before` is its turn up to the mode switch that began it anew.

        `resume` is the checkpoint it carries on from (`handle`): given to the request's first
        turn only, never to the one begun anew in another mode.
        """
        origin, request = source[0], source[1]
        pictures = shared[0]
        started = self._begin(hooks, pictures=bool(pictures))
        if resume is not None:
            started -= max(0.0, float(resume.get("elapsed_s") or 0))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        foreign = origin not in TRUSTED_ORIGINS
        shown: dict[str, object] = {"pictures": [p.name for p in pictures]} if pictures else {}
        if resume is not None:
            shown["resumed"] = True
        if source[2]:  # outside text the request began with: a note's question, a scheduled job
            shown["steered_by"] = sorted(source[2])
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
                else {"pc_echo": hooks.pc_echo}
                if hooks.pc_echo
                else {}
            ),
        )
        session = self._open(started, (text, origin, request), shared, before, kept=resume is None)
        logfiles.label(session=session)
        hooks.session(session)
        if pictures and not self._pictures:
            return self._unseen(session)
        words = (
            f"{self._audio_note(delegated=request.delegated)} <heard>{inert(text)}</heard>"
            if foreign
            else text
        )
        content: str | list[dict[str, Any]] = (
            picture_content(words, pictures, web=bool(self._registry.web_root))
            if pictures
            else words
        )
        hit = (
            None
            if pictures or resume is not None
            else shortcuts.match(
                text, self._registry.shortcuts(), self._names, reach=hooks.commands
            )
        )
        remembered = self._remembered(plain=hit is not None, call=foreign)
        if remembered:
            self._note_remembered(request, call=foreign)
        remembered = [*remembered, *self._heard_just_before(request, foreign=foreign)]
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
            client=self._registry.client,
            first=1 + len(remembered),
            foreign=foreign,
            pc_words=[text] if foreign else [],  # outside text, if the owner takes it over
            request=request,
            thinking=self._limits.thinking,
            loaded=self._kept_groups(call=foreign) if remembered else (),
            session=session,
            when=before.when if before is not None else self._wall(),
            hooks=hooks,
            words=text,
            kept=kept_calls(remembered),  # what earlier requests read, with its results
            kept_words=kept_words(remembered),
        )
        source[3].append(turn)  # the request's time left is now the turn's (`handle`)
        if pictures:
            turn.outside = Origin.PICTURE.value
            request.saw(Origin.PICTURE.value)
            self._look_hard(turn)
        count_steered(turn, source[2])
        _carried(turn, before, self._limits.tool_text_chars if self._registry.web_root else 0)
        if resume is not None:
            self._resume_request(turn, resume)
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
        while not turn.switch:
            self._deliver(reply, hooks, turn)
            if not self._steered_over(reply, hooks, turn):
                return self._finish(
                    with_pictures(words if foreign else text, pictures), reply, turn, hooks
                )
            reply = self._converse(hooks, turn)
        # The request starts again in the new mode: its prompt, tools, limits and time.
        return self._answer(text, hooks, source, shared, turn)

    def _steered_over(self, reply: str, hooks: Hooks, turn: TurnState) -> bool:
        """Wait for the reply to be heard; True when words said over it steer the request on.

        The model answers the words in the same request (`Hooks.until_heard`), told what of the
        reply was heard before them, never the rest (`_note_heard`), with the time it waited
        given back: a long reply may play past the request's own limit, and the words get a
        step budget of their own. A stopped request is not steered, nor one whose words were
        typed (`Hooks.steer_cuts_answer`).
        """
        if turn.stopped or hooks.cancelled() or not hooks.steer_cuts_answer:
            return False  # typed words wait for the next request (`Hooks.steer_cuts_answer`)
        began = self._clock()
        if not (hooks.steering() or hooks.until_heard()):
            return False
        turn.limit_s += self._clock() - began  # time spent waiting for the owner is theirs
        turn.interrupted = bool(reply.strip())
        turn.last = turn.stuck = turn.stalled = (
            False  # the words are new: the model may act on them
        )
        turn.idle = 0
        return True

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
        if turn.compactions and self._registry.web_root:
            # The continuation applies only to the in-flight task.
            work = [m for m in work if not (m["role"] == "user" and m.get("content") == CARRY_ON)]
        # Typed words the kept work holds stay there, so the request reads as the model read it.
        held = {str(m["content"]) for m in work if m.get("role") == "user"}
        label = STEERED.replace("owner", "user") if self._registry.web_root else STEERED
        steered = [line for words in turn.steered if (line := f"{label} {words}") not in held]
        overheard = [line for line in turn.overheard if line not in held]
        noted = [line for note in turn.noted if (line := f"{NOTED} {note}") not in held]
        asked = "\n".join([asked, *steered, *overheard, *noted])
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
        flag: dict[str, object] = {"stopped": True} if turn.stopped else {}
        if turn.rate:
            flag["rate"] = round(turn.rate, 1)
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

    def _start_groups(self, *, call: bool = False) -> tuple[str, ...]:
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
        return tuple(name for name in groups if name in have)

    def _kept_groups(self, *, call: bool = False) -> tuple[str, ...]:
        """Return `_start_groups`, audited when there are any (`tools_kept`)."""
        kept = self._start_groups(call=call)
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

    def _heard_just_before(self, request: Request, *, foreign: bool) -> list[dict[str, Any]]:
        """Show the owner's request the call's last exchange, when it came just before.

        The owner hears what Jarvis answers PC audio and may speak of it next ("answer without
        emojis"), but the call's conversation is its own (ADR 0003). Its newest turn, made after
        the owner's own last one and within `HEARD_JUST_BEFORE_S`, joins this request alone as
        heard text: never kept in the owner's conversation, and anything it names is refused as
        coming from PC audio unless the owner's own words say it (ADR 0042).
        """
        if foreign or not request.owner_asked or request.scheduled or not self._call.turns:
            return []
        last = self._call.turns[-1]
        owners = self._memory.turns[-1].at if self._memory.turns else 0.0
        if last.at <= owners or self._clock() - last.at > HEARD_JUST_BEFORE_S:
            return []
        request.saw(Origin.PC_AUDIO.value, f"{last.request}\n{last.reply}")
        said = f"<said>{inert(last.reply)}</said>"
        return [{"role": "user", "content": f"{HEARD_JUST_BEFORE}\n{last.request}\n{said}"}]

    @staticmethod
    def _deliver(reply: str, hooks: Hooks, turn: TurnState) -> None:
        """Speak what the owner has not heard yet of the final reply."""
        if hooks.speak is None or hooks.cancelled() or hooks.steering():
            return  # words said over it come first (`_steered_over`): the rest is not said
        rest = turn.stream.rest(reply) if turn.stream is not None else reply
        if rest.strip():
            hooks.speak(rest.strip())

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

    # --- one question about a picture, for a screen watch ---------------------------------------

"""The `Agent` layer that owns the conversation: its session, forgetting, condensing and saving."""

import logging
from typing import TYPE_CHECKING, Any

from jarvis import paths, profiles
from jarvis.agent.base import AgentBase
from jarvis.agent.claims import newest_fit, whole_sentences
from jarvis.agent.constants import (
    CLAIM_TRIES,
    HAND_OFF,
    MAX_AUDIT_TEXT,
    MAX_LOOKED,
    PICTURES_OFF,
    PRIME_S,
    PRIME_WORDS,
    SUMMARY_ASK,
    SUMMARY_PROMPT,
    SUMMARY_TOKENS,
)
from jarvis.agent.content import message_text
from jarvis.agent.digest import is_summary, rendered, result_limit, summary_tokens
from jarvis.memory import SHED_TO, Conversation, Turn, fold_view, view_of
from jarvis.model import ModelCancelledError, Thinking
from jarvis.operations import REMEMBERED, Result, current_request
from jarvis.policy import TRUSTED_ORIGINS, Origin
from jarvis.transcript import new_session_id

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from jarvis.agent.base import SharedSession
    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.operations import Operation, Request
    from jarvis.pictures import Picture

log = logging.getLogger(__name__)


def _requests(count: int, which: str) -> str:
    """Return "the oldest request" or "the oldest 3 requests"."""
    return f"{which} request" if count == 1 else f"{which} {count} requests"


class AgentMemory(AgentBase):
    """The agent's conversation: its session, forgetting, condensing and saving."""

    def _open(
        self,
        started: float,
        asked: tuple[str, Origin, Request],
        shared: tuple[Sequence[Picture], Sequence[str]],
        before: TurnState | None,
        *,
        kept: bool = True,
    ) -> str:
        """Bring the conversation up to date for a request; keep the request, return its session.

        The conversation is expired and read again from the shared file first, so the request is
        kept in the session it belongs to, and the index of earlier sessions is the one for this
        conversation. A request begun anew in another mode (`before`) was kept once already and
        stays in that session; one carried on from a checkpoint (`kept` False) was kept the first
        time.
        """
        text, origin, request = asked
        pictures, pasted = shared
        if before is not None:  # the same request, begun anew: its conversation is already read
            return before.session
        self._expire(started)
        self._take_shared(foreign=origin not in TRUSTED_ORIGINS)
        session = self._bind_session(foreign=origin not in TRUSTED_ORIGINS)
        self._follow_index()
        self._read_digest = self._prompt_digest()  # what this request's first call starts with
        if kept:
            self._keep_request(session, text, (origin, request, sum(map(len, pasted))), pictures)
        return session

    def _unseen(self, session: str) -> str:
        """Answer a request with pictures the model cannot see, and keep that reply."""
        self._audit.record("reply", text=PICTURES_OFF, seconds=0.0)
        if self._transcript is not None:
            self._transcript.reply(session, PICTURES_OFF, seconds=0.0)
        return PICTURES_OFF

    def _stale(self, hooks: Hooks) -> str:
        """Answer a request that runs in another environment than the one now chosen (ADR 0043).

        Such a process holds the other environment's stores, so it runs nothing until it is
        restarted: the model is not called and nothing is kept.
        """
        reply = profiles.stale_reply()
        self._audit.record(
            "request_refused",
            reason="environment changed",
            running=paths.profile(),
            chosen=profiles.chosen(),
        )
        if hooks.speak is not None:
            hooks.speak(reply)
        return reply

    def _bind_session(self, *, foreign: bool) -> str:
        """Return the transcript session a request is kept in, "" when none is kept (ADR 0036).

        A request heard in PC audio (`foreign`) is kept in the session the owner's conversation
        has, marked as heard there (`_call_session`); it never claims or changes that session.

        Called once a request, after the conversation was expired and read again from the shared
        file, so the id is the conversation's as the request finds it. A conversation without one
        gets a new id; a shared one claims it under the file's lock (`Session.claim`), so the
        voice and the chat starting together keep one session. Every record of the request uses
        this id, even when the conversation is forgotten while it runs.
        """
        if self._transcript is None:
            return ""
        if foreign:
            return self._call_session()
        shared = self._shared
        for _ in range(CLAIM_TRIES):
            if self._memory.session or shared is None:
                break
            try:
                if shared.claim(self._memory):
                    self._pulled = {id(turn): turn for turn in self._memory.turns}
                    break
            except OSError as exc:
                log.warning("the shared conversation's session could not be claimed: %s", exc)
                break
            self._pull()  # the other side wrote first: its conversation, and its session
        if not self._memory.session:
            self._memory.session = new_session_id()
        return self._memory.session

    def _call_session(self) -> str:
        """Return the session a request heard in PC audio is kept in (ADR 0036, amended 2026-12-03).

        The owner's conversation's session when it has one; otherwise one of the call's own,
        kept with the call's conversation, so the owner's conversation is never given a session
        by a stranger's request.
        """
        if self._memory.session:
            return self._memory.session
        if not self._call.session:
            self._call.session = new_session_id()
        return self._call.session

    def forget(self) -> None:
        """Start a new conversation: forget everything remembered, here and in the memory file.

        The operations forget what they kept from it too, such as the addresses searches found.
        """
        if self._transcript is not None and self._memory.session:
            self._transcript.cleared(self._memory.session)
        self._memory.clear()
        self._call.clear()
        self._reset_operations()
        self._last_used = 0
        self._audit.record("memory_cleared")
        self._replace_shared()  # one conversation: the other channel forgets it too
        self._save_memory()

    def _essentials(self, op: Operation | None, result: Result) -> str:
        """Return the tool's own note on using it, the first time it works in this conversation."""
        if op is None or not op.first_note or not result.ok or op.name in self._introduced:
            return ""
        self._introduced.add(op.name)
        return op.first_note

    def forget_after_request(self) -> None:
        """Forget the conversation, this request with it, once the request in flight ends."""
        self._forget_next = True

    def resume(self, path: Path) -> bool:
        """Continue a conversation saved by `Conversation.save`; return whether it was read.

        It comes back as it was saved, with what drew on outside text or the owner's files still
        marked, so it still puts actions behind a yes. The operations forget what they kept, as
        for a new conversation. A file that cannot be read leaves the conversation as it was.
        """
        restored = Conversation(
            self._memory.budget, self._memory.idle_s, reader=self._memory.reader
        )
        if not restored.load(path):
            return False
        self._memory = restored
        self._memory.last = self._clock()
        self._reset_operations()
        self._last_used = 0
        self._audit.record("memory_resumed", turns=len(restored.turns))
        self._replace_shared()  # the session goes on from it, for the other channel too
        self._save_memory()
        return True

    def compact(self, *, everything: bool = False, focus: str = "") -> bool:
        """Fold the older turns into the summary now; return whether anything was folded.

        With `everything`, all turns but the latest are folded, whatever the budget.
        """
        memory = self._memory
        folded = memory.turns[: max(0, len(memory.turns) - 1)] if everything else []
        folded = folded or memory.oldest_to_fold()
        if not folded:
            return False
        self._audit.record("memory_summarizing", turns=len(folded))
        with self._modes.answering():  # no mode switch restarts the model under the summary
            summary = self._summarize(folded, focus=focus)
        if summary is None:
            return False
        if self._registry.web_root and len(summary) >= len(memory.summary) + sum(
            t.cost() * 3 for t in folded
        ):
            return False
        memory.fold(folded, summary)
        self._last_used = 0
        self._audit.record("memory_summarized", turns=len(folded), tokens=memory.cost())
        return self._save_memory()  # the other side's newer conversation took the fold's place

    def _summarize(
        self, folded: list[Turn], base: Conversation | None = None, *, focus: str = ""
    ) -> str | None:
        """Ask the model for a summary of the old summary and `folded`; None when it fails.

        The old summary is `base`'s (a side's own view), else the conversation's.
        """
        memory = self._memory if base is None else base
        previous = memory.summary.strip()
        transcript: list[str] = []
        if previous and not self._registry.web_root:
            transcript.extend(str(m["content"]) for m in memory.summary_messages()[:1])
        web = bool(self._registry.web_root)
        # What the tools returned goes into Web's summary, or it would be lost for good.
        work = [m for t in folded for m in t.work] if web else []
        limit = result_limit(work, self._summary_room())
        for turn in folded:
            request, reply = turn.messages(work=False)
            label = "User" if web else "Owner"
            lines = [rendered(m, limit) for m in turn.work] if web else []
            transcript.append(
                "\n".join(
                    [
                        f"{label}: {request['content']}",
                        *(line for line in lines if line),
                        f"Assistant: {reply['content']}",
                    ]
                )
            )
        try:
            return self._summary_pieces(
                transcript,
                previous=previous if self._registry.web_root else "",
                focus=focus,
            )
        except ModelCancelledError:
            return None  # stopped while it waited for the model's turn: it drops turns instead

    def _summary_tokens(self) -> int:
        """Return the most a summary of the conversation may take: more in Web than in speech."""
        if not self._registry.web_root:
            return SUMMARY_TOKENS
        return summary_tokens(self._limits.context_tokens, SUMMARY_TOKENS)

    def _summary_room(self) -> int:
        """Return the characters of conversation one summary call reads (`_summary_pieces`)."""
        window = int(self._limits.context_tokens / self._ratio)
        return 2 * max(1, window - 2 * self._summary_tokens() - 600)

    def _summary_pieces(
        self, transcript: list[str], *, previous: str = "", focus: str = ""
    ) -> str | None:
        text = "\n\n".join(transcript)
        written = self._summary_tokens()
        room = max(1, int(self._limits.context_tokens / self._ratio) - 2 * written - 600)
        if self._registry.web_root and room < written:
            return None
        summary = previous.strip()
        clean_focus = " ".join(focus.split())[:500]
        focus_line = (
            f"User focus (prioritize keeping details relevant to this): "
            f"{clean_focus.replace('<', '&lt;').replace('>', '&gt;')}\n"
            if clean_focus
            else ""
        )
        pieces = [text]
        if self._registry.web_root:
            prev_cost = min(len(summary) + 3 * (summary.count("<") + summary.count(">")), room)
            chunk_room = max(256, room * 2 - prev_cost - len(focus_line))
            pieces = summary_chunks(transcript, chunk_room)
        for chunk in pieces:
            piece = chunk
            prefix = f"Previous summary:\n{summary}\n\n" if summary else ""
            if self._registry.web_root:
                inner = (
                    f"Previous notes:\n{summary}\n\nConversation data:\n{piece}"
                    if summary
                    else f"Conversation data:\n{piece}"
                )
                escaped = inner.replace("<", "&lt;").replace(">", "&gt;")
                body = f'{focus_line}<data origin="memory">{escaped}</data>'
            else:
                body = f"{focus_line}{prefix}{piece}"
            result = self._summary_call(
                SUMMARY_PROMPT.format(words=max(80, written * 3 // 5)),
                body,
                tokens=written,
            )
            if not result:
                return None
            summary = result
        return summary or None

    def _summary_timeout(self) -> float:
        request = current_request()
        if self._registry.client and request is not None:
            return min(self._limits.max_seconds, request.time_left())
        return self._limits.max_seconds

    def _summary_call(self, system: str, text: str, *, tokens: int) -> str | None:
        """Ask the model, with no tools, for a summary of `text`; None when it fails.

        The call runs inside the request's model turn (`Hooks.model_turn`) when one is in flight.
        In Web, one cut off at the cap is asked for again, shorter, and one that says next to
        nothing is asked for again as it was.

        Raises:
            ModelCancelledError: The request was stopped while it waited for the turn.
        """
        if self._registry.web_root:
            system = system.replace("the owner", "the user").replace("owner", "user")
        stricter = False
        for _ in range(2 if self._registry.web_root else 1):
            prompt = (
                f"{system} Be even more concise: stay strictly under "
                f"{max(60, tokens * 3 // 10)} words and keep only essential facts."
                if stricter
                else system
            )
            self._primed = ""  # the server's cache now holds the summary's prompt
            try:
                with self._model_turn():
                    timeout = self._summary_timeout()
                    if timeout <= 0:
                        return None
                    message = self._model.chat(
                        [
                            {"role": "system", "content": prompt},
                            {"role": "user", "content": text + SUMMARY_ASK},
                        ],
                        [],
                        timeout_s=timeout,
                        max_tokens=tokens,
                    )
            except ModelCancelledError:
                raise
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a failed summary drops turns instead
                self._audit.record("model_error", error=str(exc)[:MAX_AUDIT_TEXT])
                log.warning("the conversation could not be summarized: %s", exc)
                return None
            summary = message_text(message).strip()
            if message.get("finish_reason") == "length":
                if self._registry.web_root:
                    stricter = True
                    continue
                summary = whole_sentences(summary)  # the cap cut it: keep what it finished saying
            if is_summary(summary, text):
                return summary
        return None

    def prime(self) -> bool:
        """Have the model read the prompt and the tools once, ahead of the first request.

        Strata keeps what every request starts with (`StrataModel.chat` marks it), and a model
        just loaded holds nothing yet, so the first request would read all of it. This call starts
        like a request's first one: the same prompt, tools and thinking. One token is asked for
        and dropped; no tool runs and nothing is remembered. Return whether the model answered.
        """
        self._follow_mode()
        thinking = self._limits.thinking
        self._follow_style()  # the prompt the first request sends, style note and all
        self._follow_index()
        self._read_digest = self._prompt_digest()
        self._primed = ""
        began = self._clock()
        try:
            with self._modes.answering():  # no mode switch restarts the model under this call
                self._model.chat(
                    [
                        {"role": "system", "content": self._instructions()},
                        {"role": "user", "content": PRIME_WORDS},
                    ],
                    self._offered(()),
                    timeout_s=PRIME_S,
                    max_tokens=1,
                    thinking=None if thinking is None else Thinking(thinking.effort, 1),
                )
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the first request reads it instead
            log.warning("the model did not read its prompt ahead of the first request: %s", exc)
            return False
        self._audit.record("prompt_primed", seconds=round(self._clock() - began, 2))
        return True

    def _expire(self, now: float) -> None:
        """Forget the conversation after the idle time, with what operations kept from it.

        Every request comes here first, one from PC audio too: it reads no history, but must not
        reach search results an expired conversation left behind.
        """
        self._call.expire(now)
        if self._memory.expire(now):
            self._reset_operations()
            self._audit.record("memory_expired")

    def _take_shared(self, *, foreign: bool) -> None:
        """Read the conversation again when the other channel changed it since this one did.

        A request heard in PC audio reads no history, so it reads none either. A failure to read
        the file costs the request nothing: it goes on with the conversation as this side has it.
        """
        if foreign:
            return
        self._pull()
        gone = self._shared.expire_outside(self._memory) if self._shared is not None else 0
        if gone:
            self._reset_operations()
            self._audit.record("outside_expired", turns=gone)

    def _replace_shared(self) -> None:
        """Write this side's conversation over the shared one (forgotten, or resumed)."""
        if self._shared is None:
            return
        try:
            self._shared.replace(self._memory)
        except OSError as exc:
            log.warning("the shared conversation could not be written: %s", exc)
            return
        self._pulled = {id(turn): turn for turn in self._memory.turns}

    def _given(self, *, call: bool) -> Conversation:
        """Return the conversation a request is given: a call's own, or the owner's."""
        return self._call if call else self._memory

    def _remembered(self, *, plain: bool, call: bool = False) -> list[dict[str, Any]]:
        """Return the remembered conversation for a new request, cut to fit its budget.

        A request heard in PC audio (`call`) is given the call's own conversation, never the
        owner's.

        Nothing is summarized here, inside the request's time: a conversation over its budget
        (one loaded from the memory file, or grown by plain commands) gives the request its
        newest turns that fit, and keeps the rest for the summary after the reply
        (`_fit_memory`). A `plain` command gets it whole, as it does not call the model.
        """
        memory = self._given(call=call)
        if not call and self._shared is not None:
            memory = view_of(memory, self._shared.channel, self._memory_budget())
        if plain or not memory.over_budget():
            return memory.messages()
        return memory.fitted_messages()

    def _fit_memory(self, turn: TurnState, hooks: Hooks) -> None:
        """Fold the older turns into the summary once a reply outgrew the budget, else drop them.

        It runs after the reply is written, while it plays, and only after a request whose model
        call returned. Clients keep the request deadline. The host takes its own time. Skip
        a request heard in PC audio (it adds nothing to the conversation) or one stopped.
        """
        if not turn.answered or turn.foreign or hooks.cancelled():
            return
        memory = self._memory
        before, done = self._read_cost(), list[str]()
        if self._shared is not None:
            self._fit_view(done)
        if not memory.over_budget():
            self._settle_fit(before, done, hooks)
            return
        shed = memory.shed_work(int(memory.budget * SHED_TO))
        if shed:
            self._audit.record("memory_work_shed", turns=shed, tokens=memory.cost())
            done.append(f"left out the tool calls and results of {_requests(shed, 'the oldest')}")
        trimmed = True
        if memory.over_budget():
            if self.compact():
                trimmed = False
                done.append("summarized the oldest requests")
            if memory.over_budget():  # no summary, or one that left too little room
                trimmed = True
                summarized = bool(memory.summary)
                dropped = memory.drop_to_fit()
                self._audit.record("memory_trimmed", turns=dropped)
                done.append(f"forgot {_requests(dropped, 'the oldest')}" if dropped else "")
                if summarized and not memory.summary:
                    done.append("forgot the summary of older requests")
        self._settle_fit(before, done, hooks, trimmed=trimmed)

    def _crowded(self) -> bool:
        """Whether the next Web request would start at the size a compaction is due."""
        full = (self._read_cost() + self._fixed) * self._ratio >= self._limits.compact_at
        return full or self._memory.over_budget()

    def _settle_fit(
        self, before: int, done: list[str], hooks: Hooks, *, trimmed: bool = False
    ) -> None:
        """Save what condensing changed and tell the owner how, once something was done."""
        if not done:
            return
        self._save_memory()
        self._condensed(before, [what for what in done if what], hooks, trimmed=trimmed)

    def _read_cost(self) -> int:
        """Return what this side's next request reads of the conversation: its view when shared."""
        if self._shared is None:
            return self._memory.cost()
        return view_of(self._memory, self._shared.channel, self._memory_budget()).cost()

    def _fit_view(self, done: list[str]) -> None:
        """Fold this side's own view of the shared conversation once it outgrew this side's room.

        Only a side with less room than the file keeps a view; for the other the file is its
        view, and an old view of its own goes.
        """
        shared, memory, own = self._shared, self._memory, self._memory_budget()
        if shared is None:
            return
        if own >= memory.budget:
            if memory.views.pop(shared.channel, None) is not None:
                done.append("")  # saved, though there is nothing to tell
            return
        seen = view_of(memory, shared.channel, own)
        seen.shed_work(int(own * SHED_TO))  # what the view leaves out of the work stays in the file
        if not seen.over_budget():
            return
        folded = seen.oldest_to_fold()
        if not folded:
            return
        self._audit.record("memory_summarizing", turns=len(folded), view=shared.channel)
        with self._modes.answering():  # no mode switch restarts the model under the summary
            summary = self._summarize(folded, seen)
        if summary is None:
            return
        fold_view(memory, shared.channel, seen, (folded, summary))
        self._audit.record("memory_summarized", turns=len(folded), view=shared.channel)
        done.append("summarized the oldest requests")

    def _condensed(self, before: int, done: list[str], hooks: Hooks, *, trimmed: bool) -> None:
        """Tell the owner in one line how the conversation was condensed, and show what is left.

        The context meter shows the last model call's figure until the next call; once the
        conversation is condensed it shows what the next request starts from instead, so it
        falls when that line says why.
        """
        after = self._read_cost()
        if after >= before or not done:
            return
        self._last_used = 0
        if self._registry.web_root and hooks.compacted is not None:
            hooks.compacted(
                {
                    "before": round((self._fixed + before) * self._ratio),
                    "after": self.context_use().used,
                    "estimated": True,
                    "conversation": True,
                    "trimmed": trimmed,
                }
            )
        hooks.condensed(
            f"Condensed the conversation to make room: {' and '.join(done)} "
            f"({before:,} to {after:,} tokens)."
        )

    def _save_memory(self) -> bool:
        """Save the conversation; False when the shared one's other side replaced it meanwhile."""
        if self._shared is not None:
            return self._push(self._shared)
        if self._memory_file is not None:
            try:
                self._memory.save(self._memory_file)
            except OSError as exc:
                log.warning("the conversation could not be saved: %s", exc)
        return True

    def _push(self, shared: SharedSession) -> bool:
        """Write the conversation to the shared file, with the other side's turns kept.

        Return False when the other side's conversation took this one's place (it wrote
        meanwhile), so what this side changed but its new turns is gone.
        """
        if self._settling:
            return True
        new = self._unwritten()
        try:
            written = shared.push(self._memory, new)
        except OSError as exc:
            log.warning("the shared conversation could not be written: %s", exc)
            return True
        self._pulled = {id(turn): turn for turn in written.turns}
        if written is self._memory:
            return True
        replaced = written.era != self._memory.era  # forgotten or resumed by the other side
        self._memory = written
        self._set_budgets()
        if replaced:
            self._reset_operations()
        self._audit.record("conversation_merged", turns=len(new))
        return False

    def _remember(self, text: str, reply: str, turn: TurnState, work: list[dict[str, Any]]) -> Turn:
        """Keep a finished or stopped request, its reply and its kept `work` in the conversation.

        A reply drawn on outside text is kept as data, with what was looked up (an address
        found on a page is that page's words). A request the model answered while the
        conversation held outside text is marked as drawing on it too (`REMEMBERED`, or
        `process` for listings alone), as is its file text: what the model wrote then may repeat
        that text, and the mark stays after the turn it came from is forgotten. One stopped
        while the model wrote is marked the same once any of its words were passed on.
        """
        outside = turn.outside
        memory = self._memory
        if turn.wrote and outside in {"", Origin.PROCESS.value}:
            if memory.holds_outside_text_but(Origin.PROCESS.value):
                outside = REMEMBERED
            elif memory.holds_outside_text:
                outside = Origin.PROCESS.value
        self._memory.add(
            Turn(
                text,
                reply,
                "; ".join([*turn.earlier, *turn.actions]),
                outside,
                self._clock(),
                private=turn.private and bool(outside),
                looked=newest_fit(turn.looked, MAX_LOOKED),
                work=work,
                said=self._said(),
                answered=self._shared.channel if self._shared is not None else "",
                when=turn.when,
                thought="" if outside or turn.stopped else turn.thought,
            )
        )
        self._save_memory()
        return self._memory.turns[-1]

    def _said(self) -> str:
        """Return how the request in flight was made, in the shared conversation.

        A scheduled request is marked as one; one begun by Jarvis's own note is marked by the
        note itself, never as words the owner said or typed.
        """
        if self._shared is None or self._noted:
            return ""
        if self._scheduled:
            return "scheduled"
        return "voice" if self._spoken else self._shared.channel

    def _remember_call(self, text: str, reply: str, turn: TurnState) -> Turn:
        """Keep a request heard in PC audio and its reply in the call's own conversation.

        Only the words and what was done are kept, not the work, and the oldest turns go once
        the call outgrows its budget: it is never summarized, saved or shared. Returns the turn.
        """
        outside = turn.outside or (REMEMBERED if self._call.holds_outside_text else "")
        kept = Turn(
            text,
            reply,
            "; ".join([*turn.earlier, *turn.actions]),
            outside,
            self._clock(),
            private=turn.private and bool(outside),
            looked=newest_fit(turn.looked, MAX_LOOKED),
        )
        self._call.add(kept)
        self._call.drop_to_fit()
        return kept

    def _leave_hand_off(self, kept: Turn, turn: TurnState) -> None:
        """Drop the voice's turn that handed words to the chat, which keeps them as said aloud."""
        if self._shared is None or f"{HAND_OFF} -> ok" not in turn.actions:
            return
        if any(t is kept for t in self._memory.turns):
            self._memory.turns = [t for t in self._memory.turns if t is not kept]
            self._save_memory()


def summary_chunks(turns: list[str], limit: int) -> list[str]:
    """Prefer whole turns. Account for escaping when splitting one oversized turn."""
    chunks: list[str] = []
    part = ""
    size = 0
    for turn in turns:
        cost = len(turn) + 3 * (turn.count("<") + turn.count(">"))
        if size and cost + size + 2 > limit:
            chunks.append(part)
            part, size = "", 0
        if cost > limit:
            for ch in turn:
                width = 4 if ch in "<>" else 1
                if size + width > limit:
                    chunks.append(part)
                    part, size = "", 0
                part += ch
                size += width
        else:
            part += ("\n\n" if part else "") + turn
            size += cost + 2
    if part:
        chunks.append(part)
    return chunks

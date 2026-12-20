"""Speaking an answer's finished sentences while the model writes it, and timing its progress."""

import logging
from typing import TYPE_CHECKING

from jarvis.agent.claims import (
    MARK_STARTS,
    call_markup,
    claimed_deeds,
    claims_action,
    partial_reply,
    streamed_words,
)
from jarvis.agent.constants import MAX_STREAMED_CHARS, NO_ACTION
from jarvis.agent.hooks import PROGRESS_EVERY_S, Hooks, Progress
from jarvis.memory import CHARS_PER_TOKEN
from jarvis.replyguard import is_offer, lead_trimmed, may_lead, may_open_with_lead
from jarvis.sentences import first_clause_end, looped_at, sentence_end

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.model import Delta

log = logging.getLogger(__name__)


class Meter:
    """Count an answer's streamed pieces and pass `Progress` on, at most every PROGRESS_EVERY_S."""

    def __init__(
        self, tell: Callable[[Progress], None], clock: Callable[[], float], step: int, last: str
    ) -> None:
        """Pass `Progress` to `tell`, timed by `clock`, for model step `step` after `last`."""
        super().__init__()
        self._tell = tell
        self._clock = clock
        self._step = step
        self._last_done = last
        self._chars = 0
        self._first: float | None = None
        self._last = -PROGRESS_EVERY_S
        self._names: dict[int, str] = {}

    def feed(self, piece: Delta) -> None:
        """Count one streamed piece of the answer."""
        now = self._clock()
        if self._first is None:
            self._first = now
        self._chars += piece.thought + len(piece.text) + len(piece.name) + len(piece.arguments)
        if piece.call is not None and piece.name:
            self._names[piece.call] = piece.name
        doing = (
            "thinking"
            if piece.thinking
            else self._names.get(piece.call, "a tool call")
            if piece.call is not None
            else "reply"
        )
        if now - self._last < PROGRESS_EVERY_S:
            return
        self._last = now
        tokens = round(self._chars / CHARS_PER_TOKEN)
        try:
            self._tell(Progress(doing, tokens, now - self._first, self._step, self._last_done))
        except Exception:
            log.exception("could not show how the answer is going")


def both_listeners(
    first: Callable[[Delta], None], second: Callable[[Delta], None]
) -> Callable[[Delta], None]:
    """Return one listener that passes each piece to `first`, then to `second`."""

    def feed(piece: Delta) -> None:
        first(piece)
        second(piece)

    return feed


class StreamStopped(Exception):  # ruff: ignore[exception-class-without-error-suffix] - control flow, not an error
    """Jarvis is stopping, or words were said over it: the answer being written is not wanted."""


def _preview_text(words: str) -> str:
    """Keep comparisons visible while waiting for a possible split tool tag."""
    if "<" not in words:
        return words
    if (markup := call_markup(words)) is not None:
        return words[:markup].rstrip()
    last = words.rfind("<")
    tail = words[last:].lower()
    if any(tag.startswith(tail) for tag in ("<tool_call>", "</tool_call>", "<function=")) or (
        tail.startswith("<function=") and ">" not in tail
    ):
        return words[:last].rstrip()
    return words


class ReplyStream:
    """Speaks the finished sentences of an answer while the model is still writing it.

    Only words that will be the reply are spoken: the message's text, or the `reply` of a
    `no_action` call that comes first. A sentence that says something was done waits for the
    whole answer once it says more was done than the actions that succeeded in this request, or
    anything was done after an action failed (the claim check then decides on the whole reply).
    Once a tool call follows, nothing more of the message is spoken. Sentences of its text
    already passed on play to their end, since they passed the claim check, unless one says
    something was done. For such a claim, or a `no_action` reply
    that turns out not to be the answer, the speaker is hushed: what plays ends, the rest drops.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - the stream's settings, keyword-only
        self,
        speak: Callable[[str], None] | None,
        hooks: Hooks,
        *,
        claims_allowed: int,
        reply_allowed: bool,
        worked: bool = False,
        before_first: Callable[[], None],
        max_chars: int = MAX_STREAMED_CHARS,
        full_text_preview: bool = False,
        carried: tuple[str, str] = ("", ""),
        unlooked: Callable[[str], bool] = lambda _piece: False,
    ) -> None:
        """Speak through `speak`; `claims_allowed` successful actions may be claimed early.

        A sentence `unlooked` is true of has nothing behind it, so the whole reply is checked first.

        `carried` is a reply the length cap ended that this answer carries on, and the part of
        it already spoken: the answer's words follow it, so a window shows one growing text and
        speech goes on from where it stopped, never saying a sentence twice.
        """
        super().__init__()
        self._before, spoken = carried
        self._max_chars = max_chars + len(self._before)  # the cap is this answer's
        self._full_text_preview = full_text_preview
        self._speak = speak
        self._hooks = hooks
        self._claims_allowed = claims_allowed
        self._unlooked = unlooked
        self._worked = worked  # a call worked: "Done -" before an answer claims nothing
        self._reply_allowed = reply_allowed
        self._before_first = before_first
        self._source = ""  # "text" or "reply", once known
        self._text = ""
        self._arguments = ""
        self._held = False
        self._unsaid = False  # what is written from here on waits to be said with the reply
        self.spoken = spoken  # the start of the answer already passed on to be spoken
        self.cut = False  # a tool call came after spoken words
        self.audited = False
        self._claimed = False  # a spoken sentence says something was done
        self._told = bool(spoken)  # `Hooks.answering` was told the answer's words began
        self._previewed = ""  # the answer as far as `hooks.preview` was last given it

    def feed(self, delta: Delta) -> None:
        """Take one streamed piece of the answer.

        Raises:
            StreamStopped: the request was cancelled while the answer was being written, or
                words said over it wait to steer it (`Hooks.steering`). Typed words
                (`Hooks.steer_cuts_answer` False) stop only what has not been shown yet.
        """
        if self._hooks.cancelled() or (self._hooks.steering() and self._cut_for_steer()):
            raise StreamStopped
        if self._hooks.defer_answer or delta.thinking:
            return
        if delta.call is None:
            if self._source in {"", "text"}:
                self._source = "text"
                self._text += delta.text
        elif delta.call == 0 and (
            self._source == "reply" or (not self._source and delta.name == NO_ACTION)
        ):
            self._source = "reply"
            self._arguments += delta.arguments
        elif self._source == "reply":
            # A second call after the reply: speak no more, but it may be an exact copy the
            # agent drops, so whether what was said stands is settled once the message is whole.
            self._held = True
            return
        else:
            self.stop()  # a tool call: no later word of this message is the reply
            return
        self._speak_ready()
        self._preview_ready()

    def _cut_for_steer(self) -> bool:
        """Whether words waiting to steer stop this answer: always for a voice, else unshown."""
        return self._hooks.steer_cuts_answer or not (self._previewed or self.spoken)

    def stop(self) -> None:
        """Speak no more of this message; hush the speaker after a reply call's words or a claim.

        The message's own text plays to its end, because cutting it at the call left half a word,
        unless it says something was done: that may be the call now starting, which can fail.
        """
        self._held = True
        if self.spoken and not self.cut:
            self.cut = True
            if self._source == "reply" or self._claimed:
                self._hooks.hush()

    def rest(self, reply: str) -> str:
        """Return the part of the final `reply` not spoken yet (all of it if it changed)."""
        return reply.removeprefix(self.spoken)

    def _words(self) -> str | None:
        if self._source == "text":
            return (self._before + self._text).lstrip()
        if self._source == "reply" and self._reply_allowed:
            words = partial_reply(self._arguments)
            return None if words is None else (self._before + words).lstrip()
        return None

    @staticmethod
    def _in_run(words: str, end: int, written: int) -> bool:
        """Whether the piece ending at `end` copies a run (`looped_at`) the words still end in."""
        return looped_at(words[:end]) is not None and looped_at(words[:written]) is not None

    def _written(self, words: str) -> int:
        """Return where the last whole sentence written so far ends in `words`."""
        written = len(self.spoken)
        while (end := sentence_end(words, written)) is not None:
            written = end
        return written

    def _holds_back(self, said: str, piece: str) -> bool:
        """Whether `piece`, ending `said`, waits for the whole answer instead of being spoken now.

        It does past the stream's cap, when it claims an action that may not have been done, when
        no call stands behind what it says (`unlooked`), and when it only offers more help: `_final`
        drops that if it ends the reply (`replyguard`).
        A piece that makes a run of copies (`looped_at`) only waits while the words written so far
        still end in that run: a song's hook goes on once its next line comes, and a model that
        loops writes none, so `_final` cuts its reply where speech stopped.
        """
        if call_markup(said) is not None:
            return True  # a call written as text: what follows is markup, not words
        claimed = claimed_deeds(said, worked=self._worked)
        if len(said) > self._max_chars or claimed > self._claims_allowed:
            return True
        return is_offer(piece) or self._unlooked(piece)

    def _next_end(self, words: str) -> int | None:
        """Return where the next piece to speak ends in `words`, or None when it is not whole.

        It is the next sentence. Before anything is said, a long first sentence still being
        written is spoken from its first clause, unless that clause says something was done:
        the claim check judges whole sentences, and a sentence that says it waits for the answer.
        """
        end = sentence_end(words, len(self.spoken))
        if end is None and not self.spoken:
            clause = first_clause_end(words)
            if clause is not None and not claims_action(words[:clause], worked=self._worked):
                return clause
        return end

    def _answer(self, words: str) -> str | None:
        """Return the answer in `words` as it will be spoken, or None while that is not yet known.

        What memory's marks put round a reply is not spoken, and neither is a stock interjection
        before the answer: the same cut `_final` makes, so what is said starts the final reply.
        """
        answer = streamed_words(words) if words.lower().startswith(MARK_STARTS) else words
        if answer is None:
            return None  # it may yet turn out to be a note or a wrapper: wait for more
        if not self.spoken and may_lead(answer):
            return None  # it may still open with a stock interjection (`replyguard`)
        return lead_trimmed(answer)

    def _preview_ready(self) -> None:
        """Pass the answer as far as it is written to `hooks.preview`, before it is checked.

        It starts with the first word that cannot be a stock interjection, and nothing goes once
        speaking holds back. Words from a `<` after the checked sentences wait for their
        sentence: it may be a call written as text, which is never shown.
        """
        preview = self._hooks.preview
        if preview is None or self._held:
            return
        words = self._words()
        if words is None:
            return
        if words.lower().startswith(MARK_STARTS):
            words = streamed_words(words)  # memory's marks round a reply are never shown
        if not words or (not self.spoken and may_open_with_lead(words)):
            return  # a stock interjection the final reply drops may still be on its way
        words = lead_trimmed(words)
        # Plain CLI text is not a no_action argument or a spoken sentence.
        full = self._full_text_preview and self._source == "text"
        if full:
            words = _preview_text(words)
        elif (markup := words.find("<", len(self.spoken))) >= 0:
            words = words[:markup].rstrip()
        if words and words != self._previewed and (full or len(words) <= self._max_chars):
            self._previewed = words
            preview(words)

    def _tell_answering(self, words: str) -> None:
        """Tell `Hooks.answering`, once, that the answer's words began."""
        if not self._told and words and not words.startswith("<"):  # "<": a mark, or markup
            self._told = True
            self._hooks.answering()

    def _hold(self, said: str) -> None:
        """Say nothing more of this answer until the reply is whole.

        Markup ends the message's words, a window's preview too; a claim, an offer or the cap
        only stops what is said, so the preview goes on (the reply that replaces it is checked).
        """
        self._unsaid = True
        if call_markup(said) is not None:
            self._held = True

    def _speak_ready(self) -> None:
        if self._held or self._unsaid:
            return
        words = self._words()
        if words is None:  # not a reply
            self._held = self._source == "reply"
            return
        self._tell_answering(words)
        words = self._answer(words)
        if words is None:
            return
        written = self._written(words)
        while (end := self._next_end(words)) is not None:
            piece = words[len(self.spoken) : end]
            if self._in_run(words, end, written):
                return  # a run of copies still going: said once new words follow it (`_final`)
            if self._holds_back(words[:end], piece):
                self._hold(words[:end])
                return
            if not self.spoken:
                self._before_first()
            self._claimed = self._claimed or claims_action(piece, worked=self._worked)
            self.spoken = words[:end]
            if self._speak is not None:
                self._speak(piece.strip())
            if self._hooks.draft is not None:
                self._hooks.draft(self.spoken)

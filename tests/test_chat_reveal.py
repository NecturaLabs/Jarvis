"""How the chat shows a reply being written: animated a little at a time, or each piece at once."""

from dataclasses import dataclass
from itertools import pairwise

from jarvis.chat.reveal import CATCH_UP_S, FRAME_S, MAX_BEHIND, Reveal


@dataclass
class Clock:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now


def _frames(reveal: Reveal, clock: Clock, *, limit: int = 1000) -> list[str]:
    """Run frames, a frame's time apart, until nothing is left to show."""
    shown: list[str] = []
    while reveal.pending and len(shown) < limit:
        clock.now += FRAME_S
        shown.append(reveal.frame())
    return shown


def test_animated_text_grows_in_order_and_ends_as_written() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reveal.take("The owls sleep by day and hunt at night.")

    shown = _frames(reveal, clock)

    assert len(shown) > 1  # a little at a time
    assert all(later.startswith(earlier) for earlier, later in pairwise(shown))
    assert all(len(later) > len(earlier) for earlier, later in pairwise(shown))
    assert shown[-1] == "The owls sleep by day and hunt at night."
    assert not reveal.pending  # caught up: no more frames


def test_text_streamed_in_pieces_is_shown_whole_once() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reply = "First a clause, then the rest of the sentence. And a second one."
    seen = ""
    for end in range(4, len(reply) + 4, 4):
        reveal.take(reply[:end])
        clock.now += FRAME_S
        now = reveal.frame()
        assert now.startswith(seen)  # nothing taken back, nothing twice
        seen = now
    seen = (_frames(reveal, clock) or [seen])[-1]
    assert seen == reply


def test_it_never_falls_behind_the_model_by_more_than_a_short_buffer() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reveal.take("x" * 5000)  # far more than one frame could type at reading speed

    clock.now += FRAME_S
    shown = reveal.frame()

    assert len(shown) >= 5000 - MAX_BEHIND
    rest = _frames(reveal, clock)
    assert len(rest) * FRAME_S <= CATCH_UP_S * 6  # and catches up within moments


def test_instant_shows_each_piece_whole_as_it_arrives() -> None:
    clock = Clock()
    reveal = Reveal(clock, animated=False)
    reveal.take("A whole block.")

    clock.now += FRAME_S
    assert reveal.frame() == "A whole block."
    assert not reveal.pending


def test_the_end_of_the_reply_is_flushed_at_once() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reveal.take("A reply long enough to still be typing when it ends.")
    clock.now += FRAME_S
    reveal.frame()

    assert reveal.flush() == "A reply long enough to still be typing when it ends."
    assert not reveal.pending


def test_an_older_shorter_copy_of_the_words_changes_nothing() -> None:
    clock = Clock()
    reveal = Reveal(clock, animated=False)
    reveal.take("Here is what I found, and more.")
    reveal.take("Here is what I found,")  # the checked sentence arrives after the live words

    clock.now += FRAME_S
    assert reveal.frame() == "Here is what I found, and more."


def test_other_words_start_again_from_what_they_share() -> None:
    clock = Clock()
    reveal = Reveal(clock, animated=False)
    reveal.take("Let me look.")
    clock.now += FRAME_S
    reveal.frame()

    reveal.take("Paused it.")  # the next message of the request
    assert reveal.pending
    clock.now += FRAME_S
    assert reveal.frame() == "Paused it."


def test_a_stop_drops_what_was_still_to_come() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reveal.take("Words that will never be typed out.")

    reveal.clear()

    assert not reveal.pending
    assert not reveal.shown


def test_a_pause_between_pieces_does_not_jump_ahead() -> None:
    clock = Clock()
    reveal = Reveal(clock)
    reveal.take("Short.")
    _frames(reveal, clock)
    clock.now += 60.0  # the model thought for a minute
    reveal.take("Short. Then a second sentence that arrives later.")

    clock.now += FRAME_S
    first = reveal.frame()

    assert len(first) < len("Short. Then a second sentence that arrives later.")  # still typed

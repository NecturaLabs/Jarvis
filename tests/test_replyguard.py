"""The guard on a reply's edges: a stock interjection before it, a stock offer after it (N7)."""

import json
from typing import TYPE_CHECKING

import pytest

from jarvis.replyguard import (
    OPENER_BIAS,
    Trimmed,
    is_offer,
    lead_trimmed,
    may_lead,
    may_open_with_lead,
    opener_bias,
    trimmed,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("reply", "kept", "lead", "offer"),
    [
        ("Sure! It's 4 degrees.", "It's 4 degrees.", "Sure!", ""),
        ("Great question! The answer is 42.", "The answer is 42.", "Great question!", ""),
        ("Of course, the train is quicker.", "The train is quicker.", "Of course,", ""),
        (
            "The train is quicker. Let me know if you need anything else.",
            "The train is quicker.",
            "",
            "Let me know if you need anything else.",
        ),
        ("Paused. Hope that helps!", "Paused.", "", "Hope that helps!"),
        (
            "It's 5 pm. Anything else I can do for you?",
            "It's 5 pm.",
            "",
            "Anything else I can do for you?",
        ),
        (
            "Absolutely. Done. Feel free to ask again.",
            "Done.",
            "Absolutely.",
            "Feel free to ask again.",
        ),
        (
            "Paused. Let me know if you have any other questions.",
            "Paused.",
            "",
            "Let me know if you have any other questions.",
        ),
        (
            "Paused. If you need anything else, just let me know.",
            "Paused.",
            "",
            "If you need anything else, just let me know.",
        ),
        (
            "Paused. Let me know if there's anything else I can help with.",
            "Paused.",
            "",
            "Let me know if there's anything else I can help with.",
        ),
    ],
)
def test_a_stock_interjection_and_a_closing_offer_are_dropped(
    reply: str, kept: str, lead: str, offer: str
) -> None:
    assert trimmed(reply) == Trimmed(kept, lead, offer)


@pytest.mark.parametrize(
    "reply",
    [
        "Okay.",  # the whole reply: nothing would be left
        "Let me know if you need anything else.",
        "Let me know which one you want.",  # a real question to the owner
        "It's 5 pm. Anything else on the list?",
        "Great news: the parcel arrived.",  # an adjective, not an interjection
        "It costs 40 euros. Let me know if 40 is too much.",  # it carries a figure
        "Sure enough, it rained.",
        "The match ends at 9. Enjoy the rest of your evening with the family tonight.",
        # A closing sentence that goes on to name something the owner may want is an answer.
        "I found two copies. Let me know if you want the one in Downloads, which is older.",
        "It is in the downloads folder. If you need anything else, the settings are under Network.",
        "The file is not in Documents. Let me know if you want me to search the whole home folder.",
        "Two windows are open. Feel free to ask which one holds the draft.",
    ],
)
def test_what_is_not_a_stock_edge_is_kept_whole(reply: str) -> None:
    assert trimmed(reply) == Trimmed(reply)


def test_the_middle_of_a_reply_is_never_touched() -> None:
    reply = "Rain from 2 pm. Hope that helps with the plans. It clears by 8."

    assert trimmed(reply).reply == reply


@pytest.mark.parametrize("text", ["Su", "Sure", "Sure!", "Sure! ", "Of course, ", "The"])
def test_a_start_that_may_still_be_an_interjection_is_held(text: str) -> None:
    assert may_lead(text)


@pytest.mark.parametrize("text", ["Sure! It", "Surely, it", "It's 4 degrees. Rain"])
def test_a_start_that_cannot_be_one_is_not_held(text: str) -> None:
    assert not may_lead(text)


def test_dropping_the_interjection_keeps_what_was_spoken_the_start_of_the_reply() -> None:
    # A reply spoken while it is written must stay the start of the reply after the guard.
    reply = "Sure, it's 4 degrees, with rain after eight."
    final = lead_trimmed(reply)

    for n in range(len(reply) + 1):
        if not may_lead(reply[:n]):
            assert final.startswith(lead_trimmed(reply[:n]))


@pytest.mark.parametrize(
    ("sentence", "offer"),
    [
        ("Hope that helps!", True),
        ("Feel free to ask again.", True),
        ("Hope that helps the plants grow.", False),
        ("Feel free to skip the intro.", False),
        # An offer to try again, after the owner's session heard it close 45 replies.
        ("If you meant something else, tell me and I'll look again.", True),
        ("If that's not the one, let me know.", True),
        ("If that isn't what you meant, just say so.", True),
        # One that names what is left, or carries a fact, is an answer.
        ("Tell me if you want the other two.", False),
        ("If you meant Paris, Texas, it is 30 degrees there.", False),
        ("If that's not the one, the other is on page two.", False),
    ],
)
def test_an_offer_is_judged_as_a_whole_sentence(sentence: str, offer: bool) -> None:
    assert is_offer(sentence) is offer


def test_the_bias_against_openers_comes_from_the_models_own_vocab(tmp_path: Path) -> None:
    tokenizer = tmp_path / "tokenizer"
    tokenizer.mkdir()
    vocab = {"Sure": 5, "ĠSure": 6, "ĠCertainly": 7, "Great": 8, "sure": 9}
    (tokenizer / "vocab.json").write_text(json.dumps(vocab), encoding="utf-8")

    assert opener_bias(tokenizer) == {"5": OPENER_BIAS, "6": OPENER_BIAS, "7": OPENER_BIAS}
    assert OPENER_BIAS < 0


@pytest.mark.parametrize("vocab", [None, "not json", "[1, 2]"], ids=["none", "broken", "a list"])
def test_without_a_vocab_it_can_read_there_is_no_bias(tmp_path: Path, vocab: str | None) -> None:
    if vocab is not None:
        (tmp_path / "vocab.json").write_text(vocab, encoding="utf-8")

    assert opener_bias(tmp_path) == {}
    assert opener_bias(None) == {}


@pytest.mark.parametrize(
    ("start", "may"),
    [
        ("", True),
        ("S", True),
        ("Sur", True),
        ("Sure", True),
        ("Sure, ", True),
        ("Oh, of cou", True),
        ("Great ", True),  # "great question" is still possible
        ("He", False),
        ("Great B", False),  # "Great Britain"
        ("Sure you", False),  # no stop after it: the answer itself
        ("Paused.", False),
        ("The train", False),
    ],
)
def test_a_window_waits_only_while_the_words_may_still_be_an_interjection(
    start: str, *, may: bool
) -> None:
    assert may_open_with_lead(start) is may

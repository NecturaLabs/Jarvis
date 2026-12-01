"""Requests that skip the model must be exact; everything else is left to it."""

import pytest

from jarvis.shortcuts import Matched, Reach, Shortcut, match, normalise

SHORTCUTS = [
    ("pause", Shortcut(r"(?:pause|stop)(?: it| the music)?")),
    ("next", Shortcut(r"(?:next|skip)(?: (?:this )?(?:song|track))?")),
    (
        "set_volume",
        Shortcut(r"volume (?:to )?(?P<percent>\d{1,3})", lambda g: {"percent": int(g["percent"])}),
    ),
    ("like", Shortcut(r"like this(?: song)?")),
    ("stop_everything", Shortcut(r"halt")),
    ("also_halt", Shortcut(r"halt")),
]


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("Pause.", Matched("pause", {})),
        ("Hey Jarvis, could you please pause the music?", Matched("pause", {})),
        ("Stop it, Jarvis.", Matched("pause", {})),
        ("Skip this song please", Matched("next", {})),
        ("Volume to 40", Matched("set_volume", {"percent": 40})),
    ],
)
def test_a_plain_request_maps_to_its_operation(said: str, expected: Matched) -> None:
    assert match(said, SHORTCUTS, names=["Jarvis"]) == expected


@pytest.mark.parametrize(
    "said",
    [
        "",
        "Pause after this song",
        "Don't pause",
        "Play the song Skip",
        "What does pause do?",
        "Pause. And then play Glass Harbor",
        "halt",
        "pause " * 30,
    ],
)
def test_anything_else_is_left_to_the_model(said: str) -> None:
    assert match(said, SHORTCUTS, names=["Jarvis"]) is None


def test_normalise_strips_politeness_and_the_name_only_at_the_edges() -> None:
    assert normalise("OK Jarvis, can you just skip, please?", ["Jarvis"]) == "skip"
    assert normalise("Play Jarvis Cocker", ["Jarvis"]) == "play jarvis cocker"


def test_a_minus_sign_is_kept_so_a_signed_number_never_matches() -> None:
    assert normalise("Volume -10") != normalise("Volume 10")
    assert match("volume -10", SHORTCUTS) is None
    assert match("volume \u221210", SHORTCUTS) is None
    assert match("Volume 10", SHORTCUTS) == Matched("set_volume", {"percent": 10})


@pytest.mark.parametrize("dash", ["\u2010", "\u2011", "\u2012", "\u2013"])
def test_a_dash_written_as_the_sign_of_a_number_is_kept_too(dash: str) -> None:
    assert match(f"volume {dash}10", SHORTCUTS) is None


@pytest.mark.parametrize(
    "said", ["Would you like this song?", "will you like this song", "Would you like this"]
)
def test_a_question_opener_is_not_stripped_so_the_question_reaches_the_model(said: str) -> None:
    assert match(said, SHORTCUTS) is None


def test_a_polite_can_or_could_you_still_means_the_command() -> None:
    assert match("Could you like this song?", SHORTCUTS) == Matched("like", {})
    assert match("Can you pause", SHORTCUTS) == Matched("pause", {})


def test_a_request_heard_without_the_wake_word_takes_only_a_multi_word_phrasing() -> None:
    assert match("stop", SHORTCUTS, reach=Reach.MULTI_WORD) is None
    assert match("Jarvis, next", SHORTCUTS, ["Jarvis"], reach=Reach.MULTI_WORD) is None
    assert match("next song", SHORTCUTS, reach=Reach.MULTI_WORD) == Matched("next", {})
    assert match("volume 40", SHORTCUTS, reach=Reach.MULTI_WORD) == Matched(
        "set_volume", {"percent": 40}
    )


def test_a_request_that_may_not_use_a_shortcut_matches_nothing() -> None:
    assert match("pause", SHORTCUTS, reach=Reach.NONE) is None

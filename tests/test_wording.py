"""The one shape of a failed tool result: a prefix, the reason, one next step."""

from jarvis import wording


def test_a_line_has_its_prefix_one_full_stop_and_its_step() -> None:
    assert wording.line(wording.FAILED, "the site is down", wording.NO_RETRY) == (
        "Failed: the site is down. Don't try it again in this request."
    )


def test_a_reason_that_ends_its_own_sentence_keeps_one_mark() -> None:
    assert wording.line(wording.STOPPED, "the song was stopped..") == (
        "Stopped: the song was stopped."
    )
    assert wording.line(wording.FAILED, "is that the right name?") == (
        "Failed: is that the right name?"
    )


def test_owner_only_says_why_and_that_the_owner_can_ask() -> None:
    assert wording.owner_only("change the voice", wording.HEARD) == (
        "only the owner's own request can change the voice, and this request was heard in PC "
        "audio. Say that only the owner can ask for this."
    )


def test_owner_only_after_pc_audio_says_to_ask_again_once_it_is_quiet() -> None:
    # The owner's own request, refused because PC audio played just before it (2026-12-03): the
    # model was told "the owner can ask for it themselves", which they just had.
    said = wording.owner_only("change how you talk", wording.NEAR_PC_AUDIO)
    assert "can ask for it themselves" not in said
    assert said.endswith(
        "Say the PC was playing audio just then, so it may not have been the owner, and that they "
        "can ask again once it is quiet, or in the chat window."
    )

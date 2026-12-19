"""tools/voice_first_audio.py on a stand-in voice: what it times, and how it reports it."""

import json
from typing import TYPE_CHECKING

import numpy as np
import pytest
import voice_first_audio
from voice_first_audio import REPLIES, PacedModel, measure, percentile, report, tokens

from jarvis import config
from jarvis.model import Delta
from jarvis_host.audio import Speaker
from jarvis_host.voice.acklines import Acknowledgements

if TYPE_CHECKING:
    from pathlib import Path

RATE = 24000


def _voice(_text: str) -> tuple[bytes, int]:
    return np.full(RATE // 20, 1000, dtype=np.int16).tobytes(), RATE


def test_text_is_cut_into_pieces_that_join_back_to_it() -> None:
    text = "Tides come mainly from the Moon — at 12:30, twice."
    assert "".join(tokens(text)) == text


def test_a_reply_call_streams_the_json_of_its_reply() -> None:
    message, pieces = voice_first_audio.reply_call("It is 3 p.m.")
    arguments = "".join(piece.arguments for piece in pieces)
    assert json.loads(arguments) == {"reply": "It is 3 p.m."}
    assert message["tool_calls"][0]["function"]["arguments"] == arguments
    assert pieces[0] == Delta(call=0, name="no_action")


def test_the_paced_model_notes_its_first_token_and_streams_every_piece() -> None:
    model = PacedModel([voice_first_audio.text_answer("One. Two.")], 1000.0, 0.0)
    seen: list[Delta] = []

    model.chat([], [], on_delta=seen.append)

    assert "".join(piece.text for piece in seen) == "One. Two."
    assert len(model.first_token) == 1


def test_every_reply_is_timed_from_its_first_token_to_the_first_byte_played(
    tmp_path: Path,
) -> None:
    log = tmp_path / "played.log"
    speaker = Speaker(_voice, player=voice_first_audio.player_command(log))
    try:
        found = measure(
            config.Config(),
            speaker,
            log,
            runs=1,
            tokens_per_s=2000.0,
            first_token_s=0.0,
            acknowledge="sounds",
        )
    finally:
        speaker.stop()

    assert {kind: len(values) for kind, values in found.items()} == {
        kind: len(replies) for kind, replies in REPLIES.items()
    }
    assert all(0 < value < 5 for values in found.values() for value in values)


@pytest.mark.parametrize(("fraction", "expected"), [(0.5, 2.0), (0.95, 4.0), (0.0, 1.0)])
def test_percentile_takes_the_nearest_rank(fraction: float, expected: float) -> None:
    assert percentile([4.0, 1.0, 3.0, 2.0], fraction) == expected


def test_the_95th_percentile_of_twenty_samples_is_the_nineteenth() -> None:
    assert percentile(list(range(1, 21)), 0.95) == 19


def test_the_benchmark_skips_a_reply_that_yields_no_audio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(voice_first_audio, "REPLIES", {"short": ("Here it is.",)})
    log = tmp_path / "played.log"
    speaker = Speaker(lambda _text: (b"", RATE), player=voice_first_audio.player_command(log))
    try:
        found = measure(
            config.Config(),
            speaker,
            log,
            runs=1,
            tokens_per_s=2000.0,
            first_token_s=0.0,
            acknowledge="sounds",
        )
    finally:
        speaker.stop()

    assert found == {"short": []}


def test_the_benchmark_does_not_count_a_working_line_as_the_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(voice_first_audio, "REPLIES", {"short": ("Here it is.",)})
    log = tmp_path / "played.log"
    cfg = config.Config(audio=config.AudioConfig(working_line_s=0.02))
    speaker = Speaker(_voice, player=voice_first_audio.player_command(log))
    try:
        found = measure(
            cfg, speaker, log, runs=1, tokens_per_s=2000.0, first_token_s=0.4, acknowledge="sounds"
        )
    finally:
        speaker.stop()

    assert len(found["short"]) == 1
    assert found["short"][0] > 0


def test_spoken_benchmark_reports_failed_acknowledgement_preparation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original_refresh = Acknowledgements.refresh
    refreshes = 0

    def refresh(acks: Acknowledgements) -> bool:
        nonlocal refreshes
        refreshes += 1
        assert refreshes <= 3, "the benchmark kept polling after acknowledgement preparation failed"
        return original_refresh(acks)

    monkeypatch.setattr(Acknowledgements, "refresh", refresh)
    speaker = Speaker(lambda _text: (b"", RATE))
    try:
        with pytest.raises(ValueError, match="could not prepare spoken acknowledgements"):
            measure(
                config.Config(),
                speaker,
                tmp_path / "played.log",
                runs=1,
                tokens_per_s=2000.0,
                first_token_s=0.0,
                acknowledge="spoken",
            )
    finally:
        speaker.stop()


def test_the_report_has_a_row_per_kind_and_marks_one_with_nothing() -> None:
    table = report({"short": [0.2, 0.4], "long": [], "tool": [0.3]}, "heading")

    assert "| short | 2 | 0.30 s | 0.40 s | 0.40 s |" in table
    assert "| long | 0 | - | - | - |" in table
    assert table.startswith("heading")

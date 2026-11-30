"""Record only the PCM Jarvis sends to its player."""

import stat
import sys
import wave
from typing import TYPE_CHECKING

import pytest

from jarvis.app import channel_limits, channel_registry
from jarvis.audio import Speaker
from jarvis.config import Config
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    request_scope,
    validate_args,
)
from jarvis.policy import OpClass
from jarvis.recording import OutputRecorder

if TYPE_CHECKING:
    from pathlib import Path


def test_output_recordings_keep_pcm_and_are_private(tmp_path: Path) -> None:
    folder = tmp_path / "recordings"
    recording = OutputRecorder(folder)
    pcm = b"\x01\x00\xfe\xff" * 40
    recording.feed(b"\x7f\x7f", 24000)

    recording.start()
    recording.feed(pcm[:60], 24000)
    recording.feed(pcm[60:], 24000)
    path = recording.finish()

    assert path is not None
    assert list(folder.iterdir()) == [path]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with wave.open(str(path), "rb") as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 24000)
        assert audio.readframes(audio.getnframes()) == pcm


def test_the_save_callback_points_to_the_finished_wav_once(tmp_path: Path) -> None:
    saved: list[Path] = []
    recording = OutputRecorder(tmp_path / "recordings", on_saved=saved.append)
    recording.start()
    recording.feed(b"\x01\x00" * 24, 24000)
    assert not saved

    recording.close()
    recording.close()

    (wav,) = saved
    assert wav.is_file()
    assert wav.suffix == ".wav"


@pytest.mark.parametrize("source", ["pc_audio", "scheduled", "outside"])
def test_only_a_present_owner_can_control_recording(tmp_path: Path, source: str) -> None:
    recording = OutputRecorder(tmp_path / "recordings")
    op = recording.operation()
    start = validate_args(op, {"action": "start"})
    with request_scope(foreign=source == "pc_audio", scheduled=source == "scheduled") as request:
        if source == "outside":
            request.saw("file")
        with pytest.raises(OperationError, match="owner"):
            op.run(start)
    assert recording.finish() is None


def test_recording_converts_a_change_of_sample_rate_without_losing_time(tmp_path: Path) -> None:
    recording = OutputRecorder(tmp_path / "recordings")
    recording.start()
    recording.feed(b"\x01\x00" * 1600, 16000)
    recording.feed(b"\xff\xff" * 2400, 24000)

    path = recording.finish()

    assert path is not None
    with wave.open(str(path), "rb") as audio:
        assert audio.getframerate() == 24000
        assert audio.getnframes() == 4800


def test_the_voice_service_records_the_same_song_samples_it_plays(tmp_path: Path) -> None:
    recording = OutputRecorder(tmp_path / "recordings")
    heard = tmp_path / "player.pcm"
    player = [
        sys.executable,
        "-c",
        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
        str(heard),
    ]
    speaker = Speaker(
        lambda _text: (b"", 24000), player=lambda _rate: player, record_output=recording.feed
    )
    pcm = b"\x01\x00\xfe\xff" * 3000
    recording.start()
    speaker.queue_sound(pcm, 24000)
    speaker.wait()

    path = recording.finish()

    assert path is not None
    with wave.open(str(path), "rb") as audio:
        assert audio.readframes(audio.getnframes()) == heard.read_bytes() == pcm


def test_recording_is_available_only_with_the_live_voice_recorder(tmp_path: Path) -> None:
    cfg = Config()
    recording = OutputRecorder(tmp_path / "recordings")
    voice = channel_registry(cfg, [], channel_limits(cfg, "voice"), "voice", recording=recording)
    offline = channel_registry(cfg, [], channel_limits(cfg, "voice"), "voice")
    chat = channel_registry(cfg, [], channel_limits(cfg, "chat"), "chat", recording=recording)

    assert voice.get("voice_record") is not None
    assert offline.get("voice_record") is None
    assert chat.get("voice_record") is None


def test_a_link_in_place_of_the_recordings_folder_refuses_the_save(tmp_path: Path) -> None:
    folder = tmp_path / "recordings"
    other = tmp_path / "other"
    other.mkdir()
    folder.symlink_to(other, target_is_directory=True)
    recording = OutputRecorder(folder)
    recording.start()
    recording.feed(b"\x00\x00" * 24, 24000)

    with pytest.raises(NotADirectoryError):
        recording.finish()

    assert list(other.iterdir()) == []
    folder.unlink()
    assert recording.finish() is not None


def test_a_refused_recording_says_what_the_request_was_in_the_one_shape(tmp_path: Path) -> None:
    op = OutputRecorder(tmp_path / "recordings").operation()
    assert op.prepare is not None

    with request_scope(foreign=True), pytest.raises(OperationRefusedError) as heard:
        op.prepare({"action": "start"})

    assert str(heard.value) == (
        "only the owner's own request can start or stop a voice recording, and this request "
        "was heard in PC audio. Say that only the owner can ask for this."
    )


def test_a_save_that_fails_does_not_invite_the_model_to_stop_again(tmp_path: Path) -> None:
    folder = tmp_path / "recordings"
    recording = OutputRecorder(folder)
    op = recording.operation()
    recording.start()
    recording.feed(b"\x00\x00" * 24, 24000)
    other = tmp_path / "other"
    other.mkdir()
    folder.symlink_to(other, target_is_directory=True)

    with request_scope(foreign=False), pytest.raises(OperationError) as caught:
        op.run({"action": "stop"})

    assert "ask to stop again" not in str(caught.value).lower()
    assert str(caught.value).endswith("Tell the owner in a few words.")
    assert "Jarvis" not in str(caught.value)


def test_a_saved_recording_keeps_its_path_in_the_note_not_the_text(tmp_path: Path) -> None:
    recording = OutputRecorder(tmp_path / "recordings")
    op = recording.operation()
    with request_scope(foreign=False):
        op.run({"action": "start"})
        recording.feed(b"\x00\x00" * 24, 24000)
        result = op.run({"action": "stop"})

    assert str(tmp_path) not in result.text
    assert str(tmp_path / "recordings") in result.note


def test_the_questions_read_as_sentences(tmp_path: Path) -> None:
    op = OutputRecorder(tmp_path / "recordings").operation()

    assert op.spoken_summary({"action": "start"}) == (
        "start recording the voice's speech and singing"
    )
    assert op.spoken_summary({"action": "stop"}) == "stop recording and save it"


def test_the_description_starts_a_recording_only_when_asked_to_record_never_for_a_sound(
    tmp_path: Path,
) -> None:
    """Regression: `voice_record` started unasked on "sing me a song" (3 of 3 calls in the logs)."""
    text = OutputRecorder(tmp_path / "recordings").operation().description

    assert "only when the owner asks to record, save or keep" in text
    assert "Never start it because a song or a sound is about to play" in text
    assert "Start before making the sound" not in text


def test_starting_a_recording_stays_a_confirm_action(tmp_path: Path) -> None:
    # It records only the PCM Jarvis sends to its player and writes nothing until a stop, so it
    # is not a serious action (ADR 0033): with consent bypassed it runs unasked, by design.
    op = OutputRecorder(tmp_path / "recordings").operation()

    assert op.default_class is OpClass.CONFIRM
    assert op.serious is None

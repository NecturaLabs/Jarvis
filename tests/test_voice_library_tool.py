"""tools/voice_library.py on a synthetic library written by `VoiceLibrary`: the training sets."""

import json
import stat
import wave
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import numpy as np
import pytest
import voice_library
from voice_library import main

from jarvis import paths
from jarvis.audio import FRAME, RATE, Detection
from jarvis.voicelibrary import Recording, VoiceLibrary

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

WAKE = np.full(FRAME, 2, dtype=np.int16)
BODY = np.full(FRAME, 1, dtype=np.int16)
PC = np.full(FRAME, 5, dtype=np.int16)


def _ns(second: int) -> int:
    return int(datetime(2026, 12, 1, 10, 0, second, tzinfo=UTC).timestamp()) * 1_000_000_000


def _wake(model: str = "yo_jarvis") -> Detection:
    return Detection(model, 0.91, 0.76, [WAKE, WAKE])


def _library(*recordings: Recording) -> None:
    library = VoiceLibrary(paths.voice_library_dir(), 1 << 40, settle_s=0)
    for recording in recordings:
        library.keep(recording)
    library.close()


def _samples(wav: Path) -> NDArray[np.int16]:
    with wave.open(str(wav), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (1, 2, RATE)
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")


def _manifest(out: Path) -> list[dict[str, object]]:
    lines = (out / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _sets(out: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for line in _manifest(out):
        found.setdefault(str(line["set"]), []).append(str(line["label"]))
    return found


def _owner(second: int, text: str = "play some music", **fields: object) -> Recording:
    """The owner's microphone request with a wake, answered, unless `fields` say otherwise."""
    recording = Recording(
        "mic",
        np.concatenate([BODY] * 3),
        lead_in=_wake(),
        origin="owner_speech",
        text=text,
        outcome="answered",
        ns=_ns(second),
    )
    for name, value in fields.items():
        setattr(recording, name, value)
    return recording


@pytest.fixture
def synthetic() -> None:
    """A library with one recording of each kind the export tells apart."""
    _library(
        _owner(0),  # the owner's wake and request: all three sets
        _owner(1, "and a bit louder", lead_in=None, follow_up=True),  # no wake: no positive
        Recording(  # a request heard in PC audio: speech to text only
            "pc",
            np.concatenate([PC] * 3),
            lead_in=_wake(),
            app="discord",
            origin="pc_audio",
            text="what time is it",
            outcome="answered",
            ns=_ns(2),
        ),
        _owner(3, "stop", heard_in_pc_audio=True),  # PC audio heard the wake too: not the owner's
        _owner(4, "", outcome="no_request"),  # nothing said: nothing to train on
        _owner(5, "play some music", origin="pc_audio", outcome="duplicate"),
        _owner(6, "tell yo jarvis to stop"),  # a wake phrase inside: never a negative
        _owner(7, "turn it down", outcome="cut_off"),
    )


@pytest.mark.usefixtures("synthetic")
def test_the_export_writes_the_wake_retrain_layout(tmp_path: Path) -> None:
    out = tmp_path / "set"

    assert main([str(out)]) == 0

    assert _sets(out) == {
        "positive": ["yo jarvis"] * 3,
        "negative": ["play some music", "and a bit louder", "turn it down"],
        "stt": [
            "play some music",
            "and a bit louder",
            "what time is it",
            "stop",
            "tell yo jarvis to stop",
            "turn it down",
        ],
    }
    for line in _manifest(out):
        wav = out / str(line["file"])
        assert wav.parent.name == line["set"]
        samples = _samples(wav)
        expected = {"positive": [WAKE, WAKE], "negative": [BODY] * 3}.get(str(line["set"]))
        if expected is not None:
            assert np.array_equal(samples, np.concatenate(expected))
        assert str(line["recording"]).startswith("2026-12-01/request-")
    pc_line = next(line for line in _manifest(out) if line["label"] == "what time is it")
    assert (pc_line["source"], pc_line["app"]) == ("pc", "discord")
    assert np.array_equal(_samples(out / str(pc_line["file"])), np.concatenate([PC] * 3))


@pytest.mark.usefixtures("synthetic")
def test_the_export_is_private_and_leaves_the_library_as_it_was(tmp_path: Path) -> None:
    before = sorted(p.name for p in paths.voice_library_dir().rglob("*"))
    out = tmp_path / "set"

    assert main([str(out)]) == 0

    assert sorted(p.name for p in paths.voice_library_dir().rglob("*")) == before
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for path in out.rglob("*"):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path


@pytest.mark.usefixtures("synthetic")
def test_the_asr_filter_drops_a_positive_whose_start_is_not_a_wake_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard = iter(["Yo, Jarvis.", "you jarvis", "yo jarvis play"])
    calls: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        calls.append(samples.size)
        return next(heard)

    monkeypatch.setattr(voice_library, "speech_to_text", lambda: transcribe)
    out = tmp_path / "set"

    assert main([str(out), "--asr-filter"]) == 0

    assert calls == [2 * FRAME] * 3  # the wake segment alone is heard
    positives = [line for line in _manifest(out) if line["set"] == "positive"]
    assert [line["heard"] for line in positives] == ["Yo, Jarvis.", "yo jarvis play"]
    assert len(list((out / "positive").iterdir())) == 2


@pytest.mark.usefixtures("synthetic")
def test_without_a_destination_it_only_counts(capsys: pytest.CaptureFixture[str]) -> None:
    before = sorted(p.name for p in paths.voice_library_dir().rglob("*"))

    assert main([]) == 0

    said = capsys.readouterr().out
    assert "8 recordings" in said
    assert "positive 3" in said
    assert "negative 3" in said
    assert "stt 6" in said
    assert sorted(p.name for p in paths.voice_library_dir().rglob("*")) == before


def test_a_phrase_given_is_a_wake_phrase_too(tmp_path: Path) -> None:
    _library(_owner(0, "computer lights off"), _owner(1, "lights off"))
    out = tmp_path / "set"

    assert main([str(out), "--phrase", "computer"]) == 0

    assert _sets(out)["negative"] == ["lights off"]


def test_no_library_is_a_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == voice_library.EXIT_FAILED
    assert "audio.keep_request_audio" in capsys.readouterr().err


@pytest.mark.usefixtures("synthetic")
def test_a_destination_inside_the_library_is_refused() -> None:
    inside = paths.voice_library_dir() / "export"

    assert main([str(inside)]) == voice_library.EXIT_FAILED

    assert not inside.exists()


def test_a_recording_with_an_unreadable_sidecar_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _library(_owner(0))
    (sidecar,) = paths.voice_library_dir().glob("*/*.json")
    sidecar.write_text("{", encoding="utf-8")
    _library(_owner(1, "lights off"))
    out = tmp_path / "set"

    assert main([str(out)]) == 0

    assert _sets(out)["stt"] == ["lights off"]
    assert "skipped" in capsys.readouterr().err

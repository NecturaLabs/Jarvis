"""tools/voice_library.py on a synthetic library written by `VoiceLibrary`: the training sets."""

import io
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
from jarvis_host.audio import FRAME, RATE, Detection, write_wav
from jarvis_host.voicelibrary import Recording, VoiceLibrary

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

WAKE = np.full(FRAME, 2, dtype=np.int16)
BODY = np.full(FRAME, 1, dtype=np.int16)
PC = np.full(FRAME, 5, dtype=np.int16)


def _ns(second: int) -> int:
    return int(datetime(2026, 12, 1, 10, 0, second, tzinfo=UTC).timestamp()) * 1_000_000_000


def _wake(model: str = "yo_jarvis") -> Detection:
    return Detection(model, 0.91, 0.76, [])


def _library(*recordings: Recording) -> None:
    library = VoiceLibrary(paths.voice_library_dir(), 1 << 40)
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
        [WAKE, WAKE],
        [BODY] * 3,
        detection=_wake(),
        text=text,
        outcome="answered",
        ns=_ns(second),
    )
    for name, value in fields.items():
        setattr(recording, name, value)
    return recording


def _of_an_earlier_release(second: int, **about: object) -> None:
    """Give a recording's sidecar what a release that listened to PC audio wrote in it."""
    (sidecar,) = paths.voice_library_dir().rglob(f"{_ns(second)}.json")
    sidecar.write_text(json.dumps({**json.loads(sidecar.read_text()), **about}), encoding="utf-8")


@pytest.fixture
def synthetic() -> None:
    """A library with one recording of each kind the export tells apart."""
    _library(
        _owner(0),  # the owner's wake and request: all three sets
        _owner(1, "and a bit louder", detection=None),  # Azure's wake, no score: no positive
        Recording(  # a request heard in PC audio: speech to text only
            [WAKE],
            [PC] * 3,
            detection=_wake(),
            text="what time is it",
            outcome="answered",
            ns=_ns(2),
        ),
        _owner(3, "stop"),  # PC audio heard the wake too: not the owner's
        _owner(4, "", outcome="no_request"),  # nothing said: nothing to train on
        _owner(5, "play some music"),
        _owner(6, "tell yo jarvis to stop"),  # a wake phrase inside: never a negative
        _owner(7, "turn it down", outcome="cut_off"),
    )
    _of_an_earlier_release(2, source="pc", app="discord", origin="pc_audio")
    _of_an_earlier_release(3, heard_in_pc_audio=True)
    _of_an_earlier_release(5, origin="pc_audio", outcome="duplicate", heard_in_pc_audio=True)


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
        # A wake file whole (lead-in and the second after); a request file, the wake cut away.
        expected = {"positive": [WAKE, WAKE, *[BODY] * 3], "negative": [BODY] * 3}.get(
            str(line["set"])
        )
        if expected is not None:
            assert np.array_equal(samples, np.concatenate(expected))
        assert str(line["recording"]) == f"2026-12-01/{line['id']}"
        assert str(line["file"]).endswith(
            f"{line['id']}.{'wake' if line['set'] == 'positive' else 'request'}.wav"
        )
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
def test_the_asr_filter_drops_a_positive_whose_wake_file_holds_no_wake_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard = iter(["and then: Yo, Jarvis.", "you jarvis", "yo jarvis play"])
    calls: list[int] = []

    def transcribe(samples: NDArray[np.int16]) -> str:
        calls.append(samples.size)
        return next(heard)

    monkeypatch.setattr(voice_library, "speech_to_text", lambda: transcribe)
    out = tmp_path / "set"

    assert main([str(out), "--asr-filter"]) == 0

    assert calls == [5 * FRAME] * 3  # the wake file is heard
    positives = [line for line in _manifest(out) if line["set"] == "positive"]
    assert [line["heard"] for line in positives] == ["and then: Yo, Jarvis.", "yo jarvis play"]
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


def test_a_first_form_recording_is_split_at_its_wake_end(tmp_path: Path) -> None:
    """#125's first form kept one file; its sidecar said where the wake ended."""
    day = paths.voice_library_dir() / "2026-12-01"
    day.mkdir(parents=True)
    old = day / "request-1764583200000000000"
    data = io.BytesIO()
    write_wav(data, np.concatenate([WAKE, WAKE, BODY]))
    old.with_suffix(".wav").write_bytes(data.getvalue())
    about = {
        "file": old.with_suffix(".wav").name,
        "source": "mic",
        "origin": "owner_speech",
        "follow_up": False,
        "wake_word": "yo_jarvis",
        "score": 0.9,
        "threshold": 0.76,
        "wake_end_sample": 2 * FRAME,
        "time": "2026-12-01T10:00:00.000+00:00",
        "outcome": "answered",
        "text": "lights off",
        "heard_in_pc_audio": False,
    }
    old.with_suffix(".json").write_text(json.dumps(about), encoding="utf-8")
    out = tmp_path / "set"

    assert main([str(out)]) == 0

    by_set = {line["set"]: line for line in _manifest(out)}
    assert np.array_equal(
        _samples(out / str(by_set["positive"]["file"])), np.concatenate([WAKE, WAKE])
    )
    assert np.array_equal(_samples(out / str(by_set["negative"]["file"])), BODY)
    assert by_set["negative"]["id"] == "request-1764583200000000000"

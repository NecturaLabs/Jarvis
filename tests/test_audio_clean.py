"""Cleaning a recording: what goes to the model, and what comes back, with a stand-in for it."""

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pytest

from jarvis_host.audio import clean
from jarvis_host.audio.clean import CLEAN_RATE, CLEANER_MODEL, Cleaner, for_hearing, resampled

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

FREQUENCIES = clean.FRAME // 2 + 1


class _Model:
    """Stands in for the network: the same share of every frequency is called speech."""

    def __init__(self, share: float) -> None:
        self.share = share
        self.heard: list[NDArray[np.float32]] = []

    def run(self, _outputs: None, feed: dict[str, NDArray[np.float32]]) -> list[np.ndarray]:
        bands = feed["fbank"]
        self.heard.append(bands)
        return [np.full((1, bands.shape[1], FREQUENCIES), self.share, np.float32)]


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], _Model]:
    def install(share: float) -> _Model:
        made = _Model(share)
        monkeypatch.setattr(clean, "_session", lambda _path: made)
        return made

    return install


def _tone(seconds: float, rate: int = 16000, hz: float = 1000, peak: int = 8000) -> np.ndarray:
    return np.rint(peak * np.sin(2 * np.pi * hz * np.arange(int(seconds * rate)) / rate)).astype(
        np.int16
    )


def _apart_db(a: np.ndarray, b: np.ndarray) -> float:
    inner = slice(400, -400)
    off = (a[inner].astype(float) - b[inner]) ** 2
    return float(10 * np.log10((a[inner].astype(float) ** 2).mean() / max(off.mean(), 1e-9)))


def test_sound_that_is_all_speech_comes_back_as_it_was(model: Callable[[float], _Model]) -> None:
    heard = model(1.0)
    tone = _tone(1.0)

    out = Cleaner(Path("m.onnx"))(tone, 16000)

    assert out.dtype == np.int16
    assert len(out) == len(tone)
    assert _apart_db(tone, out) > 35
    assert heard.heard[0].shape[2] == 3 * clean.BANDS  # the bands and how they change


@pytest.mark.parametrize("seconds", [19.0, 47.3])
def test_a_long_recording_has_no_seam(model: Callable[[float], _Model], seconds: float) -> None:
    heard = model(1.0)
    tone = _tone(seconds)

    out = Cleaner(Path("m.onnx"))(tone, 16000)

    assert len(out) == len(tone)
    assert _apart_db(tone, out) > 35
    longest = clean.WINDOW_S * CLEAN_RATE // clean.HOP + 1
    assert all(bands.shape[1] <= longest for bands in heard.heard)


def test_what_is_not_speech_is_turned_down_and_some_can_be_kept(
    model: Callable[[float], _Model],
) -> None:
    model(0.0)
    cleaner = Cleaner(Path("m.onnx"))
    tone = _tone(0.5)

    assert np.abs(cleaner(tone, 16000)).max() == 0
    half = cleaner(tone, 16000, keep=0.5)
    assert _apart_db(np.rint(tone / 2).astype(np.int16), half) > 35


def test_a_recording_comes_back_at_the_rate_asked_for(model: Callable[[float], _Model]) -> None:
    model(1.0)

    out = Cleaner(Path("m.onnx"))(_tone(0.5), 16000, to=CLEAN_RATE)

    assert len(out) == CLEAN_RATE // 2
    assert _apart_db(_tone(0.5, CLEAN_RATE), out) > 35


@pytest.mark.parametrize("samples", [0, 1, 100, 8000])
def test_silence_and_next_to_nothing_stay_that(
    model: Callable[[float], _Model], samples: int
) -> None:
    heard = model(1.0)

    out = Cleaner(Path("m.onnx"))(np.zeros(samples, np.int16), 16000, to=CLEAN_RATE)

    assert len(out) == 3 * samples
    assert not out.any()
    assert not heard.heard


def test_a_few_samples_are_cleaned_too(model: Callable[[float], _Model]) -> None:
    model(1.0)

    assert len(Cleaner(Path("m.onnx"))(_tone(0.01), 16000)) == 160


@pytest.mark.parametrize("hz", [300, 7600])
def test_resampling_keeps_the_top_of_the_band(hz: float) -> None:
    tone = _tone(1.0, hz=hz).astype(np.float32)

    wide = resampled(tone, 16000, 48000)

    assert _apart_db(_tone(1.0, 48000, hz), wide) > 35
    assert _apart_db(tone, resampled(wide, 48000, 16000)) > 35


def test_nothing_is_cleaned_before_hearing_without_the_model(tmp_path: Path) -> None:
    assert for_hearing(tmp_path) is None


def test_a_broken_model_file_leaves_recordings_as_they_are(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    file = tmp_path / CLEANER_MODEL
    file.parent.mkdir()
    file.write_bytes(b"not a model")

    with caplog.at_level(logging.WARNING):
        assert for_hearing(tmp_path) is None
    assert "not cleaned" in caplog.text


def test_before_hearing_half_the_original_is_kept(
    tmp_path: Path, model: Callable[[float], _Model]
) -> None:
    model(0.0)
    file = tmp_path / CLEANER_MODEL
    file.parent.mkdir()
    file.touch()
    tone = _tone(0.5)

    ready = for_hearing(tmp_path)

    assert ready is not None
    assert _apart_db(np.rint(tone * clean.HEARING_KEEP).astype(np.int16), ready(tone)) > 35


def test_a_recording_that_cannot_be_cleaned_is_heard_as_it_is(
    tmp_path: Path, model: Callable[[float], _Model], caplog: pytest.LogCaptureFixture
) -> None:
    stand_in = model(1.0)
    file = tmp_path / CLEANER_MODEL
    file.parent.mkdir()
    file.touch()
    ready = for_hearing(tmp_path)
    assert ready is not None
    tone = _tone(0.5)

    def broken(_outputs: None, feed: dict[str, NDArray[np.float32]]) -> list[np.ndarray]:
        del feed
        msg = "the model broke"
        raise RuntimeError(msg)

    stand_in.run = broken

    assert ready(tone) is tone
    assert "the model broke" in caplog.text

"""Cloning a voice: which recordings are used, how the voice is searched for and spoken with."""

import ast
import json
import math
import wave
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import numpy as np
import pytest

from jarvis_host.cloning import fit as fitting
from jarvis_host.cloning import judges, recordings
from jarvis_host.cloning.fit import Mark, Trial, directions, pick, search, split
from jarvis_host.cloning.judges import Quality, best_first, best_first_curated
from jarvis_host.cloning.recordings import Clip, find, from_library, of_one_speaker, ready, spoken
from jarvis_host.cloning.say import Booth, wrong_words
from jarvis_host.cloning.voice import (
    RATE,
    Style,
    average,
    eq_tilt,
    fade_edges,
    is_narrow,
    read_style,
    rebuild_treble,
    resampled_as_trained,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

    from jarvis_host.cloning.judges import Judges
    from jarvis_host.cloning.voice import Encoder


def _tone(seconds: float, rate: int = 16000, hz: float = 500, peak: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (peak * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def _wav(path: Path, sound: np.ndarray, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    recordings.write_wav(path, np.rint(sound * 32767).astype(np.int16), rate)
    return path


def _clip(name: str, seconds: float = 3.0, value: float = 0.0) -> Clip:
    return Clip(Path(name), np.full(int(seconds * 16000), value, np.float32), 16000)


def _style(value: float, size: int = 8) -> Style:
    return Style(np.full((1, 2, size // 2), value, np.float32), np.full((1, 2), value, np.float32))


def test_a_written_recording_is_private_and_reads_back(tmp_path: Path) -> None:
    path = _wav(tmp_path / "a.wav", _tone(0.1))

    samples, rate = recordings.read_wav(path)

    assert rate == 16000
    np.testing.assert_array_equal(samples, np.rint(_tone(0.1) * 32767).astype(np.int16))
    assert path.stat().st_mode & 0o777 == 0o600


def test_channels_are_mixed(tmp_path: Path) -> None:
    path = tmp_path / "stereo.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(np.array([100, 300, -50, -150], "<i2").tobytes())

    samples, _ = recordings.read_wav(path)

    assert samples.tolist() == [200, -100]


def test_another_kind_of_file_is_refused_by_name(tmp_path: Path) -> None:
    text = tmp_path / "notes.wav"
    text.write_text("no sound")
    deep = tmp_path / "deep.wav"
    with wave.open(str(deep), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(3)
        out.setframerate(8000)
        out.writeframes(bytes(6))

    with pytest.raises(ValueError, match="not a WAV file"):
        recordings.read_wav(text)
    with pytest.raises(ValueError, match="not a 16-bit WAV"):
        recordings.read_wav(deep)


def test_folders_are_searched_and_no_recording_is_taken_twice(tmp_path: Path) -> None:
    a, b = _wav(tmp_path / "a.wav", _tone(0.1)), _wav(tmp_path / "x/y/b.wav", _tone(0.1))
    (tmp_path / "x/notes.txt").write_text("")

    assert find([b, tmp_path]) == [b, a]


def _kept(folder: Path, name: str, **about: object) -> None:
    files = {"request_file": f"{name}.request.wav", "wake_file": f"{name}.wake.wav"}
    for file in files.values():
        _wav(folder / "2026-01-01" / file, _tone(0.1))
    (folder / "2026-01-01" / f"{name}.json").write_text(json.dumps(files | about))


def test_the_library_gives_the_owners_microphone_or_pc_audio(tmp_path: Path) -> None:
    _kept(tmp_path, "mine", source="mic", origin="owner_speech")
    _kept(tmp_path, "echo", source="mic", origin="owner_speech", heard_in_pc_audio=True)
    _kept(tmp_path, "other", source="mic", origin="pc_audio")
    _kept(tmp_path, "call", source="pc", origin="pc_audio")
    (tmp_path / "2026-01-01" / "broken.json").write_text("{")

    def names(source: str) -> list[str]:
        return [f.name for f in from_library([tmp_path], cast("Any", source))]

    assert names("mic") == ["mine.request.wav", "mine.wake.wav"]
    assert names("pc") == ["call.request.wav", "call.wake.wav"]
    assert from_library([tmp_path / "nowhere"], "pc") == []


def test_pauses_are_cut_and_speech_is_kept() -> None:
    hush = np.full(16000, 1e-5, np.float32)
    sound = np.concatenate([hush, _tone(1.0), hush, _tone(0.5), hush])

    kept = spoken(sound, 16000)

    assert 1.5 <= len(kept) / 16000 <= 1.5 + 4 * 2 * recordings.PAD_S
    assert spoken(sound[:10], 16000).size == 0


def test_a_recording_is_levelled_and_cleaned_when_there_is_a_cleaner(tmp_path: Path) -> None:
    path = _wav(tmp_path / "a.wav", _tone(1.0, peak=0.01))
    asked: list[int] = []

    def cleaner(pcm: NDArray[np.int16], _rate: int, *, to: int) -> NDArray[np.int16]:
        asked.append(to)
        return np.repeat(pcm, 3)

    plain, cleaned = ready(path, None), ready(path, cast("Any", cleaner))

    for clip in (plain, cleaned):
        assert 20 * math.log10(np.sqrt((clip.samples**2).mean())) == pytest.approx(
            recordings.LEVEL_DB, abs=0.2
        )
    assert (plain.rate, cleaned.rate, asked) == (16000, 48000, [48000])


def test_only_the_person_most_recordings_hold_is_kept() -> None:
    people = {"a": [1.0, 0.0], "b": [0.9, 0.1], "c": [0.95, 0.0], "other": [0.0, 1.0]}
    clips = [*(_clip(name) for name in people), _clip("short", seconds=1.0)]

    def who(clip: Clip) -> NDArray[np.float32]:
        vector = np.array(people[clip.path.name], np.float32)
        return vector / np.linalg.norm(vector)

    same, centre = of_one_speaker(clips, who, 0.61)

    assert [clip.path.name for clip in same] == ["a", "b", "c"]
    assert np.linalg.norm(centre) == pytest.approx(1.0)
    with pytest.raises(ValueError, match=r"1\.5 seconds"):
        of_one_speaker([clips[-1]], who, 0.61)


def test_the_encoders_resampler_keeps_length_and_tone() -> None:
    out = resampled_as_trained(_tone(1.0), 16000)

    assert out.dtype == np.float32
    assert len(out) == RATE
    np.testing.assert_allclose(out[500:-500], _tone(1.0, RATE)[500:-500], atol=2e-3)
    assert resampled_as_trained(out, RATE) is out


def test_treble_is_rebuilt_from_the_band_below_it_and_nothing_else_changes() -> None:
    low, high = _tone(1.0, RATE, 1000), _tone(1.0, RATE, 6000)
    assert is_narrow(low + high, RATE)

    out = rebuild_treble(low + high)

    level = np.abs(np.fft.rfft(out)) / (len(out) / 2)
    gain = 10 ** (-6 / 20)
    assert level[1000] == pytest.approx(0.3, rel=0.01)
    assert level[6000] == pytest.approx(0.3, rel=0.01)
    assert level[10000] == pytest.approx(0.3 * gain, rel=0.01)
    assert level[14000] == pytest.approx(0.15 * gain, rel=0.01)
    assert not is_narrow(out, RATE)


def test_a_voice_survives_its_file() -> None:
    style = Style(np.random.default_rng(0).random((1, 3, 4), np.float32), np.ones((1, 2), "f4"))

    back = read_style(json.dumps(style.payload()))

    np.testing.assert_array_equal(back.ttl, style.ttl)
    np.testing.assert_array_equal(back.dp, style.dp)
    np.testing.assert_allclose(average([style, style.like(style.flat * 3)]).flat, style.flat * 2)


def test_recordings_are_ranked_by_sound_and_not_by_noise() -> None:
    clear = Quality(3.5, 3.0, 3.2, 4.0, -15, 6000)
    noisier = clear._replace(background=1.0, speech=3.49)
    phone = Quality(2.8, 4.5, 2.5, 2.2, -30, 3200)

    assert best_first([phone, noisier, clear]) == [2, 1, 0]
    assert best_first([phone]) == [0]


@dataclass(frozen=True, slots=True)
class _Marked(Trial):
    """A trial whose marks are set beforehand, by how many recordings a voice was made from."""

    marks: dict[int, float]

    @override
    def selection_score(self, style: Style) -> float:
        return self.marks[int(style.dp[0, 0])]


# Stands in for the encoder: a voice is how many recordings it was made from.
COUNTING = cast("Encoder", SimpleNamespace(voice=lambda clips: _style(float(len(clips)))))


def _trial(marks: dict[int, float], seconds: float = 10.0) -> Trial:
    clips = [_clip(str(i), seconds) for i in range(20)]
    return _Marked(clips, [], cast("Judges", SimpleNamespace()), _speak, marks)


def _speak(_style: Style, _text: str, _seed: int) -> NDArray[np.float32]:
    return np.zeros(100, np.float32)


@pytest.mark.parametrize(
    ("marks", "used"),
    [
        ({20: 0.80, 14: 0.70, 10: 0.70, 6: 0.70}, 20),  # more is better here
        ({20: 0.70, 14: 0.75, 10: 0.80, 6: 0.60}, 10),
        ({20: 0.80, 14: 0.80, 10: 0.795, 6: 0.70}, 10),  # as close: the better sounding ones
    ],
)
def test_the_share_that_clones_best_is_used(marks: dict[int, float], used: int) -> None:
    clips = pick(_trial(marks), COUNTING)

    assert [clip.path.name for clip in clips] == [str(i) for i in range(used)]


def test_a_share_with_too_little_speech_is_not_tried() -> None:
    # 14 of these recordings hold under three references, so only the whole archive has a mark.
    assert len(pick(_trial({20: 0.5}, seconds=1.8), COUNTING)) == 20


def _by_name(clip: Clip) -> Quality:
    return Quality(float(clip.path.name), 0, 0, 0, 0, 0)


RANKING = cast("Judges", SimpleNamespace(quality=_by_name))


def test_voices_are_judged_by_good_recordings_kept_out_of_them() -> None:
    clips = [_clip(str(i)) for i in range(40)]

    trial = split(clips, RANKING, _speak)

    assert trial is not None
    held = {int(clip.path.name) for clip in trial.held}
    heard = [int(clip.path.name) for clip in trial.heard]
    assert len(held) == 10
    assert min(held) >= 20  # of the better half
    assert heard == sorted(set(range(40)) - held, reverse=True)
    assert split(clips[:11], RANKING, _speak) is None


def test_the_search_finds_the_best_point_nearby() -> None:
    goal = np.array([0.8, -0.5, 0.0, 0.3])

    found = search(lambda point, _nth: -float(((point - goal) ** 2).sum()), 4, 40)

    np.testing.assert_allclose(found, goal, atol=0.1)


def test_the_search_goes_along_what_sets_people_apart() -> None:
    mixes = [_style(1.0).like(_style(1.0).flat + shift) for shift in (-0.1, 0.0, 0.1)]

    ways = directions(mixes, [_style(0.0), _style(0.2)])

    assert ways.shape == (1 + 2 + 1, _style(0.0).flat.size)
    np.testing.assert_allclose(ways[0], 0.3 * 0.9, atol=1e-6)  # more of the person


@dataclass(frozen=True, slots=True)
class _Fitted(Trial):
    """A trial that marks the encoder's voice first and the fitted one second."""

    given: list[Mark]

    @override
    def mark(self, style: Style) -> Mark:
        del style
        return self.given.pop(0)


MIXING = SimpleNamespace(
    stock=(_style(0.0), _style(0.2)), mixes=lambda _clips, _count: [_style(1.0), _style(1.2)]
)
ALIKE = SimpleNamespace(together=lambda _sounds: np.ones(1, np.float32))
PLEASED = SimpleNamespace(match=(ALIKE, ALIKE), natural=lambda _samples: 4.0)


@pytest.mark.parametrize(("referee", "taken"), [(0.75, True), (0.65, False)])
def test_a_fitted_voice_is_used_only_when_the_referee_agrees(
    monkeypatch: pytest.MonkeyPatch, referee: float, taken: bool
) -> None:
    monkeypatch.setattr(fitting, "search", lambda _score, size, _rounds: np.ones(size))
    marks = [Mark(0.70, 0.70, 4.0), Mark(0.80, referee, 4.0)]
    trial = _Fitted([_clip("a")], [], cast("Judges", PLEASED), _speak, marks)

    style = fitting.fit(trial, cast("Encoder", MIXING), trial.heard)

    assert np.allclose(style.flat, 1.1) is not taken


@pytest.mark.parametrize(
    ("heard", "wrong"),
    [
        ("Hello there, general.", 0),
        ("hello, their general", 1),
        ("Hello there.", 1),
        ("Hello there there general", 1),
        ("", 3),
    ],
)
def test_words_heard_otherwise_are_counted(heard: str, wrong: int) -> None:
    assert wrong_words("Hello there, general!", heard) == wrong


def test_words_written_together_or_apart_are_the_same() -> None:
    assert wrong_words("A computer made copy, goodbye.", "A computer-made copy. Good bye") == 0


def test_the_closest_take_without_wrong_words_is_kept() -> None:
    alike = (0.9, 0.5, 0.7)

    def speak(_style: Style, _text: str, seed: int) -> NDArray[np.float32]:
        return np.full(RATE // 10, alike[seed], np.float32)

    def hear(pcm: NDArray[np.int16]) -> str:  # the take most alike stumbles
        return "say say it" if pcm.max() > 0.8 * 32767 else "Say it."

    def likeness(sound: NDArray[np.float32]) -> float:
        return float(sound[0])

    checked = Booth(speak, likeness, hear).best_take("Say it.", _style(0.0), takes=3)
    unchecked = Booth(speak, likeness, None).best_take("Say it.", _style(0.0), takes=3)

    assert (checked.wrong, checked.likeness) == (0, pytest.approx(0.7))
    assert (unchecked.wrong, unchecked.likeness) == (None, pytest.approx(0.9))


def _imports(file: Path) -> set[str]:
    """Return every module and name `file` imports, relative ones by their last part."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {name.name for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            found |= {module, *(f"{module}.{name.name}" for name in node.names)}
    return found


def test_no_part_of_jarvis_can_reach_cloning() -> None:
    source = Path(fitting.__file__).parents[1]
    users = [
        str(file.relative_to(source))
        for file in source.rglob("*.py")
        if file.parent != source / "cloning"
        and any("cloning" in name.split(".") for name in _imports(file))
    ]
    assert not users


def test_split_utterances_breaks_long_audio_on_pauses() -> None:
    rate = 16000
    tone = np.full(int(2.0 * rate), 0.1, dtype=np.float32)
    silence = np.zeros(int(0.6 * rate), dtype=np.float32)
    joined = np.concatenate([silence, tone, silence, tone, silence])

    parts = recordings.split_utterances(joined, rate)
    assert len(parts) == 2
    assert all(len(part) / rate >= 1.8 for part in parts)


def test_speech_dbfs_and_gain_calibration() -> None:
    rate = 44100
    # -12 dBFS constant signal -> needs about -10.04 dB to hit TARGET_DBFS (-22.04)
    level = np.float32(10 ** (-12.0 / 20))
    sig = np.full(rate, level, dtype=np.float32)
    measured = fitting.speech_dbfs(sig, rate)
    assert measured == pytest.approx(-12.0, abs=0.1)

    gain_db = fitting.calibrate_gain_db(lambda _s, _t, _seed: sig, _style(0.0))
    assert gain_db == pytest.approx(-10.04, abs=0.1)


def test_consensus_filter_rejects_clips_that_fail_extra_speaker_model() -> None:
    people = {"a": [1.0, 0.0], "b": [0.95, 0.05], "c": [0.9, 0.1], "bad": [0.9, 0.1]}
    extra_v = {"a": [1.0, 0.0], "b": [0.98, 0.02], "c": [0.95, 0.05], "bad": [0.0, 1.0]}
    clips = [_clip(name) for name in people]

    def embed(table: dict[str, list[float]]) -> Callable[[Clip], NDArray[np.float32]]:
        def _fn(clip: Clip) -> NDArray[np.float32]:
            v = np.array(table[clip.path.name], np.float32)
            return v / np.linalg.norm(v)

        return _fn

    same, _ = of_one_speaker(clips, embed(people), 0.61, extra=[(embed(extra_v), 0.7)])
    assert [c.path.name for c in same] == ["a", "b", "c"]


def test_fade_edges_eq_tilt_and_curated_ranking() -> None:
    sig = np.ones(4000, np.float32) * 0.5
    faded = fade_edges(sig, 16000, fade_ms=15.0)
    assert faded[0] == pytest.approx(0.0, abs=1e-5)
    assert faded[-1] == pytest.approx(0.0, abs=1e-5)
    assert faded[2000] == pytest.approx(0.5)

    tilted = eq_tilt(_tone(0.25, 16000, 1000.0), 16000, 800.0, 2000.0, 4.0)
    assert tilted.shape == (4000,)
    assert np.isfinite(tilted).all()

    clean_long = Quality(3.6, 4.0, 3.4, 3.5, -10.0, 7400.0)
    noisy_hiss = Quality(3.5, 2.0, 2.3, 3.0, -4.0, 7800.0)
    assert best_first_curated([noisy_hiss, clean_long], [0.75, 0.94], [2.5, 8.0]) == [1, 0]


def test_manifold_directions_are_orthogonal_and_decoupled_from_dp() -> None:
    rng = np.random.default_rng(7)
    mixes = [
        Style(
            rng.standard_normal((1, 2, 4)).astype(np.float32),
            rng.standard_normal((1, 2, 2)).astype(np.float32),
        )
        for _ in range(6)
    ]
    tangents = [
        Style(
            rng.standard_normal((1, 2, 4)).astype(np.float32),
            rng.standard_normal((1, 2, 2)).astype(np.float32),
        )
        for _ in range(4)
    ]
    stock = [
        Style(
            rng.standard_normal((1, 2, 4)).astype(np.float32),
            rng.standard_normal((1, 2, 2)).astype(np.float32),
        )
        for _ in range(5)
    ]

    ways = fitting.manifold_directions(mixes, tangents, stock, k_manifold=4, k_stock=3)
    assert ways.shape[1] == 8  # style_ttl only
    unit_ways = ways / np.linalg.norm(ways, axis=1, keepdims=True)
    gram = unit_ways @ unit_ways.T
    np.testing.assert_allclose(gram, np.eye(len(ways)), atol=1e-5)

    dp_ways = fitting.dp_directions(mixes, stock, most=3)
    assert dp_ways.shape == (3, 4)


def test_silence_cannot_supply_a_voice(tmp_path: Path) -> None:
    silent = np.zeros(32000, np.float32)
    path = _wav(tmp_path / "silence.wav", silent)
    assert spoken(silent, 16000).size == 0
    assert recordings.split_utterances(silent, 16000) == []
    assert not ready(path, None, strip_pauses=False).samples.size
    assert not recordings.ready_split(path, None)


def test_short_sound_keeps_its_own_length() -> None:
    short = _tone(0.1)
    np.testing.assert_array_equal(spoken(short, 16000), short)


def test_long_utterance_survives_a_short_neighbour() -> None:
    sound = np.concatenate([_tone(11), np.zeros(16000, np.float32), _tone(2)])
    parts = recordings.split_utterances(sound, 16000)
    assert sum(np.count_nonzero(part) for part in parts) == np.count_nonzero(sound)
    assert all(1.5 <= len(part) / 16000 <= 8 for part in parts)


def test_library_skips_unusable_sidecars(tmp_path: Path) -> None:
    folder = tmp_path / "day"
    folder.mkdir()
    (folder / "bad.json").write_text("[]")
    (folder / "empty.json").write_text('{"source":"pc","request_file":""}')
    assert from_library([tmp_path], "pc") == []


def test_split_keeps_all_utterances_from_a_source_together() -> None:
    clips = [_clip(str(i // 3)) for i in range(36)]
    trial = split(clips, RANKING, _speak)
    assert trial is not None
    assert {c.path for c in trial.held}.isdisjoint(c.path for c in trial.heard)
    assert len(trial.held) + len(trial.heard) == len(clips)
    assert split([clips[0]] * 12, RANKING, _speak) is None


def test_word_error_count_uses_minimum_edits() -> None:
    assert wrong_words("one two three", "three two one") == 2


def test_final_evaluation_uses_new_sentences() -> None:
    spoken_lines: list[str] = []

    def speak(_style: Style, line: str, _seed: int) -> np.ndarray:
        spoken_lines.append(line)
        return _tone(1)

    class Model:
        def __call__(self, _samples: object) -> np.ndarray:
            return np.ones(1)

        @staticmethod
        def together(_samples: object) -> np.ndarray:
            return np.ones(1)

    fake = SimpleNamespace(
        match=[Model(), Model()],
        referee=Model(),
        natural=lambda _: 4.0,
        noise=lambda _: (3.0, 4.0, 3.5),
    )
    fitting.evaluate(_style(0), speak, cast("Judges", fake), [_clip("a", value=0.1)], rate=16000)
    assert spoken_lines
    assert set(spoken_lines).isdisjoint(
        (*fitting.TEST_LINES, *fitting.FIT_LINES, *fitting.DEV_VAL_LINES)
    )


def test_stage_two_cannot_displace_a_stronger_validated_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoder = SimpleNamespace(**vars(MIXING), acoustic_tangents=lambda _: [])
    trial = _Fitted(
        [_clip("a")], [], cast("Judges", PLEASED), _speak, [Mark(0.5, 0.5, 4), Mark(0.7, 0.7, 4)]
    )
    batch = SimpleNamespace(speak_batch=lambda styles, *_a, **_kw: [[styles[0]]])
    monkeypatch.setattr(fitting, "_target_acoustics", lambda _: SimpleNamespace(f0_iqr_st=0))
    monkeypatch.setattr(fitting, "cma_search", lambda _fn, size, *_a, **_kw: np.zeros(size))
    monkeypatch.setattr(fitting, "_stage2_refine", lambda *_a, **_kw: _style(-1))
    monkeypatch.setattr(
        fitting,
        "_score_takes",
        lambda _, takes, *_rest: dict.fromkeys(
            ("cam_c", "res_c", "utmos", "utmos_min", "f0_dst", "ltas_dist"),
            float(takes[0].ttl.mean()),
        ),
    )
    monkeypatch.setattr(fitting, "_rich_objective", lambda metrics, *_: float(metrics["cam_c"]))
    result = fitting.fit(
        trial,
        cast("Encoder", encoder),
        trial.heard,
        batched_speak=cast("Any", batch),
        parallel_judges=cast("Any", object()),
    )
    assert np.allclose(result.ttl, 1.1)
    assert not np.allclose(result.dp, 1.1)


def test_spectrum_compares_only_bands_both_recordings_contain() -> None:

    samples = np.random.default_rng(7).standard_normal(48000 * 3).astype(np.float32)
    narrow = recordings.at_16k(samples, 48000)
    wide = judges.acoustics(samples, 48000).ltas
    low = judges.acoustics(narrow, 16000).ltas
    assert np.sqrt(np.mean((wide[: len(low)] - low) ** 2)) < 1
    assert 0 < len(low) < len(wide) == 24


def test_best_selection_never_uses_the_final_referee() -> None:
    calls: list[str] = []

    def speak(_style: Style, line: str, _seed: int) -> np.ndarray:
        calls.append(line)
        return _tone(1)

    trial = Trial(
        [_clip(str(i)) for i in range(12)], [_clip("held")], cast("Judges", PLEASED), speak
    )
    assert pick(trial, COUNTING)
    assert set(calls) == set(fitting.DEV_VAL_LINES)


def test_multiseed_evaluation_counts_every_take_and_compares_pitch() -> None:
    class Matcher:
        def __call__(self, _samples: object) -> np.ndarray:
            return np.ones(1)

        @staticmethod
        def together(_samples: object) -> np.ndarray:
            return np.ones(1)

    fake = SimpleNamespace(
        match=[Matcher(), Matcher()],
        referee=Matcher(),
        natural=lambda _: 4.0,
        noise=lambda _: (3.0, 4.0, 3.5),
    )
    seen: list[tuple[int, str]] = []

    def speak(_style: Style, line: str, seed: int) -> np.ndarray:
        seen.append((seed, line))
        return _tone(2, hz=160 + seed * 10)

    clips = [Clip(Path("held"), _tone(2, hz=140), 16000)]
    result = fitting.evaluate(
        _style(0), speak, cast("Judges", fake), clips, rate=16000, runs=2, hear=lambda _: ""
    )
    assert seen == [(seed, line) for seed in range(2) for line in fitting.EVAL_LINES]
    assert result.words == result.wrong == 2 * sum(len(line.split()) for line in fitting.EVAL_LINES)
    assert result.f0_med == pytest.approx(165, abs=1)
    assert result.reference_f0 == pytest.approx(140, abs=1)
    assert result.dnsmos == pytest.approx(3.5)
    assert result.clipped_samples == 0
    assert result.ref_utt_min == 1
    assert result.wpm == pytest.approx(60 * result.words / (2 * len(seen)))


def test_pitch_range_score_prefers_reference_over_flat_and_exaggerated() -> None:
    assert fitting.intonation_score(5, 5) > fitting.intonation_score(0, 5)
    assert fitting.intonation_score(5, 5) > fitting.intonation_score(13, 5)
    assert fitting.intonation_score(0, 0) == fitting.intonation_score(5, 0) == 0


@pytest.mark.parametrize("split", [True, False])
def test_cleaning_mix_reaches_both_recording_paths(tmp_path: Path, *, split: bool) -> None:
    seen: list[float] = []

    def clean(samples: np.ndarray, _rate: int, *, to: int, keep: float) -> np.ndarray:
        assert to == 48000
        seen.append(keep)
        return samples

    wav = _wav(tmp_path / "source.wav", _tone(2, 48000), 48000)
    prepare = recordings.ready_split if split else recordings.ready
    prepare(wav, cast("Any", clean), keep=0.5)
    assert seen == [0.5]


def test_loud_transient_does_not_clip_a_quiet_reference(tmp_path: Path) -> None:
    sound = _tone(3.0, peak=0.01)
    sound[2000] = 0.8
    path = _wav(tmp_path / "reference.wav", sound)
    clip = ready(path, None, strip_pauses=False)
    assert 0.9 <= np.max(np.abs(clip.samples)) <= 0.951
    assert clip.samples[2000] / clip.samples[2008] == pytest.approx(-80, rel=0.01)


def test_long_utterance_prefers_short_quiet_break_over_mid_word_cut() -> None:
    gap = np.zeros(1600, np.float32)
    sound = np.concatenate([_tone(4.5), gap, _tone(5.4)])
    parts = recordings.split_utterances(sound, 16000)
    assert len(parts) == 2
    assert 4.52 <= len(parts[0]) / 16000 <= 4.58
    np.testing.assert_array_equal(np.concatenate(parts), sound)


@pytest.mark.parametrize("rate", [16000, 48000])
def test_speech_mask_keeps_timing_and_fades_at_quiet_boundaries(rate: int) -> None:
    steps = iter([0.0] * 12 + [0.9] * 26 + [0.0] * 20 + [0.9] * 15 + [0.0] * 20)
    resets = []
    detector = SimpleNamespace(
        reset=lambda: resets.append(True), speech_probability=lambda _: next(steps)
    )
    signal = np.full(round(93 * 0.032 * rate), 0.1, np.float32)
    kept = recordings.speech_only(signal, rate, cast("Any", detector))
    assert resets == [True]
    assert kept.shape == signal.shape
    assert kept[0] == kept[-1] == kept[round(1.5 * rate)] == 0
    for sec in [0.33, 0.7, 1.26, 2.1]:
        assert kept[round(sec * rate)] == signal[round(sec * rate)]
    assert np.max(np.abs(np.diff(kept))) < 0.005


def test_speech_mask_drops_non_speech_and_ignores_a_single_false_trigger() -> None:
    steps = iter([0.0] * 20 + [0.9] + [0.0] * 79)
    detector = SimpleNamespace(reset=lambda: None, speech_probability=lambda _: next(steps))
    signal = _tone(3.2)
    assert not recordings.speech_only(signal, 16000, cast("Any", detector)).any()


@pytest.mark.parametrize("split", [True, False])
def test_detector_excludes_effects_after_cleaning(tmp_path: Path, *, split: bool) -> None:
    seen: list[float] = []

    def clean(pcm: np.ndarray, rate: int, *, to: int, keep: float) -> np.ndarray:
        assert rate == to == 48000
        seen.append(keep)
        return pcm

    detector = SimpleNamespace(reset=lambda: None, speech_probability=lambda _: 0.0)
    cleaner = recordings.SpeechCleaner(cast("Any", clean), cast("Any", detector))
    path = _wav(tmp_path / "chime.wav", _tone(3, 48000), 48000)
    if split:
        assert not recordings.ready_split(path, cleaner, keep=0.5)
    else:
        assert not ready(path, cleaner, keep=0.5).samples.size
    assert seen == [0.5]


def test_speech_mask_preserves_state_across_resampling_blocks(tmp_path: Path) -> None:
    resets = []
    detector = SimpleNamespace(reset=lambda: resets.append(True), speech_probability=lambda _: 0.9)
    cleaner = recordings.SpeechCleaner(None, cast("Any", detector))
    path = _wav(tmp_path / "long.wav", _tone(8.1))
    clip = ready(path, cleaner, strip_pauses=False)
    assert resets == [True]
    assert clip.rate == 48000
    assert clip.seconds == pytest.approx(8.1, abs=0.001)
    assert np.max(np.abs(clip.samples[383900:384100])) > 0.05

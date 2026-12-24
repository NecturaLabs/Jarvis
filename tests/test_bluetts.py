# ruff: file-ignore[ambiguous-unicode-character-string] - the tests hold IPA symbols and Hebrew text
"""BlueTTS v3 ONNX synthesis, Hebrew G2P routing, chunking and voice catalogue wiring."""

import json
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from jarvis import config
from jarvis.voiceconfig import BlueTtsVoiceConfig
from jarvis_host import bluetts, voicefallback, voices
from jarvis_host.audio import BLUETTS_PREFIX, voice_files
from jarvis_host.webchat.profile import change, preferences
from jarvis_host.webchat.speech import Speech, SpeechError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class _FakeSession:
    def __init__(self, handler: Callable[[dict[str, Any]], list[np.ndarray]]) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def run(self, _outputs: None, feed: dict[str, Any]) -> list[np.ndarray]:
        self.calls.append(feed)
        return self._handler(feed)


class _FakeG2P:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def phonemize(self, text: str, *, speaker: int = 0) -> str:
        self.calls.append((text, speaker))
        return "ʃalˈom"


def _make_voice_dir(tmp_path: Path, voice_id: str = "noa") -> Path:
    base = tmp_path / "voices" / "bluetts"
    (base / "voices").mkdir(parents=True)
    style = {
        "style_ttl": {"dims": [1, 2, 4], "data": [0.1] * 8},
        "style_dp": {"dims": [1, 2, 2], "data": [0.2] * 4},
        "speed_scale": {"he": 1.0, "en": 1.0},
    }
    (base / "voices" / f"{voice_id}.json").write_text(json.dumps(style), encoding="utf-8")
    return base


def _fake_bundle() -> tuple[bluetts.BlueTtsBundle, dict[str, _FakeSession]]:
    vocab = {ch: i + 1 for i, ch in enumerate("<>/" + "he" + "en" + "ʃalˈom.ʁɡts ")}
    dp = _FakeSession(lambda _f: [np.array([0.1], dtype=np.float32)])
    te = _FakeSession(lambda f: [np.zeros((1, 4, f["text_ids"].shape[1]), dtype=np.float32)])
    vf = _FakeSession(lambda f: [f["noisy_latent"] * 0.5])
    voc = _FakeSession(lambda _f: [np.full((1, 4410), 0.5, dtype=np.float32)])
    bundle = bluetts.BlueTtsBundle(
        dp=dp,
        text_enc=te,
        vector_est=vf,
        vocoder=voc,
        vf_has_cfg=True,
        vocoder_in_channels=144,
        char_to_id=vocab,
        sample_rate=bluetts.SAMPLE_RATE,
        base_chunk=512,
        compress=6,
        ldim=24,
        total_step=2,
        cfg_scale=4.0,
        trim_edges=False,
        max_tokens=300,
        mean=np.zeros((1, 144, 1), dtype=np.float32),
        std=np.ones((1, 144, 1), dtype=np.float32),
        norm_scale=1.0,
        u_text=np.zeros((1, 4, 1), dtype=np.float32),
        u_ref=np.zeros((1, 2, 4), dtype=np.float32),
    )
    return bundle, {"dp": dp, "te": te, "vf": vf, "voc": voc}


def test_normalize_ipa_maps_hebrew_symbols_and_adds_terminal_period() -> None:
    assert bluetts.normalize_ipa("rag ts", "he") == "ʁaɡ ts."
    assert bluetts.normalize_ipa("tʃek!", "en") == "ʧek!"


def test_encode_ipa_wraps_in_language_tags() -> None:
    vocab = {"<": 1, ">": 2, "/": 3, "h": 4, "e": 5, "a": 6, ".": 7}
    assert bluetts.encode_ipa("a", "he", vocab) == [1, 4, 5, 2, 6, 7, 1, 3, 4, 5, 2]
    assert bluetts.encode_ipa("   ", "he", vocab) == []


def test_chunk_text_splits_long_sentences_under_budget() -> None:
    long_text = " ".join(["hello"] * 60)
    chunks = bluetts.chunk_text(long_text, limit=120)
    assert len(chunks) >= 2
    assert all(len(c) <= 70 for c in chunks)


def test_bluetts_synthesizes_hebrew_and_mixed_text_with_gain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _make_voice_dir(tmp_path, "noa")
    bundle, sessions = _fake_bundle()
    fake_g2p = _FakeG2P()
    monkeypatch.setattr(bluetts, "_bundle", lambda _dir: bundle)
    monkeypatch.setattr(bluetts, "_renikud", lambda _path: fake_g2p)

    tts = bluetts.BlueTTS(base, "noa")
    pcm = tts.synthesize("שלום Spotify")

    assert pcm.dtype == np.int16
    assert pcm.size > 4410
    assert fake_g2p.calls == [("שלום ", 2)]
    assert len(sessions["vf"].calls) == 2
    # Gain for bluetts:noa is -7.1 dB (~0.44x), so 0.5 peak becomes ~0.22 * 32767.
    # Edge samples fade smoothly from 0 over 6 ms; the chunk plateau reaches the expected level.
    expected = int(0.5 * voices.gain("bluetts:noa") * 32767)
    assert int(pcm[0]) == 0
    assert abs(int(pcm.max()) - expected) <= 2


def test_bluetts_rejects_missing_voice_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown BlueTTS voice"):
        bluetts.BlueTTS(tmp_path, "missing")


def test_voice_catalogue_and_voice_files_include_bluetts(tmp_path: Path) -> None:
    noa = voices.find("noa")
    assert noa is not None
    assert noa.setting == "bluetts:noa"
    assert noa.choice == "bluetts:noa"
    # Overlapping plain names stay with Kokoro unless prefixed with bluetts:.
    assert voices.find("emma") == voices.find("kokoro:bf_emma")
    blue_emma = voices.find("bluetts:emma")
    assert blue_emma is not None
    assert blue_emma.setting == "bluetts:emma"

    files = voice_files(tmp_path, BLUETTS_PREFIX + "noa")
    assert files[-1] == tmp_path / "voices" / "bluetts" / "voices" / "noa.json"
    assert tmp_path / "voices" / "bluetts" / "renikud_int8.onnx" in files


def test_voice_fallback_picks_gender_matched_model_or_english_notice(tmp_path: Path) -> None:
    # Install fake BlueTTS and Kokoro files on disk.
    blue = tmp_path / "voices" / "bluetts"
    (blue / "voices").mkdir(parents=True)
    for name in ("vocoder.onnx", "renikud_int8.onnx"):
        (blue / name).write_bytes(b"x")
    for name in ("noa.json", "adam.json"):
        (blue / "voices" / name).write_text("{}", encoding="utf-8")
    kok = tmp_path / "voices" / "kokoro"
    kok.mkdir(parents=True)
    (kok / "kokoro-v1.0.onnx").write_bytes(b"x")
    (kok / "voices-v1.0.bin").write_bytes(b"x")

    # Female Kokoro voice receiving Hebrew -> falls back to female BlueTTS (noa).
    assert voicefallback.resolve_voice("kokoro:af_heart", "שלום עולם", "", tmp_path) == (
        "bluetts:noa",
        "שלום עולם",
    )
    # Male Kokoro voice receiving Hebrew -> falls back to male BlueTTS (adam).
    assert voicefallback.resolve_voice("kokoro:am_michael", "שלום עולם", "", tmp_path) == (
        "bluetts:adam",
        "שלום עולם",
    )
    # Male BlueTTS voice receiving Japanese -> falls back to male Kokoro (am_michael).
    assert voicefallback.resolve_voice("bluetts:adam", "こんにちは", "", tmp_path) == (
        "kokoro:am_michael",
        "こんにちは",
    )
    # Explicit user-chosen fallback voice wins over automatic gender-matched default.
    assert voicefallback.resolve_voice(
        "kokoro:af_heart", "שלום עולם", "", tmp_path, fallback="bluetts:adam"
    ) == ("bluetts:adam", "שלום עולם")
    # Unsupported script (Arabic) -> stays on primary voice with English notice.
    assert voicefallback.resolve_voice("kokoro:af_heart", "مرحبا بالعالم", "", tmp_path) == (
        "kokoro:af_heart",
        voicefallback.UNSUPPORTED_NOTICE,
    )


def test_custom_bluetts_voice_config_and_catalogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    style_file = tmp_path / "custom.json"
    style_file.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "espeak_voice": "en-gb-x-rp",
                "gain_db": -6.0,
                "gender": "male",
            }
        ),
        encoding="utf-8",
    )
    bluetts_cfg = config.BlueTtsConfig(
        voices={
            "butler": BlueTtsVoiceConfig(
                file=style_file,
                about="measured British assistant",
                gender="male",
                accent="British",
                espeak_voice="en-gb-x-rp",
                gain_db=-6.0,
            )
        }
    )
    found = voices.find("bluetts:butler", bluetts=bluetts_cfg)
    assert found is not None
    assert found.setting == "bluetts:butler"
    assert found.grade == "custom"
    assert found.accent == "British"
    assert found.gender == "male"
    assert found in voices.catalogue(bluetts=bluetts_cfg)

    files = voice_files(tmp_path, "bluetts:butler", bluetts=bluetts_cfg)
    assert files[-1] == style_file

    bundle, _sessions = _fake_bundle()
    monkeypatch.setattr(bluetts, "_bundle", lambda _dir: bundle)
    tts = bluetts.BlueTTS(tmp_path / "voices" / "bluetts", style_file)
    pcm = tts.synthesize("Hello.")
    expected = int(0.5 * (10 ** (-6.0 / 20)) * 32767)
    assert abs(int(pcm.max()) - expected) <= 2

    # VoiceControl summary uses the plain voice name, never the raw bluetts: id.
    ctrl = voices.VoiceControl("kokoro:af_heart", bluetts=bluetts_cfg)
    assert ctrl.operation().spoken_summary({"voice": "bluetts:butler"}) == (
        "switch my speaking voice to Butler"
    )

    # Stock BlueTTS names cannot be shadowed by custom entries.
    with pytest.raises(ValueError, match="conflicts with built-in voice"):
        config.BlueTtsConfig(voices={"noa": BlueTtsVoiceConfig(file=style_file)})


def test_bluetts_rejects_malformed_json_and_handles_null_optional_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, _sessions = _fake_bundle()
    monkeypatch.setattr(bluetts, "_bundle", lambda _dir: bundle)

    bad = tmp_path / "bad.json"
    bad.write_text('{"style_ttl": "nope"}', encoding="utf-8")
    with pytest.raises(ValueError, match="malformed BlueTTS voice JSON"):
        bluetts.BlueTTS(tmp_path, bad)

    bad_steps = tmp_path / "bad_steps.json"
    bad_steps.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "total_step": 0,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="total_step out of range"):
        bluetts.BlueTTS(tmp_path, bad_steps)

    nulls = tmp_path / "nulls.json"
    nulls.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "espeak_voice": None,
                "gender": None,
                "gain_db": None,
                "speed_scale": None,
            }
        ),
        encoding="utf-8",
    )
    tts = bluetts.BlueTTS(tmp_path, nulls)
    assert tts.synthesize("Hello.").size > 0


def test_webchat_profile_and_preview_voice_with_custom_bluetts(tmp_path: Path) -> None:
    style_file = tmp_path / "butler.json"
    style_file.write_text("{}", encoding="utf-8")
    bluetts_cfg = config.BlueTtsConfig(
        voices={
            "butler": BlueTtsVoiceConfig(
                file=style_file,
                about="measured British assistant",
                gender="male",
                accent="British",
            )
        }
    )
    root = tmp_path / "profile"
    prefs = preferences(root, bluetts=bluetts_cfg)
    listed = prefs["voices"]
    assert isinstance(listed, list)
    assert "bluetts:butler" in [v["id"] for v in listed]

    change(root, {"voice": "bluetts:butler", "fallback_voice": ""}, bluetts=bluetts_cfg)
    assert preferences(root, bluetts=bluetts_cfg)["voice"] == "bluetts:butler"

    calls: list[str] = []
    cfg = config.Config(audio=config.AudioConfig(bluetts=bluetts_cfg))
    speech = Speech(
        cfg=cfg,
        speaker=lambda setting, _text: (calls.append(setting), b"RIFFwav")[1],
    )
    assert speech.preview_voice("bluetts:butler") == b"RIFFwav"
    assert speech.preview_voice("bluetts:butler") == b"RIFFwav"
    assert calls == ["bluetts:butler"]  # second call served from cache

    with pytest.raises(SpeechError):
        speech.preview_voice("kokoro:af_heart")


def test_bluetts_cfg_schedule_sway_and_rp_ipa_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle()
    monkeypatch.setattr(bluetts, "_bundle", lambda _dir: bundle)

    voice_json = tmp_path / "sched.json"
    voice_json.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "total_step": 4,
                "cfg_schedule": [2.0, 3.6],
                "sway": -0.2,
                "espeak_voice": "en-gb-x-rp",
            }
        ),
        encoding="utf-8",
    )
    tts = bluetts.BlueTTS(tmp_path, voice_json, seed=0)
    pcm = tts.synthesize("Hello.")
    assert pcm.size > 0
    vf_calls = sessions["vf"].calls
    assert len(vf_calls) == 4
    cfgs = [float(call["cfg_scale"][0]) for call in vf_calls]
    assert cfgs[0] == pytest.approx(2.0)
    assert cfgs[-1] == pytest.approx(3.6)
    # Sway != 0 queries continuous velocity with total_step=100 and non-uniform times.
    assert float(vf_calls[0]["total_step"][0]) == pytest.approx(100.0)
    assert float(vf_calls[1]["current_step"][0]) < 25.0

    bad_sched = tmp_path / "bad_sched.json"
    bad_sched.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "cfg_schedule": [2.0],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cfg_schedule must be a list"):
        bluetts.BlueTTS(tmp_path, bad_sched)

    bad_sway = tmp_path / "bad_sway.json"
    bad_sway.write_text(
        json.dumps(
            {
                "style_ttl": {"data": [0.0, 0.0], "dims": [1, 1, 2]},
                "style_dp": {"data": [0.0], "dims": [1, 1, 1]},
                "sway": 1.5,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sway out of range"):
        bluetts.BlueTTS(tmp_path, bad_sway)

    # Verify English RP IPA normalization:
    # - strips trailing palatalization
    # - maps unstressed word-final happy-vowel to tense /i/, keeping diphthongs intact
    # - maps RP open-mid vowel to schwa
    # - splits English affricate ligature into /t/ + /s/
    bundle.char_to_id.update(
        {
            "ˈ": 20,
            "ɜ": 21,
            "ː": 22,
            "l": 23,
            "i": 24,
            "ɪ": 25,
            "ʲ": 26,
            "a": 27,
            "ə": 28,
            "ɐ": 29,
            "t": 30,
            "s": 31,
        }
    )
    monkeypatch.setattr(
        bluetts.espeak,
        "clauses",
        lambda _text, _voice: [("ˈɜːlɪʲ laɪ bɐts", ".", True)],
    )
    sessions["te"].calls.clear()
    tts.synthesize("early lie buts")
    ids = sessions["te"].calls[-1]["text_ids"][0].tolist()
    assert bundle.char_to_id["i"] in ids
    assert bundle.char_to_id["ɪ"] in ids  # preserved inside diphthong
    assert bundle.char_to_id["ə"] in ids  # mapped from RP open-mid vowel
    assert bundle.char_to_id["ɐ"] not in ids
    assert bundle.char_to_id["ʲ"] not in ids
    assert bluetts.normalize_ipa("kæts", "en") == "kæts."

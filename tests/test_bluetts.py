# ruff: file-ignore[ambiguous-unicode-character-string] - the tests hold IPA symbols and Hebrew text
"""BlueTTS v3 ONNX synthesis, Hebrew G2P routing, chunking and voice catalogue wiring."""

import json
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from jarvis import bluetts, voicefallback, voices
from jarvis.audio import BLUETTS_PREFIX, voice_files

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
    expected = int(0.5 * voices.gain("bluetts:noa") * 32767)
    assert abs(int(pcm[0]) - expected) <= 2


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

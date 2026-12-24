"""Pocket TTS ONNX synthesis, SentencePiece Viterbi tokenizer, voice catalogue and CLI wiring."""

import argparse
import stat
import struct
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import numpy as np
import pytest

from jarvis import config
from jarvis.voiceconfig import BlueTtsVoiceConfig, PocketTtsVoiceConfig
from jarvis_host import pockettts, voicefallback, voices
from jarvis_host.audio import POCKETTTS_PREFIX, voice_files
from jarvis_host.cli import doctor as cli_doctor
from jarvis_host.cli import entry as cli_entry
from jarvis_host.cli import settings as cli_settings
from jarvis_host.cloning import pocket
from jarvis_host.cloning.fit import DEV_VAL_LINES
from jarvis_host.cloning.pocket import PocketEncoder, pocket_speaker, resample_24k
from jarvis_host.cloning.recordings import Clip
from jarvis_host.pocket_tone import Tone, spectrum
from jarvis_host.webchat.profile import change, preferences
from jarvis_host.webchat.speech import Speech, SpeechError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class _FakeSession:
    def __init__(self, handler: Callable[[dict[str, Any]], list[np.ndarray]]) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def run(self, _outputs: None, feed: dict[str, Any]) -> list[np.ndarray]:
        self.calls.append(feed)
        return self.handler(feed)


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        part = val & 0x7F
        val >>= 7
        if val:
            out.append(part | 0x80)
        else:
            out.append(part)
            return bytes(out)


def _proto_bytes(field_no: int, payload: bytes) -> bytes:
    return _varint((field_no << 3) | 2) + _varint(len(payload)) + payload


def _proto_varint(field_no: int, value: int) -> bytes:
    return _varint((field_no << 3) | 0) + _varint(value)


def _proto_float(field_no: int, value: float) -> bytes:
    return _varint((field_no << 3) | 5) + struct.pack("<f", value)


def _make_tokenizer_file(path: Path) -> Path:
    pieces: list[tuple[str, float, int]] = [
        ("<unk>", 0.0, 2),
        ("\u2581", -1.0, 1),
        ("\u2581Hello", -0.5, 1),
        ("\u2581world", -0.6, 1),
        (".", -0.2, 1),
        ("!", -0.2, 1),
        ("?", -0.2, 1),
        (",", -0.2, 1),
        (";", -0.2, 1),
        (":", -0.2, 1),
        ("a", -1.5, 1),
        ("b", -1.5, 1),
        ("<0xC3>", -5.0, 6),
        ("<0xA9>", -5.0, 6),
    ]
    data = bytearray()
    for piece, score, ptype in pieces:
        entry = (
            _proto_bytes(1, piece.encode("utf-8"))
            + _proto_float(2, score)
            + _proto_varint(3, ptype)
        )
        data += _proto_bytes(1, entry)
    data += _proto_bytes(2, _proto_varint(40, 0))
    path.write_bytes(bytes(data))
    return path


def _fake_bundle(tmp_path: Path) -> tuple[pockettts.PocketTtsBundle, dict[str, _FakeSession]]:
    tok = pockettts.UnigramTokenizer(_make_tokenizer_file(tmp_path / "tokenizer.model"))
    text_cond = _FakeSession(lambda f: [np.ones((1, f["token_ids"].shape[1], 8), dtype=np.float32)])
    step_counter = {"n": 0}

    def _flow_main(feed: dict[str, Any]) -> list[np.ndarray]:
        if feed["sequence"].shape[1] == 0:
            return [
                np.zeros((1, 1, 8), dtype=np.float32),
                np.array([[[-10.0]]], dtype=np.float32),
                feed["state_0"] + 1.0,
            ]
        step_counter["n"] += 1
        eos = 0.0 if step_counter["n"] >= 2 else -10.0
        return [
            np.ones((1, 8), dtype=np.float32),
            np.array([[[eos]]], dtype=np.float32),
            feed["state_0"] + 1.0,
        ]

    flow_main = _FakeSession(_flow_main)
    flow_net = _FakeSession(lambda f: [np.full_like(f["x"], 0.25)])
    mimi_dec = _FakeSession(
        lambda f: [
            np.full((1, 1, f["latent"].shape[1] * 480), 0.5, dtype=np.float32),
            f["mimi_0"] + 1.0,
        ]
    )
    bundle = pockettts.PocketTtsBundle(
        text_cond=text_cond,
        flow_main=flow_main,
        flow_net=flow_net,
        mimi_dec=mimi_dec,
        tokenizer=tok,
        sample_rate=pockettts.SAMPLE_RATE,
        frame_rate=12.5,
        latent_dim=4,
        conditioning_dim=8,
        max_tokens_per_chunk=50,
        pad_short=False,
        remove_semicolons=False,
        recommended_eos_frames=1,
        insert_bos_before_voice=True,
        bos_before_voice=np.ones((1, 1, 8), dtype=np.float32),
        flow_state_manifest=(
            {
                "input_name": "state_0",
                "index": 0,
                "dtype": "float32",
                "shape": [1, 2],
                "fill": "zeros",
            },
        ),
        mimi_state_manifest=(
            {
                "input_name": "mimi_0",
                "index": 0,
                "dtype": "float32",
                "shape": [1, 2],
                "fill": "zeros",
            },
        ),
    )
    return bundle, {
        "text_cond": text_cond,
        "flow_main": flow_main,
        "flow_net": flow_net,
        "mimi_dec": mimi_dec,
    }


def test_unigram_tokenizer_encodes_decodes_and_falls_back_to_bytes(tmp_path: Path) -> None:
    tok = pockettts.UnigramTokenizer(_make_tokenizer_file(tmp_path / "tok.model"))
    ids = tok.encode("Hello world.")
    assert ids == [2, 3, 4]
    assert tok.decode(ids) == "Hello world."

    # Unknown UTF-8 character falls back to <0x..> byte tokens and decodes cleanly.
    byte_ids = tok.encode("é")
    assert 12 in byte_ids
    assert 13 in byte_ids
    assert tok.decode(byte_ids) == "é"
    assert tok.encode("") == []


def test_save_and_load_voice_npz_round_trip_and_validation(tmp_path: Path) -> None:
    voice_path = tmp_path / "voice.npz"
    emb = np.ones((1, 10, 8), dtype=np.float32) * 0.25
    pockettts.save_voice_npz(
        voice_path,
        emb,
        {"temperature": 0.45, "lsd_steps": 4, "precision": "mixed", "gain_db": -3.0},
    )
    assert stat.S_IMODE(voice_path.stat().st_mode) == 0o600
    loaded, meta = pockettts.load_voice_npz(voice_path)
    assert loaded.shape == (1, 10, 8)
    assert loaded.dtype == np.float32
    assert meta["temperature"] == pytest.approx(0.45)

    with pytest.raises(ValueError, match="unknown Pocket TTS voice file"):
        pockettts.load_voice_npz(tmp_path / "missing.npz")

    bad = tmp_path / "bad.npz"
    np.savez(bad, other=np.zeros((1, 2), dtype=np.float32))
    with pytest.raises(ValueError, match="missing voice_embeddings"):
        pockettts.load_voice_npz(bad)


def test_pockettts_synthesizes_with_kv_prefill_fades_and_gain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)

    voice_path = tmp_path / "butler.npz"
    pockettts.save_voice_npz(
        voice_path,
        np.ones((1, 6, 8), dtype=np.float32),
        {"temperature": 0.0, "lsd_steps": 2, "precision": "mixed", "gain_db": -6.0},
    )
    tts = pockettts.PocketTTS(tmp_path, voice_path, seed=0)
    # Prefill ran once with BOS prepended (1 + 6 = 7 frames).
    assert len(sessions["flow_main"].calls) == 1
    assert sessions["flow_main"].calls[0]["text_embeddings"].shape == (1, 7, 8)

    pcm = tts.synthesize("Hello world.")
    assert pcm.dtype == np.int16
    assert pcm.size > 0
    # 6 ms fade-in starts at 0, while plateau matches 0.5 * 10^(-6/20) * 32767.
    expected = int(0.5 * (10 ** (-6.0 / 20)) * 32767)
    assert int(pcm[0]) == 0
    assert abs(int(pcm.max()) - expected) <= 3
    # Flow head ran 2 LSD steps per generated latent frame.
    assert len(sessions["flow_net"].calls) >= 4


def test_pockettts_rejects_bad_precision_and_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, _sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)

    bad_prec = tmp_path / "bad_prec.npz"
    pockettts.save_voice_npz(bad_prec, np.ones((1, 4, 8), dtype=np.float32), {"precision": "fp16"})
    with pytest.raises(ValueError, match="precision must be one of"):
        pockettts.PocketTTS(tmp_path, bad_prec)

    bad_steps = tmp_path / "bad_steps.npz"
    pockettts.save_voice_npz(bad_steps, np.ones((1, 4, 8), dtype=np.float32), {"lsd_steps": 0})
    with pytest.raises(ValueError, match="lsd_steps out of range"):
        pockettts.PocketTTS(tmp_path, bad_steps)


def test_pockettts_config_catalogue_fallback_and_webchat(tmp_path: Path) -> None:
    voice_path = tmp_path / "butler.npz"
    pockettts.save_voice_npz(voice_path, np.ones((1, 4, 8), dtype=np.float32), {"gain_db": -4.0})

    with pytest.raises(ValueError, match=r"absolute path of a \.npz file"):
        PocketTtsVoiceConfig(file=tmp_path / "wrong.json")

    pocket_cfg = config.PocketTtsConfig(
        voices={
            "butler": PocketTtsVoiceConfig(
                file=voice_path,
                about="smooth British assistant",
                gender="male",
                accent="British",
                gain_db=-4.0,
                temperature=0.5,
                lsd_steps=4,
                precision="mixed",
            )
        }
    )
    found = voices.find("pockettts:butler", pockettts=pocket_cfg)
    assert found is not None
    assert found.setting == "pockettts:butler"
    assert found.choice == "pockettts:butler"
    assert found.grade == "custom"
    assert found.accent == "British"
    assert found.gender == "male"
    assert found in voices.catalogue(pockettts=pocket_cfg)
    assert voices.gender("pockettts:butler", pockettts=pocket_cfg) == "male"

    ctrl = voices.VoiceControl("kokoro:af_heart", pockettts=pocket_cfg)
    assert ctrl.operation().spoken_summary({"voice": "pockettts:butler"}) == (
        "switch my speaking voice to Butler"
    )

    files = voice_files(tmp_path, POCKETTTS_PREFIX + "butler", pockettts=pocket_cfg)
    assert files[-1] == voice_path
    assert tmp_path / "voices" / "pockettts" / "flow_lm_main_int8.onnx" in files

    # Voice fallback: English stays on pockettts:butler; Hebrew falls back to male BlueTTS (adam).
    blue = tmp_path / "voices" / "bluetts"
    (blue / "voices").mkdir(parents=True)
    for name in ("vocoder.onnx", "renikud_int8.onnx"):
        (blue / name).write_bytes(b"x")
    (blue / "voices" / "adam.json").write_text("{}", encoding="utf-8")
    assert voicefallback.resolve_voice(
        "pockettts:butler", "Good morning.", "", tmp_path, pockettts=pocket_cfg
    ) == ("pockettts:butler", "Good morning.")
    assert voicefallback.resolve_voice(
        "pockettts:butler", "שלום עולם", "", tmp_path, pockettts=pocket_cfg
    ) == ("bluetts:adam", "שלום עולם")

    # Webchat profile, catalogue and live preview.
    root = tmp_path / "profile"
    prefs = preferences(root, pockettts=pocket_cfg)
    listed = prefs["voices"]
    assert isinstance(listed, list)
    assert "pockettts:butler" in [v["id"] for v in listed]
    change(root, {"voice": "pockettts:butler", "fallback_voice": ""}, pockettts=pocket_cfg)
    assert preferences(root, pockettts=pocket_cfg)["voice"] == "pockettts:butler"


def test_pockettts_webchat_preview_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    voice_path = tmp_path / "butler.npz"
    pockettts.save_voice_npz(voice_path, np.ones((1, 4, 8), dtype=np.float32), {"gain_db": -4.0})
    pocket_cfg = config.PocketTtsConfig(
        voices={"butler": PocketTtsVoiceConfig(file=voice_path, gender="male")}
    )
    calls: list[str] = []
    cfg = config.Config(
        data_dir=tmp_path,
        audio=config.AudioConfig(voice="pockettts:butler", pockettts=pocket_cfg),
    )
    speech = Speech(
        cfg=cfg,
        speaker=lambda setting, _text: (calls.append(setting), b"RIFFwav")[1],
    )
    assert speech.preview_voice("pockettts:butler") == b"RIFFwav"
    assert speech.preview_voice("pockettts:butler") == b"RIFFwav"
    assert calls == ["pockettts:butler"]
    with pytest.raises(SpeechError):
        speech.preview_voice("kokoro:af_heart")

    checks, _notes = cli_doctor.essential_checks(cfg)
    checked_what = [what for _ok, what, _fix in checks]
    assert any("flow_lm_main_int8.onnx" in what for what in checked_what)
    assert any("butler.npz" in what for what in checked_what)

    monkeypatch.setattr(cli_settings, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "load", lambda *_a, **_kw: cfg)
    assert cli_settings.cmd_voice(argparse.Namespace(name=None)) == 0
    assert "pockettts:butler" in capsys.readouterr().out
    agent_data = cli_entry.AGENT_FIELDS["voice"](argparse.Namespace())
    agent_voices = agent_data["voices"]
    assert isinstance(agent_voices, list)
    assert any(v["id"] == "pockettts:butler" for v in agent_voices)


def test_pocket_cloning_resample_and_prompt_builder(tmp_path: Path) -> None:
    t = np.linspace(0.0, 2.0, 48000 * 2, dtype=np.float32)
    wave_48k = 0.2 * np.sin(2 * np.pi * 200.0 * t).astype(np.float32)
    wave_24k = resample_24k(wave_48k, 48000)
    assert abs(len(wave_24k) - 48000) <= 2

    clips = [
        Clip(tmp_path / "a.wav", wave_48k, 48000),
        Clip(tmp_path / "b.wav", wave_48k, 48000),
        Clip(tmp_path / "c.wav", wave_48k, 48000),
    ]
    prompt, used = PocketEncoder.build_prompt(clips, max_s=4.5)
    assert len(used) == 2
    assert 3.8 <= len(prompt) / pockettts.SAMPLE_RATE <= 4.6


def test_local_voice_settings_stay_frozen(tmp_path: Path) -> None:
    blue = BlueTtsVoiceConfig(file=tmp_path / "blue.json")
    pocket = PocketTtsVoiceConfig(file=tmp_path / "pocket.npz")
    for voice in (blue, pocket):
        with pytest.raises(ValueError, match="frozen"):
            voice.file = tmp_path / "changed"  # ty: ignore[invalid-assignment] - test runtime immutability


def test_voice_save_leaves_unrelated_sibling_alone(tmp_path: Path) -> None:
    sibling = tmp_path / "voice.tmp.npz"
    sibling.write_bytes(b"existing")
    pockettts.save_voice_npz(tmp_path / "voice.npz", np.ones((1, 3, 8), dtype=np.float32), {})
    assert sibling.read_bytes() == b"existing"


@pytest.mark.parametrize("metadata", ["[]", "null", "42"])
def test_voice_metadata_must_be_an_object(tmp_path: Path, metadata: str) -> None:
    path = tmp_path / "voice.npz"
    np.savez(path, voice_embeddings=np.ones((1, 3, 8)), metadata=metadata)
    with pytest.raises(ValueError, match="metadata"):
        pockettts.load_voice_npz(path)


def test_voice_rejects_nonfinite_embeddings(tmp_path: Path) -> None:
    path = tmp_path / "voice.npz"
    np.savez(path, voice_embeddings=np.full((1, 3, 8), np.nan))
    with pytest.raises(ValueError, match="finite"):
        pockettts.load_voice_npz(path)


def test_pocket_speaker_prefill_tracks_prompt_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    speak = pocket_speaker(tmp_path)
    prompt = np.ones((1, 6, 8), dtype=np.float32)
    speak(prompt, "Hello.", 0)
    prompt.fill(2)
    speak(prompt, "Hello.", 0)
    assert any(
        feed["text_embeddings"].shape[1] == 7 and feed["text_embeddings"][0, -1, 0] == 2
        for feed in sessions["flow_main"].calls
    )


def test_long_unpunctuated_reply_respects_model_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    tts = pockettts.PocketTTS(tmp_path, np.ones((1, 6, 8), dtype=np.float32))
    sentence = "Hello " * 125 + "world."
    tts.synthesize(sentence)
    prompts = [feed["token_ids"][0].tolist() for feed in sessions["text_cond"].calls]
    assert max(map(len, prompts)) <= bundle.max_tokens_per_chunk
    assert sum(ids.count(2) for ids in prompts) == 125
    assert prompts[-1][-2:] == [3, 4]


def test_voice_rejects_wrong_model_width(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, _sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    with pytest.raises(ValueError, match="conditioning"):
        pockettts.PocketTTS(tmp_path, np.ones((1, 6, 7), dtype=np.float32))


def test_prompt_counts_only_audio_that_was_encoded(tmp_path: Path) -> None:
    clip = Clip(tmp_path / "long.wav", np.ones(24000 * 18, np.float32), 24000)
    prompt, used = PocketEncoder.build_prompt([clip], max_s=10)
    assert used[0].seconds == len(prompt) / 24000 == 10
    assert clip.seconds == 18


def test_text_conditioning_preserves_inline_punctuation_and_reads_percent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    tts = pockettts.PocketTTS(tmp_path, np.ones((1, 6, 8), np.float32))
    for source, expected in [
        ("Hello 21.5 at 7:05 p.m.", "Hello 21.5 at 7:05 p.m."),
        ("Hello 83%.", "Hello 83 percent."),
        ("Hello a.b.b, world!", "Hello a.b.b, world!"),
    ]:
        tts.synthesize(source)
        ids = sessions["text_cond"].calls[-1]["token_ids"][0].tolist()
        assert ids == bundle.tokenizer.encode(expected)


def test_pocket_keeps_quiet_onsets_and_internal_pauses_but_removes_excess_padding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    quiet = np.full(12000, 0.0001, np.float32)
    onset = np.full(1200, 0.004, np.float32)
    vowel = np.full(2400, 0.4, np.float32)
    raw = np.concatenate([quiet, onset, vowel, quiet, vowel, quiet])
    sessions["mimi_dec"].handler = lambda feed: [raw.copy(), feed["mimi_0"]]
    tts = pockettts.PocketTTS(tmp_path, np.ones((1, 6, 8), np.float32))
    pcm = tts.synthesize("Hello.")
    start = int(np.flatnonzero(pcm > 100)[0])
    assert 960 <= start <= 1920
    assert np.count_nonzero(pcm > 100) == len(onset) + 2 * len(vowel)
    assert np.count_nonzero(pcm > 10000) == 2 * len(vowel)
    assert np.flatnonzero(pcm > 10000)[-1] - start + 1 == len(onset) + 2 * len(vowel) + len(quiet)
    assert 3000 <= len(pcm) - np.flatnonzero(pcm > 10000)[-1] <= 5000
    assert pcm[0] == pcm[-1] == 0


def test_boosted_pocket_voice_keeps_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, _ = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    tts = pockettts.PocketTTS(tmp_path, np.ones((1, 6, 8), np.float32), gain_db=12.0)
    assert 30000 < tts.synthesize("Hello.").max() <= 32767 * pockettts.PEAK_LIMIT


def test_alternate_seeds_reuse_the_same_voice_prefill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    speak = pocket_speaker(tmp_path)
    prompt = np.ones((1, 6, 8), np.float32)
    noise = []
    for seed in (0, 1, 0):
        start = len(sessions["flow_net"].calls)
        speak(prompt, "Hello.", seed)
        noise.append(sessions["flow_net"].calls[start]["x"])
    calls = [f for f in sessions["flow_main"].calls if f["text_embeddings"].shape[1] == 7]
    assert len(calls) == 1
    assert not np.array_equal(noise[0], noise[1])
    np.testing.assert_array_equal(noise[0], noise[2])


def test_pocket_allows_the_last_consonant_to_finish_without_a_bundle_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(
        pockettts, "_bundle", lambda _dir, _prec: replace(bundle, recommended_eos_frames=None)
    )
    tts = pockettts.PocketTTS(tmp_path, np.ones((1, 6, 8), np.float32))
    tts.synthesize("Hello world! Hello world! Hello world!")
    assert sessions["mimi_dec"].calls[0]["latent"].shape[1] >= 6


def test_pocket_candidate_search_judges_the_saved_precision_on_multiple_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    audio = np.sin(np.arange(48000, dtype=np.float32) * 0.05)
    clips = [Clip(tmp_path / f"{i}.wav", audio, 24000) for i in range(3)]
    seen: list[tuple[np.ndarray, int]] = []
    emb = np.full((1, 3, 8), 0.123456, np.float32)

    def speak(prompt: np.ndarray, line: str, seed: int) -> np.ndarray:
        if line in DEV_VAL_LINES:
            seen.append((prompt, seed))
        return audio

    class Matcher:
        @staticmethod
        def together(_sounds: object) -> np.ndarray:
            return np.ones(1)

    m = Matcher()
    fake = SimpleNamespace(match=[m, m], referee=m, natural=lambda _: 4.0)
    enc = SimpleNamespace(voice=lambda subset, **_kw: (emb, subset))
    monkeypatch.setattr(pocket, "pocket_speaker", lambda *_a, **_kw: speak)
    monkeypatch.setattr(pocket, "_score_pocket_candidate", lambda *_: 1.0)
    pocket.pick_prompt(clips[:2], clips[2:], cast("Any", enc), cast("Any", fake), tmp_path)
    assert len({seed for _, seed in seen}) >= 2
    assert len(seen) == len({seed for _, seed in seen}) * len(DEV_VAL_LINES)
    for prompt, _ in seen:
        np.testing.assert_array_equal(prompt, emb.astype(np.float16).astype(np.float32))


@pytest.mark.parametrize("prefix", [0, 3])
def test_prompt_budget_ends_inside_nearby_pause(tmp_path: Path, prefix: int) -> None:
    rate = pockettts.SAMPLE_RATE
    sound = np.concatenate(
        [
            np.full(rate * 4, 0.2, np.float32),
            np.zeros(rate // 10, np.float32),
            np.full(rate * 2, 0.3, np.float32),
        ]
    )
    clips = [Clip(tmp_path / "line.wav", sound, rate)]
    if prefix:
        clips.insert(0, Clip(tmp_path / "first.wav", sound[: prefix * rate], rate))
    prompt, used = PocketEncoder.build_prompt(clips, max_s=prefix + 5)
    assert 4.02 <= used[-1].seconds <= 4.08
    assert np.max(prompt) <= 0.21


def test_reference_tone_restores_presence_without_turning_up_the_voice() -> None:
    def two_bands(rate: int, high: float) -> np.ndarray:
        t = np.arange(rate * 2) / rate
        return (0.2 * np.sin(t * 1256.64) + high * np.sin(t * 18849.56)).astype(np.float32)

    ref = spectrum(two_bands(48000, 0.20), 48000)
    dull = two_bands(24000, 0.06)
    original = spectrum(dull, 24000)
    tone = Tone.fit([ref], [original], None)
    assert max(abs(x) for x in tone.bands) <= 5
    fixed = tone.apply(dull)
    assert fixed.shape == dull.shape
    assert np.mean(fixed**2) == pytest.approx(np.mean(dull**2), rel=0.001)
    assert spectrum(fixed, 24000)[8] > original[8] + 1.0


def test_pocket_pause_limit_preserves_short_gaps_and_both_ends() -> None:
    voice = np.full(24000, 0.1, np.float32)
    edge = np.zeros(12000, np.float32)
    short = np.concatenate([edge, voice, edge[:2400], voice, edge])
    tone = Tone((), 220)
    np.testing.assert_array_equal(tone.apply(short), short)
    long = np.concatenate([edge, voice, edge, voice, edge])
    actual = tone.apply(long)
    assert len(actual) == len(long) - len(edge) + 5280
    np.testing.assert_array_equal(actual[:36000], long[:36000])
    np.testing.assert_array_equal(actual[-36000:], long[-36000:])
    np.testing.assert_array_equal(Tone().apply(long), long)


@pytest.mark.parametrize(
    "metadata", [{"tone_db": [0.0]}, {"tone_db": [float("nan")] * 13}, {"pause_ms": 0}]
)
def test_invalid_voice_tuning_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]
) -> None:
    bundle, _ = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    path = tmp_path / "bad-tone.npz"
    pockettts.save_voice_npz(path, np.ones((1, 6, 8), dtype=np.float32), metadata)
    with pytest.raises(ValueError, match=r"tone_db|pause_ms"):
        pockettts.PocketTTS(tmp_path, path)


def test_saved_tone_matches_the_clone_evaluation_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, sessions = _fake_bundle(tmp_path)
    monkeypatch.setattr(pockettts, "_bundle", lambda _dir, _prec: bundle)
    t = np.arange(12000) / 24000
    vowel = (0.25 * np.sin(1000 * t) + 0.1 * np.sin(19000 * t)).astype(np.float32)
    wave = np.concatenate([vowel, np.zeros(14400, np.float32), vowel])
    sessions["mimi_dec"].handler = lambda feed: [wave.copy(), feed["mimi_0"]]
    path = tmp_path / "tuned.npz"
    meta = {"tone_db": [-2.0] * 6 + [3.0] * 7, "pause_ms": 240, "gain_db": -1.5}
    emb = np.ones((1, 6, 8), np.float32)
    pockettts.save_voice_npz(path, emb, meta)
    live = pockettts.PocketTTS(tmp_path, path).synthesize("Hello.", seed=7)
    assert len(live) == 24000 + 5760
    offline = pocket_speaker(tmp_path, gain_db=-1.5, tone=Tone.read(meta))
    np.testing.assert_array_equal(offline(emb, "Hello.", 7), live.astype(np.float32) / 32768)


def test_tone_rejects_insufficient_bandwidth_and_silence() -> None:
    with pytest.raises(ValueError, match="24 kHz"):
        spectrum(np.ones(16000, np.float32), 16000)
    with pytest.raises(ValueError, match="no speech energy"):
        spectrum(np.zeros(48000, np.float32), 48000)

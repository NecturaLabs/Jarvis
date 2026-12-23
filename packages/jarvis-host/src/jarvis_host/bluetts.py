# ruff: file-ignore[ambiguous-unicode-character-string] - IPA symbols and punctuation normalization
"""BlueTTS v3 text to speech on ONNX Runtime, with RenikudPlus for Hebrew and espeak-ng for Latin.

BlueV3 (`notmax123/BlueV3-onnx`) is a 44.1 kHz flow-matching TTS model (MIT code and flow weights;
`vocoder.onnx` is fine-tuned from Supertonic-3 under BigScience OpenRAIL-M; voice JSONs are
CC-BY-4.0). Hebrew text is phonemized lazily by RenikudPlus (`model_int8.onnx`, Apache-2.0) via
the vendored MIT `renikud_onnx.py`; English, Spanish, German and Italian use the espeak-ng library
that comes with `piper-tts`.
"""

import functools
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import numpy as np
import onnxruntime as ort

from jarvis.contract import TEXTS
from jarvis_host import espeak, voices
from jarvis_host.pcm import joined, nothing, to_int16

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from numpy.typing import NDArray

SAMPLE_RATE = 44100
MAX_TOKENS = 300
PEAK_LIMIT = 0.95
DEFAULT_STEPS = 8
DEFAULT_CFG = 4.0

# Files expected inside `<data_dir>/voices/bluetts/`.
MODEL_FILES: tuple[str, ...] = (
    "duration_predictor_style.onnx",
    "text_encoder.onnx",
    "vector_estimator.int8.onnx",
    "vocoder.onnx",
    "stats.npz",
    "uncond.npz",
    "vocab.json",
    "tts.json",
    "renikud_int8.onnx",
)

_HEBREW = re.compile(r"[\u0590-\u05ff]")
_LANG_SWITCH = re.compile(r"\([^)]+\)")
_HAPPY_I = re.compile(r"(?<![aeɔ])ɪ(?=(?:[\s.,!?;:\"'()\-]|$))")
_SWAY_VEL_STEPS = 100.0
_MIN_CFG_SCHEDULE = 2
_MAX_CFG_SCHEDULE = 64
_SWAY_EPS = 1e-6
_LATIN_WORD = (
    r"\d*[A-Za-z\u00c0-\u024f][A-Za-z\u00c0-\u024f\d]*(?:['’.\-][A-Za-z\u00c0-\u024f\d]+)*"
)
_LATIN_RUN = re.compile(rf"{_LATIN_WORD}(?:\s+(?:{_LATIN_WORD}|\d+(?:[.,]\d+)*))*")
_CAPS_TAIL = re.compile(r"(?<=[a-z])(?=[A-Z]{2,}(?![A-Za-z]))")
_TERMINAL = re.compile(r"[.!?;:,'\"')\]}]$")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CLAUSE_SPLIT = re.compile(r"(?<=[,;:])\s+")
_AFFRICATES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"t͡s|ts(?=[^\w]|$)", re.IGNORECASE), "ʦ"),
    (re.compile(r"t͡ʃ|tʃ", re.IGNORECASE), "ʧ"),
    (re.compile(r"d͡ʒ|dʒ", re.IGNORECASE), "ʤ"),
    (re.compile(r"d͡z|dz", re.IGNORECASE), "ʣ"),
)
_REPLACE: dict[str, str] = {
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "´": "'",
    "`": "'",
    "–": "-",
    "‑": "-",
    "—": "-",
    "_": " ",
    "[": " ",
    "]": " ",
    "|": " ",
    "^": " ",
    "$": " ",
}
_ESPEAK_LANG: dict[str, str] = {
    "en": "en-us",
    "es": "es",
    "de": "de",
    "it": "it",
}


class _Inference(Protocol):
    def run(self, outputs: None, feed: dict[str, Any], /) -> Sequence[object]: ...


class _Phonemizer(Protocol):
    def phonemize(self, text: str, *, speaker: int = 0) -> str: ...


@dataclass(frozen=True, slots=True)
class BlueTtsBundle:
    """Loaded BlueTTS v3 ONNX sessions and inference parameters."""

    dp: _Inference
    text_enc: _Inference
    vector_est: _Inference
    vocoder: _Inference
    vf_has_cfg: bool
    vocoder_in_channels: int
    char_to_id: dict[str, int]
    sample_rate: int
    base_chunk: int
    compress: int
    ldim: int
    total_step: int
    cfg_scale: float
    trim_edges: bool
    max_tokens: int
    mean: NDArray[np.float32]
    std: NDArray[np.float32]
    norm_scale: float
    u_text: NDArray[np.float32]
    u_ref: NDArray[np.float32]


@functools.cache
def _bundle(model_dir: str) -> BlueTtsBundle:
    """Load the four BlueV3 ONNX graphs and metadata once per process."""
    from pathlib import Path  # ruff: ignore[import-outside-top-level] - only on first load

    from jarvis_host.kokoro import session_options

    base = Path(model_dir)
    opts = session_options()
    providers = ["CPUExecutionProvider"]

    def _open(name: str) -> ort.InferenceSession:
        return ort.InferenceSession(str(base / name), sess_options=opts, providers=providers)

    vf_name = (
        "vector_estimator.onnx"
        if (base / "vector_estimator.onnx").is_file()
        else "vector_estimator.int8.onnx"
    )
    vf = _open(vf_name)
    voc = _open("vocoder.onnx")
    tts_cfg = cast("dict[str, Any]", json.loads((base / "tts.json").read_text(encoding="utf-8")))
    vocab_raw = cast(
        "dict[str, Any]", json.loads((base / "vocab.json").read_text(encoding="utf-8"))
    )
    rel_inf = cast("dict[str, Any]", tts_cfg.get("blue_release", {}).get("inference", {}))
    stats = np.load(base / "stats.npz")
    uncond = np.load(base / "uncond.npz")
    voc_shape = voc.get_inputs()[0].shape
    return BlueTtsBundle(
        dp=_open("duration_predictor_style.onnx"),
        text_enc=_open("text_encoder.onnx"),
        vector_est=vf,
        vocoder=voc,
        vf_has_cfg="cfg_scale" in {item.name for item in vf.get_inputs()},
        vocoder_in_channels=(
            int(voc_shape[1]) if len(voc_shape) > 1 and isinstance(voc_shape[1], int) else 0
        ),
        char_to_id=cast("dict[str, int]", vocab_raw.get("char_to_id", vocab_raw)),
        sample_rate=int(tts_cfg["ae"]["sample_rate"]),
        base_chunk=int(tts_cfg["ae"]["base_chunk_size"]),
        compress=int(tts_cfg["ttl"]["chunk_compress_factor"]),
        ldim=int(tts_cfg["ttl"]["latent_dim"]),
        total_step=int(rel_inf.get("total_step", DEFAULT_STEPS)),
        cfg_scale=float(rel_inf.get("cfg_scale", DEFAULT_CFG)),
        trim_edges=bool(rel_inf.get("trim_edges", False)),
        max_tokens=int(rel_inf.get("max_chunk_tokens", MAX_TOKENS)),
        mean=np.asarray(stats["mean"], dtype=np.float32),
        std=np.asarray(stats["std"], dtype=np.float32),
        norm_scale=(
            float(np.asarray(stats["normalizer_scale"]).reshape(-1)[0])
            if "normalizer_scale" in stats
            else 1.0
        ),
        u_text=np.asarray(uncond["u_text"], dtype=np.float32),
        u_ref=np.asarray(uncond["u_ref"], dtype=np.float32),
    )


@functools.cache
def _renikud(model_path: str) -> _Phonemizer:
    """Load the RenikudPlus Hebrew G2P model lazily once per process."""
    from jarvis_host.kokoro import session_options
    from jarvis_host.vendor.renikud_onnx import (  # ruff: ignore[import-outside-top-level] - loaded only for Hebrew
        G2P,
    )

    return cast("_Phonemizer", G2P(model_path, sess_options=session_options()))


def _espeak_ipa(text: str, lang: str, *, espeak_voice: str = "") -> str:
    voice = espeak_voice if (lang == "en" and espeak_voice) else _ESPEAK_LANG.get(lang, "en-us")
    spoken = espeak.letter_a(text) if voice.startswith("en") else text
    parts: list[str] = []
    for phonemes, terminator, _eos in espeak.clauses(spoken, voice):
        cleaned = _LANG_SWITCH.sub("", phonemes)
        parts.append(cleaned + terminator)
    ipa = " ".join(parts).strip()
    if voice.startswith("en"):
        # espeak-ng attaches trailing palatalization (ʲ) not present in BlueV3's training G2P.
        ipa = ipa.replace("ʲ", "")
        if voice == "en-gb-x-rp":
            # Modern RP uses /i/ for unstressed word-final happy-vowels (not diphthongs),
            # and BlueV3's English training G2P uses schwa where espeak-ng RP emits open-mid /a/.
            ipa = _HAPPY_I.sub("i", ipa).replace("ɐ", "ə")
    return ipa


def normalize_ipa(ipa: str, lang: str) -> str:
    """Normalize G2P output to the symbol set BlueV3 was trained on."""
    text = unicodedata.normalize("NFD", ipa.strip())
    for old, new in _REPLACE.items():
        text = text.replace(old, new)
    if lang == "he":
        text = text.replace("r", "ʁ").replace("g", "ɡ")
    for pattern, ligature in _AFFRICATES:
        text = pattern.sub(ligature, text)
    if lang in {"he", "en"}:
        text = text.replace("ʦ", "ts")
    text = re.sub(r"\s+", " ", text).strip()
    if text and not _TERMINAL.search(text):
        text += "."
    return text


def encode_ipa(ipa: str, lang: str, char_to_id: dict[str, int]) -> list[int]:
    """Encode normalized IPA wrapped in `<lang>...</lang>` ids."""
    text = normalize_ipa(ipa, lang)
    if not text:
        return []
    ids = [char_to_id.get(ch, 0) for ch in text]
    code = [char_to_id[ch] for ch in lang if ch in char_to_id]
    head = [char_to_id["<"], *code, char_to_id[">"]]
    tail = [char_to_id["<"], char_to_id["/"], *code, char_to_id[">"]]
    return head + ids + tail


def chunk_text(text: str, limit: int) -> list[str]:
    """Split `text` into chunks short enough to fit in `limit` phoneme ids."""
    # Reserve headroom for <he>...</he> tags and IPA expansion (~1.5x Hebrew chars).
    char_budget = max(40, int(limit * 0.55))
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text.strip()) if s.strip()]
    out: list[str] = []
    for sentence in sentences:
        if len(sentence) <= char_budget:
            if out and len(out[-1]) + 1 + len(sentence) <= char_budget:
                out[-1] = f"{out[-1]} {sentence}"
            else:
                out.append(sentence)
            continue
        for clause in _CLAUSE_SPLIT.split(sentence):
            piece = clause.strip()
            while len(piece) > char_budget:
                cut = piece.rfind(" ", 1, char_budget + 1)
                if cut < 0:
                    cut = char_budget
                out.append(piece[:cut].strip())
                piece = piece[cut:].strip()
            if piece:
                out.append(piece)
    return out


def _voice_file(model_dir: Path, voice: str) -> dict[str, Any]:
    path = model_dir / "voices" / f"{voice}.json"
    if not path.is_file():
        msg = f"unknown BlueTTS voice {voice!r} (no file at {path})"
        raise ValueError(msg)
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))


def _parse_style_array(style_data: dict[str, Any], key: str) -> NDArray[np.float32]:
    part = style_data.get(key)
    if not isinstance(part, dict) or "data" not in part or "dims" not in part:
        msg = f"malformed BlueTTS voice JSON: missing {key}"
        raise ValueError(msg)
    try:
        return np.asarray(part["data"], dtype=np.float32).reshape(part["dims"])
    except (TypeError, ValueError) as exc:
        msg = f"malformed BlueTTS voice JSON: invalid {key}"
        raise ValueError(msg) from exc


def _bounded_float(value: object, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"malformed BlueTTS voice JSON: {name} must be a number"
        raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - malformed JSON is ValueError
    result = float(value)
    if not math.isfinite(result) or not low <= result <= high:
        msg = f"malformed BlueTTS voice JSON: {name} out of range [{low}, {high}]"
        raise ValueError(msg)
    return result


def _bounded_int(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"malformed BlueTTS voice JSON: {TEXTS['argument']['whole'].format(name=name)}"
        raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - malformed JSON is ValueError
    if not low <= value <= high:
        msg = f"malformed BlueTTS voice JSON: {name} out of range [{low}, {high}]"
        raise ValueError(msg)
    return value


def _bounded_schedule(value: object, name: str) -> tuple[float, ...]:
    if not isinstance(value, (list, tuple)) or not (
        _MIN_CFG_SCHEDULE <= len(value) <= _MAX_CFG_SCHEDULE
    ):
        msg = f"malformed BlueTTS voice JSON: {name} must be a list of 2 to 64 numbers"
        raise ValueError(msg)
    return tuple(_bounded_float(item, f"{name}[{i}]", 0.0, 20.0) for i, item in enumerate(value))


def _resolve_cfg_schedule(
    schedule: Sequence[float] | None, fallback: float, total_step: int
) -> list[float]:
    if not schedule:
        return [fallback] * total_step
    if len(schedule) == total_step:
        return list(schedule)
    src = np.linspace(0.0, 1.0, len(schedule))
    dst = np.linspace(0.0, 1.0, total_step)
    return [float(x) for x in np.interp(dst, src, schedule)]


def _sway_grid(total_step: int, sway: float) -> NDArray[np.float64]:
    u = np.linspace(0.0, 1.0, total_step + 1)
    ts = u + sway * (np.cos(0.5 * np.pi * u) - 1.0 + u)
    ts[0], ts[-1] = 0.0, 1.0
    return ts


class BlueTTS:
    """One BlueV3 voice; `synthesize` returns int16 PCM at 44.1 kHz."""

    def __init__(  # ruff: ignore[too-many-parameters] - voice options and per-voice overrides
        self,
        model_dir: Path,
        voice: str | Path | dict[str, Any],
        *,
        speed: float = 1.0,
        language: Callable[[], str] = str,
        seed: int | None = None,
        espeak_voice: str = "",
        gain_db: float | None = None,
        steps: int | None = None,
        cfg_scale: float | None = None,
        cfg_schedule: Sequence[float] | None = None,
        sway: float | None = None,
    ) -> None:
        """Load the shared BlueV3 ONNX bundle and `voice` style JSON from `model_dir`.

        `voice` is the name of a file under `model_dir / "voices"`, an absolute `Path` to a local
        voice JSON, or the parsed content of a voice file. With a `seed` the same text always
        sounds the same.

        Raises:
            ValueError: The named or pathed voice JSON file does not exist or is malformed.
        """
        super().__init__()
        if isinstance(voice, dict):
            style_data, name = voice, ""
        elif isinstance(voice, Path):
            if not voice.is_file():
                msg = f"unknown BlueTTS voice file {voice}"
                raise ValueError(msg)
            raw = json.loads(voice.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                msg = f"malformed BlueTTS voice JSON at {voice}"
                raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - malformed JSON is ValueError
            style_data, name = cast("dict[str, Any]", raw), ""
        else:
            style_data, name = _voice_file(model_dir, voice), voice
        self._seed = seed
        self._bundle = _bundle(str(model_dir))
        self._renikud_path = str(model_dir / "renikud_int8.onnx")
        self._ttl = _parse_style_array(style_data, "style_ttl")
        self._dp = _parse_style_array(style_data, "style_dp")
        raw_speed = style_data.get("speed_scale")
        self._speed_scale = (
            {
                k: _bounded_float(v, f"speed_scale.{k}", 0.1, 4.0)
                for k, v in raw_speed.items()
                if isinstance(k, str)
            }
            if isinstance(raw_speed, dict)
            else {}
        )
        raw_espeak = style_data.get("espeak_voice")
        self._espeak_voice = espeak_voice or (raw_espeak if isinstance(raw_espeak, str) else "")
        raw_steps = steps if steps is not None else style_data.get("total_step")
        self._steps = (
            _bounded_int(raw_steps, "total_step", 1, 64) if raw_steps is not None else None
        )
        raw_cfg = cfg_scale if cfg_scale is not None else style_data.get("cfg_scale")
        self._cfg_scale = (
            _bounded_float(raw_cfg, "cfg_scale", 0.0, 20.0) if raw_cfg is not None else None
        )
        raw_sched = cfg_schedule if cfg_schedule is not None else style_data.get("cfg_schedule")
        self._cfg_schedule = (
            _bounded_schedule(raw_sched, "cfg_schedule") if raw_sched is not None else None
        )
        raw_sway = sway if sway is not None else style_data.get("sway")
        self._sway = _bounded_float(raw_sway, "sway", -0.9, 0.9) if raw_sway is not None else 0.0
        self._speed = speed
        self._language = language
        if gain_db is not None:
            self._gain = 10 ** (_bounded_float(gain_db, "gain_db", -24.0, 18.0) / 20)
        elif name:
            self._gain = voices.gain(voices.BLUETTS + name)
        elif style_data.get("gain_db") is not None:
            self._gain = 10 ** (_bounded_float(style_data["gain_db"], "gain_db", -24.0, 18.0) / 20)
        else:
            self._gain = 1.0
        found = voices.find(voices.BLUETTS + name) if name else None
        raw_gender = style_data.get("gender")
        gender = found.gender if found else (raw_gender if isinstance(raw_gender, str) else "")
        self._speaker_hint = 1 if gender == "male" else 2

    def _phonemize_hebrew(self, text: str) -> str:
        g2p = _renikud(self._renikud_path)
        parts: list[str] = []
        pos = 0
        for match in _LATIN_RUN.finditer(text):
            before = text[pos : match.start()]
            if before.strip():
                parts.append(g2p.phonemize(before, speaker=self._speaker_hint))
            latin = _CAPS_TAIL.sub(" ", match.group(0))
            parts.append(_espeak_ipa(latin, "en", espeak_voice=self._espeak_voice))
            pos = match.end()
        tail = text[pos:]
        if tail.strip():
            parts.append(g2p.phonemize(tail, speaker=self._speaker_hint))
        return " ".join(p for p in parts if p).strip()

    def _lang_for(self, chunk: str) -> str:
        if _HEBREW.search(chunk):
            return "he"
        chosen = self._language()
        return chosen if chosen in _ESPEAK_LANG else "en"

    def _sample_sway(
        self,
        xt: NDArray[np.float32],
        text_emb: NDArray[np.float32],
        text_mask: NDArray[np.float32],
        latent_mask: NDArray[np.float32],
        cfgs: Sequence[float],
    ) -> NDArray[np.float32]:
        ts = _sway_grid(len(cfgs), self._sway)
        vel_steps = np.array([_SWAY_VEL_STEPS], dtype=np.float32)
        for step, step_cfg in enumerate(cfgs):
            dt = float(ts[step + 1] - ts[step])
            pred = np.asarray(
                self._bundle.vector_est.run(
                    None,
                    {
                        "noisy_latent": xt,
                        "text_emb": text_emb,
                        "style_ttl": self._ttl,
                        "text_mask": text_mask,
                        "latent_mask": latent_mask,
                        "current_step": np.array(
                            [float(ts[step]) * _SWAY_VEL_STEPS], dtype=np.float32
                        ),
                        "total_step": vel_steps,
                        "cfg_scale": np.array([step_cfg], dtype=np.float32),
                    },
                )[0],
                dtype=np.float32,
            )
            xt += np.float32(dt * _SWAY_VEL_STEPS) * (pred - xt)
        return xt

    def _sample_flow(
        self,
        text_emb: NDArray[np.float32],
        text_mask: NDArray[np.float32],
        latent_len: int,
    ) -> NDArray[np.float32]:
        b = self._bundle
        xt = (
            np.random.default_rng(self._seed)
            .standard_normal((1, b.ldim * b.compress, latent_len))
            .astype(np.float32)
        )
        latent_mask = np.ones((1, 1, latent_len), dtype=np.float32)
        total_step = int(self._steps) if self._steps is not None else b.total_step
        cfg_scale = float(self._cfg_scale) if self._cfg_scale is not None else b.cfg_scale
        cfgs = _resolve_cfg_schedule(self._cfg_schedule, cfg_scale, total_step)
        if b.vf_has_cfg and abs(self._sway) > _SWAY_EPS:
            return self._sample_sway(xt, text_emb, text_mask, latent_mask, cfgs)
        total_step_np = np.array([total_step], dtype=np.float32)
        u_mask = np.ones((1, 1, 1), dtype=np.float32)
        for step, step_cfg in enumerate(cfgs):
            cur = np.array([step], dtype=np.float32)
            cond: dict[str, Any] = {
                "noisy_latent": xt,
                "text_emb": text_emb,
                "style_ttl": self._ttl,
                "text_mask": text_mask,
                "latent_mask": latent_mask,
                "current_step": cur,
                "total_step": total_step_np,
            }
            if b.vf_has_cfg:
                cond["cfg_scale"] = np.array([step_cfg], dtype=np.float32)
                xt = np.asarray(b.vector_est.run(None, cond)[0], dtype=np.float32)
            else:
                v_cond = np.asarray(b.vector_est.run(None, cond)[0], dtype=np.float32)
                v_uncond = np.asarray(
                    b.vector_est.run(
                        None,
                        {
                            "noisy_latent": xt,
                            "text_emb": b.u_text,
                            "style_ttl": b.u_ref,
                            "text_mask": u_mask,
                            "latent_mask": latent_mask,
                            "current_step": cur,
                            "total_step": total_step_np,
                        },
                    )[0],
                    dtype=np.float32,
                )
                xt = v_uncond + step_cfg * (v_cond - v_uncond)
        return xt

    def _synthesize_chunk(self, chunk: str) -> NDArray[np.float32]:
        b = self._bundle
        lang = self._lang_for(chunk)
        ipa = (
            self._phonemize_hebrew(chunk)
            if lang == "he"
            else _espeak_ipa(chunk, lang, espeak_voice=self._espeak_voice)
        )
        ids = encode_ipa(ipa, lang, b.char_to_id)
        if not ids:
            return np.zeros(0, dtype=np.float32)
        if len(ids) > b.max_tokens:
            ids = ids[: b.max_tokens - 5] + ids[-5:]
        text_ids = np.array([ids], dtype=np.int64)
        text_mask = np.ones((1, 1, text_ids.shape[1]), dtype=np.float32)
        dur = np.asarray(
            b.dp.run(None, {"text_ids": text_ids, "style_dp": self._dp, "text_mask": text_mask})[0],
            dtype=np.float32,
        ).reshape(-1)
        dur /= max(float(self._speed_scale.get(lang, 1.0)) * self._speed, 0.1)
        text_emb = np.asarray(
            b.text_enc.run(
                None, {"text_ids": text_ids, "style_ttl": self._ttl, "text_mask": text_mask}
            )[0],
            dtype=np.float32,
        )
        chunk_size = b.base_chunk * b.compress
        latent_len = max(1, math.ceil(float(dur[0]) * b.sample_rate / chunk_size))
        xt = self._sample_flow(text_emb, text_mask, latent_len)
        if b.vocoder_in_channels == b.ldim:
            z = (xt / b.norm_scale) * b.std + b.mean
            z = (
                z.reshape(1, b.ldim, b.compress, latent_len)
                .transpose(0, 1, 3, 2)
                .reshape(1, b.ldim, latent_len * b.compress)
            )
        else:
            z = xt
        wav = np.asarray(b.vocoder.run(None, {"latent": z})[0], dtype=np.float32).reshape(-1)
        if b.trim_edges and wav.size > 2 * chunk_size:
            wav = wav[chunk_size:-chunk_size]
        peak = float(np.abs(wav).max()) if wav.size else 0.0
        if peak > PEAK_LIMIT:
            wav *= PEAK_LIMIT / peak
        return wav

    def pieces(
        self, text: str, between: Callable[[], object] = nothing
    ) -> Iterator[NDArray[np.int16]]:
        """Yield `text` chunk by chunk as int16 PCM at SAMPLE_RATE, each once it is made.

        `between` is called before each chunk: what it raises ends the speaking there.
        """
        gap = np.zeros(int(self._bundle.sample_rate * 0.12), dtype=np.float32)
        fade_n = int(self._bundle.sample_rate * 0.006)
        for chunk in chunk_text(text, self._bundle.max_tokens):
            between()
            wav = self._synthesize_chunk(chunk)
            if wav.size:
                if fade_n > 1 and wav.size > 2 * fade_n:
                    wav = wav.copy()
                    ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))
                    wav[:fade_n] *= ramp
                    wav[-fade_n:] *= ramp[::-1]
                yield to_int16(np.clip(np.concatenate((wav, gap)) * self._gain, -1.0, 1.0))

    def synthesize(self, text: str) -> NDArray[np.int16]:
        """Return `text` spoken as int16 PCM at SAMPLE_RATE."""
        return joined(self.pieces(text))

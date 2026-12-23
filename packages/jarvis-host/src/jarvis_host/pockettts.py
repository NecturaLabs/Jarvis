"""Pocket TTS text to speech on ONNX Runtime (Kyutai 100M Flow-LM + Mimi 24 kHz codec).

Runs entirely on CPU with ONNX Runtime, NumPy and Python's standard library (zero PyTorch or
SentencePiece native dependency). Weights are Kyutai's CC-BY-4.0 `english_2026-04` release
exported to ONNX (`KevinAHM/pocket-tts-onnx`).

Cloned voices are stored as compact `.npz` files containing pre-encoded Mimi `voice_embeddings`
(`float16`, shape `(1, T, 1024)`) plus validated inference settings (`temperature`, `lsd_steps`,
`precision`, `gain_db`). On load, the voice prompt is prefilled once into the transformer KV cache
and reused for each sentence.
"""

from __future__ import annotations

import functools
import io
import json
import math
import re
import struct
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import numpy as np
import onnxruntime as ort

from jarvis.contract import TEXTS
from jarvis.files import write_atomic_bytes
from jarvis.sentences import split_sentences
from jarvis_host.pcm import nothing, to_int16
from jarvis_host.pocket_tone import Tone

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from numpy.typing import NDArray

SAMPLE_RATE = 24000
PEAK_LIMIT = 0.95
DEFAULT_TEMPERATURE = 0.50
DEFAULT_LSD_STEPS = 6
DEFAULT_PRECISION = "mixed"
VALID_PRECISIONS: frozenset[str] = frozenset({"mixed", "int8", "fp32"})
_TOKENS_PER_SECOND_ESTIMATE = 3.0
_GEN_SECONDS_PADDING = 2.0
_EOS_LOGIT_THRESHOLD = -4.0
_DEFAULT_EOS_FRAMES = 5  # 400 ms for the last consonant and decoder tail
_LEAD_S = 0.060
_TAIL_S = 0.160
_ACTIVITY_POWER = 10 ** (-55 / 10)
_PERCENT = re.compile(r"(?<=\d)\s*%")
_CLAUSE = re.compile(r"(?<=[,;:])\s+")
_SHORT_PAD_WORDS = 5
_FADE_MS = 6.0
_GAP_S = 0.08
_PROTO_VARINT = 0
_PROTO_64BIT = 1
_PROTO_BYTES = 2
_PROTO_32BIT = 5
_SP_PIECE_NORMAL = 1
_SP_PIECE_USER_DEFINED = 4
_SP_PIECE_BYTE = 6
_SP_BYTE_LEN = 6
_SP_FIELD_PIECES = 1
_SP_FIELD_TRAINER = 2
_SP_PIECE_TEXT = 1
_SP_PIECE_SCORE = 2
_SP_PIECE_TYPE = 3
_SP_TRAINER_UNK_ID = 40
_VITERBI_FLOOR = -1e29
_BYTE_FALLBACK = -2
_VOICE_EMB_NDIM = 3

# Core ONNX bundle files expected inside `<data_dir>/voices/pockettts/`.
MODEL_FILES: tuple[str, ...] = (
    "bundle.json",
    "bos_before_voice.npy",
    "tokenizer.model",
    "text_conditioner.onnx",
    "flow_lm_main_int8.onnx",
    "flow_lm_flow.onnx",
    "mimi_decoder.onnx",
)


class _Inference(Protocol):
    def run(self, outputs: None, feed: dict[str, Any], /) -> Sequence[object]: ...


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val, shift = 0, 0
    while True:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7


def _read_proto_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    pos = 0
    fields: list[tuple[int, int, int | bytes]] = []
    while pos < len(buf):
        tag, pos = _read_varint(buf, pos)
        field_no, wire = tag >> 3, tag & 7
        if wire == _PROTO_VARINT:
            val, pos = _read_varint(buf, pos)
            fields.append((field_no, wire, val))
        elif wire == _PROTO_64BIT:
            fields.append((field_no, wire, buf[pos : pos + 8]))
            pos += 8
        elif wire == _PROTO_BYTES:
            size, pos = _read_varint(buf, pos)
            fields.append((field_no, wire, buf[pos : pos + size]))
            pos += size
        elif wire == _PROTO_32BIT:
            fields.append((field_no, wire, buf[pos : pos + 4]))
            pos += 4
        else:
            msg = f"unsupported protobuf wire type {wire} in SentencePiece model"
            raise ValueError(msg)
    return fields


class UnigramTokenizer:
    """Pure-Python SentencePiece Unigram Viterbi tokenizer matching `sentencepiece` bit-for-bit."""

    def __init__(self, model_path: Path) -> None:
        """Load SentencePiece Unigram pieces and scores from `model_path`."""
        super().__init__()
        pieces, unk_id = self._parse(model_path.read_bytes())
        self._pieces = pieces
        self._unk_id = unk_id
        self._vocab: dict[str, tuple[int, float]] = {}
        self._byte_ids: dict[int, int] = {}
        self._max_len = 0
        min_score = 0.0
        for idx, (piece, score, ptype) in enumerate(pieces):
            if (
                ptype == _SP_PIECE_BYTE
                and len(piece) == _SP_BYTE_LEN
                and piece.startswith("<0x")
                and piece.endswith(">")
            ):
                self._byte_ids[int(piece[3:5], 16)] = idx
            elif ptype in {_SP_PIECE_NORMAL, _SP_PIECE_USER_DEFINED}:
                self._vocab[piece] = (idx, score)
                self._max_len = max(self._max_len, len(piece))
                min_score = min(min_score, score)
        self._unk_penalty = min_score - 10.0

    @staticmethod
    def _parse_piece(raw: bytes) -> tuple[str, float, int]:
        piece, score, ptype = "", 0.0, _SP_PIECE_NORMAL
        for pfn, pwt, pval in _read_proto_fields(raw):
            if pfn == _SP_PIECE_TEXT and pwt == _PROTO_BYTES and isinstance(pval, bytes):
                piece = pval.decode("utf-8")
            elif pfn == _SP_PIECE_SCORE and pwt == _PROTO_32BIT and isinstance(pval, bytes):
                score = float(struct.unpack("<f", pval)[0])
            elif pfn == _SP_PIECE_TYPE and pwt == _PROTO_VARINT and isinstance(pval, int):
                ptype = pval
        return piece, score, ptype

    @classmethod
    def _parse(cls, data: bytes) -> tuple[list[tuple[str, float, int]], int]:
        pieces: list[tuple[str, float, int]] = []
        unk_id = 0
        for field_no, wire, val in _read_proto_fields(data):
            if field_no == _SP_FIELD_PIECES and wire == _PROTO_BYTES and isinstance(val, bytes):
                pieces.append(cls._parse_piece(val))
            elif field_no == _SP_FIELD_TRAINER and wire == _PROTO_BYTES and isinstance(val, bytes):
                for tfn, twt, tval in _read_proto_fields(val):
                    if tfn == _SP_TRAINER_UNK_ID and twt == _PROTO_VARINT and isinstance(tval, int):
                        unk_id = tval
        return pieces, unk_id

    def _backtrack(self, spaced: str, back: Sequence[tuple[int, int]]) -> list[int]:
        ids: list[int] = []
        pos = len(spaced)
        while pos > 0:
            prev, tid = back[pos]
            if tid == _BYTE_FALLBACK:
                ids.extend(
                    self._byte_ids.get(byte, self._unk_id)
                    for byte in reversed(spaced[prev:pos].encode("utf-8"))
                )
            else:
                ids.append(tid)
            pos = prev
        ids.reverse()
        return ids

    def encode(self, text: str) -> list[int]:
        """Encode `text` into SentencePiece token ids using exact Unigram Viterbi."""
        if not text:
            return []
        spaced = "\u2581" + unicodedata.normalize("NFKC", text).replace(" ", "\u2581")
        n = len(spaced)
        best = [-1e30] * (n + 1)
        back: list[tuple[int, int]] = [(-1, -1)] * (n + 1)
        best[0] = 0.0
        for i in range(n):
            if best[i] <= _VITERBI_FLOOR:
                continue
            matched = False
            for j in range(i + 1, min(n, i + self._max_len) + 1):
                entry = self._vocab.get(spaced[i:j])
                if entry is not None:
                    tid, sc = entry
                    if best[i] + sc > best[j]:
                        best[j] = best[i] + sc
                        back[j] = (i, tid)
                    matched = True
            if not matched and best[i] + self._unk_penalty > best[i + 1]:
                best[i + 1] = best[i] + self._unk_penalty
                back[i + 1] = (i, _BYTE_FALLBACK)
        return self._backtrack(spaced, back)

    def decode(self, ids: Sequence[int]) -> str:
        """Decode SentencePiece token ids back to UTF-8 text."""
        out = bytearray()
        for tid in ids:
            piece, _score, ptype = self._pieces[tid]
            if ptype == _SP_PIECE_BYTE and len(piece) == _SP_BYTE_LEN and piece.startswith("<0x"):
                out.append(int(piece[3:5], 16))
            elif ptype in {_SP_PIECE_NORMAL, _SP_PIECE_USER_DEFINED}:
                out.extend(piece.encode("utf-8"))
        return out.decode("utf-8", errors="replace").replace("\u2581", " ").removeprefix(" ")


@dataclass(frozen=True, slots=True)
class PocketTtsBundle:
    """Loaded Pocket TTS ONNX sessions, tokenizer, and bundle metadata."""

    text_cond: _Inference
    flow_main: _Inference
    flow_net: _Inference
    mimi_dec: _Inference
    tokenizer: UnigramTokenizer
    sample_rate: int
    frame_rate: float
    latent_dim: int
    conditioning_dim: int
    max_tokens_per_chunk: int
    pad_short: bool
    remove_semicolons: bool
    recommended_eos_frames: int | None
    insert_bos_before_voice: bool
    bos_before_voice: NDArray[np.float32] | None
    flow_state_manifest: tuple[dict[str, Any], ...]
    mimi_state_manifest: tuple[dict[str, Any], ...]


def _pick_onnx(base: Path, stem: str, precision: str) -> Path:
    if precision == "int8" or (precision == "mixed" and stem == "flow_lm_main"):
        quant = base / f"{stem}_int8.onnx"
        if quant.is_file():
            return quant
    fp32 = base / f"{stem}.onnx"
    if fp32.is_file():
        return fp32
    quant = base / f"{stem}_int8.onnx"
    if quant.is_file():
        return quant
    msg = f"missing Pocket TTS ONNX file {stem}.onnx in {base}"
    raise FileNotFoundError(msg)


@functools.cache
def _bundle(model_dir: str, precision: str) -> PocketTtsBundle:
    """Load the Pocket TTS ONNX bundle once per process and precision mode."""
    from jarvis_host.kokoro import session_options

    base = Path(model_dir)
    meta = cast("dict[str, Any]", json.loads((base / "bundle.json").read_text(encoding="utf-8")))
    opts = session_options()
    providers = ["CPUExecutionProvider"]

    def _open(path: Path) -> ort.InferenceSession:
        return ort.InferenceSession(str(path), sess_options=opts, providers=providers)

    bos_name = meta.get("bos_before_voice_file")
    bos = (
        np.asarray(np.load(base / str(bos_name)), dtype=np.float32)
        if isinstance(bos_name, str) and (base / bos_name).is_file()
        else None
    )
    rec_eos = meta.get("model_recommended_frames_after_eos")
    return PocketTtsBundle(
        text_cond=_open(base / "text_conditioner.onnx"),
        flow_main=_open(_pick_onnx(base, "flow_lm_main", precision)),
        flow_net=_open(_pick_onnx(base, "flow_lm_flow", precision)),
        mimi_dec=_open(_pick_onnx(base, "mimi_decoder", precision)),
        tokenizer=UnigramTokenizer(base / str(meta["tokenizer_file"])),
        sample_rate=int(meta["sample_rate"]),
        frame_rate=float(meta["frame_rate"]),
        latent_dim=int(meta["latent_dim"]),
        conditioning_dim=int(meta["conditioning_dim"]),
        max_tokens_per_chunk=int(meta.get("max_token_per_chunk", 50)),
        pad_short=bool(meta.get("pad_with_spaces_for_short_inputs", False)),
        remove_semicolons=bool(meta.get("remove_semicolons", False)),
        recommended_eos_frames=int(rec_eos) if rec_eos is not None else None,
        insert_bos_before_voice=bool(meta.get("insert_bos_before_voice", False)),
        bos_before_voice=bos,
        flow_state_manifest=tuple(meta["flow_lm_state_manifest"]),
        mimi_state_manifest=tuple(meta["mimi_state_manifest"]),
    )


def _numpy_dtype(name: str) -> type[np.generic]:
    return {
        "float32": np.float32,
        "float16": np.float16,
        "int64": np.int64,
        "bool": np.bool_,
    }[name]


def _init_state(manifest: Sequence[dict[str, Any]]) -> dict[str, NDArray[Any]]:
    state: dict[str, NDArray[Any]] = {}
    for entry in manifest:
        dtype = _numpy_dtype(str(entry["dtype"]))
        shape = list(entry["shape"])
        fill = str(entry["fill"])
        if fill == "nan":
            arr = np.full(shape, np.nan, dtype=dtype)
        elif fill == "ones":
            arr = np.ones(shape, dtype=dtype)
        else:
            arr = np.zeros(shape, dtype=dtype)
        state[str(entry["input_name"])] = arr
    return state


def _update_state(
    state: dict[str, NDArray[Any]],
    outputs: Sequence[object],
    manifest: Sequence[dict[str, Any]],
    offset: int,
) -> None:
    for entry in manifest:
        state[str(entry["input_name"])] = np.asarray(outputs[offset + int(entry["index"])])


def _bounded_float(value: object, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"malformed Pocket TTS voice file: {name} must be a number"
        raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - malformed file is ValueError
    result = float(value)
    if not math.isfinite(result) or not low <= result <= high:
        msg = f"malformed Pocket TTS voice file: {name} out of range [{low}, {high}]"
        raise ValueError(msg)
    return result


def _bounded_int(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"malformed Pocket TTS voice file: {TEXTS['argument']['whole'].format(name=name)}"
        raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - malformed file is ValueError
    if not low <= value <= high:
        msg = f"malformed Pocket TTS voice file: {name} out of range [{low}, {high}]"
        raise ValueError(msg)
    return value


def _read_npz_arrays(path: Path) -> tuple[NDArray[np.float32] | None, object]:
    with np.load(path, allow_pickle=False) as archive:
        if "voice_embeddings" not in archive:
            return None, "{}"
        emb = np.asarray(archive["voice_embeddings"], dtype=np.float32)
        raw_meta = archive["metadata"].item() if "metadata" in archive else "{}"
    return emb, raw_meta


def load_voice_npz(path: Path) -> tuple[NDArray[np.float32], dict[str, Any]]:
    """Load pre-encoded Pocket TTS voice embeddings and metadata from `.npz`.

    Raises:
        ValueError: The file is missing, unreadable, or malformed.
    """
    if not path.is_file():
        msg = f"unknown Pocket TTS voice file {path}"
        raise ValueError(msg)
    try:
        emb, raw_meta = _read_npz_arrays(path)
    except (OSError, ValueError) as exc:
        msg = f"malformed Pocket TTS voice file {path}: {exc}"
        raise ValueError(msg) from exc
    if emb is None:
        msg = f"malformed Pocket TTS voice file {path}: missing voice_embeddings"
        raise ValueError(msg)
    meta = json.loads(str(raw_meta))
    if not isinstance(meta, dict):
        msg = f"malformed Pocket TTS voice file {path}: metadata must be a JSON object"
        raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - invalid file contents
    if not np.isfinite(emb).all():
        msg = f"malformed Pocket TTS voice file {path}: embeddings must be finite"
        raise ValueError(msg)
    while emb.ndim > _VOICE_EMB_NDIM:
        emb = emb.squeeze(0)
    if emb.ndim == _VOICE_EMB_NDIM - 1:
        emb = emb[None]
    if emb.ndim != _VOICE_EMB_NDIM or emb.shape[0] != 1 or emb.shape[1] == 0:
        msg = f"malformed Pocket TTS voice file {path}: bad voice_embeddings shape {emb.shape}"
        raise ValueError(msg)
    return emb, meta


def save_voice_npz(
    path: Path, voice_embeddings: NDArray[np.float32], metadata: dict[str, Any]
) -> None:
    """Save pre-encoded Pocket TTS voice embeddings (`float16`) and metadata to `.npz`."""
    emb = np.asarray(voice_embeddings, dtype=np.float16)
    meta_json = np.array(json.dumps(metadata, sort_keys=True))
    buffer = io.BytesIO()
    np.savez_compressed(buffer, voice_embeddings=emb, metadata=meta_json)
    write_atomic_bytes(path, buffer.getvalue(), mode=0o600)


def _trim_padding(wav: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Keep quiet consonants and internal pauses, trimming only the outer padding."""
    frame = max(1, rate // 200)
    if len(wav) < frame:
        return wav
    power = (wav[: len(wav) // frame * frame].reshape(-1, frame) ** 2).mean(axis=1)
    active = np.flatnonzero(power > _ACTIVITY_POWER)
    if not active.size:
        return wav
    start = max(0, int(active[0]) * frame - round(_LEAD_S * rate))
    stop = (int(active[-1]) + 1) * frame + round(_TAIL_S * rate)
    return wav[start:stop]


class PocketTTS:
    """One Pocket TTS voice; `synthesize` returns int16 PCM at 24 kHz."""

    def __init__(  # ruff: ignore[too-many-parameters] - voice options and per-voice overrides
        self,
        model_dir: Path,
        voice: Path | NDArray[np.float32],
        *,
        speed: float = 1.0,
        seed: int | None = None,
        gain_db: float | None = None,
        temperature: float | None = None,
        lsd_steps: int | None = None,
        precision: str | None = None,
        tone: Tone | None = None,
    ) -> None:
        """Load the shared Pocket TTS ONNX bundle and prefill the voice's KV state once.

        Raises:
            ValueError: The voice `.npz` file is missing or malformed, or an option is out of range.
        """
        super().__init__()
        if isinstance(voice, Path):
            emb, meta = load_voice_npz(voice)
        else:
            emb = np.asarray(voice, dtype=np.float32)
            meta = {}
        self._tone = tone if tone is not None else Tone.read(meta)
        raw_prec = precision if precision is not None else meta.get("precision", DEFAULT_PRECISION)
        if not isinstance(raw_prec, str) or raw_prec not in VALID_PRECISIONS:
            allowed = sorted(VALID_PRECISIONS)
            msg = f"malformed Pocket TTS voice file: precision must be one of {allowed}"
            raise ValueError(msg)
        self._precision = raw_prec
        self._bundle = _bundle(str(model_dir), self._precision)
        raw_temp = (
            temperature if temperature is not None else meta.get("temperature", DEFAULT_TEMPERATURE)
        )
        self._temperature = _bounded_float(raw_temp, "temperature", 0.0, 2.0)
        raw_steps = lsd_steps if lsd_steps is not None else meta.get("lsd_steps", DEFAULT_LSD_STEPS)
        self._lsd_steps = _bounded_int(raw_steps, "lsd_steps", 1, 16)
        raw_gain = gain_db if gain_db is not None else meta.get("gain_db")
        self._gain = (
            10 ** (_bounded_float(raw_gain, "gain_db", -24.0, 18.0) / 20.0)
            if raw_gain is not None
            else 1.0
        )
        self._speed = speed
        self._seed = seed
        self._lock = threading.Lock()
        self._st_buffers = tuple(
            (
                np.array([[j / self._lsd_steps]], dtype=np.float32),
                np.array([[(j + 1) / self._lsd_steps]], dtype=np.float32),
            )
            for j in range(self._lsd_steps)
        )
        if emb.ndim != _VOICE_EMB_NDIM or emb.shape[-1] != self._bundle.conditioning_dim:
            msg = f"expected conditioning width {self._bundle.conditioning_dim}"
            raise ValueError(msg)
        self._base_state = self._prefill_voice(emb)

    def _prefill_voice(self, embeddings: NDArray[np.float32]) -> dict[str, NDArray[Any]]:
        b = self._bundle
        emb = embeddings
        if b.insert_bos_before_voice and b.bos_before_voice is not None:
            emb = np.concatenate([b.bos_before_voice, emb], axis=1)
        state = _init_state(b.flow_state_manifest)
        empty_seq = np.zeros((1, 0, b.latent_dim), dtype=np.float32)
        out = b.flow_main.run(None, {"sequence": empty_seq, "text_embeddings": emb, **state})
        _update_state(state, out, b.flow_state_manifest, offset=2)
        return state

    def _prepare_prompt(self, text: str) -> str:
        b = self._bundle
        cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
        if not cleaned:
            return ""
        if b.remove_semicolons:
            cleaned = cleaned.replace(";", ",")
        words = len(cleaned.split())
        if not cleaned[0].isupper():
            cleaned = cleaned[0].upper() + cleaned[1:]
        if cleaned[-1].isalnum():
            cleaned += "."
        if b.pad_short and words < _SHORT_PAD_WORDS:
            cleaned = (" " * 8) + cleaned
        return cleaned

    def _split_chunks(self, text: str) -> list[str]:
        # Split the original text. Decoding and rejoining punctuation tokens breaks
        # decimals, initials and times, and a final percent sign can stop speech early.
        text = _PERCENT.sub(" percent", text)
        chunks: list[str] = []
        current = ""
        for sentence in split_sentences(text):
            pieces = [sentence] if self._fits(sentence) else _CLAUSE.split(sentence)
            for piece in pieces:
                joined = f"{current} {piece}".strip()
                if current and not self._fits(joined):
                    chunks.extend(self._bounded_parts(current))
                    current = piece
                else:
                    current = joined
        if current:
            chunks.extend(self._bounded_parts(current))
        return chunks

    def _fits(self, text: str) -> bool:
        prompt = self._prepare_prompt(text)
        return len(self._bundle.tokenizer.encode(prompt)) <= self._bundle.max_tokens_per_chunk

    def _bounded_parts(self, chunk: str) -> Iterator[str]:
        """Count the final prompt including padding, even without punctuation.

        Raises:
            ValueError: The model cannot fit even one character.
        """
        if self._fits(chunk):
            yield chunk
            return
        middle = len(chunk) // 2
        if not middle:
            msg = "Pocket TTS token limit is too small for one character"
            raise ValueError(msg)
        spaces = [i for i, char in enumerate(chunk) if char == " "]
        cut = min(spaces, key=lambda i: abs(i - middle), default=middle)
        yield from self._bounded_parts(chunk[:cut].strip())
        yield from self._bounded_parts(chunk[cut:].strip())

    def _generate_latents(  # ruff: ignore[too-many-locals] - autoregressive Flow-LM + LSD loop
        self, chunk: str, rng: np.random.Generator
    ) -> Iterator[NDArray[np.float32]]:
        b = self._bundle
        prepared = self._prepare_prompt(chunk)
        if not prepared:
            return
        ids = b.tokenizer.encode(prepared)
        if not ids:
            return
        text_ids = np.array([ids], dtype=np.int64)
        text_emb = np.asarray(b.text_cond.run(None, {"token_ids": text_ids})[0], dtype=np.float32)
        if text_emb.ndim == _VOICE_EMB_NDIM - 1:
            text_emb = text_emb[None]

        state = {k: v.copy() for k, v in self._base_state.items()}
        empty_seq = np.zeros((1, 0, b.latent_dim), dtype=np.float32)
        empty_text = np.zeros((1, 0, b.conditioning_dim), dtype=np.float32)
        out = b.flow_main.run(None, {"sequence": empty_seq, "text_embeddings": text_emb, **state})
        _update_state(state, out, b.flow_state_manifest, offset=2)

        curr = np.full((1, 1, b.latent_dim), np.nan, dtype=np.float32)
        eos_step: int | None = None
        frames_after_eos = (
            b.recommended_eos_frames
            if b.recommended_eos_frames is not None
            else _DEFAULT_EOS_FRAMES
        )
        max_frames = math.ceil(
            (text_ids.shape[1] / _TOKENS_PER_SECOND_ESTIMATE + _GEN_SECONDS_PADDING) * b.frame_rate
        )
        dt = np.float32(1.0 / self._lsd_steps)
        std = math.sqrt(self._temperature) if self._temperature > 0.0 else 0.0

        for step in range(max_frames):
            out = b.flow_main.run(None, {"sequence": curr, "text_embeddings": empty_text, **state})
            cond = np.asarray(out[0], dtype=np.float32)
            eos_logit = float(np.asarray(out[1]).reshape(-1)[0])
            _update_state(state, out, b.flow_state_manifest, offset=2)
            if eos_logit > _EOS_LOGIT_THRESHOLD and eos_step is None:
                eos_step = step
            if eos_step is not None and step >= eos_step + frames_after_eos:
                break
            x = (
                rng.normal(0.0, std, (1, b.latent_dim)).astype(np.float32)
                if std > 0.0
                else np.zeros((1, b.latent_dim), dtype=np.float32)
            )
            for s_arr, t_arr in self._st_buffers:
                flow = np.asarray(
                    b.flow_net.run(None, {"c": cond, "s": s_arr, "t": t_arr, "x": x})[0],
                    dtype=np.float32,
                )
                x += flow * dt
            latent = x.reshape(1, 1, b.latent_dim)
            yield latent
            curr = latent

    def _decode_chunk(self, latents: Sequence[NDArray[np.float32]]) -> NDArray[np.float32]:
        if not latents:
            return np.zeros(0, dtype=np.float32)
        b = self._bundle
        stacked = np.concatenate(latents, axis=1)
        mimi_state = _init_state(b.mimi_state_manifest)
        pieces: list[NDArray[np.float32]] = []
        step = 15
        for idx in range(0, stacked.shape[1], step):
            out = b.mimi_dec.run(None, {"latent": stacked[:, idx : idx + step, :], **mimi_state})
            pieces.append(np.asarray(out[0], dtype=np.float32).reshape(-1))
            _update_state(mimi_state, out, b.mimi_state_manifest, offset=1)
        wav = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
        wav = _trim_padding(wav, b.sample_rate)
        fade_n = int(b.sample_rate * _FADE_MS / 1000.0)
        if fade_n > 1 and wav.size > 2 * fade_n:
            ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n, dtype=np.float32)))
            wav[:fade_n] *= ramp
            wav[-fade_n:] *= ramp[::-1]
        peak = float(np.abs(wav).max()) if wav.size else 0.0
        if peak > PEAK_LIMIT:
            wav *= PEAK_LIMIT / peak
        return wav

    def pieces(
        self, text: str, between: Callable[[], object] = nothing
    ) -> Iterator[NDArray[np.int16]]:
        """Yield `text` spoken, in one piece: its level is set over the whole of it.

        `between` is called before each chunk: what it raises ends the speaking there.
        """
        pcm = self.synthesize(text, between=between)
        if pcm.size:
            yield pcm

    def synthesize(
        self,
        text: str,
        *,
        seed: int | None = None,
        between: Callable[[], object] = nothing,
    ) -> NDArray[np.int16]:
        """Return `text` spoken as int16 PCM at SAMPLE_RATE (24 kHz)."""
        chunks = self._split_chunks(text)
        if not chunks:
            return np.zeros(0, dtype=np.int16)
        rng = np.random.default_rng(self._seed if seed is None else seed)
        gap = np.zeros(int(self._bundle.sample_rate * _GAP_S), dtype=np.float32)
        parts: list[NDArray[np.float32]] = []
        for chunk in chunks:
            between()  # outside the lock: it may wait for another request of the same voice
            with self._lock:
                wav = self._decode_chunk(list(self._generate_latents(chunk, rng)))
            if wav.size:
                if parts:
                    parts.append(gap)
                parts.append(wav)
        if not parts:
            return np.zeros(0, dtype=np.int16)
        audio = self._tone.apply(np.concatenate(parts))
        peak = float(np.abs(audio).max())
        gain = min(self._gain, PEAK_LIMIT / peak) if peak else self._gain
        return to_int16(audio * gain)

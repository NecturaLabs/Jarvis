"""Kokoro-82M text to speech (Apache-2.0 weights) on ONNX Runtime, phonemized by espeak-ng.

Kokoro takes espeak IPA phonemes mapped through its vocabulary (stored in the model's own
metadata), a 256-value style vector chosen by phoneme count, and a speed; it returns 24 kHz audio.
The espeak-ng library and data come from the `piper-tts` wheel already installed.
"""

import functools
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

import numpy as np
import onnxruntime as ort

from jarvis import speechlang
from jarvis_host import espeak, voices
from jarvis_host.pcm import joined, nothing, to_int16
from jarvis_host.phonemes import trained_phonemes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

SAMPLE_RATE = 24000
FRAME_SAMPLES = 600  # the audio one step of the model's `duration` output lasts (25 ms)
MAX_PHONEMES = 510
MAX_THREADS = 8
TOKEN_INPUTS = ("input_ids", "tokens")  # what the v1.0 and the older model builds call the phonemes
_LANG_SWITCH = re.compile(r"\([^)]+\)")


# espeak says "yeah" as jɛh. English ends no word on h, and the model, trained on jɛə, stops the
# vowel short on it: "Yeah?" sounded cut off (the owner, 2026-12-03). An h inside a word is kept.
_FINAL_H = re.compile(r"ɛh(?!\w)")


def _english_spoken(phonemes: str) -> str:
    """Return espeak's English `phonemes` with "yeah" ending on its vowel, as Kokoro learned it."""
    return _FINAL_H.sub("ɛə", phonemes)


def _espeak_phonemes(text: str, voice: str) -> list[str]:
    sentences: list[str] = []
    current = ""
    for phonemes, terminator, end_of_sentence in espeak.clauses(text, voice):
        current += _LANG_SWITCH.sub("", phonemes) + terminator
        if terminator in {",", ":", ";"}:
            current += " "
        if end_of_sentence:
            sentences.append(current.strip())
            current = ""
    if current.strip():
        sentences.append(current.strip())
    return [unicodedata.normalize("NFC", s) for s in sentences if s]


def _chunks(phonemes: str) -> list[str]:
    """Split `phonemes` into pieces of at most MAX_PHONEMES, at a space where there is one."""
    out: list[str] = []
    rest = phonemes
    while len(rest) > MAX_PHONEMES:
        cut = rest.rfind(" ", 1, MAX_PHONEMES + 1)
        if cut < 0:
            cut = MAX_PHONEMES  # one word longer than the window
        out.append(rest[:cut])
        rest = rest[cut:].lstrip()
    out.append(rest)
    return [chunk for chunk in out if chunk.strip()]


def session_options() -> ort.SessionOptions:
    """Return ONNX Runtime options for the voice model: bounded threads that never spin-wait.

    Measured on a 16-thread CPU: a short reply takes 0.1 s and a long one 0.5 s with 8 threads,
    the same as with one thread per core, so more threads only take cores from the language model.
    """
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(MAX_THREADS, os.cpu_count() or 1)
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return options


@functools.cache
def _session(model_path: str) -> ort.InferenceSession:
    """Return the ONNX Runtime session of a model file, loaded once per process.

    The speaking voice and the singing one share it, so the model is in memory once; a session
    may run from several threads at once.
    """
    return ort.InferenceSession(
        model_path, sess_options=session_options(), providers=["CPUExecutionProvider"]
    )


@dataclass(frozen=True, slots=True)
class Timed:
    """One chunk of speech with how long each of its phoneme symbols lasts.

    `frames[i]` is how many `FRAME_SAMPLES` steps `symbols[i]` lasts in `audio`, which begins
    with `lead` samples of the model's own start padding.
    """

    audio: NDArray[np.float32]
    symbols: tuple[str, ...]
    frames: NDArray[np.int64]
    lead: int


class _Inference(Protocol):
    def run(self, outputs: None, feed: dict[str, Any], /) -> Sequence[object]: ...


class Kokoro:
    """One Kokoro model and voice pack; `synthesize` returns int16 PCM at 24 kHz."""

    def __init__(  # ruff: ignore[too-many-parameters] - the model, its voice and how it speaks
        self,
        model_path: Path,
        voices_path: Path,
        voice: str,
        *,
        speed: float = 1.0,
        phoneme_map: bool = False,
        language: Callable[[], str] = str,
    ) -> None:
        """Load the model and pick a voice (e.g. `bm_george`).

        `language` returns the code of the language the owner chose (`jarvis.speechlang`), ""
        for English; it is read for each text, so a change takes effect on the next sentence.

        With `phoneme_map`, espeak's phonemes are rewritten into the symbols the model was trained
        on (`trained_phonemes`) before they are looked up; off, they are looked up as espeak gives
        them.

        Raises:
            ValueError: the file is not a Kokoro model, or the voice pack has no voice of that
                name.
        """
        super().__init__()
        session = _session(str(model_path))
        self._session: _Inference = session
        inputs = {item.name: str(item.type) for item in session.get_inputs()}
        names = [name for name in TOKEN_INPUTS if name in inputs]
        if not names or not {"style", "speed"} <= inputs.keys():
            msg = (
                f"{model_path} is not a Kokoro model Jarvis can run: it takes {sorted(inputs)}, "
                f"not one of {TOKEN_INPUTS} with style and speed"
            )
            raise ValueError(msg)
        self._tokens_input = names[0]
        self._speed_type = np.int32 if inputs["speed"] == "tensor(int32)" else np.float32
        meta = session.get_modelmeta().custom_metadata_map
        self._vocab = cast("dict[str, int]", json.loads(meta["kokoro_config"])["vocab"])
        parts = voices.blend_parts(voice) or ((voice, 1.0),)
        with np.load(voices_path) as pack:
            for name, _weight in parts:
                if name not in pack.files:
                    known = ", ".join(sorted(pack.files))
                    msg = f"unknown Kokoro voice {name!r}; available: {known}"
                    raise ValueError(msg)
            # A blend speaks with the weighted mean of its voices' style vectors.
            self._style = sum(
                (np.asarray(pack[name], dtype=np.float32) * weight for name, weight in parts),
                np.zeros_like(np.asarray(pack[parts[0][0]], dtype=np.float32)),
            )
        self._gain = voices.gain(voice)  # each listed voice and blend to the same speech level
        self._british = parts[0][0].startswith("b")  # a blend takes its heaviest voice's accent
        self._espeak_voice = "en-gb-x-rp" if self._british else "en-us"
        self._speed = speed
        self._phoneme_map = phoneme_map
        self._language = language

    def tokens(self, text: str) -> list[list[int]]:
        """Return the token ids of each sentence, split to fit the model's window."""
        out: list[list[int]] = []
        for espeak_voice, piece in speechlang.runs(text, self._language(), self._espeak_voice):
            english = espeak_voice == self._espeak_voice
            text_said = (
                espeak.letter_a(piece) if english else speechlang.prepared(piece, espeak_voice)
            )
            for sentence in _espeak_phonemes(text_said, espeak_voice):
                if english:
                    said = _english_spoken(sentence)
                    spoken = (
                        trained_phonemes(said, british=self._british) if self._phoneme_map else said
                    )
                else:
                    spoken = speechlang.phonemes_for_kokoro(sentence, espeak_voice)
                known = "".join(ch for ch in spoken if ch in self._vocab)
                out.extend([self._vocab[ch] for ch in chunk] for chunk in _chunks(known))
        return [ids for ids in out if ids]

    def symbols(self, text: str) -> tuple[str, ...]:
        """Return the phoneme symbols `text` is said with, making no sound (`tokens`)."""
        names = {index: symbol for symbol, index in self._vocab.items()}
        return tuple(names[i] for ids in self.tokens(text) for i in ids)

    def _feed(self, ids: list[int], speed: float) -> dict[str, Any]:
        style = self._style[min(len(ids), len(self._style)) - 1]
        return {
            self._tokens_input: np.array([[0, *ids, 0]], dtype=np.int64),
            "style": style.reshape(1, -1),
            "speed": np.array([speed], dtype=self._speed_type),
        }

    def timed(
        self, text: str, *, speed: float = 1.0, between: Callable[[], object] = nothing
    ) -> list[Timed]:
        """Return each chunk of `text` spoken at `speed`, with its symbols and their lengths.

        `between` is called before each chunk, as `pieces` does.

        Raises:
            ValueError: the model gives no duration per symbol (an older build).
        """
        symbols = {index: symbol for symbol, index in self._vocab.items()}
        out: list[Timed] = []
        for ids in self.tokens(text):
            between()
            outputs = self._session.run(None, self._feed(ids, speed))
            if len(outputs) < 2:  # ruff: ignore[magic-value-comparison] - audio, then durations
                msg = "this Kokoro model gives no duration per phoneme"
                raise ValueError(msg)
            audio = np.asarray(outputs[0], dtype=np.float32).reshape(-1) * self._gain
            steps = np.asarray(outputs[1], dtype=np.int64).reshape(-1)
            if steps.size != len(ids) + 2:  # the two pads around the ids
                msg = f"Kokoro gave {steps.size} durations for {len(ids) + 2} tokens"
                raise ValueError(msg)
            out.append(
                Timed(
                    audio,
                    tuple(symbols[i] for i in ids),
                    steps[1:-1].copy(),
                    int(steps[0]) * FRAME_SAMPLES,
                )
            )
        return out

    def pieces(
        self, text: str, between: Callable[[], object] = nothing
    ) -> Iterator[NDArray[np.int16]]:
        """Yield the utterance chunk by chunk as int16 PCM at SAMPLE_RATE, each once it is made.

        `between` is called before each chunk: what it raises ends the speaking there.
        """
        gap = np.zeros(int(SAMPLE_RATE * 0.12), dtype=np.float32)
        for ids in self.tokens(text):
            between()
            audio = self._session.run(None, self._feed(ids, self._speed))[0]
            # Kokoro's first output is its float32 audio tensor.
            samples = cast("NDArray[np.float32]", audio).reshape(-1)
            yield to_int16(np.clip(np.concatenate((samples, gap)) * self._gain, -1.0, 1.0))

    def synthesize(self, text: str) -> NDArray[np.int16]:
        """Return the whole utterance as int16 PCM at SAMPLE_RATE."""
        return joined(self.pieces(text))

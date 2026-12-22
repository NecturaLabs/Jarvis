"""Speech with the time of every word, from Kokoro's own phoneme durations (`jarvisctl say`).

Kokoro gives how long each phoneme symbol it speaks lasts (`Kokoro.timed`), so the time of each
sound is exact. Which words those sounds belong to is not: espeak runs short words together ("in
the" as one group) and reads a number or a symbol as several words. Each word of the text is
therefore phonemized on its own and its sounds are aligned with the sounds actually spoken, by
the fewest sounds added, dropped or changed; a word spans the spoken sounds aligned with its own.
A word with no sound of its own (a dash) takes no time, at the end of the word before it.
"""

import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import numpy as np

from jarvis.sentences import sentence_end

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

    from jarvis_host.kokoro import Timed

SENTENCE_GAP_S = 0.12  # the pause between sentences, as `Kokoro.synthesize` leaves it
FORMAT_VERSION = 1


class TimedSpeech(Protocol):
    """What speaks with timings: `jarvis_host.kokoro.Kokoro`."""

    def timed(self, text: str, *, speed: float = 1.0) -> list[Timed]:
        """Return each chunk of `text` spoken, with how long each of its symbols lasts."""
        ...

    def symbols(self, text: str) -> tuple[str, ...]:
        """Return the phoneme symbols `text` is said with."""
        ...


@dataclass(frozen=True, slots=True)
class Span:
    """A word or a sentence and when it is said, in seconds from the start of the audio."""

    text: str
    start_s: float
    end_s: float


@dataclass(frozen=True, slots=True)
class Spoken:
    """Speech as float32 samples at `rate`, with its words and sentences."""

    audio: NDArray[np.float32]
    rate: int
    words: tuple[Span, ...]
    sentences: tuple[Span, ...]

    @property
    def duration_s(self) -> float:
        """How long the speech lasts, in seconds."""
        return len(self.audio) / self.rate

    def timings(self, voice: str, speed: float) -> dict[str, object]:
        """Return the timings as the JSON `jarvisctl say --timings` writes."""

        def spans(items: Sequence[Span]) -> list[dict[str, object]]:
            return [
                {"text": s.text, "start_s": round(s.start_s, 3), "end_s": round(s.end_s, 3)}
                for s in items
            ]

        return {
            "version": FORMAT_VERSION,
            "voice": voice,
            "speed": speed,
            "sample_rate": self.rate,
            "duration_s": round(self.duration_s, 3),
            "sentences": spans(self.sentences),
            "words": spans(self.words),
        }


def is_sound(symbol: str) -> bool:
    """Whether a phoneme symbol is a sound, not a space, stress, length or a modifier."""
    category = unicodedata.category(symbol)
    return category.startswith("L") and category != "Lm"


def sentences_of(text: str) -> list[str]:
    """Return the sentences of `text`, as Jarvis splits what it speaks (`jarvis.sentences`)."""
    out: list[str] = []
    start = 0
    while (end := sentence_end(text, start)) is not None:
        out.append(text[start:end].strip())
        start = end
    out.append(text[start:].strip())
    return [sentence for sentence in out if sentence]


def _sounds(chunks: Sequence[Timed], offset: int) -> tuple[list[str], list[tuple[int, int]]]:
    """Return the sounds of `chunks` with the samples each spans, from `offset`."""
    from jarvis_host.kokoro import FRAME_SAMPLES

    sounds: list[str] = []
    spans: list[tuple[int, int]] = []
    for chunk in chunks:
        at = offset + chunk.lead
        for symbol, frames in zip(chunk.symbols, chunk.frames, strict=True):
            length = int(frames) * FRAME_SAMPLES
            if is_sound(symbol):
                sounds.append(symbol)
                spans.append((at, at + length))
            at += length
        offset += len(chunk.audio)
    return sounds, spans


def align(spoken: Sequence[str], alone: Sequence[str]) -> list[int | None]:
    """Return, for each sound of `alone`, the index of the spoken sound it is aligned with.

    The alignment changes the fewest sounds (each added, dropped or changed counts one); a sound
    of `alone` that was dropped gets None.
    """
    rows, cols = len(alone), len(spoken)
    cost = np.zeros((rows + 1, cols + 1), dtype=np.int32)
    cost[:, 0] = np.arange(rows + 1)
    cost[0, :] = np.arange(cols + 1)
    for i in range(1, rows + 1):
        for j in range(1, cols + 1):
            cost[i, j] = min(
                cost[i - 1, j] + 1,
                cost[i, j - 1] + 1,
                cost[i - 1, j - 1] + (alone[i - 1] != spoken[j - 1]),
            )
    out: list[int | None] = [None] * rows
    i, j = rows, cols
    while i > 0 and j > 0:
        if cost[i, j] == cost[i - 1, j - 1] + (alone[i - 1] != spoken[j - 1]):
            out[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif cost[i, j] == cost[i - 1, j] + 1:
            i -= 1
        else:
            j -= 1
    return out


def _word_spans(
    speech: TimedSpeech, words: Sequence[str], sounds: list[str], spans: list[tuple[int, int]]
) -> list[tuple[int, int] | None]:
    """Return the samples each of `words` spans among the spoken `sounds`, None for none."""
    alone: list[str] = []
    owner: list[int] = []
    for index, word in enumerate(words):
        own = [symbol for symbol in speech.symbols(word) if is_sound(symbol)]
        alone.extend(own)
        owner.extend([index] * len(own))
    found: list[list[int]] = [[] for _ in words]
    for position, spoken in enumerate(align(sounds, alone)):
        if spoken is not None:
            found[owner[position]].append(spoken)
    return [(spans[min(i)][0], spans[max(i)][1]) if i else None for i in found]


def speak(speech: TimedSpeech, text: str, speed: float = 1.0) -> Spoken:
    """Return `text` spoken at `speed` with the time of each word and sentence."""
    from jarvis_host.kokoro import SAMPLE_RATE

    gap = np.zeros(int(SAMPLE_RATE * SENTENCE_GAP_S), dtype=np.float32)
    parts: list[NDArray[np.float32]] = []
    words: list[Span] = []
    sentences: list[Span] = []
    offset = 0
    for sentence in sentences_of(text):
        chunks = speech.timed(sentence, speed=speed)
        if not chunks:
            continue
        if parts:
            parts.append(gap)
            offset += len(gap)
        sounds, spans = _sounds(chunks, offset)
        tokens = sentence.split()
        last = offset
        for token, span in zip(tokens, _word_spans(speech, tokens, sounds, spans), strict=True):
            start, end = span if span is not None else (last, last)
            words.append(Span(token, start / SAMPLE_RATE, end / SAMPLE_RATE))
            last = end
        length = sum(len(chunk.audio) for chunk in chunks)
        sentences.append(Span(sentence, offset / SAMPLE_RATE, (offset + length) / SAMPLE_RATE))
        parts.extend(chunk.audio for chunk in chunks)
        offset += length
    audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
    return Spoken(np.clip(audio, -1.0, 1.0), SAMPLE_RATE, tuple(words), tuple(sentences))

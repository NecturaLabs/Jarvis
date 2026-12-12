"""Speaks with a cloned voice: each sentence a few times, the best take kept."""

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from jarvis.cloning.recordings import at_16k
from jarvis.cloning.voice import RATE

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.cloning.fit import Speak
    from jarvis.cloning.voice import Style

    # What is heard in 16 kHz sound.
    type Hear = Callable[[NDArray[np.int16]], str]

TAKES = 12


class Take(NamedTuple):
    """A sentence as it was spoken best."""

    sound: NDArray[np.float32]
    wrong: int | None  # words heard otherwise than written, None when nobody listened
    likeness: float


def speaker(
    model_dir: Path,
    language: str = "en",
    *,
    espeak_voice: str = "",
    steps: int | None = None,
    cfg_scale: float | None = None,
) -> Speak:
    """Return what speaks a sentence in a voice, with BlueTTS's files in `model_dir`."""
    from jarvis.bluetts import BlueTTS

    def speak(style: Style, text: str, seed: int) -> NDArray[np.float32]:
        voice = BlueTTS(
            model_dir,
            style.payload(),
            language=lambda: language,
            seed=seed,
            espeak_voice=espeak_voice,
            steps=steps,
            cfg_scale=cfg_scale,
        )
        return voice.synthesize(text).astype(np.float32) / np.float32(32768)

    return speak


def _words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", "", text.lower().replace("-", " ")).split()


def wrong_words(written: str, heard: str) -> int:
    """Return how many words differ; "good bye" for "goodbye" does not count."""
    meant, got = _words(written), _words(heard)
    if "".join(meant) == "".join(got):
        return 0
    steps = SequenceMatcher(None, meant, got, autojunk=False).get_opcodes()
    return sum(max(b - a, d - c) for step, a, b, c, d in steps if step != "equal")


@dataclass(frozen=True, slots=True)
class Booth:
    """What a sentence is spoken and judged with."""

    speak: Speak
    alike: Callable[[NDArray[np.float32]], float]  # how much sound at `RATE` is like the person
    hear: Hear | None  # speech to text, None to leave the words unchecked

    def best_take(self, text: str, style: Style, takes: int = TAKES) -> Take:
        """Speak `text` `takes` times; of those with the fewest wrong words return the most alike.

        BlueTTS starts each take from noise, so no two are the same and one may stumble on a word.
        """
        tried = [self._take(text, style, seed) for seed in range(max(1, takes))]
        return max(tried, key=lambda take: (-(take.wrong or 0), take.likeness))

    def _take(self, text: str, style: Style, seed: int) -> Take:
        sound = self.speak(style, text, seed)
        wrong = None
        if self.hear is not None:
            pcm = np.rint(np.clip(at_16k(sound, RATE), -1, 1) * 32767).astype(np.int16)
            wrong = wrong_words(text, self.hear(pcm))
        return Take(sound, wrong, self.alike(sound))

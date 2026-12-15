"""The recordings a voice is made from: found, cleaned, cut to the speech and levelled."""

import io
import json
import math
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

import numpy as np

from jarvis.files import write_atomic_bytes
from jarvis_host.audio.clean import CLEAN_RATE, resampled

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from numpy.typing import NDArray

    from jarvis_host.audio.clean import Cleaner

LEVEL_DB = -23.0  # each recording's loudness (RMS) once readied
REF_LEVEL_DB = -20.0  # optimal RMS loudness for BlueV3's reference encoder
LEAST_S = 1.5  # less speech than this says too little about a voice
STEP_S = 0.01
PAD_S = 0.12  # kept around speech, so no word loses its start
LOUD_DB, QUIET_DB = 35.0, 8.0  # speech lies within the first of the loudest, above the second
STEADY_DB = 10.0  # sound this close to the loudest is never a pause, if there is no pause at all
PCM_BYTES = 2


class Clip(NamedTuple):
    """One recording, ready: float samples between -1 and 1, without noise or pauses."""

    path: Path
    samples: NDArray[np.float32]
    rate: int

    @property
    def seconds(self) -> float:
        """How much speech it holds."""
        return len(self.samples) / self.rate


def total_seconds(clips: Iterable[Clip]) -> float:
    """Return how much speech `clips` hold together."""
    return sum(clip.seconds for clip in clips)


def read_wav(path: Path) -> tuple[NDArray[np.int16], int]:
    """Return a 16-bit WAV file's sound, its channels mixed, and its rate.

    Raises:
        ValueError: it is another kind of sound file.
    """
    try:
        with wave.open(str(path), "rb") as sound:
            channels, width, rate = (
                sound.getnchannels(),
                sound.getsampwidth(),
                sound.getframerate(),
            )
            data = sound.readframes(sound.getnframes())
    except (wave.Error, EOFError) as exc:
        msg = f"{path} is not a WAV file: {exc}"
        raise ValueError(msg) from exc
    if width != PCM_BYTES:
        msg = f"{path} is not a 16-bit WAV file"
        raise ValueError(msg)
    samples = np.frombuffer(data, "<i2").reshape(-1, channels)
    return np.rint(samples.mean(axis=1)).astype(np.int16), rate


def write_wav(path: Path, samples: NDArray[np.int16], rate: int) -> None:
    """Write 16-bit mono sound to `path`, readable only by its owner."""
    sound = io.BytesIO()
    with wave.open(sound, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(PCM_BYTES)
        out.setframerate(rate)
        out.writeframes(samples.astype("<i2").tobytes())
    write_atomic_bytes(path, sound.getvalue(), 0o600)


def find(given: Sequence[Path]) -> list[Path]:
    """Return the WAV files among `given`, folders searched to the bottom, each once."""
    found: dict[Path, None] = {}
    for path in given:
        inside = sorted(path.rglob("*.wav")) if path.is_dir() else [path]
        found.update(dict.fromkeys(inside))
    return list(found)


def from_library(folders: Sequence[Path], source: Literal["mic", "pc"]) -> list[Path]:
    """Return the recordings Jarvis's voice library (ADR 0044) holds of the microphone or the PC.

    From the microphone only what was taken as the owner's own voice, with PC audio silent.
    """
    found: list[Path] = []
    for sidecar in sorted(path for folder in folders for path in folder.glob("*/*.json")):
        try:
            about: object = json.loads(sidecar.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if not isinstance(about, dict):
            continue
        theirs = about.get("origin") != "owner_speech" or about.get("heard_in_pc_audio")
        if about.get("source") != source or (source == "mic" and theirs):
            continue
        names = [about.get("request_file"), about.get("wake_file")]
        files = [
            sidecar.with_name(Path(name).name)
            for name in names
            if isinstance(name, str) and Path(name).name
        ]
        found += [file for file in files if file.is_file()]
    return found


def _active(samples: NDArray[np.float32], step: int, steps: int) -> NDArray[np.bool_]:
    power = (samples[: steps * step].reshape(steps, step) ** 2).mean(axis=1)
    level = 10 * np.log10(power + 1e-10)
    loud, quiet = (float(np.percentile(level, share)) for share in (97, 8))
    floor = min(max(loud - LOUD_DB, quiet + QUIET_DB), loud - STEADY_DB)
    return (power > 0) & (level > floor)


def enough_speech(clip: Clip) -> bool:
    """Count active frames before accepting an utterance with padding or pauses."""
    step = max(1, round(clip.rate * STEP_S))
    steps = len(clip.samples) // step
    return clip.seconds >= LEAST_S and bool(
        np.count_nonzero(_active(clip.samples, step, steps)) * step >= LEAST_S * clip.rate
    )


def spoken(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return `samples` without their pauses."""
    step = max(1, round(rate * STEP_S))
    steps = len(samples) // step
    if steps == 0 or not samples.any():
        return samples[:0]
    active = _active(samples, step, steps)
    around = np.ones(min(steps, 2 * round(PAD_S / STEP_S) + 1))
    kept = np.convolve(active, around, "same") > 0
    return samples[: steps * step][np.repeat(kept, step)]


def _level(samples: NDArray[np.float32], level_db: float = LEVEL_DB) -> NDArray[np.float32]:
    loud = float(np.sqrt((samples**2).mean())) if samples.size else 0.0
    if loud > 0:
        return samples * np.float32(10 ** (level_db / 20) / loud)
    return samples


def split_utterances(
    samples: NDArray[np.float32],
    rate: int,
    *,
    min_s: float = LEAST_S,
    max_s: float = 8.0,
    pause_s: float = 0.14,
) -> list[NDArray[np.float32]]:
    """Split `samples` on pauses into single-utterance segments between `min_s` and `max_s`."""
    step = max(1, round(rate * STEP_S))
    steps = len(samples) // step
    if steps == 0 or not samples.any():
        return []
    active = _active(samples, step, steps)
    gap_max = max(1, round(pause_s / STEP_S))
    idx = 0
    while idx < steps:
        if not active[idx]:
            end = idx
            while end < steps and not active[end]:
                end += 1
            if idx > 0 and end < steps and (end - idx) < gap_max:
                active[idx:end] = True
            idx = end
        else:
            idx += 1
    pad = round(PAD_S / STEP_S)
    segments: list[NDArray[np.float32]] = []
    idx = 0
    while idx < steps:
        if active[idx]:
            end = idx
            while end < steps and active[end]:
                end += 1
            if (end - idx) * STEP_S >= min_s:
                start = max(0, (idx - pad) * step)
                stop = min(len(samples), (end + pad) * step)
                # Keep continuous speech even when a neighbouring utterance fits on its own.
                count = math.ceil((stop - start) / (max_s * rate))
                segments.extend(np.array_split(samples[start:stop], count))
            idx = end
        else:
            idx += 1
    return segments


def ready(
    path: Path,
    cleaner: Cleaner | None,
    *,
    strip_pauses: bool = True,
    level_db: float = LEVEL_DB,
    keep: float = 0.0,
) -> Clip:
    """Return the recording at `path` cleaned (unless `cleaner` is None), cut if asked, levelled."""
    pcm, rate = read_wav(path)
    if cleaner is not None:
        pcm = (
            cleaner(pcm, rate, to=CLEAN_RATE, keep=keep)
            if keep
            else cleaner(pcm, rate, to=CLEAN_RATE)
        )
        rate = CLEAN_RATE
    raw = pcm.astype(np.float32) / np.float32(32768)
    samples = spoken(raw, rate) if strip_pauses or not raw.any() else raw
    return Clip(path, _level(samples, level_db), rate)


def ready_split(
    path: Path,
    cleaner: Cleaner | None,
    *,
    strip_pauses: bool = False,
    level_db: float = LEVEL_DB,
    keep: float = 0.0,
) -> list[Clip]:
    """Return `path` split into cleaned, levelled utterance clips (or one clip if short)."""
    pcm, rate = read_wav(path)
    if cleaner is not None:
        pcm = (
            cleaner(pcm, rate, to=CLEAN_RATE, keep=keep)
            if keep
            else cleaner(pcm, rate, to=CLEAN_RATE)
        )
        rate = CLEAN_RATE
    samples = pcm.astype(np.float32) / np.float32(32768)
    if not samples.any():
        return []
    parts = split_utterances(samples, rate)
    if not parts:
        fallback = spoken(samples, rate) if strip_pauses else samples
        return [Clip(path, _level(fallback, level_db), rate)]
    return [
        Clip(path, _level(spoken(part, rate) if strip_pauses else part, level_db), rate)
        for part in parts
    ]


def at_16k(samples: NDArray[np.float32], rate: int) -> NDArray[np.float32]:
    """Return `samples` at 16 kHz, what every model that judges speech hears."""
    return resampled(samples, rate, 16000)


def of_one_speaker(
    clips: Sequence[Clip],
    who: Callable[[Clip], NDArray[np.float32]],
    alike: float,
    *,
    extra: Sequence[tuple[Callable[[Clip], NDArray[np.float32]], float]] = (),
) -> tuple[list[Clip], NDArray[np.float32]]:
    """Return the clips of the one person most of them hold, and that person's vector.

    When `extra` pairs of `(embedder, threshold)` are given, a clip must also agree with the
    median speaker in every extra model (consensus filtering).

    Raises:
        ValueError: no clip is long enough, or they hold nobody in common.
    """
    usable = [clip for clip in clips if clip.seconds >= LEAST_S]
    if not usable:
        msg = f"no recording holds {LEAST_S:g} seconds of speech"
        raise ValueError(msg)
    vectors = np.stack([who(clip) for clip in usable])
    centre = np.median(vectors, axis=0)
    centre /= np.linalg.norm(centre)
    keep = (vectors @ centre) >= alike
    for embed, threshold in extra:
        vecs = np.stack([embed(clip) for clip in usable])
        med = np.median(vecs, axis=0)
        norm = float(np.linalg.norm(med))
        if norm > 0:
            med /= norm
            keep &= (vecs @ med) >= threshold
    same = [clip for clip, ok in zip(usable, keep, strict=True) if ok]
    if not same:
        msg = "the recordings do not agree on one speaker"
        raise ValueError(msg)
    return same, centre

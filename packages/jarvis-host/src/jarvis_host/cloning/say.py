"""Speaks with a cloned voice: each sentence a few times, the best take kept."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from jarvis_host.cloning.recordings import at_16k
from jarvis_host.cloning.voice import RATE
from jarvis_host.pcm import to_int16_rounded

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.cloning.fit import Speak, SpeakAny
    from jarvis_host.cloning.voice import Style

    # What is heard in 16 kHz sound.
    type Hear = Callable[[NDArray[np.int16]], str]

TAKES = 12


class Take(NamedTuple):
    """A sentence as it was spoken best."""

    sound: NDArray[np.float32]
    wrong: int | None  # words heard otherwise than written, None when nobody listened
    likeness: float


def speaker(  # ruff: ignore[too-many-parameters] - mirrors BlueTTS per-voice inference options
    model_dir: Path,
    language: str = "en",
    *,
    espeak_voice: str = "",
    steps: int | None = None,
    cfg_scale: float | None = None,
    cfg_schedule: Sequence[float] | None = None,
    sway: float | None = None,
    speed: float = 1.0,
    gain_db: float | None = None,
) -> Speak:
    """Return what speaks a sentence in a voice, with BlueTTS's files in `model_dir`."""
    from jarvis_host.bluetts import BlueTTS

    def speak(style: Style, text: str, seed: int) -> NDArray[np.float32]:
        voice = BlueTTS(
            model_dir,
            style.payload(),
            speed=speed,
            gain_db=gain_db,
            language=lambda: language,
            seed=seed,
            espeak_voice=espeak_voice,
            steps=steps,
            cfg_scale=cfg_scale,
            cfg_schedule=cfg_schedule,
            sway=sway,
        )
        return voice.synthesize(text).astype(np.float32) / np.float32(32768)

    return speak


class BatchedSpeaker:
    """Fast batched BlueTTS speaker with cached phonemes for candidate evaluation during `fit`."""

    def __init__(  # ruff: ignore[too-many-parameters] - mirrors BlueTTS per-voice inference options
        self,
        model_dir: Path,
        language: str = "en",
        *,
        espeak_voice: str = "",
        steps: int | None = None,
        cfg_scale: float | None = None,
        cfg_schedule: Sequence[float] | None = None,
        sway: float = 0.0,
        speed: float = 1.0,
    ) -> None:
        """Load the shared BlueTTS bundle and cache phoneme encodings per sentence."""
        from jarvis_host.bluetts import _bundle, _resolve_cfg_schedule

        super().__init__()
        self._b = _bundle(str(model_dir))
        self._language = language
        self._espeak_voice = espeak_voice
        self._steps = steps if steps is not None else self._b.total_step
        base_cfg = cfg_scale if cfg_scale is not None else self._b.cfg_scale
        self._cfgs = _resolve_cfg_schedule(cfg_schedule, base_cfg, self._steps)
        self._sway = sway
        self._speed = max(speed, 0.1)
        self._cache: dict[str, NDArray[np.int64]] = {}

    def _ids(self, text: str) -> NDArray[np.int64]:
        from jarvis_host.bluetts import _espeak_ipa, encode_ipa

        cached = self._cache.get(text)
        if cached is not None:
            return cached
        ipa = _espeak_ipa(text, self._language, espeak_voice=self._espeak_voice)
        ids = encode_ipa(ipa, self._language, self._b.char_to_id)
        if len(ids) > self._b.max_tokens:
            ids = ids[: self._b.max_tokens - 5] + ids[-5:]
        arr = np.array([ids], dtype=np.int64)
        self._cache[text] = arr
        return arr

    def _run_flow(
        self,
        xt: NDArray[np.float32],
        text_emb: NDArray[np.float32],
        ttls: NDArray[np.float32],
        tmask_b: NDArray[np.float32],
        lmask_b: NDArray[np.float32],
    ) -> NDArray[np.float32]:
        from jarvis_host.bluetts import _SWAY_EPS, _SWAY_VEL_STEPS, _sway_grid

        batch = len(ttls)
        if abs(self._sway) > _SWAY_EPS and self._b.vf_has_cfg:
            ts = _sway_grid(self._steps, self._sway)
            tot = np.full((batch,), _SWAY_VEL_STEPS, dtype=np.float32)
            for step, step_cfg in enumerate(self._cfgs):
                dt = float(ts[step + 1] - ts[step])
                cur = np.full((batch,), float(ts[step]) * _SWAY_VEL_STEPS, dtype=np.float32)
                pred = np.asarray(
                    self._b.vector_est.run(
                        None,
                        {
                            "noisy_latent": xt,
                            "text_emb": text_emb,
                            "style_ttl": ttls,
                            "text_mask": tmask_b,
                            "latent_mask": lmask_b,
                            "current_step": cur,
                            "total_step": tot,
                            "cfg_scale": np.array([step_cfg], dtype=np.float32),
                        },
                    )[0],
                    np.float32,
                )
                xt += np.float32(dt * _SWAY_VEL_STEPS) * (pred - xt)
            return xt
        tot = np.full((batch,), self._steps, dtype=np.float32)
        for step, step_cfg in enumerate(self._cfgs):
            cur = np.full((batch,), step, dtype=np.float32)
            xt = np.asarray(
                self._b.vector_est.run(
                    None,
                    {
                        "noisy_latent": xt,
                        "text_emb": text_emb,
                        "style_ttl": ttls,
                        "text_mask": tmask_b,
                        "latent_mask": lmask_b,
                        "current_step": cur,
                        "total_step": tot,
                        "cfg_scale": np.array([step_cfg], dtype=np.float32),
                    },
                )[0],
                np.float32,
            )
        return xt

    def speak_batch(  # ruff: ignore[too-many-locals] - batched DP, text encoder, flow and vocoder
        self, styles: Sequence[Style], lines: Sequence[str], seed: int
    ) -> list[list[NDArray[np.float32]]]:
        """Synthesize `lines` for each style in `styles` using batched ONNX calls."""
        from jarvis_host.bluetts import PEAK_LIMIT

        b = self._b
        batch = len(styles)
        ttls = np.concatenate([s.ttl for s in styles], axis=0).astype(np.float32)
        dps = np.concatenate([s.dp for s in styles], axis=0).astype(np.float32)
        chunk_size = b.base_chunk * b.compress
        out: list[list[NDArray[np.float32]]] = [[] for _ in range(batch)]

        for li, line in enumerate(lines):
            tids = self._ids(line)
            tids_b = np.repeat(tids, batch, axis=0)
            tmask_b = np.ones((batch, 1, tids.shape[1]), dtype=np.float32)
            dur = (
                np.asarray(
                    b.dp.run(None, {"text_ids": tids_b, "style_dp": dps, "text_mask": tmask_b})[0],
                    np.float32,
                ).reshape(-1)
                / self._speed
            )
            text_emb = np.asarray(
                b.text_enc.run(None, {"text_ids": tids_b, "style_ttl": ttls, "text_mask": tmask_b})[
                    0
                ],
                np.float32,
            )
            lat_lens = np.maximum(1, np.ceil(dur * b.sample_rate / chunk_size).astype(int))
            max_lat = int(lat_lens.max())
            lmask_b = np.zeros((batch, 1, max_lat), dtype=np.float32)
            for i, ll in enumerate(lat_lens):
                lmask_b[i, 0, :ll] = 1.0
            noise = (
                np.random.default_rng(seed + li * 1009)
                .standard_normal((1, b.ldim * b.compress, max_lat))
                .astype(np.float32)
            )
            xt = self._run_flow(np.repeat(noise, batch, axis=0), text_emb, ttls, tmask_b, lmask_b)
            wavs = np.asarray(b.vocoder.run(None, {"latent": xt})[0], np.float32)
            for i in range(batch):
                w = wavs[i, : int(lat_lens[i]) * chunk_size].copy()
                peak = float(np.abs(w).max()) if w.size else 0.0
                if peak > PEAK_LIMIT:
                    w *= PEAK_LIMIT / peak
                out[i].append(w)
        return out


def _words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", "", text.lower().replace("-", " ")).split()


def wrong_words(written: str, heard: str) -> int:
    """Return how many words differ; "good bye" for "goodbye" does not count."""
    meant, got = _words(written), _words(heard)
    if "".join(meant) == "".join(got):
        return 0
    previous = list(range(len(got) + 1))
    for i, expected in enumerate(meant, 1):
        row = [i]
        for j, actual in enumerate(got, 1):
            row.append(min(row[-1] + 1, previous[j] + 1, previous[j - 1] + (expected != actual)))
        previous = row
    return previous[-1]


@dataclass(frozen=True, slots=True)
class Booth[V]:
    """What a sentence is spoken and judged with."""

    speak: SpeakAny[V]
    alike: Callable[[NDArray[np.float32]], float]  # how much sound at `rate` is like the person
    hear: Hear | None  # speech to text, None to leave the words unchecked
    rate: int = RATE

    def best_take(self, text: str, style: V, takes: int = TAKES) -> Take:
        """Speak `text` `takes` times; of those with the fewest wrong words return the most alike.

        BlueTTS and Pocket TTS start each take from noise, so no two are the same.
        """
        tried = [self._take(text, style, seed) for seed in range(max(1, takes))]
        return max(tried, key=lambda take: (-(take.wrong or 0), take.likeness))

    def _take(self, text: str, style: V, seed: int) -> Take:
        sound = self.speak(style, text, seed)
        wrong = None
        if self.hear is not None:
            pcm = to_int16_rounded(np.clip(at_16k(sound, self.rate), -1, 1))
            wrong = wrong_words(text, self.hear(pcm))
        return Take(sound, wrong, self.alike(sound))

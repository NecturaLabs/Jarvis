#!/usr/bin/env python3
# ruff: file-ignore[import-outside-top-level] - each step imports the trainer packages it needs; most exist only on the VM
"""Retrain the `hey_jarvis` and `yo_jarvis` wake models on a rented GPU (Colab L4), resumably.

Builds on the recipe of the deployed models (LiveKit `standard` encoder, the same training sets and
noise and RIR pools, `livekit-wakeword[train]==2.1.4`) and adds what the 2026-12-07 baseline showed
missing: solo singing and Jarvis's own reply voice in the noise pool (so they are both background
behind wake phrases and stand-alone negatives), and a hard-negative round that mines what still
fools the model on singing, replies and read speech. No owner audio is used.

    wake_l4_train.py ROOT STEP [STEP ...]

ROOT holds `bundle/` (the uploaded training sets, pools and deployed checkpoints, as `p.*`
chunks with `bundle.sha256`) and receives everything else. Steps, each skipped once its marker in
ROOT/done/ exists: unpack, vocalset, replies, pool, train-<hey|yo>, mine-<hey|yo>, hnm-<hey|yo>,
minedep-<hey|yo>, qft-<hey|yo>, qfa-<hey|yo>, qfb-<hey|yo>, qfk-<hey|yo>, qfc-<hey|yo> (the last
six fine-tune the deployed model, whose ONNX must be in ROOT/out/ as `<key>_Q.onnx`), s2data,
s2train. Models land in ROOT/out/ as `<tag>.onnx` and `<tag>.pt`, with `summary.json`. `vocalset`
and `replies` run on this PC.

VocalSet's own test singers (female2, female8, male3, male5, male10) are never used here, so the
local benchmark can score singing on them.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import subprocess
import sys
import tarfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np

RATE = 16000
FRAME = 1280
WINDOW = 41_000  # the trainer's 2.56 s window
VOCALSET_URL = "https://zenodo.org/records/1193957/files/VocalSet.zip?download=1"
VOCALSET_TEST = frozenset({"female2", "female8", "male3", "male5", "male10"})
REPLY_VOICES = ("af_heart", "bm_george", "af_bella", "am_michael", "bf_emma", "am_adam")
STEPS = 5000
HNM_STEPS = 2000
MINE_FLOOR = 0.18
MINE_PER_SOURCE = 1500
MINE_COOLDOWN_FRAMES = 25  # 2 s
SEED = 0
SILENT_RMS = 1e-5  # a piece this quiet is left out of the pool
P_ROOM = 0.5
P_NOISE = 0.85
ACCEPT = 0.5

log = logging.getLogger("wake_l4")

_OPENERS = (
    "Sure.",
    "Okay.",
    "Done.",
    "Got it.",
    "Here you go.",
    "Right away.",
    "No problem.",
    "Alright.",
)
_BODIES = (
    "It is half past seven and the sky is clear, with a light wind from the west.",
    "I set a timer for ten minutes and I will tell you when it ends.",
    "Your next meeting starts in twenty minutes in the small conference room.",
    "Playing the playlist you liked yesterday, at forty percent volume.",
    "The package was delivered this morning and left at the front door.",
    "Tomorrow looks rainy in the afternoon, so take an umbrella.",
    "I turned the volume down and paused the music for now.",
    "There are three new messages, two from work and one from a friend.",
    "The game you asked about starts at nine tonight and is on channel five.",
    "I saved that note and added it to your list for the weekend.",
    "The traffic on the highway is heavy, so the trip will take forty minutes.",
    "Your computer has about two hundred gigabytes of free space left.",
    "That song is called Midnight Train and it came out in nineteen seventy three.",
    "I could not find that file, but there is one with a similar name.",
    "The oven should be at two hundred degrees for about half an hour.",
    "Your battery is at sixty percent and should last the rest of the day.",
    "The capital of Australia is Canberra, not Sydney, as many people think.",
    "I am skipping to the next track and turning shuffle on.",
    "It will be cold tonight, down to four degrees, with frost by the morning.",
    "The meeting was moved to Thursday at three in the afternoon.",
    "Here is a quick summary of the news: markets are up and the storm has passed.",
    "One cup is about two hundred and forty milliliters.",
    "I have read the article and the main point is that sleep matters more than diet.",
    "Your reminder to call the dentist is set for ten in the morning.",
)


def _marker(root: Path, step: str) -> Path:
    return root / "done" / step


def _run(cmd: str) -> None:
    log.info("$ %s", cmd)
    subprocess.run(cmd, shell=True, check=True)  # ruff: ignore[subprocess-popen-with-shell-equals-true] - fixed commands on a scratch VM


def _read_audio(path: Path) -> np.ndarray:
    sf = importlib.import_module("soundfile")
    soxr = importlib.import_module("soxr")

    x, sr = sf.read(str(path), dtype="float32", always_2d=True)
    x = x.mean(1)
    if sr != RATE:
        x = soxr.resample(x, sr, RATE)
    return np.asarray(x, np.float32)


def _normalised(x: np.ndarray) -> np.ndarray | None:
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2) + 1e-12))
    return (x / rms * 0.1).astype(np.float16) if rms > SILENT_RMS else None


# --- data --------------------------------------------------------------------------------------


def step_unpack(root: Path) -> None:
    """Join and check the bundle, then unpack it into ROOT/r.

    Raises:
        RuntimeError: the joined bundle does not match its checksum.
    """
    bundle = root / "bundle"
    joined = root / "bundle.tar"
    with joined.open("wb") as out:
        for part in sorted(bundle.glob("p.*")):
            out.write(part.read_bytes())
    want = (bundle / "bundle.sha256").read_text().split()[0]
    digest = hashlib.sha256()
    with joined.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 24), b""):
            digest.update(block)
    if digest.hexdigest() != want:
        msg = f"bundle checksum mismatch: {digest.hexdigest()} != {want}"
        raise RuntimeError(msg)
    (root / "r").mkdir(exist_ok=True)
    with tarfile.open(joined) as tar:
        tar.extractall(root / "r", filter="data")
    joined.unlink()


def step_vocalset(root: Path) -> None:
    """Keep VocalSet's (CC BY 4.0) 15 training singers as one 16 kHz float16 array.

    Reads `$VOCALSET_FULL` (an unpacked `FULL` folder) when set, else downloads the archive.
    """
    full_dir = os.environ.get("VOCALSET_FULL")
    if full_dir:
        full = Path(full_dir)
    else:
        zip_path = root / "VocalSet.zip"
        if not zip_path.exists():
            _run(f"curl -fsSL --retry 8 -o {zip_path} '{VOCALSET_URL}'")
        _run(f"rm -rf {root}/vocalset && unzip -q -o {zip_path} -d {root}/vocalset")
        full = next((root / "vocalset").rglob("FULL"))
    parts, used = [], set()
    for wav in sorted(full.rglob("*.wav")):
        singer = wav.relative_to(full).parts[0]
        if singer in VOCALSET_TEST or wav.name.startswith("._"):
            continue
        x = _read_audio(wav)
        if x.size:
            parts.append(x.astype(np.float16))
            used.add(singer)
    audio = np.concatenate(parts)
    np.save(root / "singing_train.npy", audio)
    log.info("vocalset: %d training singers, %.2f h", len(used), audio.size / RATE / 3600)


def _reply_texts(n: int, rng: np.random.Generator) -> list[str]:
    out = []
    for _ in range(n):
        picks = rng.choice(len(_BODIES), size=int(rng.integers(1, 4)), replace=False)
        body = [_BODIES[int(i)] for i in picks]
        out.append(" ".join([_OPENERS[int(rng.integers(len(_OPENERS)))], *body]))
    return out


def step_replies(root: Path) -> None:
    """Speak replies in Jarvis's own Kokoro voices: the voice a barge-in talks over.

    Runs on this PC in Jarvis's environment (`uv run`), as Kokoro does not install on the VM's
    Python; upload the `replies.npy` it writes.
    """
    from livekit.wakeword._resample import Resampler  # ruff: ignore[import-private-name] - the library's resampler

    from jarvis.audio import make_synthesizer

    rng = np.random.default_rng(SEED)
    data_dir = Path(os.environ.get("JARVIS_DATA_DIR", str(Path.home() / ".local/share/jarvis")))
    parts, synths = [], {}
    for i, text in enumerate(_reply_texts(240, rng)):
        voice = "kokoro:" + REPLY_VOICES[i % len(REPLY_VOICES)]
        speed = round(float(rng.uniform(0.9, 1.15)), 1)
        if (voice, speed) not in synths:
            synths[voice, speed] = make_synthesizer(data_dir, voice, speed)
        pcm, rate = synths[voice, speed](text)
        x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        parts.append(np.asarray(Resampler(rate)(x) if rate != RATE else x, np.float32))
    audio = np.concatenate(parts)
    np.save(root / "replies.npy", audio.astype(np.float16))
    log.info("replies: %d, %.1f min", len(parts), audio.size / RATE / 60)


def step_pool(root: Path) -> None:
    """Noise pool = the deployed models' pool + training singers + replies (x3), as cache-new."""
    base = root / "r" / "cache-ext" / "pools"
    new = root / "cache-new" / "pools"
    new.mkdir(parents=True, exist_ok=True)
    noise = np.load(base / "noise.npy", mmap_mode="r")
    singing = np.load(root / "singing_train.npy", mmap_mode="r")
    replies = np.load(root / "replies.npy")
    parts: list[np.ndarray] = [np.asarray(noise)]
    hop = 30 * RATE  # normalise in 30 s pieces, as the trainer does per file
    for src, reps in ((singing, 1), (replies, 3)):
        for _ in range(reps):
            for s in range(0, src.size, hop):
                piece = _normalised(np.asarray(src[s : s + hop], np.float32))
                if piece is not None:
                    parts.append(piece)
    pool = np.concatenate(parts)
    np.save(new / "noise.npy", pool)
    (new / "rirs.npy").write_bytes((base / "rirs.npy").read_bytes())
    log.info("noise pool: %.2f h -> %.2f h", noise.size / RATE / 3600, pool.size / RATE / 3600)


# --- training ----------------------------------------------------------------------------------


def _phrase(key: str) -> str:
    return {"hey": "hey jarvis", "yo": "yo jarvis"}[key]


def _datasets(root: Path, key: str) -> list[str]:
    r = root / "r"
    name = f"{key}_jarvis"
    sets = [
        r / "work" / "datasets" / name / "steered",
        r / "work" / "datasets" / name / "natural",
        r / "work" / "datasets" / name / "piper1k",
        r / "work" / "datasets" / name / "piper1k_neg",
        r / "gemini" / f"{key}-ds2" / "pos",
        r / "gemini" / f"{key}-ds2" / "neg",
        r / "gemini" / f"{key}-ds2" / "speech",
        r / "r3" / f"oss-{key}" / "qwen_pos",
        r / "r3" / f"oss-{key}" / "qwen_neg",
    ]
    missing = [str(p) for p in sets if not p.is_dir()]
    if missing:
        msg = f"missing training sets: {missing}"
        raise RuntimeError(msg)
    return [str(p) for p in sets]


def _use_cache(root: Path, *, new_pool: bool = True) -> None:
    from livekit.wakeword_train import data

    data.CACHE = root / "cache-new" if new_pool else root / "r" / "cache-ext"


def _export(det: Any, aug: Any, phrase: str, out: Path, tag: str) -> dict[str, Any]:  # ruff: ignore[any-type] - trainer objects
    torch = importlib.import_module("torch")
    from livekit.wakeword_train.export import calibrate, export_streaming
    from livekit.wakeword_train.loop import calibration_logit

    out.mkdir(parents=True, exist_ok=True)
    torch.save(det.state_dict(), out / f"{tag}.pt")
    c = float(calibration_logit(det, target_fpph=0.5, device=None, aug=aug))
    meta = {"wake_word": phrase, "language": "en", "threshold": "0.5"}
    meta["format"] = "livekit-wakeword-v2"
    export_streaming(calibrate(det.cpu(), c), out / f"{tag}.onnx", metadata=meta)
    det.cuda()
    info = {"tag": tag, "phrase": phrase, "calibration_logit": round(c, 4)}
    log.info("exported %s (logit %.3f)", tag, c)
    return info


def _start(phrase: str, pt: Path | None) -> Any:  # ruff: ignore[any-type] - trainer objects
    torch = importlib.import_module("torch")
    from livekit.wakeword_train.encoders import load_pretrained

    det = load_pretrained("standard").bake(phrase)
    if pt is not None:
        det.load_state_dict(torch.load(pt, map_location="cpu", weights_only=True))
    return det.cuda()


def _train(  # ruff: ignore[too-many-arguments] - the trainer's own knobs
    det: Any,  # ruff: ignore[any-type] - trainer objects
    sets: list[str],
    steps: int,
    *,
    finetune: bool,
    seed: int,
    teacher: Any = None,  # ruff: ignore[any-type] - trainer objects
    n_adv: int = 16,
) -> Any:  # ruff: ignore[any-type] - trainer objects
    from livekit.wakeword_train import pipeline
    from livekit.wakeword_train.loop import TrainConfig, default_aug, train

    aug = default_aug(det)
    cfg = TrainConfig(
        steps=steps, aug=replace(aug, p_party=pipeline.STANDARD_P_PARTY), seed=seed, n_adv=n_adv
    )
    if finetune:
        cfg = replace(cfg, lr_head=2e-4, lr_encoder=2e-5, warmup=100, neg_weight=(2.0, 4.0))
    return train(det, sets, cfg, device="cuda", teacher=teacher), aug


def _record(root: Path, info: dict[str, Any], seconds: float) -> None:
    path = root / "out" / "summary.json"
    rows = json.loads(path.read_text()) if path.exists() else []
    rows = [r for r in rows if r["tag"] != info["tag"]] + [{**info, "train_s": round(seconds)}]
    path.write_text(json.dumps(rows, indent=2))


def step_train(root: Path, key: str) -> None:
    """Round 1: the deployed recipe from the pretrained encoder, on the new noise pool."""
    _use_cache(root)
    phrase, t0 = _phrase(key), time.time()
    det, aug = _train(_start(phrase, None), _datasets(root, key), STEPS, finetune=False, seed=SEED)
    _record(root, _export(det, aug, phrase, root / "out", f"{key}_S1"), time.time() - t0)


def _mine_sources(root: Path) -> dict[str, np.ndarray]:
    from livekit.wakeword_train import data

    rng = np.random.default_rng(SEED + 7)
    singing = np.load(root / "singing_train.npy", mmap_mode="r")
    take = min(singing.size, 4 * 3600 * RATE)
    start = int(rng.integers(0, max(1, singing.size - take)))
    want = 3 * 3600 * RATE  # 3 h of the trainer's own negative speech, streamed once
    pool = data.StreamPool(data.negative_speech_files(), buffer_s=want / RATE, seed=SEED + 3)
    deadline = time.time() + 1800
    while pool.filled < want and time.time() < deadline:
        time.sleep(10)
    pool.stop()
    with pool.lock:
        speech = pool.buf[: pool.filled].astype(np.float32) / 32768
    return {
        "singing": np.asarray(singing[start : start + take], np.float32),
        "replies": np.load(root / "replies.npy").astype(np.float32),
        "speech": speech,
    }


def _frame_scores(onnx: Path, audio: np.ndarray) -> np.ndarray:
    import onnxruntime as ort
    from livekit.wakeword import WakeWordModel

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    model = WakeWordModel()
    model.load_model(onnx, model_name="m", sess_options=opts)
    n = audio.size // FRAME
    pcm = np.clip(audio * 32768, -32768, 32767).astype(np.int16)
    out = np.zeros(n, np.float32)
    for j in range(n):
        out[j] = float(model.predict(pcm[j * FRAME : (j + 1) * FRAME])["m"])
    return out


def _windows(audio: np.ndarray, scores: np.ndarray, limit: int) -> list[tuple[float, np.ndarray]]:
    hits: list[tuple[float, np.ndarray]] = []
    ready = 0
    for j in np.flatnonzero(scores >= MINE_FLOOR):
        if j < ready:
            continue
        end = min(audio.size, (int(j) + 1) * FRAME + int(0.3 * RATE))
        clip = audio[max(0, end - WINDOW) : end]
        hits.append((float(scores[j]), clip.astype(np.float32)))
        ready = int(j) + MINE_COOLDOWN_FRAMES
    hits.sort(key=lambda h: -h[0])
    return hits[:limit]


def _score_job(job: tuple[str, str, np.ndarray]) -> tuple[str, np.ndarray]:
    onnx, name, audio = job
    return name, _frame_scores(Path(onnx), audio)


def step_mine(root: Path, key: str, tag: str) -> None:
    """Score the mining sources with ROOT/out/<tag>.onnx and keep each window it scores >= 0.18."""
    from concurrent.futures import ProcessPoolExecutor

    shard_writer = importlib.import_module("livekit_wakeword_bench.dataset").ShardWriter

    _use_cache(root)
    phrase = _phrase(key)
    sources = _mine_sources(root)
    onnx = root / "out" / f"{tag}.onnx"
    jobs = []
    for name, audio in sources.items():  # split each source so all cores score it
        step = max(FRAME, (audio.size // 10) // FRAME * FRAME)
        jobs += [(str(onnx), name, audio[s : s + step]) for s in range(0, audio.size, step)]
    scored: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
    with ProcessPoolExecutor(10) as pool:
        for (name, scores), (_o, _n, audio) in zip(pool.map(_score_job, jobs), jobs, strict=True):
            scored.setdefault(name, []).append((audio, scores))
    out = root / "mined" / tag
    writer = shard_writer(out, "train", RATE)
    counts = {}
    keep: list[np.ndarray] = []
    kinds: list[str] = []
    for name, pieces in scored.items():
        hits = [h for audio, scores in pieces for h in _windows(audio, scores, MINE_PER_SOURCE)]
        hits = sorted(hits, key=lambda h: -h[0])[:MINE_PER_SOURCE]
        counts[name] = len(hits)
        for i, (score, clip) in enumerate(hits):
            padded = np.zeros(WINDOW, np.float32)
            padded[WINDOW - clip.size :] = clip
            keep.append(np.clip(padded * 32768, -32768, 32767).astype(np.int16))
            kinds.append(name)
            writer.add(
                clip,
                {
                    "id": f"mined-{tag}-{name}-{i:05d}",
                    "label": 0,
                    "category": "adversarial",
                    "wake_word": phrase,
                    "text": "",
                    "text_form": "isolated",
                    "phrase": "",
                    "provider": f"mined:{name}",
                    "model": tag,
                    "voice_id": name,
                    "voice_name": name,
                    "gender": "unknown",
                    "accent": "",
                    "speed": 1.0,
                    "level_dbfs": round(score, 4),
                    "onset_s": 0.0,
                    "offset_s": clip.size / RATE,
                    "phrase_onset_s": 0.0,
                    "phrase_offset_s": clip.size / RATE,
                    "tts_input": "",
                },
            )
    writer.flush()
    np.savez(out / "windows.npz", audio=np.stack(keep), kind=np.array(kinds))
    hours = {k: round(v.size / RATE / 3600, 2) for k, v in sources.items()}
    (out / "mined.json").write_text(json.dumps({"counts": counts, "hours": hours}, indent=2))
    log.info("mined %s: %s over %s h", tag, counts, hours)


def step_hnm(  # ruff: ignore[too-many-arguments] - three ablation switches
    root: Path,
    key: str,
    start_tag: str,
    tag: str,
    *,
    new_pool: bool = True,
    mined: bool = True,
    distil: bool = False,
    n_adv: int = 16,
) -> None:
    """Round 2: continue from START_TAG, with the mined windows as extra confusables if `mined`.

    `new_pool` picks the noise pool with singing and replies; False keeps the deployed models' own.
    `distil` keeps a frozen copy of the start model as teacher, so the scores on everything but
    the confusables stay close to it while the mined windows are learnt. `n_adv` is the number of
    confusables (similar phrases and mined windows) in each batch; the trainer's default is 16.
    """
    _use_cache(root, new_pool=new_pool)
    phrase, t0 = _phrase(key), time.time()
    pt = root / "out" / f"{start_tag}.pt"
    pt = pt if pt.exists() else root / "r" / "models" / f"{start_tag}.pt"
    det = _start(phrase, pt)
    teacher = _start(phrase, pt) if distil else None
    sets = [*_datasets(root, key), *([str(root / "mined" / start_tag)] if mined else [])]
    det, aug = _train(
        det, sets, HNM_STEPS, finetune=True, seed=SEED + 1, teacher=teacher, n_adv=n_adv
    )
    _record(root, _export(det, aug, phrase, root / "out", tag), time.time() - t0)


# --- Stage-2 verifier (ADR 0049) ---------------------------------------------------------------

S2_WIN = 2 * RATE  # the runtime's window: the 2.0 s that end at the Stage-1 trigger frame
S2_POS = 12000  # positive windows per phrase
S2_ADV = 6000  # confusable windows per phrase
S2_CROPS = 6000  # plain singing, reply and pool crops, each


class _Aug:
    """Room echo, noise at an SNR and a random level: close to the trainer's own augmentation."""

    def __init__(self, root: Path, rng: np.random.Generator) -> None:
        pools = root / "cache-new" / "pools"
        self.noise = np.load(pools / "noise.npy", mmap_mode="r")
        self.rirs = np.load(pools / "rirs.npy", mmap_mode="r")
        self.rng = rng

    def crop(self, src: np.ndarray) -> np.ndarray:
        s = int(self.rng.integers(0, max(1, src.size - S2_WIN)))
        out = np.zeros(S2_WIN, np.float32)
        piece = np.asarray(src[s : s + S2_WIN], np.float32)
        out[: piece.size] = piece
        return out

    def __call__(self, w: np.ndarray, *, speech: bool = True) -> np.ndarray:
        rng = self.rng
        if speech and rng.random() < P_ROOM:
            r = np.asarray(self.rirs[int(rng.integers(len(self.rirs)))], np.float32)
            n = S2_WIN + r.size
            w = np.fft.irfft(np.fft.rfft(w, n) * np.fft.rfft(r, n), n)[:S2_WIN].astype(np.float32)
        if speech and rng.random() < P_NOISE:
            noise = self.crop(self.noise)
            p_sig = float(np.mean(w**2)) + 1e-10
            p_noise = float(np.mean(noise**2)) + 1e-10
            snr = rng.uniform(-3.0, 25.0)
            w += noise * np.sqrt(p_sig / (p_noise * 10 ** (snr / 10)))
        peak = float(np.abs(w).max()) + 1e-9
        return (w / peak * 10 ** (rng.uniform(-40.0, -3.0) / 20)).astype(np.float32)


def _placed(clip: np.ndarray, end: int, rng: np.random.Generator) -> np.ndarray:
    """Put the phrase end 0 to 0.4 s before the window end, as Stage-1 fires just after it."""
    end_at = S2_WIN - int(rng.uniform(0.0, 0.4) * RATE)
    st = end_at - end
    out = np.zeros(S2_WIN, np.float32)
    a, b = max(0, st), min(S2_WIN, st + clip.size)
    if b > a:
        out[a:b] = clip[a - st : b - st].astype(np.float32) / 32768
    return out


def step_s2data(root: Path) -> None:  # ruff: ignore[too-many-locals] - one pass over every source
    """Build the Stage-2 windows: labels [hey, yo, singing] with a mask for unknown entries."""
    from livekit.wakeword_train import data

    _use_cache(root)
    rng = np.random.default_rng(SEED + 11)
    aug = _Aug(root, rng)
    xs: list[np.ndarray] = []
    ys: list[tuple[float, float, float]] = []
    ms: list[tuple[float, float, float]] = []

    def add(w: np.ndarray, y: tuple[float, float, float], m: tuple[float, float, float]) -> None:
        xs.append(np.clip(w * 32768, -32768, 32767).astype(np.int16))
        ys.append(y)
        ms.append(m)

    for cls, key in enumerate(("hey", "yo")):
        sets = data.load_clipsets(_datasets(root, key))
        pos, adv = sets["positive"], sets["adversarial"]
        for _ in range(S2_POS):
            i = int(rng.integers(len(pos)))
            y = (1.0, 0.0, 0.0) if cls == 0 else (0.0, 1.0, 0.0)
            add(aug(_placed(pos.clip(i), int(pos.ends[i]), rng)), y, (1.0, 1.0, 0.0))
        for _ in range(S2_ADV):  # may hold the other phrase, so only this class is known
            i = int(rng.integers(len(adv)))
            m = (1.0, 0.0, 0.0) if cls == 0 else (0.0, 1.0, 0.0)
            add(aug(_placed(adv.clip(i), int(adv.ends[i]), rng)), (0.0, 0.0, 0.0), m)
    for tag in ("hey_S1", "yo_S1", "hey_Q", "yo_Q"):
        path = root / "mined" / tag / "windows.npz"
        if not path.exists():
            continue
        mined = np.load(path)
        for w, kind in zip(mined["audio"], mined["kind"], strict=True):
            shift = int(rng.uniform(0.2, 0.4) * RATE)  # the trigger is at or just before the peak
            win = w[WINDOW - shift - S2_WIN : WINDOW - shift].astype(np.float32) / 32768
            sung = 1.0 if kind == "singing" else 0.0
            add(aug(win, speech=False), (0.0, 0.0, sung), (1.0, 1.0, 1.0))
    singing = np.load(root / "singing_train.npy", mmap_mode="r")
    replies = np.load(root / "replies.npy", mmap_mode="r")
    for _ in range(S2_CROPS):
        add(aug(aug.crop(singing), speech=False), (0.0, 0.0, 1.0), (1.0, 1.0, 1.0))
        add(aug(aug.crop(replies)), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0))
        add(aug(aug.crop(aug.noise), speech=False), (0.0, 0.0, 0.0), (1.0, 1.0, 0.0))
    order = rng.permutation(len(xs))
    (root / "s2").mkdir(exist_ok=True)
    np.savez(
        root / "s2" / "windows.npz",
        x=np.stack(xs)[order],
        y=np.array(ys, np.float32)[order],
        m=np.array(ms, np.float32)[order],
    )
    log.info("stage-2 windows: %d", len(xs))


def step_s2train(root: Path) -> None:  # ruff: ignore[too-many-locals] - a plain training loop
    """Train the Stage-2 verifier on the windows and export FP32 and INT8 ONNX (90/10 split)."""
    torch = importlib.import_module("torch")

    sys.path.insert(0, str(root))
    import wake_colab_stage2 as s2

    d = np.load(root / "s2" / "windows.npz")
    x = torch.from_numpy(d["x"])
    y = torch.from_numpy(d["y"])
    m = torch.from_numpy(d["m"])
    n_val = len(x) // 10
    torch.manual_seed(SEED)
    cfg = s2.VerifierConfig(epochs=14, batch_size=128)
    model = s2.build_verifier_module(cfg).cuda()
    opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=1e-2)
    steps = cfg.epochs * ((len(x) - n_val) // cfg.batch_size)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=cfg.lr, total_steps=steps)
    bce = torch.nn.BCEWithLogitsLoss(reduction="none")

    def batch(idx: torch.Tensor) -> tuple[Any, Any, Any]:
        xb = x[idx].cuda().float() / 32768
        gain = torch.exp(torch.empty(len(idx), 1, device="cuda").uniform_(-0.7, 0.7))
        return xb * gain, y[idx].cuda(), m[idx].cuda()

    history = []
    for epoch in range(cfg.epochs):
        model.train()
        perm = torch.randperm(len(x) - n_val) + n_val
        total = 0.0
        for k in range(0, len(perm) - cfg.batch_size + 1, cfg.batch_size):
            xb, yb, mb = batch(perm[k : k + cfg.batch_size])
            loss = (bce(model.forward_logits(xb), yb) * mb).sum() / mb.sum().clamp(min=1)
            opt.zero_grad()
            loss.backward()
            opt.step()
            sched.step()
            total += float(loss)
        model.eval()
        with torch.no_grad():
            chunks = [torch.arange(k, min(k + 256, n_val)) for k in range(0, n_val, 256)]
            probs = torch.cat([model(batch(idx)[0]) for idx in chunks])
        yv, mv = y[:n_val].cuda(), m[:n_val].cuda()
        acc = (((probs >= ACCEPT).float() == yv).float() * mv).sum(0) / mv.sum(0).clamp(min=1)
        row = {
            "epoch": epoch,
            "loss": round(total, 2),
            "val_acc": [round(float(a), 4) for a in acc],
        }
        history.append(row)
        log.info("s2 %s", row)
    out = root / "out"
    torch.save(model.state_dict(), out / "wake_verifier.pt")
    int8 = out / "wake_verifier_int8.onnx"
    s2.export_verifier_onnx(model, out / "wake_verifier_fp32.onnx", out_int8=int8)
    (out / "s2_history.json").write_text(json.dumps(history, indent=2))


STEPS_TABLE = {
    "unpack": step_unpack,
    "vocalset": step_vocalset,
    "replies": step_replies,
    "pool": step_pool,
    "s2data": step_s2data,
    "s2train": step_s2train,
}


MINE_STARTS = {"mine": "S1", "minedep": "Q"}  # step -> the model whose hits are mined
FINETUNES: dict[str, tuple[str, str, dict[str, Any]]] = {  # step -> start, result, switches
    "hnm": ("S1", "S2", {}),
    "qft": ("Q", "QF", {}),
    "qfa": ("Q", "QFA", {"new_pool": False}),  # ablation: mined windows, the deployed pool
    "qfb": ("Q", "QFB", {"mined": False}),  # ablation: the new pool, no mined windows
    "qfk": ("Q", "QFK", {"distil": True}),  # both, the deployed model as teacher
    "qfc": ("Q", "QFC", {"distil": True, "n_adv": 32}),  # qfk with twice the confusables
}


def run_step(root: Path, step: str) -> None:
    """Run one named step unless its marker exists.

    Raises:
        ValueError: the step is unknown.
    """
    marker = _marker(root, step)
    if marker.exists():
        log.info("skip %s", step)
        return
    t0 = time.time()
    log.info("=== %s", step)
    if step in STEPS_TABLE:
        STEPS_TABLE[step](root)
    else:
        action, key = step.split("-", 1)
        if action == "train":
            step_train(root, key)
        elif action in MINE_STARTS:
            step_mine(root, key, f"{key}_{MINE_STARTS[action]}")
        elif action in FINETUNES:
            start, end, switches = FINETUNES[action]
            step_hnm(root, key, f"{key}_{start}", f"{key}_{end}", **switches)
        else:
            msg = f"unknown step {step!r}"
            raise ValueError(msg)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{time.time() - t0:.0f}\n")
    log.info("=== %s done in %.0f s", step, time.time() - t0)


def main(argv: list[str]) -> int:
    """Run the named steps in order."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    root = Path(argv[0])
    for step in argv[1:]:
        run_step(root, step)
    log.info("ALL STEPS DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

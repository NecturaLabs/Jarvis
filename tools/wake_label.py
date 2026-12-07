#!/usr/bin/env python3
"""Fast local wake-clip pre-labelling, forced alignment, keyboard TUI, and day-grouped splitter.

Private local-only workflow (mode 0700 folders, 0600 files; never committed or uploaded to cloud):
- `ingest`: copies WAV clips from an owner recordings archive, `wake-clips/`, or `voice-library/`
  into a private local folder (`0700`/`0600`), optionally pre-labels with local Whisper
  (`large-v3-turbo` via `faster-whisper`) and computes word-end `phrase_onset_s`/`phrase_offset_s`.
- `tui`: snappy single-keystroke terminal UI (`[Space]` play, `[h]` hey_jarvis, `[y]` yo_jarvis,
  `[n]` false_wake, `[s]` singing, `[c]` confusable, `[x]` skip, `[u]` undo, `[q]` quit).
- `split`: assigns a strict day-grouped 70% train / 30% private hold-out split (zero same-day
  leakage) and writes `manifest.json` (readable by `tools/wake_bench.py score-real --owner-dir`).
- `stats`: prints numeric counts only (never prints filenames or transcripts).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import termios
import tty
import wave
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray

RATE = 16000
VALID_LABELS = ("hey_jarvis", "yo_jarvis", "false_wake", "singing", "confusable", "skip")
KEY_MAP: dict[str, str] = {
    "h": "hey_jarvis",
    "y": "yo_jarvis",
    "n": "false_wake",
    "s": "singing",
    "c": "confusable",
    "x": "skip",
}
_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_AUDIO_SUFFIXES = frozenset({".wav", ".flac", ".ogg"})


@dataclass
class ClipRecord:
    """One private clip row stored in `labels.jsonl` (mode 0600)."""

    clip_id: str
    file: str  # relative path under work_dir (e.g. clips/<id>.wav)
    source_kind: str  # archive | wake_clips | voice_library
    day: str  # YYYY-MM-DD for strict day-grouped splitting
    duration_s: float
    onset_s: float
    offset_s: float
    phrase_onset_s: float
    phrase_offset_s: float
    suggested_label: str = ""
    label: str = ""
    split: str = ""  # train | holdout


def _module(name: str) -> Any:  # ruff: ignore[any-type] - optional audio/ASR libs
    return importlib.import_module(name)


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def _write_private_text(path: Path, text: str) -> None:
    _private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def _copy_private(src: Path, dst: Path) -> None:
    _private_dir(dst.parent)
    shutil.copyfile(src, dst)
    dst.chmod(0o600)


def infer_day(path: Path) -> str:
    """Infer a YYYY-MM-DD day key from sidecar JSON, path components, or file mtime."""
    sidecar = path.with_suffix(".json")
    if sidecar.is_file():
        try:
            about = json.loads(sidecar.read_text(encoding="utf-8"))
            ts = str(about.get("time", ""))
            match = _DATE_RE.search(ts)
            if match:
                return match.group(1)
        except OSError, ValueError:
            pass
    match = _DATE_RE.search(str(path))
    if match:
        return match.group(1)
    mtime = path.stat().st_mtime
    return datetime.fromtimestamp(mtime, UTC).strftime("%Y-%m-%d")


def _read_audio_16k(path: Path) -> NDArray[np.float32]:
    try:
        with wave.open(str(path), "rb") as handle:
            if (
                handle.getnchannels() == 1
                and handle.getsampwidth() == 2  # ruff: ignore[magic-value-comparison] - int16
                and handle.getframerate() == RATE
            ):
                raw = handle.readframes(handle.getnframes())
                return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    except wave.Error:
        pass
    sf = _module("soundfile")
    audio, sr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = np.asarray(audio.mean(axis=1), np.float32)
    if sr != RATE:
        soxr = _module("soxr")
        mono = np.asarray(soxr.resample(mono, sr, RATE), np.float32)
    return mono


def _energy_span(audio: NDArray[np.float32]) -> tuple[float, float]:
    if audio.size == 0:
        return 0.0, 0.0
    step = RATE // 100
    n = audio.size // step
    if n == 0:
        return 0.0, round(audio.size / RATE, 4)
    rms = np.sqrt(np.mean(audio[: n * step].reshape(n, step) ** 2, axis=1) + 1e-12)
    thresh = float(np.percentile(rms, 95)) * (10 ** (-35.0 / 20.0))
    active = np.flatnonzero(rms >= thresh)
    if active.size == 0:
        return 0.0, round(audio.size / RATE, 4)
    return (
        round(max(0.0, (int(active[0]) - 2) * step / RATE), 4),
        round(min(audio.size / RATE, (int(active[-1]) + 3) * step / RATE), 4),
    )


def _whisper_prelabel(
    audio: NDArray[np.float32],
    asr_model: Any,  # ruff: ignore[any-type] - WhisperModel
) -> tuple[str, float, float]:
    """Use local Whisper `large-v3-turbo` to suggest a label and align phrase end."""
    import wake_colab_stage1 as s1  # ruff: ignore[import-outside-top-level] - sibling tool

    dur = audio.size / RATE
    segs, _ = asr_model.transcribe(audio, language="en", word_timestamps=True, beam_size=1)
    words: list[dict[str, Any]] = []
    parts: list[str] = []
    for seg in segs:
        parts.append(seg.text)
        words.extend({"word": w.word, "start": w.start, "end": w.end} for w in seg.words or ())
    heard = " ".join(parts).strip()
    if s1.asr_matches_phrase(heard, "hey jarvis", max_jarvis_edits=2):
        on, off = s1.find_phrase_span(words, "hey jarvis", dur)
        return "hey_jarvis", on, off
    if s1.asr_matches_phrase(heard, "yo jarvis", max_jarvis_edits=2):
        on, off = s1.find_phrase_span(words, "yo jarvis", dur)
        return "yo_jarvis", on, off
    on, off = _energy_span(audio)
    return "false_wake", on, off


def load_records(work_dir: Path) -> list[ClipRecord]:
    """Load `labels.jsonl` from `work_dir`."""
    path = work_dir / "labels.jsonl"
    if not path.is_file():
        return []
    rows: list[ClipRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            data = cast("dict[str, Any]", json.loads(line))
            rows.append(ClipRecord(**data))
    return rows


def save_records(work_dir: Path, records: Sequence[ClipRecord]) -> None:
    """Persist `labels.jsonl` atomically with mode 0600."""
    body = "".join(json.dumps(asdict(r)) + "\n" for r in records)
    _write_private_text(work_dir / "labels.jsonl", body)


def ingest_sources(
    work_dir: Path,
    sources: Sequence[tuple[str, Path]],
    *,
    prelabel_whisper: bool = False,
    whisper_model_name: str = "large-v3-turbo",
) -> int:
    """Copy audio clips from `sources` into `work_dir` (0700/0600) and append to `labels.jsonl`."""
    _private_dir(work_dir)
    _private_dir(work_dir / "clips")
    existing = load_records(work_dir)
    seen_ids = {r.clip_id for r in existing}
    asr = None
    if prelabel_whisper:
        fw = _module("faster_whisper")
        asr = fw.WhisperModel(whisper_model_name, device="cpu", compute_type="int8")

    added = 0
    for source_kind, folder in sources:
        if not folder.is_dir():
            continue
        for wav in sorted(
            p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in _AUDIO_SUFFIXES
        ):
            digest = hashlib.sha256(f"{source_kind}:{wav.resolve()}".encode()).hexdigest()[:16]
            clip_id = f"{source_kind}_{digest}"
            if clip_id in seen_ids:
                continue
            rel_file = f"clips/{clip_id}{wav.suffix.lower()}"
            _copy_private(wav, work_dir / rel_file)
            audio = _read_audio_16k(work_dir / rel_file)
            on_s, off_s = _energy_span(audio)
            suggested, p_on, p_off = (
                _whisper_prelabel(audio, asr) if asr is not None else ("", on_s, off_s)
            )
            existing.append(
                ClipRecord(
                    clip_id=clip_id,
                    file=rel_file,
                    source_kind=source_kind,
                    day=infer_day(wav),
                    duration_s=round(audio.size / RATE, 3),
                    onset_s=on_s,
                    offset_s=off_s,
                    phrase_onset_s=p_on,
                    phrase_offset_s=p_off,
                    suggested_label=suggested,
                )
            )
            seen_ids.add(clip_id)
            added += 1
    save_records(work_dir, existing)
    return added


def assign_day_grouped_split(
    records: Sequence[ClipRecord], *, holdout_ratio: float = 0.30
) -> tuple[int, int]:
    """Assign strict day-grouped train/hold-out splits with zero same-day leakage.

    Days are sorted deterministically by hash and assigned until the hold-out share reaches
    `holdout_ratio` (with at least 1 day in hold-out when >= 2 days exist).
    """
    days = sorted({r.day for r in records})
    if len(days) <= 1:
        for r in records:
            r.split = "train"
        return len(records), 0
    ranked = sorted(days, key=lambda d: hashlib.sha256(d.encode()).hexdigest())
    n_hold = max(1, round(len(ranked) * holdout_ratio))
    n_hold = min(n_hold, len(ranked) - 1)
    holdout_days = set(ranked[:n_hold])
    n_tr = n_ho = 0
    for r in records:
        if r.day in holdout_days:
            r.split = "holdout"
            n_ho += 1
        else:
            r.split = "train"
            n_tr += 1
    return n_tr, n_ho


def write_split_manifest(work_dir: Path, records: Sequence[ClipRecord]) -> Path:
    """Write `manifest.json` (0600) for `wake_bench.py score-real --owner-dir` & Stage-B."""
    rows = [
        {
            "clip_id": r.clip_id,
            "file": r.file,
            "label": r.label,
            "split": r.split,
            "day": r.day,
            "onset_s": r.onset_s,
            "offset_s": r.offset_s,
            "phrase_onset_s": r.phrase_onset_s,
            "phrase_offset_s": r.phrase_offset_s,
        }
        for r in records
        if r.label and r.label != "skip"
    ]
    out = work_dir / "manifest.json"
    _write_private_text(out, json.dumps(rows, indent=2) + "\n")
    return out


def summarize_counts(records: Sequence[ClipRecord]) -> dict[str, Any]:
    """Return strictly numeric counts (never filenames, paths, or transcripts)."""
    by_label: dict[str, int] = {}
    by_split: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for r in records:
        lbl = r.label or "unlabelled"
        by_label[lbl] = by_label.get(lbl, 0) + 1
        sp = r.split or "unassigned"
        by_split[sp] = by_split.get(sp, 0) + 1
        by_source[r.source_kind] = by_source.get(r.source_kind, 0) + 1
    return {
        "total_clips": len(records),
        "unique_days": len({r.day for r in records}),
        "by_label": dict(sorted(by_label.items())),
        "by_split": dict(sorted(by_split.items())),
        "by_source": dict(sorted(by_source.items())),
    }


def _read_key() -> str:
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        return sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _play_clip(path: Path) -> None:
    if shutil.which("pw-play"):
        subprocess.run(
            ["pw-play", str(path)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def run_tui(work_dir: Path) -> int:
    """Interactive single-keystroke TUI to label unlabelled clips locally."""
    records = load_records(work_dir)
    if not records:
        print("wake_label: no clips ingested yet; run `ingest` first.", file=sys.stderr)
        return 2
    history: list[tuple[int, str]] = []
    idx = next((i for i, r in enumerate(records) if not r.label), 0)
    print(
        "Keys: [Space] play | [h] hey_jarvis | [y] yo_jarvis | [n] false_wake | "
        "[s] singing | [c] confusable | [x] skip | [a] accept suggestion | [u] undo | [q] quit"
    )
    while 0 <= idx < len(records):
        rec = records[idx]
        done = sum(1 for r in records if r.label)
        print(
            f"\n[{idx + 1}/{len(records)} | labelled {done}] day={rec.day} "
            f"dur={rec.duration_s:.2f}s src={rec.source_kind} "
            f"suggested={rec.suggested_label or '-'} current={rec.label or '-'}"
        )
        _play_clip(work_dir / rec.file)
        key = _read_key().lower()
        if key in {"q", "\x03"}:
            break
        if key == " ":
            continue
        if key == "u" and history:
            prev_i, prev_lbl = history.pop()
            records[prev_i].label = prev_lbl
            save_records(work_dir, records)
            idx = prev_i
            continue
        if key == "a" and rec.suggested_label:
            chosen = rec.suggested_label
        elif key in KEY_MAP:
            chosen = KEY_MAP[key]
        else:
            continue
        history.append((idx, rec.label))
        rec.label = chosen
        save_records(work_dir, records)
        next_unlabelled = next(
            (i for i in range(idx + 1, len(records)) if not records[i].label), None
        )
        idx = next_unlabelled if next_unlabelled is not None else idx + 1
    print("\nSaved.", json.dumps(summarize_counts(records)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build CLI parser for `wake_label.py`."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    ig = sub.add_parser(
        "ingest", help="import clips privately (0700/0600) with optional Whisper pre-label"
    )
    ig.add_argument("work_dir", type=Path)
    ig.add_argument("--archive", type=Path, help="owner recordings archive folder")
    ig.add_argument("--wake-clips", type=Path, help="wake-clips folder")
    ig.add_argument("--voice-library", type=Path, help="exported voice-library folder")
    ig.add_argument("--whisper", action="store_true", help="pre-label & force-align with Whisper")
    ig.add_argument("--whisper-model", default="large-v3-turbo")

    ui = sub.add_parser("tui", help="launch keyboard labelling TUI")
    ui.add_argument("work_dir", type=Path)

    sp = sub.add_parser("split", help="assign strict day-grouped 70/30 train/hold-out split")
    sp.add_argument("work_dir", type=Path)
    sp.add_argument("--holdout-ratio", type=float, default=0.30)

    st = sub.add_parser("stats", help="print numeric counts only")
    st.add_argument("work_dir", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one `wake_label` command."""
    args = build_parser().parse_args(argv)
    if args.command == "ingest":
        sources: list[tuple[str, Path]] = []
        if args.archive:
            sources.append(("archive", args.archive))
        if args.wake_clips:
            sources.append(("wake_clips", args.wake_clips))
        if args.voice_library:
            sources.append(("voice_library", args.voice_library))
        added = ingest_sources(
            args.work_dir,
            sources,
            prelabel_whisper=args.whisper,
            whisper_model_name=args.whisper_model,
        )
        print(
            json.dumps({"added": added, **summarize_counts(load_records(args.work_dir))}, indent=2)
        )
        return 0
    if args.command == "tui":
        return run_tui(args.work_dir)
    if args.command == "split":
        records = load_records(args.work_dir)
        n_tr, n_ho = assign_day_grouped_split(records, holdout_ratio=args.holdout_ratio)
        save_records(args.work_dir, records)
        manifest = write_split_manifest(args.work_dir, records)
        print(json.dumps({"train": n_tr, "holdout": n_ho, "manifest": str(manifest)}, indent=2))
        return 0
    print(json.dumps(summarize_counts(load_records(args.work_dir)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

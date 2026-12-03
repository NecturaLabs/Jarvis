#!/usr/bin/env python3
"""List the wake clips Jarvis kept (`audio.keep_wake_clips`, ADR 0038) and copy them for a retrain.

The clips are the owner's own microphone: the audio of each wake (`wake-*`, how it ended) and of
the tries before a wake that fell short of its score (`near-*`, `kind: "near_miss"`). This lists
them with their kind, model, score, threshold and time, and with a destination copies the WAV and
JSON files of the ones chosen there, as a folder only the owner can open (0700, files 0600). It
sends, plays and changes nothing; the originals stay where Jarvis keeps them.

    uv run python tools/wake_clips_export.py
    uv run python tools/wake_clips_export.py --kind near_miss
    uv run python tools/wake_clips_export.py ~/wake-retrain/clips --kind near_miss

Exit status: 0 done, 2 the folder has no clips or cannot be read or written.
"""

import argparse
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import paths

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_FAILED = 2
KINDS = ("wake", "near_miss")


@dataclass(frozen=True, slots=True)
class Clip:
    """One kept clip: its WAV file and what its JSON file says."""

    wav: Path
    kind: str
    model: str
    score: float
    threshold: float
    time: str
    detail: str  # how the wake ended, or how long before the wake the try was


def read_clips(folder: Path) -> list[Clip]:
    """Return the clips in `folder`, oldest first, leaving out a WAV file with no readable JSON."""
    clips: list[Clip] = []
    for wav in sorted(folder.glob("*.wav")):
        try:
            about: dict[str, Any] = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
            near = about.get("kind") == "near_miss"
            clips.append(
                Clip(
                    wav,
                    "near_miss" if near else "wake",
                    str(about["wake_word"]),
                    float(about["score"]),
                    float(about["threshold"]),
                    str(about["time"]),
                    f"{about['seconds_before']} s before the wake"
                    if near
                    else str(about["outcome"]),
                )
            )
        except OSError, ValueError, KeyError, TypeError:
            print(f"wake_clips_export: skipped {wav.name}: no readable JSON file", file=sys.stderr)
    return sorted(clips, key=lambda clip: clip.time)


def listing(clips: Sequence[Clip]) -> str:
    """Return one line per clip: time, kind, model, score over threshold, and the detail."""
    return "\n".join(
        f"{clip.time}  {clip.kind:9}  {clip.model}  {clip.score:.2f}/{clip.threshold:.2f}  "
        f"{clip.detail}  {clip.wav.name}"
        for clip in clips
    )


def copy_clips(clips: Sequence[Clip], destination: Path) -> int:
    """Copy each clip's WAV and JSON files into `destination` (0600, in a 0700 folder).

    Return how many clips were copied.

    Raises:
        OSError: the destination cannot be made or written, or is the folder the clips are in.
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    for clip in clips:
        if clip.wav.parent.resolve() == destination.resolve():
            msg = "the destination is the folder the clips are kept in"
            raise OSError(msg)
        for source in (clip.wav, clip.wav.with_suffix(".json")):
            target = destination / source.name
            shutil.copyfile(source, target)
            target.chmod(0o600)
    return len(clips)


def build_parser() -> argparse.ArgumentParser:
    """Return the command line."""
    parser = argparse.ArgumentParser(
        prog="wake_clips_export.py", description="List the kept wake clips, and copy them."
    )
    parser.add_argument(
        "destination", nargs="?", type=Path, help="copy the clips here (omit it to only list)"
    )
    parser.add_argument("--kind", choices=KINDS, help="only this kind of clip")
    parser.add_argument(
        "--folder", type=Path, help="the folder the clips are kept in (default: Jarvis's own)"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """List the clips, copy them when asked, and return the exit status."""
    args = build_parser().parse_args(argv)
    folder: Path = args.folder or paths.wake_clips_dir()
    try:
        clips = [c for c in read_clips(folder) if args.kind in {None, c.kind}]
    except OSError as exc:
        print(f"wake_clips_export: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_FAILED
    if not clips:
        print(
            f"wake_clips_export: no clips in {folder} (is audio.keep_wake_clips on?)",
            file=sys.stderr,
        )
        return EXIT_FAILED
    print(listing(clips))
    if args.destination is None:
        return 0
    try:
        count = copy_clips(clips, args.destination)
    except OSError as exc:
        print(f"wake_clips_export: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_FAILED
    print(f"copied {count} clips to {args.destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

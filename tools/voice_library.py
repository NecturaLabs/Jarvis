#!/usr/bin/env python3
"""Export training sets from the voice library Jarvis kept (`audio.keep_request_audio`, ADR 0044).

The library holds every request said to Jarvis, from the microphone and from PC audio: each one
a WAV file from the wake through the request that was transcribed, with a JSON sidecar that
says where the wake ended (`wake_end_sample`) and what was heard (`text`). This writes three
sets from it, in the layout the wake retrain reads:

- `positive/`: the wake segment of microphone recordings that began with a wake word, were
  taken as the owner's (PC audio did not hear that wake too) and led to a request that was
  answered or cut off. Its label is the wake phrase. The request's own transcript starts after
  the wake, so `--asr-filter` hears each wake segment with Jarvis's speech-to-text and drops
  one whose start is not a wake phrase.
- `negative/`: the owner's voice as hard negatives: the request with the wake cut away, from the
  same microphone recordings and from follow-ups, leaving out any whose transcript holds a wake
  phrase.
- `stt/`: a speech-to-text evaluation set: each request (microphone and PC audio) that was
  answered or cut off and has a transcript, the transcript as its label. The label is what Jarvis
  heard, not a checked one.

`manifest.jsonl` has a line per file written: its set, file, label and where it came from. The
copy is a folder only the owner can open (0700, files 0600). It sends nothing anywhere, and the
library stays as it was. Without a destination it only counts.

    uv run python tools/voice_library.py
    uv run python tools/voice_library.py ~/wake-retrain/library
    uv run python tools/voice_library.py ~/wake-retrain/library --asr-filter --phrase "hey jarvis"

Exit status: 0 done, 2 no library, or the destination cannot be written or is inside the library.
"""

import argparse
import io
import json
import os
import re
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np

from jarvis import paths
from jarvis.audio import RATE, write_wav

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from numpy.typing import NDArray

EXIT_FAILED = 2
SETS = ("positive", "negative", "stt")
TAKEN = frozenset({"answered", "cut_off"})  # a request followed the wake
_NOT_WORD = re.compile(r"[^\w]+")


@dataclass(frozen=True, slots=True)
class Kept:
    """One recording of the library: its WAV file and what its sidecar says."""

    wav: Path
    about: dict[str, Any]

    @property
    def name(self) -> str:
        """The recording as the library names it: its day and file."""
        return f"{self.wav.parent.name}/{self.wav.name}"

    @property
    def wake_end(self) -> int:
        """The sample where the wake ended and the request began (0: no wake segment)."""
        return int(self.about.get("wake_end_sample") or 0)

    @property
    def owners(self) -> bool:
        """Whether it is the owner's microphone: taken as theirs, and PC audio did not hear it."""
        return (
            self.about.get("source") == "mic"
            and self.about.get("origin") == "owner_speech"
            and not self.about.get("heard_in_pc_audio")
        )

    @property
    def text(self) -> str:
        """The transcript, the request's label."""
        return str(self.about.get("text") or "")


def words(text: str) -> str:
    """Return `text` in lower case with its punctuation gone: "Yo, Jarvis!" is "yo jarvis"."""
    return " ".join(_NOT_WORD.sub(" ", text.lower()).replace("_", " ").split())


def _sidecar(wav: Path) -> dict[str, Any] | None:
    """Return what the recording's sidecar says; None when it cannot be read as a JSON object."""
    try:
        about = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return cast("dict[str, Any]", about) if isinstance(about, dict) else None


def read_library(folder: Path) -> list[Kept]:
    """Return the recordings in `folder`, oldest first, leaving out one with no readable sidecar."""
    found: list[Kept] = []
    for wav in sorted(folder.glob("*/request-*.wav"), key=lambda p: (p.parent.name, p.name)):
        about = _sidecar(wav)
        if about is None:
            print(f"voice_library: skipped {wav.name}: no readable sidecar", file=sys.stderr)
            continue
        found.append(Kept(wav, about))
    return found


def phrases_of(kept: Iterable[Kept], given: Sequence[str] = ()) -> list[str]:
    """Return the wake phrases: those `given`, and each wake word model's name in the library."""
    named = {words(str(k.about["wake_word"])) for k in kept if k.about.get("wake_word")}
    return sorted(({words(phrase) for phrase in given} | named) - {""})


def _starts(text: str, phrases: Sequence[str]) -> bool:
    heard = words(text)
    return any(heard == p or heard.startswith(f"{p} ") for p in phrases)


def _holds(text: str, phrases: Sequence[str]) -> bool:
    heard = f" {words(text)} "
    return any(f" {p} " in heard for p in phrases)


@dataclass(frozen=True, slots=True)
class Piece:
    """One file of a set: which set, the recording it is cut from, the samples and its label."""

    set: str
    kept: Kept
    start: int
    end: int | None
    label: str


def pieces(kept: Sequence[Kept], phrases: Sequence[str]) -> list[Piece]:
    """Return what the three sets take from each recording, in the library's order."""
    out: list[Piece] = []
    for k in kept:
        outcome, text, wake_end = k.about.get("outcome"), k.text, k.wake_end
        if k.owners and outcome in TAKEN and wake_end and k.about.get("wake_word"):
            out.append(Piece("positive", k, 0, wake_end, words(str(k.about["wake_word"]))))
        if k.owners and outcome in TAKEN and text and not _holds(text, phrases):
            out.append(Piece("negative", k, wake_end, None, text))
        if outcome in TAKEN and text:
            out.append(Piece("stt", k, wake_end, None, text))
    return out


def _samples(wav: Path) -> NDArray[np.int16]:
    with wave.open(str(wav), "rb") as handle:
        if (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) != (1, 2, RATE):
            msg = f"{wav.name} is not 16 kHz 16-bit mono"
            raise ValueError(msg)
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2").copy()


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)


def _folder(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def export(
    chosen: Sequence[Piece],
    destination: Path,
    *,
    heard: Callable[[NDArray[np.int16]], str] | None = None,
    phrases: Sequence[str] = (),
) -> dict[str, int]:
    """Write each piece into its set's folder under `destination`, with `manifest.jsonl`.

    With `heard`, a positive whose transcript does not start with one of `phrases` is dropped.
    Return how many files each set got. A destination that cannot be written stops it with an
    `OSError`, a recording not in the library's WAV format with a `ValueError`.
    """
    _folder(destination)
    counts: dict[str, int] = dict.fromkeys(SETS, 0)
    lines: list[str] = []
    for piece in chosen:
        audio = _samples(piece.kept.wav)[piece.start : piece.end]
        extra: dict[str, object] = {}
        if piece.set == "positive" and heard is not None:
            said = heard(audio)
            if not _starts(said, phrases):
                continue
            extra["heard"] = said
        _folder(destination / piece.set)
        name = f"{piece.set}/{piece.kept.wav.parent.name}-{piece.kept.wav.name}"
        data = io.BytesIO()
        write_wav(data, audio)
        _write_private(destination / name, data.getvalue())
        about = piece.kept.about
        lines.append(
            json.dumps(
                {
                    "set": piece.set,
                    "file": name,
                    "label": piece.label,
                    "recording": piece.kept.name,
                    "source": about.get("source"),
                    "app": about.get("app"),
                    "wake_word": about.get("wake_word"),
                    "score": about.get("score"),
                    "threshold": about.get("threshold"),
                    "outcome": about.get("outcome"),
                    "time": about.get("time"),
                    **extra,
                }
            )
        )
        counts[piece.set] += 1
    _write_private(destination / "manifest.jsonl", "".join(f"{line}\n" for line in lines).encode())
    return counts


def speech_to_text() -> Callable[[NDArray[np.int16]], str]:
    """Return Jarvis's own speech-to-text with the owner's settings, written to its own file."""
    from jarvis import config  # ruff: ignore[import-outside-top-level] - only `--asr-filter` needs it
    from jarvis.cli.run import transcribers  # ruff: ignore[import-outside-top-level] - only `--asr-filter` needs it

    return transcribers(config.load(), str, settings_file="voxtype-library.toml")[1]


def build_parser() -> argparse.ArgumentParser:
    """Return the command line."""
    parser = argparse.ArgumentParser(
        prog="voice_library.py", description="Export training sets from the voice library."
    )
    parser.add_argument(
        "destination", nargs="?", type=Path, help="write the sets here (omit it to only count)"
    )
    parser.add_argument(
        "--phrase", action="append", default=[], help="a wake phrase, beside the models' names"
    )
    parser.add_argument(
        "--asr-filter",
        action="store_true",
        help="hear each positive and drop one whose start is not a wake phrase",
    )
    parser.add_argument("--folder", type=Path, help="the library's folder (default: Jarvis's own)")
    return parser


def _inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def main(argv: Sequence[str] | None = None) -> int:
    """Count the sets, write them when asked, and return the exit status."""
    args = build_parser().parse_args(argv)
    folder: Path = args.folder or paths.voice_library_dir()
    kept = read_library(folder)
    if not kept:
        print(
            f"voice_library: no recordings in {folder} (is audio.keep_request_audio on?)",
            file=sys.stderr,
        )
        return EXIT_FAILED
    phrases = phrases_of(kept, args.phrase)
    chosen = pieces(kept, phrases)
    counts = {name: sum(p.set == name for p in chosen) for name in SETS}
    print(f"{len(kept)} recordings; " + ", ".join(f"{n} {c}" for n, c in counts.items()))
    if args.destination is None:
        return 0
    if _inside(args.destination, folder):
        print("voice_library: the destination is inside the library", file=sys.stderr)
        return EXIT_FAILED
    try:
        written = export(
            chosen,
            args.destination,
            heard=speech_to_text() if args.asr_filter else None,
            phrases=phrases,
        )
    except (OSError, ValueError) as exc:
        print(f"voice_library: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(f"wrote {', '.join(f'{n} {c}' for n, c in written.items())} to {args.destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

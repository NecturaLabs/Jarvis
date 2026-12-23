#!/usr/bin/env python3
"""Export training sets from the voice library Jarvis kept (`audio.keep_request_audio`, ADR 0044).

The library holds every activation said to Jarvis, from the microphone and from PC audio, as two
WAV files sharing one id: `<id>.wake.wav` (about 5 s before the keyword, the keyword and about a
second after it) and `<id>.request.wav` (from the end of the keyword to the end of what was said),
with a JSON sidecar that says what was heard (`text`). This pairs them by id and writes three
sets, in the layout the wake retrain reads:

- `positive/`: the wake file of each microphone activation with a wake word's score, taken as
  the owner's (PC audio did not hear that wake too), whose request was answered or cut off. Its
  label is the wake phrase. `--asr-filter` hears each wake file with Jarvis's speech-to-text and
  drops one in which no wake phrase is heard.
- `negative/`: the owner's voice as hard negatives: the request file of the same activations,
  leaving out any whose transcript holds a wake phrase.
- `stt/`: a speech-to-text evaluation set: the request file of each activation (microphone and
  PC audio) that was answered or cut off and has a transcript, the transcript as its label. The
  label is what Jarvis heard, not a checked one.

A recording of the library's first form (one file, `wake_end_sample` in its sidecar) is split
where its wake ended.

`manifest.jsonl` has a line per file written: its set, the activation's id, file, label and where it
came from. The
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
from jarvis_host.audio import RATE, write_wav

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from numpy.typing import NDArray

EXIT_FAILED = 2
SETS = ("positive", "negative", "stt")
TAKEN = frozenset({"answered", "cut_off"})  # a request followed the wake
_NOT_WORD = re.compile(r"[^\w]+")


@dataclass(frozen=True, slots=True)
class Kept:
    """One activation of the library: its sidecar, and what it says."""

    sidecar: Path
    about: dict[str, Any]

    @property
    def ident(self) -> str:
        """The id its wake and request files share (`request-<ns>` in the first form)."""
        return str(self.about.get("id") or self.sidecar.stem)

    @property
    def name(self) -> str:
        """The activation as the library names it: its day and id."""
        return f"{self.sidecar.parent.name}/{self.ident}"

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

    def audio(self, part: str) -> NDArray[np.int16]:
        """Return the `wake` or `request` recording's samples; none when it has no such file.

        The first form (`wake_end_sample`) kept one file, split here where the wake ended.
        """
        if "wake_end_sample" in self.about:
            whole = _samples(self.sidecar.with_name(str(self.about["file"])))
            end = int(self.about["wake_end_sample"])
            return whole[:end] if part == "wake" else whole[end:]
        name = self.about.get(f"{part}_file")
        if not name:
            return np.zeros(0, dtype=np.int16)
        return _samples(self.sidecar.with_name(Path(str(name)).name))


def words(text: str) -> str:
    """Return `text` in lower case with its punctuation gone: "Yo, Jarvis!" is "yo jarvis"."""
    return " ".join(_NOT_WORD.sub(" ", text.lower()).replace("_", " ").split())


def _sidecar(path: Path) -> dict[str, Any] | None:
    """Return what a sidecar says; None when it cannot be read as a JSON object."""
    try:
        about = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return cast("dict[str, Any]", about) if isinstance(about, dict) else None


def read_library(folder: Path) -> list[Kept]:
    """Return the activations in `folder`, oldest first, leaving out an unreadable sidecar's."""
    found: list[Kept] = []
    for path in sorted(folder.glob("*/*.json"), key=lambda p: (p.parent.name, _order(p.stem))):
        about = _sidecar(path)
        if about is None:
            print(f"voice_library: skipped {path.name}: no readable sidecar", file=sys.stderr)
            continue
        found.append(Kept(path, about))
    return found


def _order(stem: str) -> int:
    digits = "".join(c for c in stem if c.isdigit())
    return int(digits) if digits else 0


def phrases_of(kept: Iterable[Kept], given: Sequence[str] = ()) -> list[str]:
    """Return the wake phrases: those `given`, and each wake word model's name in the library."""
    named = {words(str(k.about["wake_word"])) for k in kept if k.about.get("wake_word")}
    return sorted(({words(phrase) for phrase in given} | named) - {""})


def _holds(text: str, phrases: Sequence[str]) -> bool:
    heard = f" {words(text)} "
    return any(f" {p} " in heard for p in phrases)


@dataclass(frozen=True, slots=True)
class Piece:
    """One file of a set: which set, the activation it comes from, which recording, its label."""

    set: str
    kept: Kept
    part: str  # "wake" or "request"
    label: str


def pieces(kept: Sequence[Kept], phrases: Sequence[str]) -> list[Piece]:
    """Return what the three sets take from each activation, by id, in the library's order."""
    out: list[Piece] = []
    for k in kept:
        taken, text = k.about.get("outcome") in TAKEN, k.text
        if k.owners and taken and k.about.get("wake_word"):
            out.append(Piece("positive", k, "wake", words(str(k.about["wake_word"]))))
        if k.owners and taken and text and not _holds(text, phrases):
            out.append(Piece("negative", k, "request", text))
        if taken and text:
            out.append(Piece("stt", k, "request", text))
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

    With `heard`, a positive whose wake file holds none of `phrases` when heard is dropped.
    Return how many files each set got. A destination that cannot be written stops it with an
    `OSError`, a recording not in the library's WAV format with a `ValueError`.
    """
    _folder(destination)
    counts: dict[str, int] = dict.fromkeys(SETS, 0)
    lines: list[str] = []
    for piece in chosen:
        audio = piece.kept.audio(piece.part)
        if not audio.size:
            continue
        extra: dict[str, object] = {}
        if piece.set == "positive" and heard is not None:
            said = heard(audio)
            if not _holds(said, phrases):
                continue
            extra["heard"] = said
        _folder(destination / piece.set)
        name = f"{piece.set}/{piece.kept.sidecar.parent.name}-{piece.kept.ident}.{piece.part}.wav"
        data = io.BytesIO()
        write_wav(data, audio)
        _write_private(destination / name, data.getvalue())
        about = piece.kept.about
        lines.append(
            json.dumps(
                {
                    "set": piece.set,
                    "id": piece.kept.ident,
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
    from jarvis_host.cli.run import own_noise_removal, transcribers  # ruff: ignore[import-outside-top-level] - only `--asr-filter` needs it

    return transcribers(
        config.load(), str, settings_file="voxtype-library.toml", removal=own_noise_removal
    )[1]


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

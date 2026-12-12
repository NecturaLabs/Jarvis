#!/usr/bin/env python3
"""Make a BlueTTS voice from recordings of a person who agreed to it, and speak with it (ADR 0059).

    uv run python tools/voice_clone.py build me --mic
    uv run python tools/voice_clone.py build sam ~/recordings/sam --best --fit
    uv run python tools/voice_clone.py say me "First sentence." "Second one." --out ~/me.wav
    uv run python tools/voice_clone.py rank ~/recordings/sam

`build` takes 16-bit WAV files and folders of them, or what Jarvis's voice library holds of the
microphone (`--mic`) or of PC audio (`--pc`). Background noise is removed, pauses are cut and
only the person most recordings hold is kept. `--best` first finds the share of the recordings
that makes the closest voice, `--fit` then searches for a closer one still (about ten minutes).
`say` speaks each sentence `--takes` times, has Jarvis's speech to text listen, and keeps the take
without wrong words that sounds most like the person. It plays nothing.

Voices are kept in `<data_dir>/voices/cloned/`, readable only by you, and are in none of Jarvis's
lists of voices. Recordings stay on this PC; what `say` made goes to `audio.speech_server` when
that is set. Clone only a person who agreed: BlueTTS's vocoder licence forbids anything else.
`tools/get_speech_tools.py` fetches the models. Exit status: 0 done, 1 not.
"""

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from jarvis import config, paths
from jarvis.audio.clean import CLEANER_MODEL, Cleaner
from jarvis.cli.run import transcribers
from jarvis.cloning import recordings
from jarvis.cloning.fit import HEARD, Mark, calibrate_gain_db, evaluate, fit, pick, split
from jarvis.cloning.judges import FILES, JUDGES, Judges, best_first, voiced
from jarvis.cloning.say import TAKES, Booth, speaker
from jarvis.cloning.voice import ENCODER, RATE, SAME_SPEAKER, Encoder, Style, enough, read_style
from jarvis.secretfile import private_folder, read_private, write_private

if TYPE_CHECKING:
    from numpy.typing import NDArray

BLUETTS = "voices/bluetts"
CLONED = "voices/cloned"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_ACCENTS: dict[str, str] = {"us": "en-us", "gb": "en-gb-x-rp", "british": "en-gb-x-rp"}


def _espeak_voice(accent: str) -> str:
    chosen = accent.strip().lower()
    return _ACCENTS.get(chosen, chosen)


class CloneError(Exception):
    """The voice could not be made or used."""


def _needs(data_dir: Path, *files: str) -> None:
    missing = [file for file in files if not (data_dir / file).is_file()]
    if missing:
        msg = f"not in {data_dir}: {', '.join(missing)} (run tools/get_speech_tools.py)"
        raise CloneError(msg)


def _voice_file(data_dir: Path, name: str) -> Path:
    if not _NAME.fullmatch(name):
        msg = f"{name!r} is no name for a voice: use a to z, 0 to 9 and dashes"
        raise CloneError(msg)
    return data_dir / CLONED / f"{name}.json"


def _given(args: argparse.Namespace) -> list[Path]:
    library = (
        paths.live_state_dir() / "voice-library",
        paths.sandbox_state_dir() / "voice-library",
    )
    files = recordings.find(args.recordings)
    for source in ("mic", "pc"):
        if getattr(args, source):
            files += recordings.from_library(library, source)
    if not files:
        msg = "no recordings were given or found"
        raise CloneError(msg)
    return files


def _load_clips(
    files: list[Path], cleaner: Cleaner | None, *, do_split: bool
) -> list[recordings.Clip]:
    if not do_split:
        return [recordings.ready(file, cleaner) for file in files]
    out: list[recordings.Clip] = []
    for file in files:
        out.extend(recordings.ready_split(file, cleaner))
    return out


def _saved_voice(  # ruff: ignore[too-many-parameters] - style, speaker, calibration and CLI options
    style: Style,
    used: list[recordings.Clip],
    real: NDArray[np.float32],
    args: argparse.Namespace,
    *,
    gain_db: float,
    mark: Mark | None,
) -> dict[str, object]:
    about: dict[str, object] = {
        "recordings": len(used),
        "seconds": round(recordings.total_seconds(used)),
    }
    if mark is not None:
        about["likeness"] = round(mark.match, 4)
        about["referee"] = round(mark.referee, 4)
        about["natural"] = round(mark.natural, 3)
    saved: dict[str, object] = style.payload() | {
        "gain_db": gain_db,
        "metadata": about,
        "speaker": real.tolist(),
    }
    if espeak_voice := _espeak_voice(args.accent):
        saved["espeak_voice"] = espeak_voice
    if args.steps is not None:
        saved["total_step"] = args.steps
    if args.cfg is not None:
        saved["cfg_scale"] = args.cfg
    return saved


def build(args: argparse.Namespace, data_dir: Path) -> None:
    """Make a voice from the recordings and save it."""
    target = _voice_file(data_dir, args.name)
    _needs(
        data_dir,
        f"{BLUETTS}/{ENCODER}",
        *(() if args.no_clean else (CLEANER_MODEL,)),
        *(f"{JUDGES}/{file}" for file in FILES),
    )
    cleaner = None if args.no_clean else Cleaner(data_dir / CLEANER_MODEL)
    encoder, judges = Encoder(data_dir / BLUETTS), Judges(data_dir / JUDGES)
    speak_fn = speaker(
        data_dir / BLUETTS,
        espeak_voice=_espeak_voice(args.accent),
        steps=args.steps,
        cfg_scale=args.cfg,
    )
    files = _given(args)
    clips, _ = recordings.of_one_speaker(
        _load_clips(files, cleaner, do_split=args.split), encoder.who, SAME_SPEAKER
    )
    print(
        f"{len(files)} recordings, {len(clips)} of one speaker, "
        f"{recordings.total_seconds(clips):.0f} s of speech"
    )
    if not enough(clips):
        print("that is little speech: the voice will be less alike", file=sys.stderr)
    trial = split(clips, judges, speak_fn) if args.best or args.fit else None
    if trial is None:
        if args.best or args.fit:
            print("too few recordings to choose from or fit to: using them all", file=sys.stderr)
        used, style = clips, encoder.voice(clips)
    else:
        used = pick(trial, encoder) if args.best else trial.heard
        hear = (
            transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
            if args.fit and args.check_words
            else None
        )
        style = (
            fit(trial, encoder, used, rounds=args.rounds, hear=hear)
            if args.fit
            else encoder.voice([*used, *trial.held])
        )
    # Kept with the voice, so that `say` knows the person without the recordings.
    real = judges.match[0].together(voiced(c.samples, c.rate) for c in clips[:HEARD])
    gain_db = calibrate_gain_db(speak_fn, style)
    saved = _saved_voice(
        style, used, real, args, gain_db=gain_db, mark=trial.mark(style) if trial else None
    )
    private_folder(target.parent)
    write_private(target, json.dumps(saved))
    print(f"wrote {target}, from {len(used)} recordings (gain_db={gain_db:+.2f})")


def say(args: argparse.Namespace, data_dir: Path) -> None:
    """Speak each sentence in the voice and write them as one WAV file.

    Raises:
        CloneError: there is no such voice, or a model is missing.
    """
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    voice = _voice_file(data_dir, args.name)
    saved = read_private(voice)
    if saved is None:
        msg = f"no voice is called {args.name}: make it with `build {args.name}`"
        raise CloneError(msg)
    parsed = json.loads(saved)
    style = read_style(saved)
    real = np.asarray(parsed["speaker"], np.float32)
    judges = Judges(data_dir / JUDGES)
    hear = None
    if not args.unchecked:
        hear = transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
    raw_espeak = parsed.get("espeak_voice")
    espeak_voice = _espeak_voice(args.accent) or (raw_espeak if isinstance(raw_espeak, str) else "")
    booth = Booth(
        speaker(
            data_dir / BLUETTS,
            args.language,
            espeak_voice=espeak_voice,
            steps=args.steps if args.steps is not None else parsed.get("total_step"),
            cfg_scale=args.cfg if args.cfg is not None else parsed.get("cfg_scale"),
        ),
        lambda sound: float(judges.match[0](voiced(sound, RATE)) @ real),
        hear,
    )
    sounds = []
    for sentence in args.text:
        take = booth.best_take(sentence, style, args.takes)
        heard = "not checked" if take.wrong is None else f"{take.wrong} wrong words"
        print(f"likeness {take.likeness:.2f}, {heard}: {sentence}")
        sounds.append(take.sound)
    pcm = np.rint(np.clip(np.concatenate(sounds), -1, 1) * 32767).astype(np.int16)
    recordings.write_wav(args.out, pcm, RATE)
    print(f"wrote {args.out} ({len(pcm) / RATE:.1f} s)")


def eval_voice(args: argparse.Namespace, data_dir: Path) -> None:
    """Measure a built voice in single-take live mode against reference recordings.

    Raises:
        CloneError: there is no such voice, no usable reference recordings, or a model is missing.
    """
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    voice = _voice_file(data_dir, args.name)
    saved = read_private(voice)
    if saved is None:
        msg = f"no voice is called {args.name}: make it with `build {args.name}`"
        raise CloneError(msg)
    parsed = json.loads(saved)
    style = read_style(saved)
    judges = Judges(data_dir / JUDGES)
    clips = [
        clip
        for clip in _load_clips(_given(args), None, do_split=args.split)
        if clip.seconds >= recordings.LEAST_S
    ]
    if not clips:
        msg = "no usable reference recordings found"
        raise CloneError(msg)
    raw_espeak = parsed.get("espeak_voice")
    espeak_voice = _espeak_voice(args.accent) or (raw_espeak if isinstance(raw_espeak, str) else "")
    speak_fn = speaker(
        data_dir / BLUETTS,
        espeak_voice=espeak_voice,
        steps=args.steps if args.steps is not None else parsed.get("total_step"),
        cfg_scale=args.cfg if args.cfg is not None else parsed.get("cfg_scale"),
    )
    hear = None
    if not args.unchecked:
        hear = transcribers(config.load(), str, settings_file="voxtype-clone.toml")[1]
    report = evaluate(style, speak_fn, judges, clips[:HEARD], hear=hear)
    heard = "not checked" if report.wrong is None else f"{report.wrong} wrong words"
    print(
        f"{args.name}: match={report.match:.4f}, referee={report.referee:.4f}, "
        f"natural={report.natural:.3f}, dBFS={report.dbfs:.2f} (gain_db={report.gain_db:+.2f}), "
        f"{heard}, {report.ms_per_sentence:.1f} ms/sent ({report.rtf:.2f}x RT)"
    )


def rank(args: argparse.Namespace, data_dir: Path) -> None:
    """Print the recordings, the best sounding first."""
    _needs(data_dir, *(f"{JUDGES}/{file}" for file in FILES))
    judges = Judges(data_dir / JUDGES)
    clips = _load_clips(_given(args), None, do_split=args.split)
    clips = [clip for clip in clips if clip.seconds >= recordings.LEAST_S]
    marks = [judges.quality(clip) for clip in clips]
    print("speech  background  natural  up to Hz  seconds  recording")
    for i in best_first(marks) if clips else []:
        q, clip = marks[i], clips[i]
        print(
            f"{q.speech:6.2f}  {q.background:10.2f}  {q.natural:7.2f}  {q.top_hz:8.0f}"
            f"  {clip.seconds:7.1f}  {clip.path}"
        )


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(required=True)
    made = sub.add_parser("build", help="make a voice")
    made.add_argument("name")
    made.add_argument("--best", action="store_true", help="choose the recordings that clone best")
    made.add_argument("--fit", action="store_true", help="search for a closer voice (slow)")
    made.add_argument("--rounds", type=int, default=30, help="search rounds for --fit")
    made.add_argument("--check-words", action="store_true", help="reject --fit if WER worsens")
    made.add_argument("--no-clean", action="store_true", help="leave the background noise in")
    made.add_argument("--accent", default="", help="English accent (us, gb, or espeak voice)")
    made.add_argument("--steps", type=int, default=None, help="BlueTTS flow steps override")
    made.add_argument("--cfg", type=float, default=None, help="BlueTTS CFG scale override")
    made.set_defaults(run=build)
    ranked = sub.add_parser("rank", help="list recordings, the best sounding first")
    ranked.set_defaults(run=rank)
    checked = sub.add_parser("eval", help="score a built voice in live single-take mode")
    checked.add_argument("name")
    checked.add_argument("--accent", default="", help="English accent override")
    checked.add_argument("--steps", type=int, default=None, help="BlueTTS flow steps override")
    checked.add_argument("--cfg", type=float, default=None, help="BlueTTS CFG scale override")
    checked.add_argument("--unchecked", action="store_true", help="skip speech-to-text WER check")
    checked.set_defaults(run=eval_voice)
    for command in (made, ranked, checked):
        command.add_argument("recordings", nargs="*", type=Path, help="WAV files or folders")
        command.add_argument("--mic", action="store_true", help="the library's microphone clips")
        command.add_argument("--pc", action="store_true", help="the library's PC audio clips")
        command.add_argument(
            "--split", action="store_true", help="split long recordings on pauses first"
        )
    spoken = sub.add_parser("say", help="speak with a voice")
    spoken.add_argument("name")
    spoken.add_argument("text", nargs="+", help="one sentence each")
    spoken.add_argument("--out", type=Path, required=True)
    spoken.add_argument("--language", default="en")
    spoken.add_argument("--accent", default="", help="English accent override")
    spoken.add_argument("--steps", type=int, default=None, help="BlueTTS flow steps override")
    spoken.add_argument("--cfg", type=float, default=None, help="BlueTTS CFG scale override")
    spoken.add_argument("--takes", type=int, default=TAKES)
    spoken.add_argument("--unchecked", action="store_true", help="have nobody listen to the words")
    spoken.set_defaults(run=say)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the command; 0 when it is done."""
    logging.basicConfig(format="%(message)s")
    logging.getLogger("jarvis.cloning").setLevel(logging.INFO)
    args = _arguments(argv)
    try:
        args.run(args, config.load().data_dir)
    except (CloneError, OSError, ValueError) as exc:
        print(f"voice_clone: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

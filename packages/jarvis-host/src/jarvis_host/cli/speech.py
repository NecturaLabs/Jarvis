"""`jarvisctl speech-test`: record the owner's voice and score how well it is heard."""

import json
import random
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.files import write_atomic
from jarvis_host import control
from jarvis_host.app import SetupError, build
from jarvis_host.cli.common import VAD_MODEL, load_config
from jarvis_host.cli.run import Transcriber, own_noise_removal, transcribers

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    import numpy as np
    from numpy.typing import NDArray

    from jarvis import config


LISTEN_WAIT_S = 8.0  # how long a speech-test card waits for speech to start


def _listening() -> bool:
    """Whether a running Jarvis may hold the microphone: it runs, and has not said it is paused."""
    status = control.send("status", timeout=1.0)
    return status is not None and status.get("paused") is not True


def _listener(
    cfg: config.Config,
) -> tuple[Callable[[], NDArray[np.int16] | None], Callable[[], None]]:
    """Return a capture of one request as Jarvis takes it after the wake word, and its stop."""
    from jarvis_host.audio import MIC_STALL_S, Microphone, Vad  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis_host.voice import capture_utterance  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio

    mic = Microphone(cfg.audio.source, stall_s=MIC_STALL_S)
    vad = Vad(cfg.data_dir / VAD_MODEL)
    settings = cfg.audio.model_copy(
        update={"no_speech_timeout_s": max(cfg.audio.no_speech_timeout_s, LISTEN_WAIT_S)}
    )
    mic.start()

    def listen() -> NDArray[np.int16] | None:
        mic.drain()
        print("  listening…")
        return capture_utterance(mic.frames(), vad, settings).samples

    return listen, mic.stop


def _compare_scores(scores: list[Path]) -> int:
    """Print whether two saved scores differ beyond chance; return the exit code."""
    from jarvis_host import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio

    if len(scores) != 2:  # ruff: ignore[magic-value-comparison] - a pair
        print("jarvis: compare takes two score files saved by `score --out`", file=sys.stderr)
        return 2
    try:
        first, second = (json.loads(path.read_text(encoding="utf-8")) for path in scores)
        print(speechtest.compare(first, second))
    except (OSError, ValueError) as exc:  # ScoreError is a ValueError
        print(f"jarvis: a score could not be read: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_speech_test(args: argparse.Namespace) -> int:
    """Record a private set of your requests, score speech-to-text on it, or compare two scores."""
    from jarvis_host import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio
    from jarvis_host.audio import AudioError  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if args.action == "compare":
        return _compare_scores([Path(score) for score in args.scores])
    cfg = load_config()
    folder = Path(args.dir) if args.dir is not None else cfg.data_dir / "speech-test"
    audio = cfg.audio.model_copy(
        update={
            key: value
            for key, value in (
                ("transcribe_engine", args.engine),
                ("transcribe_model", args.model),
                ("vocabulary_hint", False if args.no_hint else None),
                # Another engine or model is tried here, with Voxtype: the server has its own.
                ("speech_server", "" if args.engine or args.model else None),
            )
            if value is not None
        }
    )
    cfg = cfg.model_copy(update={"audio": audio})
    try:
        jarvis = build(cfg, via="speech-test")
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    if jarvis.ops is not None:
        jarvis.ops.refresh()  # your artists, for the cards and the hint
    if args.action == "record" and _listening():
        print(
            "jarvis: Jarvis is listening; `jarvisctl pause` it first, then record", file=sys.stderr
        )
        return 1
    heard_with = f"{audio.transcribe_engine or 'default'} {audio.transcribe_model}".strip()
    if audio.speech_server:
        heard_with = "the speech server"
    artists = jarvis.ops.artist_names() if jarvis.ops is not None else []
    if args.action == "record" and not artists:
        print("No artists from Spotify, so every card is an open request.")
    try:
        # ValueError: a --model path TOML can't hold
        request, _answer = transcribers(
            cfg, jarvis.hint, "voxtype-speech-test.toml", removal=own_noise_removal
        )
        if args.action == "record":
            return _record_set(cfg, folder, request, args, (artists, heard_with))
        print(f"Scoring {folder} with {heard_with} …")
        results = speechtest.score(folder, request, print)
    except (AudioError, speechtest.FolderError, OSError, ValueError) as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 1
    print(speechtest.report(results))
    if args.out is not None:
        write_atomic(
            Path(args.out), json.dumps(results, ensure_ascii=False, indent=1) + "\n", 0o600
        )
        print(f"Saved each request's result to {args.out}.")
    return 0


def _record_set(
    cfg: config.Config,
    folder: Path,
    request: Transcriber,
    args: argparse.Namespace,
    about: tuple[list[str], str],
) -> int:
    """Record `args.count` cards into `folder`; return the exit code.

    `about` holds the owner's artists, for the cards, and the transcriber that hears first.
    """
    artists, heard_with = about
    from jarvis_host import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio

    rng = random.Random()  # ruff: ignore[suspicious-non-cryptographic-random-usage] - card order
    to_say = speechtest.cards(artists, args.count, rng)
    print(f"Recording into {folder}. Say each card in your own words, as you would to Jarvis,")
    print("without the wake word.")
    listen, stop = _listener(cfg)
    try:
        saved = speechtest.record(
            folder,
            to_say,
            listen,
            request,
            ask=input,
            show=print,
            music=args.music,
            heard_with=heard_with,
        )
    finally:
        stop()
    print(f"Saved {saved} requests; `jarvisctl speech-test score` scores the set.")
    return 0

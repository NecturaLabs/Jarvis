"""`jarvisctl say`: speak text into a WAV file, with the time of every word in a JSON file.

For narration made outside Jarvis (a video's voice and captions), in Jarvis's own Kokoro voices
and blends (`jarvis_host.wordtimes`). Nothing is played and no service is needed: the speech
process speaks when it runs (`audio.speech_process`), this command itself when it does not.
"""

import contextlib
import io
import json
import sys
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis.files import write_atomic, write_atomic_bytes
from jarvis_host import voices
from jarvis_host.audio.speaker import KOKORO_PREFIX, voice_files
from jarvis_host.cli.common import load_config
from jarvis_host.pcm import to_int16
from jarvis_host.speechproc.client import SpeechClient, SpeechFailedError, SpeechProcessError

if TYPE_CHECKING:
    import argparse
    from collections.abc import Generator

    from jarvis.config import Config
    from jarvis_host.wordtimes import Spoken, TimedSpeech

MAX_TEXT_CHARS = 20000  # about 25 minutes of speech


def _read(args: argparse.Namespace) -> str:
    """Return the text as given: an argument, a file or standard input (`-`).

    Raises:
        ValueError: the file cannot be read.
    """
    if args.text_file is None:
        return args.text or ""
    try:
        if args.text_file == "-":
            return sys.stdin.read()
        return Path(args.text_file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read {args.text_file}: {exc}"
        raise ValueError(msg) from exc


def _text(args: argparse.Namespace) -> str:
    """Return the text to say.

    Raises:
        ValueError: what is wrong with it: unreadable, empty or too long.
    """
    text = _read(args)
    if not text.strip():
        msg = "give the text to say, or --text-file (- for standard input)"
        raise ValueError(msg)
    if len(text) > MAX_TEXT_CHARS:
        msg = f"the text is over {MAX_TEXT_CHARS} characters"
        raise ValueError(msg)
    return text


def _voice(args: argparse.Namespace, cfg: Config) -> voices.Voice:
    """Return the Kokoro voice or blend to speak with: `--voice`, else the speaking voice.

    Raises:
        ValueError: it is not a Kokoro voice or blend.
    """
    setting = args.voice or cfg.audio.synth_voice
    chosen = voices.find(setting, cfg.audio.rvc)
    if chosen is None or chosen.prefix != voices.KOKORO:
        msg = (
            f"say speaks with a Kokoro voice or blend, not {setting!r}; "
            "`jarvisctl voice` lists them"
        )
        raise ValueError(msg)
    return chosen


def _wav_bytes(spoken: Spoken) -> bytes:
    samples = to_int16(spoken.audio)
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(spoken.rate)
        wav.writeframes(samples.tobytes())
    return out.getvalue()


@contextlib.contextmanager
def _speaking(cfg: Config, chosen: voices.Voice) -> Generator[TimedSpeech]:
    """Give the voice that speaks; one that cannot be loaded is an `OSError` or `ValueError`."""
    from jarvis_host.kokoro import Kokoro

    with contextlib.ExitStack() as opened:
        if cfg.audio.speech_process:
            from jarvis_host.speechproc.remote import RemoteKokoro  # ruff: ignore[import-outside-top-level] - only when it is used

            client = opened.enter_context(contextlib.closing(SpeechClient(cfg, "tool")))
            if client.ready():
                client.load(chosen.setting, speed=1.0)
                yield RemoteKokoro(client, chosen.setting)
                return
        model, pack = voice_files(cfg.data_dir, KOKORO_PREFIX + chosen.id)
        yield Kokoro(model, pack, chosen.id, phoneme_map=cfg.audio.kokoro_phoneme_map)


def cmd_say(args: argparse.Namespace) -> int:
    """Speak the text into `--wav`, and write its word times to `--timings` when given."""
    from jarvis_host.wordtimes import speak  # ruff: ignore[import-outside-top-level] - imports the voice model's module, only here

    outputs = [Path(args.wav)] + ([Path(args.timings)] if args.timings else [])
    cfg = load_config()
    try:
        text, chosen = _text(args), _voice(args, cfg)
    except ValueError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    if not args.force and (taken := [str(p) for p in outputs if p.exists()]):
        print(f"jarvis: {', '.join(taken)} exists; --force replaces it", file=sys.stderr)
        return 2
    speed = args.speed if args.speed is not None else cfg.audio.speech_speed
    with contextlib.ExitStack() as opened:
        try:
            voice = opened.enter_context(_speaking(cfg, chosen))
        except (OSError, ValueError) as exc:
            print(f"jarvis: the voice could not be loaded: {exc}", file=sys.stderr)
            return 1
        try:
            spoken = speak(voice, text, speed)
        except (SpeechProcessError, SpeechFailedError) as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return 1
    write_atomic_bytes(outputs[0], _wav_bytes(spoken))
    if args.timings:
        timings = spoken.timings(chosen.setting, speed)
        write_atomic(outputs[1], json.dumps(timings, ensure_ascii=False, indent=1) + "\n")
    args.say_answer = {
        "wav": str(outputs[0]),
        "timings": str(outputs[1]) if args.timings else None,
        "voice": chosen.setting,
        "speed": speed,
        "duration_s": round(spoken.duration_s, 3),
        "words": len(spoken.words),
    }
    print(
        f"said {len(spoken.words)} words in {spoken.duration_s:.1f} s to {outputs[0]}"
        + (f", word times in {outputs[1]}" if args.timings else "")
    )
    return 0

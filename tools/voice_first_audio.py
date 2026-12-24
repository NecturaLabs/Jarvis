#!/usr/bin/env python3
"""Time the voice's own wait: from the model's first token to the first sample of the reply played.

A scripted model writes replies at a set pace (`--tokens-per-s`, the owner's decode rate in the
audit log: a median about 60 on 2026-12-03), after `--first-token-s` of reading the prompt. The
real agent, reply stream, voice loop and configured Kokoro or Piper voice run on the CPU. The
measurement includes the first piece of text, the line for a request taken, synthesis and the
player's start. It uses the LiveKit own-voice check when barge-in is configured and benchmarks
the base voice with its default language. Working lines and thinking sounds are disabled so
the first sample measured is from the reply. A stand-in player takes sound at the speed of
speech for its first 1.5 s, then at once, and notes when the first byte arrives. The benchmark
plays no sound, uses no model server and writes no audit log.

Three kinds of reply are timed: short (one sentence), long (several, with a long first sentence)
and after a tool call (timed from the first token of the call that writes the answer). Each row
gives the median, 95th percentile and largest value, in seconds.

    uv run tools/voice_first_audio.py
    uv run tools/voice_first_audio.py --runs 10 --first-token-s 0.8 --acknowledge sounds
    uv run tools/voice_first_audio.py --json    # every time, as one JSON object

The real agent is the Rust one, by its example program (`tools/rust_agent.py`).

Exit status: 0 measured, 2 refused (config, that program, voice or spoken acknowledgements
unavailable).
"""

import argparse
import json
import math
import re
import statistics
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from rust_agent import REAL_WAIT_S, Agent, LostError, NoProgramError, ends_programs, needs_program

from jarvis import config
from jarvis.audit import AuditLog
from jarvis.model import Delta
from jarvis.operations import Operation, Registry, Result
from jarvis.policy import Origin
from jarvis_host.app import no_action_operation

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from numpy.typing import NDArray

    from jarvis.model import Thinking
    from jarvis_host.audio import Speaker

type Kind = Literal["short", "long", "tool"]

# Generic replies, nobody's own words: what a spoken answer of each kind looks like.
REPLIES: dict[Kind, tuple[str, ...]] = {
    "short": (
        "It's twenty past three in the afternoon.",
        "Paris is the capital of France.",
        "The film runs for about two hours and ten minutes.",
    ),
    "long": (
        (
            "Owls hunt at night because their eyes and ears are built for darkness, and their "
            "soft feathers let them fly without a sound. They can turn their heads about 270 "
            "degrees. Most species eat small mammals, insects and other birds."
        ),
        (
            "A rainbow forms when sunlight enters raindrops and bends as it goes in and again as "
            "it comes out of each drop. Each colour bends by a slightly different amount, so the "
            "light spreads into a band. You see it with the sun behind you."
        ),
        (
            "Tides come mainly from the pull of the Moon \u2014 the water bulges toward it on one "
            "side of the Earth and away from it on the other. As the Earth turns, most coasts pass "
            "through two high tides and two low tides each day."
        ),
    ),
    "tool": (
        "It's 12 degrees and cloudy right now, with light rain expected after six.",
        "The next event is the team meeting at 2 p.m. tomorrow.",
        "Three files are in that folder: a report, a draft and a spreadsheet.",
    ),
}
DEFAULT_RUNS = 5
DEFAULT_TOKENS_PER_S = 60.0
DEFAULT_FIRST_TOKEN_S = 0.35
P95 = 0.95
EXIT_REFUSED = 2
REAL_TIME_S = 1.5  # the stand-in plays this long at real speed, then takes the rest at once
# Roughly how a byte-level tokenizer cuts text: a word with the space before it, or a mark.
_TOKEN = re.compile(r"\s?\w+|\s?[^\w\s]|\s+")
# The stand-in player, run with the interpreter: raw 16-bit mono on stdin at the rate given, and
# the moment (on the system's monotonic clock) its first byte arrived, written to the log given.
PLAYER = """
import os, sys, time
log, rate, real_s = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
first, until = None, 0.0
while chunk := os.read(0, 8192):
    now = time.monotonic()
    if first is None:
        first = until = now
    until = max(until, now) + len(chunk) / (2 * rate)
    ahead = until - time.monotonic() - 0.1
    if ahead > 0 and now - first < real_s:
        time.sleep(ahead)
if first is not None:
    with open(log, "a") as out:
        out.write(f"{first}\\n")
"""


def tokens(text: str) -> list[str]:
    """Return `text` cut as a model writes it, roughly: words with their space, and marks."""
    return _TOKEN.findall(text)


type Written = tuple[dict[str, Any], list[Delta]]


def reply_call(text: str) -> Written:
    """Return a `no_action` call whose `reply` is `text`, and its pieces as they stream."""
    arguments = json.dumps({"reply": text})
    function = {"name": "no_action", "arguments": arguments}
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "function": function}],
    }
    return message, [Delta(call=0, name="no_action")] + [
        Delta(call=0, arguments=piece) for piece in tokens(arguments)
    ]


def look_up_call() -> Written:
    """Return a call to `look_up`, the stand-in tool, and its pieces."""
    arguments = json.dumps({"q": "now"})
    function = {"name": "look_up", "arguments": arguments}
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "t1", "function": function}],
    }
    return message, [Delta(call=0, name="look_up")] + [
        Delta(call=0, arguments=piece) for piece in tokens(arguments)
    ]


def text_answer(text: str) -> Written:
    """Return an answer written as the message's text, and its pieces."""
    return {"role": "assistant", "content": text}, [Delta(text=piece) for piece in tokens(text)]


def look_up() -> Operation:
    """Return a tool that only looks something up, so the answer after it may stream."""
    return Operation(
        "look_up",
        "Look something up.",
        {"type": "object", "properties": {"q": {"type": "string"}}},
        lambda _args: Result("the answer", Origin.TOOL_STATUS),
        side_effect=False,
    )


@dataclass
class PacedModel:
    """Writes each scripted answer piece by piece at `tokens_per_s`, after `first_token_s`."""

    answers: list[Written]
    tokens_per_s: float
    first_token_s: float
    first_token: list[float] = field(default_factory=list[float])  # per call, `time.monotonic`

    def chat(  # ruff: ignore[too-many-parameters] - the ChatModel protocol
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        require_tool: bool | str = False,
        timeout_s: float | None = None,
        on_delta: Callable[[Delta], None] | None = None,
        max_tokens: int | None = None,
        load_s: float = 0.0,
        thinking: Thinking | None = None,
    ) -> dict[str, Any]:
        """Stream the next answer to `on_delta` at the set pace and return it whole."""
        del messages, tools, require_tool, timeout_s, max_tokens, load_s, thinking
        message, pieces = self.answers.pop(0)
        began = time.monotonic() + self.first_token_s
        pause = threading.Event()
        for number, piece in enumerate(pieces):
            pause.wait(max(0.0, began + number / self.tokens_per_s - time.monotonic()))
            if number == 0:
                self.first_token.append(time.monotonic())
            if on_delta is not None:
                on_delta(piece)
        return message

    def is_loaded(self) -> bool:  # ruff: ignore[unused-self] - the ChatModel protocol
        """Always: there is no server."""
        return True


class _QuietMic:
    """A microphone that hears nothing; the barge-in watcher is off here."""

    def frames(self) -> Iterator[NDArray[np.int16]]:  # ruff: ignore[unused-self] - the Mic protocol
        pause = threading.Event()
        while True:
            pause.wait(0.08)
            yield np.zeros(1280, dtype=np.int16)

    def drain(self) -> None:
        """Nothing is kept."""

    def close(self) -> None:
        """Nothing to close."""


class _NoWake:
    def heard(self, frame: NDArray[np.int16]) -> bool:  # ruff: ignore[unused-self] - the WakeDetector protocol
        del frame
        return False

    def reset(self) -> None:
        """Nothing is kept."""


class _NoSpeech:
    def speech_probability(self, frame: NDArray[np.int16]) -> float:  # ruff: ignore[unused-self] - the VadModel protocol
        del frame
        return 0.0

    def reset(self) -> None:
        """Nothing is kept."""


def player_command(log: Path) -> Callable[[int], list[str]]:
    """Return the stand-in player's command for a rate, noting its first byte in `log`."""
    return lambda rate: [
        sys.executable,
        "-I",
        "-S",
        "-c",
        PLAYER,
        str(log),
        str(rate),
        str(REAL_TIME_S),
    ]


def make_speaker(cfg: config.Config, log: Path) -> Speaker:
    """Return the configured base voice and optional LiveKit guard on the stand-in player."""
    from jarvis_host.audio import OwnVoiceCheck, Speaker, make_synthesizer  # ruff: ignore[import-outside-top-level] - loads ONNX Runtime and the voice only when measuring
    from jarvis_host.cli.run import livekit_wake  # ruff: ignore[import-outside-top-level] - the service's own wake model, only when measuring

    synthesize = make_synthesizer(
        cfg.data_dir,
        cfg.audio.synth_voice,
        cfg.audio.speech_speed,
        phoneme_map=cfg.audio.kokoro_phoneme_map,
    )
    own_wake = OwnVoiceCheck(livekit_wake(cfg), None) if cfg.audio.barge_in else None
    synthesize("Ready.")  # the service's voice is loaded and warm before a request
    return Speaker(synthesize, player=player_command(log), own_wake=own_wake)


def _answers(kind: Kind, text: str) -> list[Written]:
    return [look_up_call(), text_answer(text)] if kind == "tool" else [reply_call(text)]


def measure(  # ruff: ignore[too-many-parameters] - the run's settings, keyword-only
    cfg: config.Config,
    speaker: Speaker,
    log: Path,
    *,
    runs: int,
    tokens_per_s: float,
    first_token_s: float,
    acknowledge: str,
) -> dict[Kind, list[float]]:
    """Return, per kind of reply, the seconds from the model's first token to the first sample.

    A reply whose sound never reached the player is left out.

    Raises:
        ValueError: Spoken acknowledgements were requested but could not be prepared.
    """
    from jarvis_host.voice import Acknowledgements, VoiceLoop  # ruff: ignore[import-outside-top-level] - loads the audio stack only when measuring

    audio = cfg.audio.model_copy(
        update={
            "barge_in": False,
            "acknowledge": acknowledge,
            "working_line_s": 0,
            "thinking_sound": False,
        }
    )
    acks = Acknowledgements(
        speaker.render, speaker.play_clip, voice=lambda: speaker.voice, name=lambda: ""
    )
    pause = threading.Event()
    if acknowledge == "spoken" and not acks.wait_until_ready():
        msg = "could not prepare spoken acknowledgements"
        raise ValueError(msg)
    found: dict[Kind, list[float]] = {kind: [] for kind in REPLIES}
    for _ in range(runs):
        for kind, replies in REPLIES.items():
            for text in replies:
                model = PacedModel(_answers(kind, text), tokens_per_s, first_token_s)
                agent = Agent(
                    model,
                    Registry([look_up(), no_action_operation()]),
                    "system",
                    AuditLog(None),
                    {},
                )
                agent.patience_s = REAL_WAIT_S
                agent.starts()
                loop = VoiceLoop(
                    agent,
                    _QuietMic(),
                    _NoWake(),
                    _NoSpeech(),
                    speaker,
                    audio,
                    lambda _samples: "",
                    acknowledgements=acks,
                )
                before = log.read_text(encoding="utf-8").split() if log.exists() else []
                speaker.take_first_audio()
                # No public seam starts a request past capture and transcription.
                think = loop._think  # ruff: ignore[private-member-access] - see above
                think("a question", Origin.OWNER_SPEECH, taken=acknowledge == "spoken")
                handed = speaker.take_first_audio()
                if handed is None:
                    ends_programs()
                    continue
                pause.wait(0.05)  # the stand-in writes its log as it exits
                firsts = [
                    float(at) for at in log.read_text(encoding="utf-8").split()[len(before) :]
                ]
                # The reply's first sample: the first byte any player got once it was handed over
                # (a line for a request taken plays on a player of its own, before it).
                played = [at for at in firsts if at >= handed - 0.001]
                if played:
                    found[kind].append(min(played) - model.first_token[-1])
                ends_programs()
    return found


def percentile(values: Sequence[float], fraction: float) -> float:
    """Return the value at `fraction` of the sorted values (nearest rank, never below the first)."""
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))]


def report(found: dict[Kind, list[float]], heading: str) -> str:
    """Return a table of the medians, 95th percentiles and largest values, as Markdown."""
    lines = [heading, "", "| Reply | Requests | Median | p95 | Max |", "|---|---|---|---|---|"]
    for kind, values in found.items():
        if values:
            lines.append(
                f"| {kind} | {len(values)} | {statistics.median(values):.2f} s | "
                f"{percentile(values, P95):.2f} s | {max(values):.2f} s |"
            )
        else:
            lines.append(f"| {kind} | 0 | - | - | - |")
    return "\n".join(lines)


def _positive(text: str) -> float:
    number = float(text)
    if number <= 0:
        msg = "must be above 0"
        raise argparse.ArgumentTypeError(msg)
    return number


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="voice_first_audio.py",
        description="Time the voice from the model's first token to the first sample played.",
    )
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="rounds (default 5)")
    parser.add_argument(
        "--tokens-per-s", type=_positive, default=DEFAULT_TOKENS_PER_S, help="writing pace"
    )
    parser.add_argument(
        "--first-token-s",
        type=float,
        default=DEFAULT_FIRST_TOKEN_S,
        help="seconds the model reads before its first token (default 0.35)",
    )
    parser.add_argument("--json", action="store_true", help="print every time as one JSON object")
    parser.add_argument(
        "--acknowledge",
        choices=("spoken", "sounds"),
        default=None,
        help="audio.acknowledge to measure with (default: the config's)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the measurement and print its table; return the exit status."""
    args = build_parser().parse_args(argv)
    try:
        cfg = config.load()
        needs_program()
    except (config.ConfigError, LostError, NoProgramError) as exc:
        print(f"voice_first_audio: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    acknowledge = args.acknowledge or cfg.audio.acknowledge
    with tempfile.TemporaryDirectory(prefix="jarvis-first-audio-") as folder:
        log = Path(folder) / "played.log"
        try:
            speaker = make_speaker(cfg, log)
        except (OSError, ValueError) as exc:
            print(f"voice_first_audio: cannot load the voice: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        try:
            found = measure(
                cfg,
                speaker,
                log,
                runs=max(1, args.runs),
                tokens_per_s=args.tokens_per_s,
                first_token_s=args.first_token_s,
                acknowledge=acknowledge,
            )
        except ValueError as exc:
            print(f"voice_first_audio: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        finally:
            speaker.stop()
    if args.json:
        settings = {
            "tokens_per_s": args.tokens_per_s,
            "first_token_s": args.first_token_s,
            "acknowledge": acknowledge,
        }
        print(json.dumps({"settings": settings, "seconds": found}))
        return 0
    heading = (
        f"First token to first sample, {args.tokens_per_s:g} tokens/s, first token after "
        f"{args.first_token_s:g} s, acknowledge = {acknowledge}"
    )
    print(report(found, heading))
    return 0


if __name__ == "__main__":
    sys.exit(main())

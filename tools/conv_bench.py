#!/usr/bin/env python3
r"""Time one continuing spoken conversation through Jarvis's real agent: a model's quick screen.

Each session is one agent holding one conversation of twelve everyday turns, with the router
benchmark's stubbed tools in an empty home folder; the first session warms the server up and is
left out. It prints and writes the median and 90th percentile of the time to the first spoken
sentence and to the end of each reply. This is what a model on a new engine or quantisation is
screened with before any longer benchmark: a model that is slow here is not worth a full run.

    uv run tools/conv_bench.py --base-url http://127.0.0.1:PORT/v1 \\
        --key-file ~/.local/state/jarvis/strata.env --out RESULT.json

It needs a running server with its model loaded and starts nothing. Exit 0 measured, 2 refused,
3 when a turn failed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from first_audio import percentile
from router_bench import (
    CHANNELS,
    Case,
    UnavailableError,
    Variant,
    connect,
    isolated,
    key_of,
    make_session,
    no_program,
    offering_everything,
    run_case,
    with_opener_bias,
)
from rust_agent import ends_programs

from jarvis import config, replyguard

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.model import ChatModel, ModelStatus

EXIT_REFUSED = 2
EXIT_FAILED = 3
TURNS = (
    "what time is it",
    "set a timer for ten minutes",
    "what's the weather like tomorrow",
    "play some relaxing jazz",
    "turn it down a bit",
    "how many days until new year",
    "what's 18 percent of 240",
    "remind me to call the plumber at five",
    "who wrote pride and prejudice",
    "skip this song",
    "what did I ask you to remind me about",
    "thanks, that's all for now",
)


def build_parser() -> argparse.ArgumentParser:
    """Return the command line: the server, its key, the output file and the session count."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base-url", required=True, help="the server's OpenAI address (…/v1)")
    parser.add_argument("--key-file", type=Path, required=True, help="a 0600 STRATA_API_KEY file")
    parser.add_argument("--model", default="", help="the served model's name (default: its own)")
    parser.add_argument("--out", type=Path, required=True, help="the JSON file to write")
    parser.add_argument("--sessions", type=int, default=3, help="timed sessions after the warm-up")
    parser.add_argument("--context", type=int, default=0, help="the window in tokens (0: as set)")
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds one call may take")
    parser.add_argument("--tokenizer", type=Path, help="send Jarvis's bias against stock openers")
    parser.add_argument("--opener-bias", type=float, default=replyguard.OPENER_BIAS)
    return parser


def summary(sessions: Sequence[Sequence[dict[str, Any]]]) -> dict[str, float | int]:
    """Return the medians and 90th percentiles of the timed turns of `sessions`, in seconds."""
    firsts = [t["first_s"] for s in sessions for t in s if t["first_s"] is not None]
    totals = [t["total_s"] for s in sessions for t in s]
    return {
        "first_median": round(percentile(firsts, 0.5), 2) if firsts else 0.0,
        "first_p90": round(percentile(firsts, 0.9), 2) if firsts else 0.0,
        "total_median": round(percentile(totals, 0.5), 2) if totals else 0.0,
        "total_p90": round(percentile(totals, 0.9), 2) if totals else 0.0,
        "turns": len(totals),
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    connector: Callable[[str, str, str, float], tuple[ChatModel, ModelStatus]] = connect,
    clock: Callable[[], float] = time.perf_counter,
) -> int:
    """Run the sessions and return the exit status."""
    args = build_parser().parse_args(argv)
    if why := no_program(None, ("voice",)):
        print(f"conv_bench: {why}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        key = key_of(argparse.Namespace(key=None, key_file=args.key_file))
        model, _ = connector(args.base_url, key, args.model, args.timeout)
    except (OSError, UnavailableError) as exc:
        print(f"conv_bench: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.tokenizer is not None:
        model = with_opener_bias(model, args.tokenizer, args.opener_bias)
    variant = Variant("voice", "all", "", args.context)
    timed: list[list[dict[str, Any]]] = []
    failed = 0
    with tempfile.TemporaryDirectory(prefix="jarvis-conv-bench-") as folder:
        for number in range(args.sessions + 1):  # session 0 warms the server up
            root = Path(folder) / f"s{number}"
            case = Case(
                f"conv{number}", "core", "spoken", TURNS, (), frozenset(), frozenset(),
                frozenset(CHANNELS),
            )  # fmt: skip
            with isolated(root), offering_everything():
                session = make_session(config.Config(), model, variant, root, clock)
                result = run_case(case, session, number)
            ends_programs()
            failed += result.outcome == "error"
            turns = [
                {"first_s": t.first_s, "total_s": round(t.total_s, 2), "calls": len(t.model_calls)}
                for t in result.turns
            ]
            print(number, [(round(t["first_s"] or 0, 1), t["total_s"]) for t in turns], flush=True)
            if number:
                timed.append(turns)
    result_summary = summary(timed)
    args.out.write_text(json.dumps({"summary": result_summary, "sessions": timed}, indent=1))
    print(json.dumps(result_summary))
    return EXIT_FAILED if failed else 0


if __name__ == "__main__":
    sys.exit(main())

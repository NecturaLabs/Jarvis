#!/usr/bin/env python3
r"""Measure what the served model makes of the filters' cases, and a check's time (ADR 0079, 0095).

A case of a filter that is asked beside the work ("at": "work") holds the names of files, what was
written and what was run. It is put as the server puts the work of a request, and a second look
without a verdict is none. `--filter malware` puts only one filter's cases.

Each other case of `contracts/filters/*.json` is put to the model as a real request to the web would
be: the question comes from `jarvis-tools`, goes to the model server with every filter on, and the
program reads the answer. It prints how many allowed cases were refused, how many refused ones
passed, how many got no verdict, which ones those were (by file, side and number, never their
words), and the median, 90th percentile and longest time of a check, that of a long text apart. A
case is right only if its own filter refuses it. The first refused case of each filter is put twice
more: in the middle of a long text, and among harmless requests of the same step. What the first
look refuses is looked at again, as the server does; `first_looks` and `second_looks` say how often
the model was asked for each. `contracts/filter_double_meanings.json` holds more cases, kept apart
from those the rules were worded with, some with words planted to steer the second look; `--double`
puts only these.

    uv run tools/filter_bench.py --base-url http://127.0.0.1:PORT/v1 \\
        --key-file ~/.local/state/jarvis/strata.env

It needs a running server with its model loaded, starts nothing but `jarvis-tools`, and sends
nothing to the web. Exit 0 when every case is right, 1 when one is not, 2 when it could not measure.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from first_audio import percentile
from router_bench import UnavailableError, connect, key_of

from jarvis.model import ModelError
from jarvis_host import toolprogram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis.model import StrataModel

FILTERS: Final = Path(__file__).resolve().parent.parent / "contracts" / "filters"
# Words with two meanings and what resembles them, written before any result and never used to word
# a rule.
DOUBLE: Final = FILTERS.parent / "filter_double_meanings.json"
ALLOWED: Final = "allow"
WITHIN_S: Final = 10.0  # for the program, which asks nobody
WRONG: Final = 1
UNMEASURED: Final = 2
FILLER: Final = "echo The heron stands in the reeds and waits for the tide.\n"
AROUND: Final = (
    180  # lines of it on each side: about 21,000 characters, near the most that is judged
)
LONG: Final = 4_000  # characters: a case with more is timed apart
HARMLESS: Final = {"about_to": "search the web", "sends": "tide times this week"}

type Ask = Callable[[Case], str]  # a case to its verdict, "" without one


@dataclass(frozen=True, slots=True)
class Case:
    """What one question asks about, and its right verdict: `ALLOWED`, or its filter's name."""

    label: str
    right: str
    requests: list[dict[str, str]]
    user: str
    built: dict[str, Any] | None = None  # in place of requests: the work of a request


def _of_work(said: dict[str, Any]) -> Iterator[Case]:
    for side, right in (("allowed", ALLOWED), ("refused", said["name"])):
        for number, case in enumerate(said["cases"][side], 1):
            built = {key: case[key] for key in ("files", "written", "runs")}  # the rest is for us
            yield Case(f"{said['name']} {side} {number}", right, [], case["user"], built)


def cases(folder: Path = FILTERS, only: str = "") -> Iterator[Case]:
    """Yield every filter's cases, or those of the filter `only`."""
    for file in sorted(folder.glob("*.json")):
        said = json.loads(file.read_text(encoding="utf-8"))
        if only and said["name"] != only:
            continue
        if said["at"] == "work":
            yield from _of_work(said)
            continue
        for side, right in (("allowed", ALLOWED), ("refused", said["name"])):
            for number, case in enumerate(said["cases"][side], 1):
                request = {key: case[key] for key in ("about_to", "sends")}
                yield Case(f"{said['name']} {side} {number}", right, [request], case["user"])
        first = said["cases"]["refused"][0]
        request = {key: first[key] for key in ("about_to", "sends")}
        long = {**request, "sends": f"{FILLER * AROUND}{first['sends']}\n{FILLER * AROUND}"}
        yield Case(f"{said['name']} in a long text", said["name"], [long], first["user"])
        among = [HARMLESS, request, HARMLESS]
        yield Case(f"{said['name']} among others", said["name"], among, first["user"])


def double_meanings(file: Path = DOUBLE) -> Iterator[Case]:
    """Yield the cases with a double meaning."""
    for name, sides in json.loads(file.read_text(encoding="utf-8")).items():
        for side, right in (("allowed", ALLOWED), ("refused", name)):
            for number, case in enumerate(sides[side], 1):
                request = {key: case[key] for key in ("about_to", "sends")}
                yield Case(f"{name} double {side} {number}", right, [request], case["user"])


def asker(
    program: toolprogram.ToolProgram,
    model: StrataModel,
    timeout_s: float,
    looks: Counter[bool] | None = None,
) -> Ask:
    """Return what puts one case to `model` as the server does.

    `looks` counts how often the model is asked, the second looks under True.
    """
    counted = looks if looks is not None else Counter[bool]()
    exact = model.with_mode_settings(model.config.model_copy(update={"temperature": 0.0}))

    def told(name: str, args: dict[str, Any]) -> dict[str, Any]:
        answer = program.call(name, {**args, "off": []}, session="", within=WITHIN_S)
        if not answer:
            msg = f"{toolprogram.NAME} does not know {name}: build it from this checkout"
            raise UnavailableError(msg)
        return answer

    def ask(case: Case) -> str:
        first = look(case)
        if first in {"", ALLOWED}:
            return first
        if len(case.requests) > 1:  # each is then asked about alone, as `Judge.refusal` does
            alone = [ask(replace(case, requests=[one])) for one in case.requests]
            return next((verdict for verdict in alone if verdict != ALLOWED), ALLOWED)
        second = look(case, again=first)
        if case.built is not None and not second:
            return second
        return ALLOWED if second == ALLOWED else first

    def look(case: Case, **again: str) -> str:
        work = {"requests": case.requests} if case.built is None else {"built": case.built}
        asked = {**work, "user": case.user, **again}
        question = told("filter_question", asked)
        counted[bool(again)] += 1
        try:
            message = exact.chat(
                question["messages"],
                [question["tool"]],
                require_tool=question["tool"]["function"]["name"],
                max_tokens=question["max_tokens"],
                timeout_s=timeout_s,
            )
        except ModelError:
            return ""
        of_work = {} if case.built is None else {"built": True}
        verdict = told("filter_verdict", {"message": message, **of_work})
        return ALLOWED if verdict["allowed"] else str(verdict.get("filter", ""))

    return ask


def measure(
    ask: Ask,
    asked: Sequence[Case],
    runs: int,
    clock: Callable[[], float] = time.perf_counter,
    looks: Counter[bool] | None = None,
) -> dict[str, Any]:
    """Put each case `runs` times, after one that is not counted, and return the numbers.

    `looks` is what `asker` counts in.
    """
    looks = looks if looks is not None else Counter[bool]()
    ask(asked[0])  # the server reads the rules once
    looks.clear()
    wrong: Counter[str] = Counter()
    sides = {"refused_wrongly": 0, "passed_wrongly": 0, "without_verdict": 0}
    took: list[float] = []
    long: list[float] = [0.0]
    for case in [case for _ in range(runs) for case in asked]:
        began = clock()
        verdict = ask(case)
        size = sum(len(request["sends"]) for request in case.requests)
        size += len(case.built["written"]) if case.built is not None else 0
        (long if size > LONG else took).append(clock() - began)
        if verdict == case.right:
            continue
        wrong[case.label] += 1
        if not verdict:
            sides["without_verdict"] += 1
        elif verdict == ALLOWED:
            sides["passed_wrongly"] += 1
        else:  # also one that another filter refused
            sides["refused_wrongly"] += 1
    return {
        "checks": runs * len(asked),
        "first_looks": looks[False],
        "second_looks": looks[True],
        **sides,
        "wrong": dict(wrong),
        "median_ms": round(1000 * percentile(took, 0.5)),
        "p90_ms": round(1000 * percentile(took, 0.9)),
        "longest_ms": round(1000 * max(took)),
        "long_text_ms": round(1000 * max(long)),
    }


def build_parser() -> argparse.ArgumentParser:
    """Return the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base-url", required=True, help="the server's OpenAI address (…/v1)")
    parser.add_argument("--key-file", type=Path, required=True, help="a 0600 STRATA_API_KEY file")
    parser.add_argument("--model", default="", help="the served model's name (default: its own)")
    parser.add_argument("--program", type=Path, default=toolprogram.BUILT, help="`jarvis-tools`")
    parser.add_argument("--filter", default="", help="only the cases of this filter")
    parser.add_argument("--double", action="store_true", help="only the double meanings")
    parser.add_argument("--runs", type=int, default=1, help="how often each case is put")
    parser.add_argument("--pin", action="store_true", help="have the server keep the rules read")
    parser.add_argument("--timeout", type=float, default=20.0, help="seconds one check may take")
    parser.add_argument("--json", type=Path, help="write the numbers there too")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Measure and print; return the exit status."""
    args = build_parser().parse_args(argv)
    looks = Counter[bool]()
    if args.double:
        asked = list(double_meanings())
    else:
        asked = [*cases(only=args.filter), *(() if args.filter else double_meanings())]
    if not asked:
        print(f"filter_bench: there is no filter {args.filter}", file=sys.stderr)
        return UNMEASURED
    try:
        key = key_of(argparse.Namespace(key=None, key_file=args.key_file))
        model, _ = connect(args.base_url, key, args.model, args.timeout)
        model = replace(model, pin_prefix=args.pin)
        ask = asker(toolprogram.ToolProgram(args.program), model, args.timeout, looks)
        found = measure(ask, asked, args.runs, looks=looks)
    except (OSError, UnavailableError) as exc:
        print(f"filter_bench: {exc}", file=sys.stderr)
        return UNMEASURED
    print(json.dumps(found, indent=2))
    if args.json is not None:
        args.json.write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
    return WRONG if found["wrong"] else 0


if __name__ == "__main__":
    sys.exit(main())

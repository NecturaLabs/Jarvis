"""Run paired Web and native trials serially, in randomized blocks."""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import guide_coding
from guide_eval import CASES

if TYPE_CHECKING:
    from collections.abc import Iterator

BENCH = Path(__file__).with_name("guide_bench.py")
RESEARCH = Path(__file__).with_name("guide_research.json")
NEUTRAL = Path(__file__).with_name("guide_neutral.json")
EDITS = Path(__file__).with_name("guide_edits.json")
EXTRA = {
    "research": RESEARCH,
    "neutral": NEUTRAL,
    "edits": EDITS,
    "preferences": Path(__file__).with_name("guide_preferences.json"),
}


def blocks(
    ids: list[str], arms: list[str], repeats: int, seed: int
) -> Iterator[tuple[int, str, str]]:
    """Keep revisions together, shuffle both the case order and the order within pairs."""
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - scheduling only
    pairs = [(r, name) for r in range(repeats) for name in ids]
    rng.shuffle(pairs)
    for repeat, name in pairs:
        order = list(arms)
        rng.shuffle(order)
        for arm in order:
            yield repeat, name, arm


def cases_for(suite: str) -> list[str]:
    """Keep the short development screen and independent research sessions distinct."""
    if suite == "coding":
        return list(guide_coding.TASKS)
    if suite in EXTRA:
        return [row["id"] for row in json.loads(EXTRA[suite].read_text(encoding="utf-8"))]
    rows = json.loads(CASES.read_text(encoding="utf-8"))
    if suite == "screen":
        return [row["id"] for row in rows[:72]]
    return [row["id"] for row in rows if row["split"] == suite]


def exercise(args: argparse.Namespace, arm: str, name: str) -> bytes:
    """Launch a fresh worker or binary for every case and keep its complete evidence.

    Raises:
        ValueError: selected profile or model changed.
    """
    env = os.environ.copy()
    cmd = [sys.executable, str(BENCH), "--key-file", str(args.key_file), "--arm", arm]
    if arm.startswith("R"):
        binary = args.base_binary if arm == "RA" else args.candidate_binary
        cmd.extend(["--binary", str(binary), "--channel", args.channel])
    else:
        packages = (args.base_root if arm == "WA" else args.candidate_root).resolve() / "packages"
        roots = [packages / "jarvis/src", packages / "jarvis-host/src"]
        if not all(root.is_dir() for root in roots):
            raise ValueError("Missing Web package source directory")
        env["PYTHONPATH"] = os.pathsep.join(map(str, roots))
    if args.suite == "coding":
        cmd.extend(["--coding", name, "--effort", "low"])
    else:
        cmd.extend(["--case", name])
        if args.suite in EXTRA:
            cmd.extend(["--cases", str(EXTRA[args.suite])])
    result = subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=900)
    trial = json.loads(result.stdout)
    if trial["model"] != args.model or trial["id"] != name or trial["arm"] != arm:
        raise ValueError("Trial does not match the requested model and case")
    return result.stdout


def main() -> None:
    """Write one private, non-overwriting trial tree per invocation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("screen", "validation", "locked", *EXTRA, "coding"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--seed", type=int, default=277)
    parser.add_argument(
        "--channel", choices=("one-shot", "interactive", "editor"), default="one-shot"
    )
    parser.add_argument("--base-root", type=Path)
    parser.add_argument("--candidate-root", type=Path)
    parser.add_argument("--base-binary", type=Path)
    parser.add_argument("--candidate-binary", type=Path)
    args = parser.parse_args()
    arms = []
    if args.base_root and args.candidate_root:
        arms.extend(["WA", "WG"])
    if args.base_binary and args.candidate_binary:
        arms.extend(["RA", "RG"])
    if not arms or (args.channel != "one-shot" and (args.base_root or args.suite == "coding")):
        parser.error("Supply matched revisions. Streaming probes require native single-line cases.")
    args.output.mkdir(mode=0o700)
    repeats = 3 if args.suite in {"locked", "coding", "preferences"} else 1
    for repeat, name, arm in blocks(cases_for(args.suite), arms, repeats, args.seed):
        folder = args.output / str(repeat)
        folder.mkdir(exist_ok=True)
        print(repeat, name, arm, flush=True)
        raw = exercise(args, arm, name)
        with (folder / f"{name}-{arm}.json").open("xb") as stream:
            stream.write(raw)


if __name__ == "__main__":
    main()

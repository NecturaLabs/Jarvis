"""Run paired Web and native trials serially, in randomized blocks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import time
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


CHANNELS = ("one-shot", "interactive", "editor")


def native_blocks(suite: str, seed: int) -> Iterator[tuple[int, str, str, str]]:
    """Shuffle complete six-cell blocks without separating matched trials."""
    cells = [f"{channel}:{arm}" for channel in CHANNELS for arm in ("RA", "RG")]
    repeats = 3 if suite in {"locked", "coding", "preferences"} else 1
    for repeat, name, cell in blocks(cases_for(suite), cells, repeats, seed):
        channel, arm = cell.split(":")
        yield repeat, name, channel, arm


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
        if args.approve_edit:
            cmd.append("--approve-edit")
        if args.common:
            cmd.append("--common")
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
    start = time.monotonic()
    try:
        result = subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=900)
        trial = json.loads(result.stdout)
    except (subprocess.SubprocessError, ValueError) as error:
        return failed_worker(args, arm, name, time.monotonic() - start, type(error).__name__)
    if trial["model"] != args.model or trial["id"] != name or trial["arm"] != arm:
        raise ValueError("Trial does not match the requested model and case")
    return result.stdout


def failed_worker(
    args: argparse.Namespace, arm: str, name: str, seconds: float, reason: str
) -> bytes:
    """Keep the failed cell without retaining a traceback, arguments or credentials."""
    cases = EXTRA.get(args.suite, CASES)
    raw = cases.read_bytes()
    prompt = next((row["words"] for row in json.loads(raw) if row["id"] == name), "")
    binary = args.base_binary if arm == "RA" else args.candidate_binary
    return json.dumps(
        {
            "id": name,
            "prompt": prompt,
            "arm": arm,
            "model": args.model,
            "channel": args.channel if arm.startswith("R") else "web",
            "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest()
            if binary and arm.startswith("R")
            else None,
            "cases_sha256": hashlib.sha256(raw).hexdigest(),
            "log": [],
            "answer": "",
            "files": {},
            "steps": [],
            "seconds": seconds,
            "infrastructure": reason,
            "effort": "low" if args.suite == "coding" else "none",
            "budget": 40 if args.suite == "coding" else 12,
            "capabilities": "common" if args.common else "normal",
            "approval": "exact edit" if args.approve_edit else "deny prompts",
            "worker_failed": True,
        }
    ).encode()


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
    parser.add_argument("--matched", action="store_true")
    parser.add_argument("--common", action="store_true")
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--base-root", type=Path)
    parser.add_argument("--candidate-root", type=Path)
    parser.add_argument("--base-binary", type=Path)
    parser.add_argument("--candidate-binary", type=Path)
    parser.add_argument("--approve-edit", action="store_true")
    args = parser.parse_args()
    arms = []
    if args.base_root and args.candidate_root:
        arms.extend(["WA", "WG"])
    if args.base_binary and args.candidate_binary:
        arms.extend(["RA", "RG"])
    if not arms or (args.channel != "one-shot" and (args.base_root or args.suite == "coding")):
        parser.error("Supply matched revisions. Streaming probes require native single-line cases.")
    if args.matched and (arms != ["RA", "RG"] or args.suite == "coding"):
        parser.error("Matched mode requires both native binaries and single-line cases.")
    if args.only and (args.suite == "locked" or not set(args.only) <= set(cases_for(args.suite))):
        parser.error("Use --only with cases from a non-locked suite.")
    exact_edits = args.only and all(name.startswith("edit-") for name in args.only)
    if args.approve_edit and (
        args.matched or args.channel != "editor" or args.suite != "edits" or not exact_edits
    ):
        parser.error("Scripted review requires --channel editor, edits and explicit edit IDs.")
    args.output.mkdir(mode=0o700)
    freeze(args)
    repeats = 3 if args.suite in {"locked", "coding", "preferences"} else 1
    if args.matched:
        schedule = native_blocks(args.suite, args.seed)
    else:
        schedule = (
            (r, n, args.channel, a)
            for r, n, a in blocks(cases_for(args.suite), arms, repeats, args.seed)
        )
    for repeat, name, channel, arm in schedule:
        if args.only and name not in args.only:
            continue
        folder = (args.output / channel if args.matched else args.output) / str(repeat)
        folder.mkdir(exist_ok=True, parents=True)
        print(repeat, name, channel, arm, flush=True)
        raw = exercise(argparse.Namespace(**{**vars(args), "channel": channel}), arm, name)
        record(folder / f"{name}-{arm}.json", raw)


def record(path: Path, raw: bytes) -> None:
    """Store every cell once, including a worker that failed to start.

    Raises:
        SystemExit: the harness failed and continuing would invalidate the run.
    """
    with path.open("xb") as stream:
        stream.write(raw)
    if json.loads(raw).get("worker_failed"):
        raise SystemExit("Worker failed. Trace retained. Check prerequisites before another run.")


def freeze(args: argparse.Namespace) -> None:
    """Record the recipe privately without copying credentials or local paths."""
    files = [
        BENCH,
        Path(__file__),
        BENCH.with_name("guide_eval.py"),
        BENCH.with_name("guide_sessions.py"),
        BENCH.with_name("guide_coding.py"),
        BENCH.with_name("guide_sources.py"),
        BENCH.parent.parent / "packages/jarvis/src/jarvis/prompts/skills/security-guidance.md",
        EXTRA.get(args.suite, CASES),
    ]
    files.extend(sorted((BENCH.parent.parent / "cli-rs/local/guides").rglob("*.md")))
    manifest = {
        "model": args.model,
        "suite": args.suite,
        "seed": args.seed,
        "channel": "matched" if args.matched else args.channel,
        "common": args.common,
        "only": args.only,
        "inputs": {
            str(p.relative_to(BENCH.parent.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files
        },
        "binaries": {
            k: hashlib.sha256(v.read_bytes()).hexdigest()
            for k, v in (("RA", args.base_binary), ("RG", args.candidate_binary))
            if v
        },
        "trust": "synthetic fixture",
        "approval": "exact edit" if args.approve_edit else "deny prompts",
        "sampling": "per-request payload, server defaults for omitted fields",
        "effort": "low" if args.suite == "coding" else "none",
        "budget": 40 if args.suite == "coding" else 12,
    }
    (args.output / "manifest").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

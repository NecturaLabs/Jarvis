#!/usr/bin/env python3
"""Time long-term memory (`jarvis.longterm.store.MemoryStore`) at several sizes, on invented data.

For each size it builds a fresh store of synthetic memories in a scratch folder (never the
owner's file, never any real memory), then times the calls a request makes, in milliseconds:

- recall for a voice request (10 words), a chat request (40 words) and a 2,000-character paste,
  with every memory already used today (the common case: a read, no write);
- recall for a voice request on a first use of the day (a hit also writes the day);
- `search` with a voice request's words;
- `save` of a new fact (the duplicate check included).

Each call opens the file and closes it again, as a request does. The numbers are the 50th and
95th percentile of that many calls. With `--json FILE` the numbers and the memories each request
found are written, so two runs on the same seed (before and after a change) can be compared:
`--compare OLD.json` prints, per size, how many requests found the same memories.

    uv run python tools/memory_bench.py --sizes 2000,10000,50000,100000
    uv run python tools/memory_bench.py --sizes 50000 --json after.json --compare before.json

It reads and writes only under `--work` (a new temporary folder by default, removed at the end).
It starts no service and plays no sound.
"""

import argparse
import json
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.longterm import store as longterm

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

DEFAULT_SIZES = (2_000, 10_000, 50_000, 100_000)
PERCENTILES = (0.5, 0.95)
VOICE_WORDS = 10
CHAT_WORDS = 40
PASTE_CHARS = 2_000
PASTE_PARTS = 8
MS = 1000.0


def _pool(words: str) -> list[str]:
    return words.split()


SYL = _pool("""
    ka ri mo ta len sa vi do ne ru po li ma zu fe go ha ji ko lu mi na or pe qu ra se ti un ve wa
    xe yo ze
""")
RELS = _pool("""
    sister brother mother father aunt uncle cousin friend neighbour colleague boss dentist doctor
    teacher son daughter niece nephew partner grandmother
""")
JOBS = _pool("""
    nurse engineer teacher plumber designer lawyer chef pilot accountant electrician architect
    pharmacist librarian mechanic baker journalist translator carpenter developer gardener
""")
ITEMS = _pool("""
    passport keys charger umbrella notebook headphones wallet glasses torch drill ladder tent
    kettle blender camera tripod helmet gloves scarf blanket toolbox printer router battery
    stapler
""")
ROOMS = _pool(
    "kitchen garage attic basement bedroom hallway office shed cellar pantry bathroom lounge"
)
FURN = _pool("drawer cupboard shelf box cabinet wardrobe chest rack bin basket")
FOODS = _pool("""
    curry pasta sushi tacos ramen pizza salad soup pancakes risotto falafel dumplings noodles
    stew burritos paella omelette waffles
""")
BRANDS = _pool("""
    Velto Marik Sorrel Pandor Quill Tessa Brunn Oakley Corvin Halden Ystad Lumo Nerva Kesh Arlo
    Fenwick
""")
THINGS = _pool("""
    car bike laptop phone boiler fridge washer television scooter van guitar piano lawnmower
    dishwasher
""")
SERVICES = _pool("service checkup oil change filter change tyre check update cleaning inspection")
MONTHS = _pool("""
    January February March April May June July August September October November December
""")
HOBBY = _pool("""
    climbing chess pottery sailing running painting fishing cycling baking knitting birdwatching
    photography gardening rowing
""")
DAYS = _pool("Monday Tuesday Wednesday Thursday Friday Saturday Sunday")
FILLER = _pool("""
    could you please tell me what the weather is like and also remind me about the meeting later
    today because I keep forgetting things when I am busy with work and the kids and everything
    else going on
""")
STATUSES = ("saved", "replaced", "known", "similar")
FAMILY = 8  # the first relations are family, the rest people
YEAR_FROM = 2010
YEAR_TO = 2026
Fact = tuple[str, list[str]]


def _name(rng: random.Random) -> str:
    return "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).capitalize()


def _place(rng: random.Random) -> str:
    return _name(rng) + rng.choice(("ton", "by", "ford", "ham", "wick", "field", "burg", ""))


def _relative(rng: random.Random, who: str) -> Fact:
    rel = rng.choice(RELS)
    return (
        f"The owner's {rel} {who} lives in {_place(rng)}.",
        ["family" if rel in RELS[:FAMILY] else "people"],
    )


def _birthday(rng: random.Random, who: str) -> Fact:
    return f"{who}'s birthday is on {rng.randint(1, 28)} {rng.choice(MONTHS)}.", ["birthday"]


def _job(rng: random.Random, who: str) -> Fact:
    return f"{who} works as a {rng.choice(JOBS)} at {rng.choice(BRANDS)} {_place(rng)}.", ["work"]


def _kept(rng: random.Random, _who: str) -> Fact:
    return f"The {rng.choice(ITEMS)} is kept in the {rng.choice(ROOMS)} {rng.choice(FURN)}.", []


def _owned(rng: random.Random, _who: str) -> Fact:
    thing = rng.choice(THINGS)
    year = rng.randint(YEAR_FROM, YEAR_TO)
    return f"The owner's {thing} is a {rng.choice(BRANDS)} {_name(rng)} bought in {year}.", [thing]


def _taste(rng: random.Random, who: str) -> Fact:
    return f"{who} likes {rng.choice(FOODS)} and hates {rng.choice(FOODS)}.", ["food"]


def _upkeep(rng: random.Random, _who: str) -> Fact:
    thing = rng.choice(THINGS)
    months = rng.randint(2, 18)
    return (
        f"The {thing} needs a {rng.choice(SERVICES)} every {months} months.",
        [thing, "maintenance"],
    )


def _hobby(rng: random.Random, who: str) -> Fact:
    return f"{who} goes {rng.choice(HOBBY)} every {rng.choice(DAYS)} with {_name(rng)}.", ["hobby"]


def _allergy(rng: random.Random, who: str) -> Fact:
    return f"The owner's {rng.choice(RELS)} {who} is allergic to {rng.choice(FOODS)}.", ["allergy"]


def _trip(rng: random.Random, who: str) -> Fact:
    return f"The owner plans a trip to {_place(rng)} in {rng.choice(MONTHS)} with {who}.", [
        "travel"
    ]


def _phone(rng: random.Random, who: str) -> Fact:
    return f"{who}'s phone number ends in {rng.randint(100, 999)} and they prefer texts.", [
        "contact"
    ]


def _insurance(rng: random.Random, _who: str) -> Fact:
    brand, thing = rng.choice(BRANDS), rng.choice(THINGS)
    return (
        f"The owner decided to use {brand} for the {thing} insurance from {rng.choice(MONTHS)}.",
        ["decision"],
    )


KINDS = (
    _relative,
    _birthday,
    _job,
    _kept,
    _owned,
    _taste,
    _upkeep,
    _hobby,
    _allergy,
    _trip,
    _phone,
    _insurance,
)


def _fact(rng: random.Random) -> Fact:
    """One invented fact and its topics: a few frequent words, a long tail of made-up names."""
    kind = rng.randrange(len(KINDS))
    return KINDS[kind](rng, _name(rng))


def corpus(count: int, seed: int = 1) -> list[tuple[str, list[str]]]:
    """Return `count` different invented memories, the same for the same seed."""
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - invented data
    seen: set[str] = set()
    out: list[tuple[str, list[str]]] = []
    while len(out) < count:
        text, topics = _fact(rng)
        if text not in seen:
            seen.add(text)
            out.append((text, topics))
    return out


def requests(
    memories: Sequence[tuple[str, list[str]]], count: int, words: int, seed: int
) -> list[str]:
    """Return requests of about `words` words; every other one mentions three words of a memory."""
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - invented data
    out: list[str] = []
    for number in range(count):
        base = [rng.choice(FILLER) for _ in range(words)]
        if number % 2 == 0:
            text = rng.choice(memories)[0].rstrip(".").split()
            for pick in rng.sample(text, k=min(3, len(text))):
                base[rng.randrange(len(base))] = pick
        out.append(" ".join(base))
    return out


def _same(text: str) -> str:
    """Return the form the store compares for a duplicate: its words, one case, one script."""
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def percentile(values: Sequence[float], share: float) -> float:
    """Return the `share` percentile of `values`, interpolated."""
    ordered = sorted(values)
    place = (len(ordered) - 1) * share
    low = int(place)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (place - low)


def summary(seconds: Sequence[float]) -> dict[str, float]:
    """Return the p50, p95 and largest of `seconds`, in milliseconds."""
    return {
        "p50": round(percentile(seconds, PERCENTILES[0]) * MS, 2),
        "p95": round(percentile(seconds, PERCENTILES[1]) * MS, 2),
        "max": round(max(seconds) * MS, 2),
    }


def timed[T](call: Callable[[Any], T], items: Sequence[Any]) -> tuple[list[float], list[T]]:
    """Return how long `call` took for each of `items`, and what it returned."""
    seconds: list[float] = []
    answers: list[T] = []
    for item in items:
        start = time.perf_counter()
        answers.append(call(item))
        seconds.append(time.perf_counter() - start)
    return seconds, answers


def build(folder: Path, memories: Sequence[tuple[str, list[str]]]) -> longterm.MemoryStore:
    """Return a store in `folder` holding `memories`, put in at once through SQL."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    folder.chmod(0o700)
    path = folder / "memory.sqlite"
    store = longterm.MemoryStore(path, limit=10**9)
    first = memories[0]
    store.save(first[0], topics=first[1], separate=True)  # makes the file and its tables
    now = time.time()
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO memories(text, topics, same, saved, changed, outside)"
            " VALUES (?, ?, ?, ?, ?, 0)",
            [
                (text, "\n".join(topics), _same(text), now + n, now + n)
                for n, (text, topics) in enumerate(memories[1:], 1)
            ],
        )
        db.execute("COMMIT")
    finally:
        db.close()
    return store


def mark_all_used_today(path: Path, *, used: bool) -> None:
    """Set every memory's last day of use to today, or to none."""
    today = f"{datetime.now(UTC):%Y-%m-%d}"
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("UPDATE memories SET recalled = ?", (today if used else "",))
    finally:
        db.close()


def measure(size: int, work: Path, reps: int) -> tuple[dict[str, Any], dict[str, list[list[int]]]]:
    """Return the timings of one store size, and the memories each request found."""
    memories = corpus(size)
    started = time.perf_counter()
    store = build(work / f"store_{size}", memories)
    path = work / f"store_{size}" / "memory.sqlite"
    row: dict[str, Any] = {
        "build_s": round(time.perf_counter() - started, 2),
        "file_mb": round(path.stat().st_size / 1e6, 2),
    }
    voice = requests(memories, reps, VOICE_WORDS, seed=3)
    chat = requests(memories, reps, CHAT_WORDS, seed=4)
    parts = [" ".join(requests(memories, PASTE_PARTS, CHAT_WORDS, seed=5 + n)) for n in range(reps)]
    paste = [part[:PASTE_CHARS] for part in parts[: max(10, reps // 3)]]
    found: dict[str, list[list[int]]] = {}

    def ids(found_memories: Sequence[longterm.Memory]) -> list[int]:
        return [memory.id for memory in found_memories]

    store.count()  # warm the page cache once
    mark_all_used_today(path, used=True)  # a hit then writes nothing
    for label, items in (("recall_voice", voice), ("recall_chat", chat), ("recall_paste", paste)):
        seconds, answers = timed(store.recall, items)
        row[label] = summary(seconds)
        found[label] = [ids(answer) for answer in answers]
    mark_all_used_today(path, used=False)  # a hit writes the day
    seconds, _answers = timed(store.recall, voice)
    row["recall_voice_first_use"] = summary(seconds)
    seconds, answers = timed(store.search, voice)
    row["search"] = summary(seconds)
    found["search"] = [ids(answer) for answer in answers]
    fresh = corpus(size + 40, seed=1)[size:]
    seconds, saved = timed(lambda memory: store.save(memory[0], topics=memory[1]), fresh)
    row["save"] = summary(seconds)
    row["saved_share"] = round(sum(1 for one in saved if one.status == "saved") / len(saved), 2)
    found["save"] = [[STATUSES.index(one.status), *ids(one.similar)] for one in saved]
    row["recall_hit_share_voice"] = round(
        sum(1 for one in found["recall_voice"] if one) / len(voice), 2
    )
    return row, found


def compare(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return a line per size: how many requests found the same memories as in `old`."""
    lines: list[str] = []
    for size, answers in new.items():
        before = old.get(size)
        if before is None:
            continue
        parts: list[str] = []
        for label, found in answers.items():
            same = sum(1 for a, b in zip(found, before[label], strict=True) if a == b)
            overlap = sum(1 for a, b in zip(found, before[label], strict=True) if set(a) == set(b))
            parts.append(f"{label} {same}/{len(found)} same ({overlap} same set)")
        lines.append(f"{size}: " + "; ".join(parts))
    return lines


def table(results: dict[str, Any]) -> str:
    """Return the timings as a Markdown table of p50 / p95 in milliseconds."""
    labels = (
        ("recall_voice", "Recall, voice request"),
        ("recall_chat", "Recall, chat request"),
        ("recall_paste", "Recall, 2,000-char paste"),
        ("recall_voice_first_use", "Recall, voice, first use of the day"),
        ("search", "`search`"),
        ("save", "`save`"),
    )
    sizes = list(results)
    out = ["| Operation (ms, p50 / p95) | " + " | ".join(f"{int(s):,}" for s in sizes) + " |"]
    out.append("|---|" + "---|" * len(sizes))
    for key, name in labels:
        cells = " | ".join(f"{results[s][key]['p50']} / {results[s][key]['p95']}" for s in sizes)
        out.append(f"| {name} | {cells} |")
    cells = " | ".join(f"{results[s]['file_mb']} MB" for s in sizes)
    out.append(f"| File size | {cells} |")
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the benchmark; print the table; exit 0, or 2 on a wrong call."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "--sizes", default=",".join(map(str, DEFAULT_SIZES)), help="memories, comma-separated"
    )
    parser.add_argument("--reps", type=int, default=100, help="requests timed for each call")
    parser.add_argument(
        "--work", type=Path, help="scratch folder (default: a temporary one, removed)"
    )
    parser.add_argument("--json", type=Path, help="write the numbers and what each request found")
    parser.add_argument(
        "--compare", type=Path, help="a --json file of an earlier run to compare to"
    )
    args = parser.parse_args(argv)
    try:
        sizes = [int(part) for part in args.sizes.split(",")]
    except ValueError:
        parser.error("--sizes takes whole numbers")
    owned = args.work is None
    work = Path(tempfile.mkdtemp(prefix="jarvis-memory-bench-")) if owned else args.work
    work.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {}
    answers: dict[str, Any] = {}
    try:
        for size in sizes:
            results[str(size)], answers[str(size)] = measure(size, work, args.reps)
            print(size, json.dumps(results[str(size)]), file=sys.stderr, flush=True)
            shutil.rmtree(work / f"store_{size}", ignore_errors=True)
    finally:
        if owned:
            shutil.rmtree(work, ignore_errors=True)
    print(table(results))
    if args.json:
        args.json.write_text(
            json.dumps({"results": results, "answers": answers}, indent=1), encoding="utf-8"
        )
    if args.compare:
        old = json.loads(args.compare.read_text(encoding="utf-8"))["answers"]
        print("\n".join(["", *compare(old, answers)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

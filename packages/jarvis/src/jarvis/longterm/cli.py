"""`jarvisctl memory`: the owner lists, searches, corrects and forgets long-term memory (ADR 0040).

It runs at the owner's own terminal, on the file the agent's tools use, opened for one call at a
time, so it works while Jarvis runs. `forget` shows each line and asks once at the terminal,
unless `--yes` is given, and deletes only a memory that still says what was shown. A correction
typed here is the owner's own words: the mark of a memory saved beside outside text goes once
nothing of the old memory stays, so with new words and, where it had topics, other ones or
none (`--topics`).
"""

import argparse
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from jarvis import cliout, config, paths
from jarvis.audit import AuditLog
from jarvis.longterm.store import (
    MAX_ITEMS,
    SEARCH_DEPTH,
    ChangedError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

ACTIONS = ("list", "search", "forget", "correct")
SHOWN = 20  # memories a plain listing shows; `--all` shows every one
YES = frozenset({"y", "yes"})
DETAILS = (
    "With no action it lists the newest memories; `search WORDS` finds them by shared words, "
    "`forget ID...` deletes after asking, `correct ID TEXT` puts new words in place of a "
    "memory's (and `--topics` new words to find it by), and `--unused DAYS` lists what was "
    "neither saved, corrected nor used in that many days."
)
MARK_STAYS = (
    "still marked as saved beside outside text: some of its old words or topics were kept. "
    "New words with other topics (`--topics WORDS`, or `--topics ''`) take the mark off."
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `jarvisctl memory`'s action, its values and options to `parser`."""
    parser.add_argument("action", nargs="?", choices=ACTIONS, default="list", help="what to do")
    parser.add_argument(
        "values", nargs="*", metavar="VALUE", help="words to search, or a number and new text"
    )
    parser.add_argument(
        "--unused", type=_days, metavar="DAYS", help="list what was not used in this many days"
    )
    parser.add_argument("--all", action="store_true", help="list every memory, not the newest")
    parser.add_argument("--yes", action="store_true", help="forget without asking")
    parser.add_argument(
        "--topics",
        metavar="WORDS",
        help="with correct: the words to find the memory by, separated by commas ('' for "
        "none); without it the memory keeps the ones it has",
    )


def _days(value: str) -> int:
    """Return `--unused`'s whole number of days, one or more.

    Raises:
        argparse.ArgumentTypeError: it is not a whole number of days, or less than one.
    """
    if not (value.isascii() and value.isdigit() and int(value) >= 1):
        msg = f"{value!r} is not a number of days, one or more"
        raise argparse.ArgumentTypeError(msg)
    return int(value)


def _audit(event: str, **fields: object) -> None:
    """Note a change the owner made here in the audit log, by number only."""
    AuditLog(paths.audit_file(), privacy=config.load().privacy).record(
        event, source="cli", **fields
    )


def _day(when: float) -> str:
    return f"{datetime.fromtimestamp(when):%Y-%m-%d}"  # ruff: ignore[call-datetime-fromtimestamp] - the owner's own time zone, at their terminal


def _line(memory: Memory) -> str:
    extras = [f"topics: {', '.join(memory.topics)}"] if memory.topics else []
    if memory.outside:
        extras.append("saved beside outside text")
    tail = f"  ({'; '.join(extras)})" if extras else ""
    return f"[{memory.id}] {_day(memory.changed)}  {memory.text}{tail}"


def _entry(memory: Memory) -> dict[str, object]:
    def stamp(when: float) -> str:
        return datetime.fromtimestamp(when, UTC).isoformat(timespec="seconds")

    return {
        "id": memory.id,
        "text": memory.text,
        "topics": list(memory.topics),
        "saved": stamp(memory.saved),
        "changed": stamp(memory.changed),
        "used": stamp(memory.used),
        "outside": memory.outside,
    }


def _fail(what: str, fix: str = "") -> None:
    print(cliout.check(what, fix, ok=False, stream=sys.stderr), file=sys.stderr)


def _numbers(values: Sequence[str]) -> list[int] | None:
    """Return the memory numbers in `values`, None when one is not a number."""
    numbers = [int(value) for value in values if value.isascii() and value.isdigit()]
    return numbers if numbers and len(numbers) == len(values) else None


def _list(store: MemoryStore, args: argparse.Namespace) -> int:
    count = store.count()
    if args.unused is not None:
        found = store.unused(args.unused)
        head = f"{len(found)} of {count} not used in {args.unused} days, longest unused first:"
        lines = [f"{_line(memory)}  last used {_day(memory.used)}" for memory in found]
    elif args.action == "search":
        found = store.search(" ".join(args.values), MAX_ITEMS)
        head = (
            f"The best {len(found)} of {count} share a word with it (a search reaches that far):"
            if len(found) >= SEARCH_DEPTH
            else f"{len(found)} of {count} share a word with it, best match first:"
        )
        lines = [_line(memory) for memory in found]
    else:
        found = store.newest(MAX_ITEMS if args.all else SHOWN)
        head = (
            f"{count} kept, newest first:"
            if len(found) == count
            else (f"The newest {len(found)} of {count} (`--all` lists every one):")
        )
        lines = [_line(memory) for memory in found]
    args.memory_answer = {"count": count, "memories": [_entry(memory) for memory in found]}
    if not count:
        print(cliout.note("Long-term memory holds nothing yet."))
        return 0
    print(head)
    for line in lines:
        print(line)
    return 0


def _refused(count: int, args: argparse.Namespace) -> int:
    """Return 0 once the owner agreed to forget `count` memories, else the exit code to end with."""
    if args.yes:
        return 0
    if cliout.agent_mode(asked=getattr(args, "agent", False)):
        _fail("forget asks at the terminal, and nobody is there", "add --yes to forget unasked")
        return 2
    what = "this memory" if count == 1 else f"these {count} memories"
    try:
        typed = input(f"Forget {what} for good? [y/N] ")
    except EOFError:
        typed = ""
    if typed.strip().lower() in YES:
        return 0
    print("Nothing was forgotten.")
    return 1


def _dropped(store: MemoryStore, memory: Memory) -> bool:
    """Forget `memory` as it was shown; say so, or that it changed meanwhile and was kept."""
    try:
        store.forget(memory.id, revision=memory.revision, stamp=memory.stamp)
    except LookupError, ChangedError:
        _fail(f"memory [{memory.id}] changed meanwhile and was kept", "look at it again")
        return False
    print(cliout.check(f"forgot [{memory.id}]", ok=True))
    return True


def _forget(store: MemoryStore, args: argparse.Namespace) -> int:
    numbers = _numbers(args.values)
    if numbers is None:
        _fail("forget takes the numbers of the memories", "jarvisctl memory forget 12 15")
        return 2
    found = [(number, store.get(number)) for number in dict.fromkeys(numbers)]
    missing = [number for number, memory in found if memory is None]
    if missing:
        _fail(f"there is no memory {', '.join(f'[{n}]' for n in missing)}", "jarvisctl memory")
        return 1
    kept = [memory for _number, memory in found if memory is not None]
    for memory in kept:
        print(_line(memory))
    if code := _refused(len(kept), args):
        return code
    gone = [memory.id for memory in kept if _dropped(store, memory)]
    if gone:
        _audit("memory_forgotten", ids=gone)
    args.memory_answer = {"forgotten": gone, "count": store.count()}
    return 0 if len(gone) == len(kept) else 1


def _not_corrected(old: Memory, why: Exception) -> int:
    """Say why memory `old` kept its words, and return the exit code for it."""
    if isinstance(why, SecretError):
        _fail(f"long-term memory never keeps a secret, and {why}")
        return 1
    if isinstance(why, ValueError):
        _fail(str(why))
        return 2
    _fail(f"memory [{old.id}] changed meanwhile and was kept", "look at it again")
    return 1


def _correct(store: MemoryStore, args: argparse.Namespace) -> int:
    numbers = _numbers(args.values[:1])
    text = " ".join(args.values[1:])
    if numbers is None or not text.strip():
        _fail(
            "correct takes a memory's number and its new text", 'jarvisctl memory correct 12 "..."'
        )
        return 2
    old = store.get(numbers[0])
    if old is None:
        _fail(f"there is no memory [{numbers[0]}]", "jarvisctl memory")
        return 1
    topics = None if args.topics is None else [t.strip() for t in args.topics.split(",")]
    try:
        saved = store.save(
            text, topics=topics, replaces=old.id, revision=old.revision, stamp=old.stamp
        )
    except (ValueError, LookupError, ChangedError) as exc:
        return _not_corrected(old, exc)
    kept = saved.memory
    assert kept is not None  # ruff: ignore[assert] - a correction names the memory it left
    if saved.status == "known":
        _fail(f"memory [{kept.id}] already says that; nothing was changed")
        return 1
    _audit("memory_corrected", ids=[kept.id])
    print(cliout.check(f"memory {_line(kept)}", ok=True))
    if kept.outside:
        print(cliout.note(MARK_STAYS))
    args.memory_answer = {"corrected": _entry(kept)}
    return 0


def command(args: argparse.Namespace) -> int:
    """Run `jarvisctl memory`; return its exit code (2 for a wrong call, 1 for nothing done)."""
    store = MemoryStore(paths.memory_file())
    run = {"forget": _forget, "correct": _correct}.get(args.action, _list)
    if run is _list and args.action == "list" and args.values:
        _fail("list takes no words", "jarvisctl memory search WORDS")
        return 2
    if args.topics is not None and run is not _correct:
        _fail("--topics goes with correct", 'jarvisctl memory correct 12 "..." --topics "a, b"')
        return 2
    try:
        return run(store, args)
    except StoreError as exc:
        _fail(f"long-term memory could not be used: {exc}", f"check {paths.memory_file()}")
        return 1


def agent_fields(args: argparse.Namespace) -> dict[str, object]:
    """Return the answer's own fields for the agent format (`--agent`)."""
    answer: dict[str, object] = getattr(args, "memory_answer", {})
    return answer

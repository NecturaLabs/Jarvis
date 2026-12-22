"""`jarvisctl memory`: the owner lists, searches, corrects and forgets long-term memory (ADR 0040).

It runs at the owner's own terminal, on the file the agent's tools use, opened for one call at a
time, so it works while Jarvis runs. `forget` shows each line and asks once at the terminal,
unless `--yes` is given, and deletes only a memory that still says what was shown. A correction
typed here is the owner's own words: the mark of a memory saved beside outside text goes once
nothing of the old memory stays, so with new words and, where it had topics, other ones or
none (`--topics`).
"""

import sys
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from jarvis import cliout, config, contract, paths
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
    import argparse
    from collections.abc import Sequence

# What it says, and `host-rs/ctl/src/memory.rs`, which answers when it is there.
_MEMORY: Final[dict[str, Any]] = contract.jarvisctl()["memory"]
SHOWN: Final[int] = _MEMORY["newest"]  # a plain listing shows these; `--all` shows every one
YES: Final = frozenset(_MEMORY["yes"])


def _said(name: str, **about: object) -> str:
    text: str = _MEMORY["said"][name]
    return text.format(**about)


def _audit(event: str, **fields: object) -> None:
    """Note a change the owner made here in the audit log, by number only."""
    AuditLog(paths.audit_file(), privacy=config.load().privacy).record(
        event, source="cli", **fields
    )


def _day(when: float) -> str:
    return f"{datetime.fromtimestamp(when):%Y-%m-%d}"  # ruff: ignore[call-datetime-fromtimestamp] - the owner's own time zone, at their terminal


def _line(memory: Memory) -> str:
    extras = [_said("topics", topics=", ".join(memory.topics))] if memory.topics else []
    if memory.outside:
        extras.append(_said("outside"))
    tail = _said("extras", extras="; ".join(extras)) if extras else ""
    return _said("line", id=memory.id, day=_day(memory.changed), text=memory.text) + tail


def _fail(what: str, fix: str = "") -> None:
    print(cliout.check(what, fix, ok=False, stream=sys.stderr), file=sys.stderr)


def _wrong(name: str, **about: object) -> None:
    """Say what is wrong, with how to mend it."""
    _fail(_said(name, **about), _said(f"{name}_fix", **about))


def _numbers(values: Sequence[str]) -> list[int] | None:
    """Return the memory numbers in `values`, None when one is not a number."""
    numbers = [int(value) for value in values if value.isascii() and value.isdigit()]
    return numbers if numbers and len(numbers) == len(values) else None


def _list(store: MemoryStore, args: argparse.Namespace) -> int:
    count = store.count()
    if args.unused is not None:
        found = store.unused(args.unused)
        head = _said("unused", found=len(found), count=count, days=args.unused)
        lines = [_line(memory) + _said("last_used", day=_day(memory.used)) for memory in found]
    elif args.action == "search":
        found = store.search(" ".join(args.values), MAX_ITEMS)
        name = "search_whole" if len(found) >= SEARCH_DEPTH else "search"
        head = _said(name, found=len(found), count=count)
        lines = [_line(memory) for memory in found]
    else:
        found = store.newest(MAX_ITEMS if args.all else SHOWN)
        head = _said("all" if len(found) == count else "newest", found=len(found), count=count)
        lines = [_line(memory) for memory in found]
    args.memory_answer = {"count": count, "memories": [memory.entry() for memory in found]}
    if not count:
        print(cliout.note(_said("nothing")))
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
        _wrong("nobody")
        return 2
    what = _said("one" if count == 1 else "several", count=count)
    try:
        typed = input(_said("ask", what=what))
    except EOFError:
        typed = ""
    if typed.strip().lower() in YES:
        return 0
    print(_said("not_forgotten"))
    return 1


def _dropped(store: MemoryStore, memory: Memory) -> bool:
    """Forget `memory` as it was shown; say so, or that it changed meanwhile and was kept."""
    try:
        store.forget(memory.id, revision=memory.revision, stamp=memory.stamp)
    except LookupError, ChangedError:
        _wrong("changed", id=memory.id)
        return False
    print(cliout.check(_said("forgot", id=memory.id), ok=True))
    return True


def _left(store: MemoryStore) -> bool:
    """Say when a copy from before could not be deleted, which may hold what is gone."""
    if left := store.drop_copy():
        _fail(left, _said("copy_fix"))
    return bool(left)


def _forget(store: MemoryStore, args: argparse.Namespace) -> int:
    numbers = _numbers(args.values)
    if numbers is None:
        _wrong("forget_numbers")
        return 2
    found = [(number, store.get(number)) for number in dict.fromkeys(numbers)]
    missing = [number for number, memory in found if memory is None]
    if missing:
        _wrong("missing", ids=", ".join(f"[{number}]" for number in missing))
        return 1
    kept = [memory for _number, memory in found if memory is not None]
    for memory in kept:
        print(_line(memory))
    if code := _refused(len(kept), args):
        return code
    gone: list[int] = []
    left = False
    try:
        gone += (memory.id for memory in kept if _dropped(store, memory))
    finally:  # also when a later one fails
        if gone:
            left = _left(store)
            _audit("memory_forgotten", ids=gone)
    args.memory_answer = {"forgotten": gone, "count": store.count()}
    return 0 if len(gone) == len(kept) and not left else 1


def _not_corrected(old: Memory, why: Exception) -> int:
    """Say why memory `old` kept its words, and return the exit code for it."""
    if isinstance(why, SecretError):
        _fail(_said("secret", why=why))
        return 1
    if isinstance(why, ValueError):
        _fail(str(why))
        return 2
    _wrong("changed", id=old.id)
    return 1


def _correct(store: MemoryStore, args: argparse.Namespace) -> int:
    numbers = _numbers(args.values[:1])
    text = " ".join(args.values[1:])
    if numbers is None or not text.strip():
        _wrong("correct_what")
        return 2
    old = store.get(numbers[0])
    if old is None:
        _wrong("missing", ids=f"[{numbers[0]}]")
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
        _fail(_said("known", id=kept.id))
        return 1
    _audit("memory_corrected", ids=[kept.id])
    print(cliout.check(_said("corrected", line=_line(kept)), ok=True))
    if kept.outside:
        print(cliout.note(_said("mark_stays")))
    args.memory_answer = {"corrected": kept.entry()}
    return 1 if _left(store) else 0


def command(args: argparse.Namespace) -> int:
    """Run `jarvisctl memory`; return its exit code (2 for a wrong call, 1 for nothing done)."""
    store = MemoryStore(paths.memory_file())
    run = {"forget": _forget, "correct": _correct}.get(args.action, _list)
    if run is _list and args.action == "list" and args.values:
        _wrong("list_words")
        return 2
    if args.topics is not None and run is not _correct:
        _wrong("topics_alone")
        return 2
    try:
        return run(store, args)
    except StoreError as exc:
        _wrong("cannot_use", why=exc, file=paths.memory_file())
        return 1


def agent_fields(args: argparse.Namespace) -> dict[str, object]:
    """Return the answer's own fields for the agent format (`--agent`)."""
    answer: dict[str, object] = getattr(args, "memory_answer", {})
    return answer

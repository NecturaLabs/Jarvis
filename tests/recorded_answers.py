"""What Python's `jarvisctl` said, did and left: written down, and the program is held to it.

A test asks for what is kept with the `recorded` fixture. The answers of a test file are in
`fixtures/jarvisctl/<file>.json`, by the test and in the order in which it asks for them. What
differs from one run to the next has a name in their place, such as `{tmp}` for the test's folder.

`JARVIS_ANSWERS=python` asks Python as well, holds the program to that, and writes it down.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from difflib import unified_diff
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "tests" / "fixtures" / "jarvisctl"
WRITES = os.environ.get("JARVIS_ANSWERS", "")
# A port that the system gave: the ones a test names itself are lower.
PORT = re.compile(
    r"(?:(?<=127\.0\.0\.1:)|(?<=\bport = )|(?<=\"port\": ))(?:3[2-9]|4\d|5\d|6[0-5])\d{3}\b"
)
THREADS = max(
    1, min((os.cpu_count() or 1) // 2, contract.SERVICES["profile"]["most_reader_threads"])
)
LARGE = 160  # letters of JSON

type Plain = dict[str, Any] | list[Any] | str | int | float | bool | None


@functools.cache
def _written(file: Path) -> dict[str, list[Plain]]:
    if not file.exists():
        return {}
    kept = json.loads(file.read_text(encoding="utf-8"))
    parts: dict[str, Any] = kept["parts"]

    def whole(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON
        match value:
            case {"part": str(name)} if len(value) == 1:
                return whole(parts[name])
            case {"lines": list(lines)} if len(value) == 1:
                return "\n".join(lines)
            case dict():
                return {name: whole(of) for name, of in value.items()}
            case list():
                return [whole(one) for one in value]
            case _:
                return value

    return cast("dict[str, list[Plain]]", whole(kept["answers"]))


def _day(later: int) -> re.Pattern[str]:
    """Match the day so many days from now, with the time after it: here and in Greenwich."""
    now = datetime.now(UTC) + timedelta(days=later)
    moments = [now, now - timedelta(minutes=5)]  # also just after midnight
    days = {f"{at:%Y-%m-%d}" for at in (*moments, *(at.astimezone() for at in moments))}
    clock = r"[T ]\d\d:\d\d(?::\d\d(?:[.]\d+)?)?(?:Z|[+-]\d\d:\d\d| UTC)?"
    return re.compile(f"(?:{'|'.join(sorted(days))})(?:{clock})?")


def _digest(value: object) -> str:
    """Return a name for a large part, and none for a small one."""
    text = json.dumps(value, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12] if len(text) >= LARGE else ""


def _once(answers: dict[str, list[Plain]]) -> dict[str, dict[str, Any]]:
    """Return the same with each large part that comes back written once, under its digest.

    A text of more lines than one is written as its lines.
    """
    seen: Counter[str] = Counter()

    def count(value: Any) -> None:  # ruff: ignore[any-type] - any JSON
        name = _digest(value)
        seen[name] += 1
        if name and seen[name] > 1:
            return
        inner = value.values() if isinstance(value, dict) else value
        for one in inner if isinstance(value, dict | list) else ():
            count(one)

    parts: dict[str, object] = {}

    def put(value: Any, *, whole: bool = False) -> Any:  # ruff: ignore[any-type] - any JSON
        name = "" if whole else _digest(value)
        if name and seen[name] > 1:
            if name not in parts:
                parts[name] = put(value, whole=True)
            return {"part": name}
        match value:
            case dict():
                return {of: put(one) for of, one in value.items()}
            case list():
                return [put(one) for one in value]
            case str() if "\n" in value[:-1]:
                return {"lines": value.split("\n")}
            case _:
                return value

    count(answers)
    written = {test: [put(one) for one in answers[test]] for test in sorted(answers)}
    return {"answers": written, "parts": dict(sorted(parts.items()))}


def _shown(kept: dict[str, dict[str, Any]]) -> str:
    """Return the text of a file: each answer and each part has a line of its own."""
    tests = [
        f"  {json.dumps(test)}: [\n   {',\n   '.join(json.dumps(one) for one in answers)}\n  ]"
        for test, answers in kept["answers"].items()
    ]
    parts = [f"  {json.dumps(name)}: {json.dumps(part)}" for name, part in kept["parts"].items()]
    written = [
        f' "{name}": {{{"\n" if lines else ""}{",\n".join(lines)}{"\n " if lines else ""}}}'
        for name, lines in (("answers", tests), ("parts", parts))
    ]
    return "{\n" + ",\n".join(written) + "\n}\n"


def _write(file: Path, test: str, answers: list[Plain]) -> None:
    """Put the answers of one test in the file, beside other processes that do the same."""
    file.parent.mkdir(parents=True, exist_ok=True)
    folder = os.open(file.parent, os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        _written.cache_clear()  # another process may have written since
        whole = _written(file) | {test: answers}
        file.write_text(_shown(_once(whole)), encoding="utf-8")
        _written.cache_clear()
    finally:
        os.close(folder)


def _lined(value: Plain) -> Plain:
    """Return the same with each text of more lines than one as its lines."""
    match value:
        case dict():
            return {name: _lined(one) for name, one in value.items()}
        case list():
            return [_lined(one) for one in value]
        case str() if "\n" in value:
            return value.split("\n")
        case _:
            return value


def _unlike(kept: Plain, now: Plain) -> str:
    """Return the lines that are not the same."""
    was, is_ = (
        json.dumps(_lined(one), indent=1, sort_keys=True).splitlines() for one in (kept, now)
    )
    return "\n".join(unified_diff(was, is_, "kept", "now", n=1, lineterm=""))


class Recorded:
    """The answers of one test."""

    def __init__(self, file: Path, test: str) -> None:
        super().__init__()
        self.file, self.test = file, test
        self.names: list[tuple[str, str]] = []
        self.days = {0: "today"}  # how many days from now each is, and its name
        self.answers: list[Plain] = []
        self.at = 0

    @property
    def sides(self) -> int:
        """How many are asked: the program, and Python only to write down what it says."""
        return 2 if WRITES == "python" else 1

    def hide(self, what: object, name: str) -> None:
        """Have `{name}` stand for something that is another in the next run."""
        self.names.append((str(what), f"{{{name}}}"))
        # A folder in another has its own name.
        self.names.sort(key=lambda known: -len(known[0]))

    def hide_time(self, at: datetime, name: str) -> None:
        """Have this name stand for a moment, both as a log has it and as it is shown."""
        told = at.isoformat(timespec="milliseconds")
        self.hide(told, name)
        self.hide(f"{told[:10]} {told[11:19]}", f"{name}, shown")

    def _text(self, text: str) -> str:
        for what, name in self.names:
            text = text.replace(what, name)
        for later, name in self.days.items():
            text = _day(later).sub(f"{{{name}}}", text)
        return PORT.sub("{port}", text)

    def plain(self, value: object) -> Plain:
        """Return the same as JSON has it, without what differs between two runs."""
        match value:
            case bytes():
                return {"bytes": self._text(value.decode("latin-1"))}
            case tuple() if hasattr(value, "_asdict"):
                return self.plain(cast("Any", value)._asdict())
            case dict():
                return {self._text(str(name)): self._held(name, of) for name, of in value.items()}
            case list() | tuple():
                return [self.plain(one) for one in value]
            case int() | float() | None:
                return value
            case _:
                return self._text(str(value))

    def _held(self, name: object, value: object) -> Plain:
        if name == "port" and PORT.search(f"port = {value}"):
            return "{port}"
        # The model server's picture reader gets half of the computer's processors.
        return "{threads}" if name == "threads" and value == THREADS else self.plain(value)

    def python(self, ask: Callable[[], object]) -> Any:  # ruff: ignore[any-type] - as the test asked for it
        """Return what Python answered here, as `plain` has it."""
        if WRITES == "python":
            self.answers.append(json.loads(json.dumps(self.plain(ask()))))
            return self.answers[-1]
        kept = _written(self.file).get(self.test, [])
        assert self.at < len(kept), f"nothing is kept for answer {self.at} of {self.test}"
        self.at += 1
        return kept[self.at - 1]

    def same(self, got: object, ask: Callable[[], object]) -> None:
        """Hold what the program did to what Python did."""
        kept, now = self.python(ask), self.plain(got)
        assert now == kept, _unlike(kept, now)

    def ended(self) -> None:
        """Write what was asked, or see that nothing kept was left out."""
        if WRITES == "python":
            if self.answers:
                _write(self.file, self.test, self.answers)
            return
        kept = len(_written(self.file).get(self.test, []))
        assert self.at == kept, f"{self.test} asked for {self.at} of the {kept} answers kept"


@pytest.fixture
def recorded(
    request: pytest.FixtureRequest, hermetic: list[str], tmp_path: Path
) -> Generator[Recorded]:
    """What Python answered in this test."""
    name = cast("pytest.Function", request.node).name
    answers = Recorded(FOLDER / f"{request.path.stem.removeprefix('test_')}.json", name)
    del hermetic  # it gives the test a home, and folders beside that
    for folder, name in ((tmp_path, "tmp"), (Path.home().parent, "own")):
        answers.hide(folder, name)
        answers.hide(folder / "home", f"{name} home")
    answers.hide(ROOT, "checkout")
    answers.hide(sys.prefix, "environment")
    failed = request.session.testsfailed
    yield answers
    if request.session.testsfailed == failed:
        answers.ended()

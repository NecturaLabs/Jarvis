"""What a request to the agent left when Python answered it too: the program is held to it since.

Each file in `tests/fixtures/agent/` was written while both answered and were compared. Its `texts`
hold each prompt, each tool and each other long text once, and `left` holds what each test left,
which names them. To change an answer on purpose, run its tests with `JARVIS_RECORD=1`, in one
process, and read the difference before it is committed.
"""

import atexit
import hashlib
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

if TYPE_CHECKING:
    from collections.abc import Callable

FOLDER: Final = Path(__file__).parent / "fixtures" / "agent"
RECORDS = bool(os.environ.get("JARVIS_RECORD"))
LONG = 400  # letters of a text that is kept among the texts
WIDE = 100  # letters of a value that is written on one line
TEXT, SAME = "TEXT ", "AS BEFORE"

_DAYS = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_SHORT = "|".join(month[:3] for month in _MONTHS.split("|"))
_DATE = re.compile(
    rf"\b(({_DAYS}), )?\d{{1,2}} ({_MONTHS})( \d{{4}})?\b|\b20\d\d-\d\d-\d\d\b|\b({_SHORT}) \d\d?\b"
)
_VERSION = re.compile(r"\bJarvis \d+\.\d+\.\d+\b")
# Omarchy's guides are those of the computer the tests run on, so what is said of them is left out.
_GUIDES = re.compile(r"^- Omarchy's guides: .*\n(  - .*\n)*", re.MULTILINE)
_OF_GUIDES = "os_skill"


def _each(value: object, change: Callable[[str], object]) -> object:
    """Change each text of a value."""
    if isinstance(value, dict):
        named = cast("dict[str, object]", value)
        return {name: _each(one, change) for name, one in named.items()}
    if isinstance(value, list):
        return [_each(one, change) for one in cast("list[object]", value)]
    return change(value) if isinstance(value, str) else value


def _of_any_day(text: str) -> str:
    """Leave out of a text what the day, the release and the computer put there."""
    text = _VERSION.sub("Jarvis <version>", _GUIDES.sub("", text))
    # An hour from now may be tomorrow.
    return _DATE.sub("<date>", re.sub(r"\b(today|tomorrow)(?= at <time>)", "<day>", text))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _digests_of_any_day(asked: object) -> dict[str, str]:
    """The digest of each text the model was sent, with that of the text as it is on any day.

    The audit log keeps a tool's result as a digest, and a saved memory says its day.
    """
    texts: list[str] = []
    _each(asked, lambda text: texts.append(text) or text)
    return {_digest(text): _digest(_of_any_day(text)) for text in texts}


def sent(asked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the model was sent, with how the kept part of the prompt ends in place of its length."""
    said: list[dict[str, Any]] = []
    for one in asked:
        body = dict(one)
        if mark := body.get("strata_prefix"):
            text = body["messages"][mark["message"]]["content"]
            body["strata_prefix"] = {**mark, "chars": f"up to {text[: mark['chars']][-40:]!r}"}
        if tools := body.get("tools"):
            body["tools"] = [tool for tool in tools if tool["function"]["name"] != _OF_GUIDES]
        said.append(body)
    return said


class _Texts:
    """The long texts and the tools of one file, each by a name."""

    def __init__(self, texts: dict[str, object]) -> None:
        self.texts = texts
        self._names = {json.dumps(one): name for name, one in texts.items()}

    def name(self, kind: str, value: object) -> str:
        """The name of a value, which is kept when it is not yet."""
        written = json.dumps(value)
        if written not in self._names:
            count = sum(name.rpartition(" ")[0] == kind for name in self.texts)
            self._names[written] = f"{kind} {count + 1}"
            self.texts[self._names[written]] = value
        return TEXT + self._names[written]

    def fold(self, value: object, kind: str = "said") -> object:
        """Put names in place of the long texts of a value."""

        def brief(text: str) -> str:
            return self.name(kind, text.split("\n")) if len(text) > LONG else text

        return _each(value, brief)

    def _whole(self, text: str) -> object:
        if not text.startswith(TEXT):
            return text
        kept = self.texts[text.removeprefix(TEXT)]
        return "\n".join(cast("list[str]", kept)) if isinstance(kept, list) else kept

    def unfold(self, value: object) -> object:
        """Put the long texts back."""
        return _each(value, self._whole)

    def fold_asked(self, asked: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fold what the model was sent: of each body only what is not as in the one before."""
        before: dict[str, Any] = {}
        said: list[dict[str, Any]] = []
        for body in asked:
            folded: dict[str, Any] = {**body}
            folded["messages"] = [
                self.fold(one, "prompt" if one["role"] == "system" else "said")
                for one in body["messages"]
            ]
            if "tools" in body:
                named = [self.name(f"tool {one['function']['name']}", one) for one in body["tools"]]
                folded["tools"] = self.name("offer", {"of": named})
            brief = {n: SAME if before.get(n) == one else one for n, one in folded.items()}
            first, known = folded["messages"], before.get("messages", [])
            if known and first != known and first[: len(known)] == known:
                brief["messages"] = [f"{SAME}: {len(known)}", *first[len(known) :]]
            before = folded
            said.append(brief)
        return said

    def unfold_asked(self, asked: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Put back what each body has as the one before had it."""
        before: dict[str, Any] = {}
        said: list[dict[str, Any]] = []
        for brief in asked:
            body = {name: before[name] if one == SAME else one for name, one in brief.items()}
            if str(body["messages"][0]).startswith(SAME):
                body["messages"] = [*before["messages"], *body["messages"][1:]]
            before = body
            whole = cast("dict[str, Any]", self.unfold(body))
            if "tools" in whole:
                whole["tools"] = self.unfold(whole["tools"]["of"])
            said.append(whole)
        return said


def _written(value: object, at: str = "") -> str:
    """Write a value as JSON, each part that is short on one line."""
    line = json.dumps(value, ensure_ascii=False)
    if len(at) + len(line) <= WIDE or not value or not isinstance(value, (dict, list)):
        return line
    deeper = f"{at} "
    if isinstance(value, list):
        inside = [f"{deeper}{_written(one, deeper)}" for one in cast("list[object]", value)]
        return "[\n" + ",\n".join(inside) + f"\n{at}]"
    named = cast("dict[str, object]", value).items()
    inside = [
        f"{deeper}{json.dumps(name, ensure_ascii=False)}: {_written(one, deeper)}"
        for name, one in named
    ]
    return "{\n" + ",\n".join(inside) + f"\n{at}}}"


class Left:
    """What the tests of one file of fixtures left."""

    def __init__(self, name: str) -> None:
        """Read what is kept."""
        self._file = FOLDER / f"{name}.json"
        self._left: dict[str, dict[str, Any]] = {}
        if self._file.exists():
            read = json.loads(self._file.read_text("utf-8"))
            texts = _Texts(read["texts"])
            for test, one in read["left"].items():
                whole = cast("dict[str, Any]", texts.unfold({**one, "asked": []}))
                self._left[test] = {**whole, "asked": texts.unfold_asked(one["asked"])}
        self._records = False  # written at the end only when this run changed it

    def of_this_test(self, found: dict[str, object]) -> tuple[object, object]:
        """Return what this test left and what it is to leave, which a recording takes from it."""
        test = os.environ["PYTEST_CURRENT_TEST"].partition("::")[2].rpartition(" (")[0]
        read = json.loads(json.dumps(found))  # as the file has it
        digests = _digests_of_any_day(read["asked"])
        any_day = _each(read, lambda text: digests.get(text) or _of_any_day(text))
        found = cast("dict[str, object]", any_day)
        if RECORDS:
            self._left[test] = found
            if not self._records:
                atexit.register(self._write)
                self._records = True
        assert test in self._left, f"nobody kept {test!r}: run with JARVIS_RECORD=1"
        return found, self._left[test]

    def _write(self) -> None:
        texts = _Texts({})
        left = {
            test: {
                **cast("dict[str, object]", texts.fold({**one, "asked": []})),
                "asked": texts.fold_asked(one["asked"]),
            }
            for test, one in sorted(self._left.items())
        }
        self._file.parent.mkdir(exist_ok=True)
        whole = {"texts": dict(sorted(texts.texts.items())), "left": left}
        self._file.write_text(_written(whole) + "\n", "utf-8")

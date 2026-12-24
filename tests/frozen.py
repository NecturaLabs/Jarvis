"""What Jarvis Web's server in Python answered until it went, which the program is held to since.

Each file in `tests/fixtures/web/` was written while both servers were asked and compared. To change
an answer on purpose, run its test with `JARVIS_RECORD=1`, which writes what is said now, and read
the difference before it is committed.
"""

import atexit
import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from jarvis import contract

FOLDER = Path(__file__).parent / "fixtures" / "web"
CHECKOUT = Path(__file__).resolve().parent.parent
PAGE: Final = CHECKOUT / "packages/jarvis-host/src/jarvis_host/webchat/ui"
LONGEST_NAME = 160
LONGEST, BEGINS = 800, 200  # letters of an answer that is kept whole, and of a longer one
RECORDS = bool(os.environ.get("JARVIS_RECORD"))


_PAGE = json.loads((contract.FOLDER / "page.json").read_text("utf-8"))
_SIGN_IN = json.loads((contract.FOLDER / "sign_in.json").read_text("utf-8"))
_PICTURES = " ".join(_SIGN_IN[name]["pictures"] for name in ("discord", "google"))
CSP: Final[str] = _PAGE["policy"].replace("{pictures}", _PICTURES)
# What the contracts or the page say, which an answer has word for word, with its name.
_NAMED = {CSP: "OF THE PAGE", _PAGE["permissions"]: "OF THE PAGE"}
_BUILD = re.compile(r'("ui_build": ")[0-9a-f]{8}(?=")')  # of the page's files
_FILES = {
    file.read_bytes().decode("latin-1"): file.name for file in PAGE.iterdir() if file.is_file()
}


def plain(reply: str) -> str:
    """Name what an answer has of the contracts and of the page's files, which change by themselves.

    The answer is read as Latin-1, so that a letter is a byte.
    """
    for words, name in _NAMED.items():
        reply = reply.replace(words, name)
    reply = _BUILD.sub(r"\1BUILD", reply)
    head, ends, body = reply.partition("\r\n\r\n")
    if body and (file := _FILES.get(body)):
        return re.sub(r"(Content-Length: )\d+", r"\1LONG", head) + ends + f"FILE {file}"
    return reply


def nameless(value: object, *names: tuple[str, str]) -> object:
    """Say what is of this run or this computer by its name, the longest first."""
    words = json.dumps(value, ensure_ascii=False)
    homes = [(os.environ.get(f"XDG_{kind}_HOME", ""), kind) for kind in ("CONFIG", "DATA", "STATE")]
    known = [*names, *homes, (str(CHECKOUT), "CHECKOUT"), (str(Path.home()), "HOME")]
    for found, name in sorted(known, key=lambda pair: -len(pair[0])):
        if found:
            said = re.escape(json.dumps(found, ensure_ascii=False)[1:-1])
            words = re.sub(rf"(?<!\d){said}(?!\d)", name, words)
    return json.loads(words)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


class Frozen:
    """The answers kept in one file, by name."""

    def __init__(self, name: str) -> None:
        """Read what is kept, and keep more at the end of a run that records."""
        self._file = FOLDER / f"{name}.json"
        self._kept: dict[str, object] = (
            json.loads(self._file.read_text("utf-8")) if self._file.exists() else {}
        )
        if RECORDS:
            atexit.register(self._write)

    def holds(self, name: str, said: object) -> None:
        """Fail unless this is what was said before under the name."""
        said = json.loads(json.dumps(said))  # as the file has it
        if RECORDS:
            self._kept[name] = said
            return
        assert name in self._kept, f"nobody kept {name!r}: run with JARVIS_RECORD=1"
        assert (name, said) == (name, self._kept[name])  # so that a failure shows where they differ

    def _write(self) -> None:
        self._file.parent.mkdir(exist_ok=True)
        said = sorted(self._kept.items())  # each on a line of its own
        lines = [f" {_json(name)}: {_json(one)}" for name, one in said]
        self._file.write_text("{\n" + ",\n".join(lines) + "\n}\n", "utf-8")


USUAL: Final = "THE USUAL HEADERS"
_USUAL: Final = (
    "X-Content-Type-Options: nosniff\r\n"
    "Content-Security-Policy: OF THE PAGE\r\n"
    "Referrer-Policy: no-referrer\r\n"
    "Permissions-Policy: OF THE PAGE\r\n"
    "Connection: close\r\n"
    "Strict-Transport-Security: max-age=86400"
)


def _kept(value: object) -> object:
    """Write a value as JSON has it, and of a long text only how it begins and its hash."""
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    if isinstance(value, str):
        if value.startswith("HTTP/1.1 "):
            value = plain(value).replace(_USUAL, USUAL)
            # An hour that began a few seconds ago is over that much sooner.
            value = re.sub(r"(?<=\r\nRetry-After: )359\d", "3600", value)
        if len(value) <= LONGEST:
            return value
        whole = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
        return f"{value[:BEGINS]}… {len(value)} letters, {whole}"
    if isinstance(value, Mapping):
        return {str(_kept(name)): _kept(one) for name, one in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_kept(one) for one in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_kept(one) for one in value]
    return value


_FILES_OF_TESTS: dict[str, Frozen] = {}
_ASKED: Counter[tuple[str, str]] = Counter()
_BEFORE: dict[tuple[str, str, str], dict[object, object]] = {}


def held(name: object, said: object, *, since: str = "") -> None:
    """Fail unless this is what Python's server said at this step of the test that runs.

    Of a state that is looked at after each step, called `since`, only what changed is kept.
    """
    module, _, test = os.environ["PYTEST_CURRENT_TEST"].partition("::")
    test = test.rpartition(" (")[0]
    kept = Path(module).stem.removeprefix("test_webchat_")
    if since:
        assert isinstance(said, Mapping)
        before = _BEFORE.get((module, test, since), {})
        _BEFORE[module, test, since] = dict(said)
        gone = dict.fromkeys(name for name in before if name not in said)
        said = {name: one for name, one in said.items() if before.get(name) != one} | gone
    if kept not in _FILES_OF_TESTS:
        _FILES_OF_TESTS[kept] = Frozen(kept)
    step = f"{test}: {name}"
    if len(step) > LONGEST_NAME:
        step = f"{step[:LONGEST_NAME]}… {hashlib.sha256(step.encode()).hexdigest()[:12]}"
    _ASKED[kept, step] += 1
    if (time := _ASKED[kept, step]) > 1:
        step += f" ({time})"
    _FILES_OF_TESTS[kept].holds(step, _kept(said))

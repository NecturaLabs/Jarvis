"""Guards on `contracts/`: what it holds is not typed again in Python, Rust or the web page.

A number, a list of options or a sentence that two sides must agree on is read from the contracts.
These tests read the code of all three and find one that is written out once more.
"""

import ast
import functools
import json
import math
import operator
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = ROOT / "contracts"
CODE = {
    "Python": [*(ROOT / "packages").glob("*/src/**/*.py")],
    "Rust": [
        *(ROOT / "cli-rs").glob("**/src/**/*.rs"),
        *(ROOT / "host-rs").glob("**/src/**/*.rs"),
    ],
    "page": [*(ROOT / "webchat-ui/src").glob("**/*.ts*")],
}
HOST = "packages/jarvis-host/src/jarvis_host/"
SENTENCE = 30  # characters from which words are a sentence that only one language may hold
SENTENCE_WORDS = 5
# Sentences written out in two languages, for the next reader to move into the contracts. None now.
SHARED_SENTENCES = 0
# Until the Python half of the web server goes (ADR 0070), both halves run the same SQL on the same
# files. That is code, not words: `test_webchat_front_accounts.py` compares what the two do.
SQL_OF_BOTH_SERVERS = "host-rs/web/src/store/"
_SQL = re.compile(r"\s*(?:SELECT|INSERT|UPDATE|DELETE)\s.*\b(?:FROM|INTO|SET)\s", re.DOTALL)
# Words of a name that say how a number is counted, not what it is about.
UNITS = {"bytes", "characters", "chars", "s", "ms", "hz", "max", "min", "default", "of", "per"}
# Constants with the number and a word of a contract that are about something else, and what. Each
# names its file below `jarvis_host/`, or whole.
OWN_NUMBERS = {
    "app.py:MAX_HINT_NAME_CHARS": "a playlist's name in the hints for speech to text",
    "packages/jarvis/src/jarvis/agent/constants.py:MEMORY_IDLE_S": "how long a chat is remembered",
    "audio/speaker.py:SPEECH_BOOST_DB": "decibels",
    "audio/warm.py:_CACHE_SAMPLES": "samples kept against clicks between two sounds",
    "control.py:STATUS_ALIVE_S": "a status stream's sign of life, not the wake socket's",
    "azure_wake_helper.py:RATE": "runs in Azure's own Python, without this package",
    "besidegate.py:WAITING": "calls that wait to be compared",
    "cli/run.py:RESTART_WAIT_S": "the wait for systemd",
    "cloning/recordings.py:_SPEECH_THRESHOLD": "the detector's own threshold, for training clips",
    "cloning/voice.py:_MIN_EQ_SAMPLES": "the shortest sound worth an equalizer",
    "packages/jarvis/src/jarvis/agent/constants.py:PART_SECONDS": "the time a part of a song earns",
    "packages/jarvis/src/jarvis/longterm/ops.py:MAX_QUERY": "what the model may look up at once",
    "packages/jarvis/src/jarvis/transcript.py:MAX_QUERY": "what the model may look up at once",
    "pc/hearing.py:MAX_LISTEN_S": "how long the PC's sound is recorded",
    "pc/screenshot.py:MAX_PICTURE_BYTES": "what a screenshot program may write",
    "rvc_worker.py:WARM_UP_RATE": "runs in the voice converter's own Python, without this package",
    "speechproc/server.py:MAX_WAITING": "connections that said nothing yet",
    "update.py:WAIT_S": "the wait for a service",
    "voice/constants.py:BARGE_SPEECH_S": "speech that counts as an interruption",
    "web/ops.py:MAX_QUERY": "a web search",
    "web/seeing.py:FULL_SIZE_PICTURES": "pictures of a page the model sees at full size",
    "webchat/program_line.py:ANSWER_S": "the wait for the web program, not for speech",
    "webchat/shell.py:OPEN_FILES": "files a program of a command may have open",
    "webchat-ui/src/components/ChartCard.tsx:MAX_TITLE": "a chart's title",
    "host-rs/web/src/engine/sandbox.rs:OPEN_FILES": "the files one command may hold open",
}

_STRINGS = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|`((?:[^`\\]|\\.)*)`')
# A test, a test module or anything else Rust builds for tests only: on one line, or up to the
# bracket that closes it at the same depth, as rustfmt writes it.
_RUST_TESTS = re.compile(
    r"^([ ]*)#\[(?:cfg\(test\)|cfg\(all\(test,[^\n]*|test)\]?[^\n]*\n(?:\1(?:#\[|//)[^\n]*\n)*"
    r"\1(?:[^\n]*[;,}]|[^\n]*\n(?:.*\n)*?\1}[^\n]*)$",
    re.MULTILINE,
)
_NUMBER = re.compile(
    r"\b(?:const|static|let)\s+(\w+)(?:\s*:[^=;]+)?\s*=\s*([0-9][0-9_ *.+()]*)[a-z0-9_]*\s*[;,\n]"
)
_SUM = {ast.Mult: operator.mul, ast.Add: operator.add, ast.Pow: operator.pow}


def _name(file: Path) -> str:
    return file.relative_to(ROOT).as_posix()


def _source(file: Path) -> str:
    """Return a file's own code, without what Rust builds for tests only."""
    text = file.read_text(encoding="utf-8")
    return _RUST_TESTS.sub("", text) if file.suffix == ".rs" else text


def _tests(file: Path) -> bool:
    return "test" in file.name or "tests" in file.parts


@functools.cache
def _tree(file: Path) -> ast.Module:
    return ast.parse(file.read_text(encoding="utf-8"))


def _python_strings(file: Path) -> Iterator[str]:
    said = {
        id(node.value)
        for node in ast.walk(_tree(file))
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(_tree(file)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in said:
            yield node.value


def _strings(file: Path) -> Iterator[str]:
    if file.suffix == ".py":
        yield from _python_strings(file)
        return
    joined = re.sub(r"\\\n\s*", "", _source(file))
    for match in _STRINGS.finditer(joined):
        yield next(filter(None, match.groups()), "").replace('\\"', '"').replace("\\'", "'")


def _plain(words: str) -> str:
    return " ".join(words.split()).casefold()


def _is_shared_sql(file: Path, words: str) -> bool:
    return _name(file).startswith(SQL_OF_BOTH_SERVERS) and _SQL.match(words) is not None


@functools.cache
def _sentences() -> dict[str, dict[str, str]]:
    """Return the sentences of each language, each with the last file that holds it."""
    return {
        side: {
            words: _name(file)
            for file in files
            if not _tests(file)
            for words in (
                _plain(words) for words in _strings(file) if not _is_shared_sql(file, words)
            )
            if len(words) >= SENTENCE and words.count(" ") >= SENTENCE_WORDS - 1
        }
        for side, files in CODE.items()
    }


def _leaves(value: object) -> Iterator[object]:
    if isinstance(value, dict | list):
        for inner in value.values() if isinstance(value, dict) else value:
            yield from _leaves(inner)
    else:
        yield value


def _contract(name: str) -> dict[str, dict[str, object]]:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def _value(node: ast.expr) -> float | None:
    """Work out a number written as one or as a product, such as `16 * 1024 * 1024`."""
    if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
        return float(str(node.value))
    if isinstance(node, ast.BinOp) and (sums := _SUM.get(type(node.op))):
        left, right = _value(node.left), _value(node.right)
        return None if left is None or right is None else sums(left, right)
    return None


def _numbers(file: Path) -> Iterator[tuple[str, float]]:
    """Yield each constant a file names, with its number."""
    if file.suffix == ".py":
        for node in _tree(file).body:
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if (value := _value(node.value)) is not None:
                    yield ast.unparse(target), value
        return
    for name, written in _NUMBER.findall(_source(file)):
        try:
            value = _value(ast.parse(written.strip(), mode="eval").body)
        except SyntaxError:
            continue
        if value is not None:
            yield name, value


def test_no_sentence_is_written_in_two_languages() -> None:
    said = _sentences()
    shared = {
        words: (said[one][words], said[other][words])
        for one, other in (("Python", "Rust"), ("Python", "page"), ("Rust", "page"))
        for words in said[one].keys() & said[other].keys()
    }
    assert len(shared) <= SHARED_SENTENCES, f"write these once, in contracts/texts.json: {shared}"


def test_only_sql_of_the_shared_stores_may_be_in_both() -> None:
    store, api = (ROOT / "host-rs/web/src" / name for name in ("store/access.rs", "api/own.rs"))
    sql = "DELETE FROM flow WHERE expires <= ?"
    assert _is_shared_sql(store, sql)
    assert not _is_shared_sql(api, sql)
    assert not _is_shared_sql(store, "Select another account from the list, then try again.")
    assert not _is_shared_sql(store, "Update your settings and set a name for this computer.")


def test_no_sentence_of_the_contracts_is_typed_again() -> None:
    files = ("texts", "commands", "serious")
    texts = [str(text) for name in files for text in _leaves(_contract(name))]
    # A text with {names} in it is found by its longest part.
    parts = {_plain(max(re.split(r"\{\w+\}", text), key=len)): text for text in texts}
    parts = {part: text for part, text in parts.items() if part.count(" ") >= 2}
    assert len(parts) > 40
    again = [
        f"{_name(file)}: {parts[part]}"
        for files in CODE.values()
        for file in files
        if not _tests(file)
        for words in {_plain(words) for words in _strings(file)}
        for part in parts
        if (part in words if len(part) >= SENTENCE else part == words)
    ]
    assert not again


def _words(name: str) -> set[str]:
    """Return what a name is about, in single words without a plural."""
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", name))
    return {word.lower().removesuffix("s") for word in words if word.lower() not in UNITS}


def test_no_number_of_the_contracts_is_typed_again() -> None:
    limits = [
        (f"{about}.{name}", _words(f"{about}_{name}"), float(number))
        for about, values in _contract("limits").items()
        for name, number in values.items()
        if isinstance(number, int | float)
    ]
    found = {
        f"{_name(file).removeprefix(HOST)}:{name}": limit
        for files in CODE.values()
        for file in files
        if not _tests(file)
        for name, value in _numbers(file)
        for limit, about, number in limits
        if math.isclose(value, number) and about & _words(name)
    }
    again = {place: limit for place, limit in found.items() if place not in OWN_NUMBERS}
    assert not again, "read these from contracts/limits.json, or say in OWN_NUMBERS what they are"
    assert not OWN_NUMBERS.keys() - found.keys(), "these are gone: take them off OWN_NUMBERS"


def test_no_list_of_options_of_the_contracts_is_typed_again() -> None:
    lists = {
        frozenset(options): name
        for name, options in _contract("choices").items()
        if isinstance(options, dict | list) and len(options) >= 2
    }
    assert len(lists) > 10
    again = [
        f"{_name(file)}: {lists[options]}"
        for files in CODE.values()
        for file in files
        if not _tests(file)
        for options in _option_lists(file)
        if options in lists
    ]
    assert not again


def _option_lists(file: Path) -> Iterator[frozenset[str]]:
    """Yield the lists of words a file writes out; a type's words are held to the list by a test."""
    if file.suffix != ".py":
        for inner in re.findall(r"\"[^\"\n]*\"(?:\s*[,|]\s*\"[^\"\n]*\")+", _source(file)):
            yield frozenset(re.findall(r'"([^"]*)"', inner))
        return
    types = {id(node.slice) for node in ast.walk(_tree(file)) if isinstance(node, ast.Subscript)}
    for node in ast.walk(_tree(file)):
        if isinstance(node, ast.List | ast.Tuple | ast.Set) and id(node) not in types:
            words = [part.value for part in node.elts if isinstance(part, ast.Constant)]
            if len(words) == len(node.elts):
                yield frozenset(map(str, words))


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("limits.py", "SIZE: Final = 16 * 1024  # bytes\nKINDS = {'a', 'b'}\nsay('hello there')\n"),
        (
            "limits.rs",
            'pub const SIZE: usize = 16 * 1024;\nconst K: [&str; 2] = ["a", "b"];\n"hello there"',
        ),
        (
            "limits.ts",
            'export const SIZE = 16 * 1024;\nconst K = ["a", "b"] as const;\nsay("hello there");',
        ),
    ],
)
def test_the_guards_read_every_language(tmp_path: Path, name: str, code: str) -> None:
    file = tmp_path / name
    file.write_text(code, encoding="utf-8")
    assert list(_numbers(file)) == [("SIZE", 16384)]
    assert frozenset({"a", "b"}) in set(_option_lists(file))
    assert "hello there" in set(_strings(file))


def test_only_the_tests_of_a_rust_file_are_left_out(tmp_path: Path) -> None:
    file = tmp_path / "lib.rs"
    file.write_text(
        "#[cfg(test)]\nmod early;\nconst A: usize = 1;\n"
        "#[test]\nfn one() {\n    if true {\n        let x = 9;\n    }\n}\nconst B: usize = 2;\n"
        "#[cfg(test)]\npub fn helper(\n    x: usize,\n) -> usize {\n    let y = 9;\n    y\n}\n"
        "const C: usize = 3;\n"
        '#[cfg(all(test, unix))]\n#[path = "x.rs"]\nmod more {\n    const X: usize = 9;\n}\n'
        'fn last(s: &str) -> bool {\n    matches!(s, "a" | "b")\n}\n',
        encoding="utf-8",
    )
    assert list(_numbers(file)) == [("A", 1), ("B", 2), ("C", 3)]
    assert list(_option_lists(file)) == [frozenset({"a", "b"})]


def _named_once(pairs: list[tuple[str, object]]) -> dict[str, object]:
    names = [name for name, _ in pairs]
    assert len(set(names)) == len(names), sorted({name for name in names if names.count(name) > 1})
    return dict(pairs)


def test_no_contract_names_a_thing_twice() -> None:
    """Two branches that add the same line leave it twice, and the last one counts unseen."""
    for file in CONTRACTS.rglob("*.json"):
        json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=_named_once)

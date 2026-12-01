"""Limits read from the tree that may only tighten.

Each guard is a scanner function that takes one file's source and returns line numbers, so it is
tested on small snippets (it counts what it should and passes what it should), and one test per
guard runs it over the tree.
"""

import io
import json
import re
import tokenize
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

REPOSITORY = Path(__file__).resolve().parent.parent
TESTS = REPOSITORY / "tests"

# The `reportPrivateUsage` suppressions in tests/. It only falls: give a test a public name to go
# through, remove the suppressions that frees and set this to the new count.
PRIVATE_USAGE_CEILING = 319

# Pyright's own pattern for an ignore comment, at the start of a comment or after another hash.
# Without rule names it silences every rule on its line, private usage among them.
_IGNORE = re.compile(r"#\s*pyright:\s*ignore(?:\s*\[(?P<rules>[^\]]*)\]|(?=\s|$))")
# Any other pyright comment sets rules for the whole file.
_FILE_SETTINGS = re.compile(r"#\s*pyright:(?!\s*ignore\b)(?P<settings>[^#]*)")
# What turns private usage off there: the rule itself, or a looser checking mode.
_SILENCING = re.compile(r"\b(?:reportPrivateUsage|basic|standard)\b")
# Keys of pyrightconfig.json that can silence private usage in tests with no comment to count.
_SILENCING_KEYS = frozenset(
    {
        "reportPrivateUsage",
        "executionEnvironments",
        "typeCheckingMode",
        "enableTypeIgnoreComments",
        "ignore",
        "exclude",
    }
)


def _comments(source: str) -> Iterator[tuple[int, str]]:
    """Yield each comment with its line; a string that looks like one is not a comment."""
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def scan_private_ignores(source: str) -> list[int]:
    """Return the line of each `# pyright: ignore` that silences `reportPrivateUsage`."""
    found: list[int] = []
    for line, comment in _comments(source):
        for match in _IGNORE.finditer(comment):
            rules = match["rules"]
            if rules is None or "reportPrivateUsage" in (rule.strip() for rule in rules.split(",")):
                found.append(line)
    return found


def scan_private_switches(source: str) -> list[int]:
    """Return the line of each comment that turns `reportPrivateUsage` off for the whole file."""
    return [
        line
        for line, comment in _comments(source)
        if any(_SILENCING.search(m["settings"]) for m in _FILE_SETTINGS.finditer(comment))
    ]


@pytest.mark.parametrize(
    "source",
    [
        "a._b  # pyright: ignore[reportPrivateUsage]",
        "a._b  # pyright: ignore[reportPrivateUsage] - the seam under test",
        "a._b = 1  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]",
        "a._b = 1  # pyright: ignore[reportAttributeAccessIssue,reportPrivateUsage]",
        "from a import _b  # ruff: ignore[a-rule] # pyright: ignore[reportPrivateUsage]",
        "a._b  #pyright:ignore[reportPrivateUsage]",
        "a._b  # pyright: ignore",
        "a._b  # pyright: ignore - why",
    ],
)
def test_a_suppression_of_private_usage_is_counted(source: str) -> None:
    assert scan_private_ignores(source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "a.b  # pyright: ignore[reportAttributeAccessIssue]",
        "a.b  # the reportPrivateUsage rule",
        'text = "a._b  # pyright: ignore[reportPrivateUsage]"',
        '"""\n# pyright: ignore[reportPrivateUsage]\n"""',
    ],
)
def test_another_comment_or_a_string_is_not_counted(source: str) -> None:
    assert scan_private_ignores(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "# pyright: reportPrivateUsage=false",
        "# pyright: reportUnknownMemberType=false, reportPrivateUsage = none",
        "# pyright: basic",
        "# pyright: standard",
    ],
)
def test_a_file_wide_switch_is_flagged(source: str) -> None:
    assert scan_private_switches(source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "# pyright: strict",
        "# pyright: reportUnknownMemberType=false",
        "a._b  # pyright: ignore[reportPrivateUsage] - the standard seam",
        'text = "# pyright: basic"',
    ],
)
def test_a_comment_that_keeps_private_usage_checked_passes(source: str) -> None:
    assert scan_private_switches(source) == []


def test_private_usage_suppressions_in_the_tests_only_fall() -> None:
    count = sum(
        len(scan_private_ignores(path.read_text(encoding="utf-8"))) for path in TESTS.rglob("*.py")
    )

    assert count <= PRIVATE_USAGE_CEILING, (
        f"tests/ has {count} `reportPrivateUsage` suppressions, over the ceiling of "
        f"{PRIVATE_USAGE_CEILING}. Test through a public name, or give the module one, instead of "
        "reaching into a private one."
    )
    assert count == PRIVATE_USAGE_CEILING, (
        f"tests/ is down to {count} `reportPrivateUsage` suppressions: lower "
        f"PRIVATE_USAGE_CEILING in tests/test_guards.py to {count}, so they cannot come back."
    )


def test_no_test_file_turns_private_usage_off_as_a_whole() -> None:
    switched = [
        f"{path.relative_to(REPOSITORY).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        for line in scan_private_switches(path.read_text(encoding="utf-8"))
    ]

    assert not switched, (
        "suppress `reportPrivateUsage` on the line that needs it, where it is counted: "
        + ", ".join(switched)
    )


def test_the_type_checker_config_keeps_private_usage_checked_in_the_tests() -> None:
    config = json.loads((REPOSITORY / "pyrightconfig.json").read_text(encoding="utf-8"))

    assert config["extends"] == ".lint/pyrightconfig.json"  # strict mode comes from it
    assert "tests" in config["include"]
    assert not _SILENCING_KEYS & config.keys(), (
        "these keys can silence `reportPrivateUsage` in tests/ with no comment to count"
    )

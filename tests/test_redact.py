"""What looks like a secret is masked in what Jarvis keeps and shows; ordinary text is left alone.

`contracts/cases/masks.json` holds the texts. The Rust test of the same file is in
`cli-rs/secrets/src/lib.rs`.
"""

import json
import time
from pathlib import Path

import pytest

from jarvis.redact import (
    TYPED,
    credential_input,
    is_secret_field,
    named_plainly,
    redact,
    redact_value,
    typed,
    untyped,
    visible,
)

CASES = json.loads(Path("contracts/cases/masks.json").read_text(encoding="utf-8"))


def test_texts_are_masked_as_the_shared_cases_say() -> None:
    wrong = [
        case
        for case in CASES["texts"]
        for shown in [case.get("shown", case["text"])]
        if redact(case["text"]) != shown
        or redact(shown) != shown  # masked twice, as the web's two sides do
    ]

    assert not wrong
    assert sum("shown" in case for case in CASES["texts"]) >= 40


def test_what_is_not_seen_hides_no_secret_as_the_shared_cases_say() -> None:
    assert [redact(visible(case["text"])) for case in CASES["visible"]] == [
        case["shown"] for case in CASES["visible"]
    ]


def test_values_are_masked_as_the_shared_cases_say() -> None:
    assert [redact_value(case["value"]) for case in CASES["values"]] == [
        case["shown"] for case in CASES["values"]
    ]
    assert [
        redact_value(case["value"], lambda text: redact(visible(text)))
        for case in CASES["cleaned_values"]
    ] == [case["shown"] for case in CASES["cleaned_values"]]


def test_fields_that_hold_a_secret_are_told_apart_as_the_shared_cases_say() -> None:
    fields = CASES["fields"]
    assert [name for name in fields["yes"] if not is_secret_field(name)] == []
    assert [name for name in fields["no"] if is_secret_field(name)] == []


def test_names_that_are_no_plain_ones_are_told_apart_as_the_shared_cases_say() -> None:
    names = CASES["plain_names"]
    assert [name for name in names["yes"] if not named_plainly(name)] == []
    assert [name for name in names["no"] if named_plainly(name)] == []


def test_commands_that_read_a_password_are_told_apart_as_the_shared_cases_say() -> None:
    commands = CASES["password_input"]
    assert [command for command in commands["yes"] if not credential_input(command)] == []
    assert [command for command in commands["no"] if credential_input(command)] == []


@pytest.mark.parametrize(
    "text",
    [
        "\n" * 20_000,
        " " * 20_000,
        "\n " * 10_000,
        "://a:" * 4_000,
        'password="' * 2_000,
        "eyJ" * 40_000,
        "eyJabcdefgh." * 10_000,
        "\x1bP" * 40_000,
        "\x07sk-" * 40_000,
        "a\x07sk-abcdefghij " * 20_000,
        "sudo " + "x" * 500_000,
        "sudo '" + "x " * 250_000,
    ],
    ids=[
        "blank lines",
        "spaces",
        "both",
        "addresses",
        "quotes",
        "JWTs",
        "dots",
        "escapes",
        "cuts",
        "keys",
        "word",
        "words",
    ],
)
def test_long_runs_are_masked_in_no_time(text: str) -> None:
    before = time.process_time()
    redact(visible(text))
    assert time.process_time() - before < 1  # 1,500 blank lines once took 14 seconds


def test_words_that_were_a_password_once_stay_hidden() -> None:
    call = {"element": "e2", "text": "robin-4 "}
    assert untyped("browser_act", call)["text"] == TYPED  # nobody asked a page yet
    for password, seen in ((False, "robin-4 "), (True, TYPED), (False, TYPED)):
        typed("robin-4", password=password)
        assert untyped("browser_act", call) == {**call, "text": seen}

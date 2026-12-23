"""`jarvisctl memory`: list, search, correct and forget long-term memory (ADR 0040)."""

import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from jarvis import cliout, config, paths
from jarvis.longterm.store import MemoryStore, StoreError
from jarvis_host.cli import main

if TYPE_CHECKING:
    from collections.abc import Callable

DAY_S = 86_400.0
SAVED_AT = time.time() - 2 * DAY_S
SAVED = time.strftime("%Y-%m-%d", time.localtime(SAVED_AT))
DENTIST = "The owner's dentist is Dr. Okafor on Mill Lane."
KEY = "The spare key is under the blue flowerpot."


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test starts as a person would
def _human_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cliout.AGENT_ENV, raising=False)
    config.save(config.Config())


def _store(clock: Callable[[], float] = time.time) -> MemoryStore:
    return MemoryStore(paths.memory_file(), clock=clock)


def _typed(monkeypatch: pytest.MonkeyPatch, answer: str) -> list[str]:
    asked: list[str] = []

    def typed(prompt: str = "") -> str:
        asked.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", typed)
    return asked


def _texts() -> list[str]:
    return [memory.text for memory in _store().newest(50)]


def _answer(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    return json.loads(out)


# --- listing ----------------------------------------------------------------------------------


def test_an_empty_memory_says_so_and_makes_no_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["memory"]) == 0

    assert "Long-term memory holds nothing yet." in capsys.readouterr().out
    assert not paths.memory_file().exists()


def test_the_listing_gives_each_memory_its_number_day_text_and_topics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store(lambda: SAVED_AT).save(DENTIST, topics=["health", "teeth"])
    _store(lambda: SAVED_AT).save(KEY, outside=True)

    assert main(["memory"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "2 kept, newest first:",
        f"[2] {SAVED}  {KEY}  (saved beside outside text)",
        f"[1] {SAVED}  {DENTIST}  (topics: health, teeth)",
    ]


def test_a_long_memory_lists_its_newest_twenty_and_all_of_it_when_asked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _store()
    for number in range(1, 24):
        store.save(f"Box {number} in the attic holds item {number * 37}.", separate=True)

    assert main(["memory", "list"]) == 0
    short = capsys.readouterr().out.splitlines()
    assert main(["memory", "--all"]) == 0
    whole = capsys.readouterr().out.splitlines()

    assert short[0] == "The newest 20 of 23 (`--all` lists every one):"
    assert len(short) == 21
    assert short[1].startswith("[23] ")
    assert whole[0] == "23 kept, newest first:"
    assert len(whole) == 24


def test_search_lists_what_shares_a_word_best_first(capsys: pytest.CaptureFixture[str]) -> None:
    _store().save(DENTIST)
    _store().save(KEY)
    _store().save("The dentist's practice on Mill Lane closes at five.", separate=True)

    assert main(["memory", "search", "dentist", "Okafor"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2 of 3 share a word with it, best match first:"
    assert lines[1].startswith("[1] ")
    assert lines[2].startswith("[3] ")


def test_list_with_words_points_to_search(capsys: pytest.CaptureFixture[str]) -> None:
    _store().save(DENTIST)

    assert main(["memory", "list", "dentist"]) == 2

    assert "jarvisctl memory search WORDS" in capsys.readouterr().err


def test_unused_lists_only_what_was_not_used_for_that_long(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store(lambda: time.time() - 90 * DAY_S).save(DENTIST)
    _store(lambda: time.time() - 10 * DAY_S).save(KEY)

    assert main(["memory", "--unused", "30"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "1 of 2 not used in 30 days, longest unused first:"
    assert len(lines) == 2
    assert DENTIST in lines[1]
    assert "last used " in lines[1]


@pytest.mark.parametrize("days", ["0", "-3", "soon"])
def test_unused_takes_a_day_or_more(days: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        main(["memory", "--unused", days])

    assert refused.value.code == 2
    assert "--unused" in capsys.readouterr().err


# --- forgetting -------------------------------------------------------------------------------


def test_forget_shows_the_line_asks_and_deletes_on_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _store(lambda: SAVED_AT).save(DENTIST)
    _store(lambda: SAVED_AT).save(KEY)
    asked = _typed(monkeypatch, " Y ")

    assert main(["memory", "forget", "1"]) == 0

    out = capsys.readouterr().out
    assert asked == ["Forget this memory for good? [y/N] "]
    assert f"[1] {SAVED}  {DENTIST}" in out
    assert "forgot [1]" in out
    assert _texts() == [KEY]


@pytest.mark.parametrize("typed", ["", "n", "no", "maybe", "yes please"])
def test_forget_deletes_nothing_for_any_other_answer(
    typed: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _store().save(DENTIST)
    _typed(monkeypatch, typed)

    assert main(["memory", "forget", "1"]) == 1

    assert "Nothing was forgotten." in capsys.readouterr().out
    assert _texts() == [DENTIST]


def test_forget_without_a_terminal_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def closed(_prompt: str = "") -> str:
        raise EOFError

    _store().save(DENTIST)
    monkeypatch.setattr("builtins.input", closed)

    assert main(["memory", "forget", "1"]) == 1

    assert _texts() == [DENTIST]


def test_forget_keeps_a_memory_that_changed_while_the_owner_was_asked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Jarvis corrected it by voice meanwhile: the yes was for the line shown, not for this one.
    new = "The owner's dentist is Dr. Lindqvist on Quay Street."

    def corrected_meanwhile(_prompt: str = "") -> str:
        _store().save(new, replaces=1)
        return "y"

    _store().save(DENTIST)
    monkeypatch.setattr("builtins.input", corrected_meanwhile)

    assert main(["memory", "forget", "1"]) == 1

    assert "memory [1] changed meanwhile and was kept" in capsys.readouterr().err
    assert _texts() == [new]


def test_forget_keeps_another_memory_that_got_the_number_while_the_owner_was_asked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Everything was forgotten from another terminal and a new first memory kept: same number,
    # same revision, other words. The yes was for the line shown.
    def reset_meanwhile(_prompt: str = "") -> str:
        paths.memory_file().unlink()
        _store().save(KEY)
        return "y"

    _store().save(DENTIST)
    monkeypatch.setattr("builtins.input", reset_meanwhile)

    assert main(["memory", "forget", "1"]) == 1

    assert "memory [1] changed meanwhile and was kept" in capsys.readouterr().err
    assert _texts() == [KEY]


def test_forget_keeps_the_same_words_kept_anew_with_other_topics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def reset_meanwhile(_prompt: str = "") -> str:
        paths.memory_file().unlink()
        _store(lambda: time.time() + DAY_S).save(DENTIST, topics=["teeth"])
        return "y"

    _store().save(DENTIST, topics=["health"])
    monkeypatch.setattr("builtins.input", reset_meanwhile)

    assert main(["memory", "forget", "1"]) == 1

    assert "memory [1] changed meanwhile and was kept" in capsys.readouterr().err
    assert [memory.topics for memory in _store().newest()] == [("teeth",)]


def test_correct_with_a_topic_it_had_keeps_the_outside_mark(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store().save(DENTIST, topics=["health"], outside=True)

    assert (
        main(
            [
                "memory",
                "correct",
                "1",
                "The owner's dentist is Dr. Lindqvist.",
                "--topics",
                "Health",
            ]
        )
        == 0
    )

    (kept,) = _store().newest()
    assert kept.outside is True
    assert "still marked" in capsys.readouterr().out


def test_forget_with_yes_asks_nothing_and_takes_several(monkeypatch: pytest.MonkeyPatch) -> None:
    _store().save(DENTIST)
    _store().save(KEY)
    asked = _typed(monkeypatch, "n")

    assert main(["memory", "forget", "2", "1", "--yes"]) == 0

    assert asked == []
    assert _texts() == []


def test_forget_of_a_number_that_is_not_there_deletes_none_of_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _store().save(DENTIST)
    asked = _typed(monkeypatch, "y")

    assert main(["memory", "forget", "1", "7"]) == 1

    assert "there is no memory [7]" in capsys.readouterr().err
    assert asked == []
    assert _texts() == [DENTIST]


@pytest.mark.parametrize("values", [[], ["dentist"], ["1", "all"], ["-1"], ["1.5"]])
def test_forget_takes_numbers_only(values: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _store().save(DENTIST)
    _typed(monkeypatch, "y")

    try:
        code = main(["memory", "forget", *values])
    except SystemExit as refused:  # argparse's own refusal of "-1"
        code = refused.code

    assert code == 2
    assert _texts() == [DENTIST]


# --- correcting -------------------------------------------------------------------------------


def test_correct_puts_new_words_in_place_and_keeps_number_and_topics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store(lambda: SAVED_AT).save(DENTIST, topics=["health"], outside=True)
    new = "The owner's dentist is Dr. Lindqvist on Quay Street."

    assert (
        main(["memory", "correct", "1", "The owner's dentist is", "Dr. Lindqvist on Quay Street."])
        == 0
    )

    (kept,) = _store().newest()
    assert (kept.id, kept.text, kept.topics) == (1, new, ("health",))
    # The topics were written beside outside text and stay, so the mark stays with them.
    assert kept.outside is True
    out = capsys.readouterr().out
    corrected = time.strftime("%Y-%m-%d", time.localtime(kept.changed))
    assert f"[1] {corrected}  {new}  (topics: health; saved beside outside text)" in out
    assert "--topics" in out  # how to take the mark off is said


@pytest.mark.parametrize(("topics", "kept_topics"), [("teeth, care", ("teeth", "care")), ("", ())])
def test_correct_with_its_own_topics_takes_the_outside_mark_off(
    topics: str, kept_topics: tuple[str, ...]
) -> None:
    _store().save(DENTIST, topics=["health"], outside=True)
    new = "The owner's dentist is Dr. Lindqvist on Quay Street."

    assert main(["memory", "correct", "1", new, "--topics", topics]) == 0

    (kept,) = _store().newest()
    assert (kept.text, kept.topics) == (new, kept_topics)
    assert kept.outside is False  # words and topics typed at the owner's terminal: their own now


def test_correct_of_a_memory_without_topics_takes_the_outside_mark_off() -> None:
    _store().save(DENTIST, outside=True)

    assert main(["memory", "correct", "1", "The owner's dentist is Dr. Lindqvist."]) == 0

    (kept,) = _store().newest()
    assert kept.outside is False


def test_topics_alone_do_not_take_the_outside_mark_off() -> None:
    _store().save(DENTIST, outside=True)

    assert main(["memory", "correct", "1", DENTIST, "--topics", "teeth"]) == 0

    (kept,) = _store().newest()
    assert kept.topics == ("teeth",)
    assert kept.outside is True  # the words are still the ones saved beside outside text


@pytest.mark.parametrize(
    "call", [["memory", "--topics", "x"], ["memory", "forget", "1", "--topics", "x"]]
)
def test_topics_go_with_a_correction_only(
    call: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _store().save(DENTIST)

    assert main(call) == 2

    assert "--topics" in capsys.readouterr().err
    assert _texts() == [DENTIST]


def test_correct_never_keeps_a_secret(capsys: pytest.CaptureFixture[str]) -> None:
    _store().save(DENTIST)

    assert main(["memory", "correct", "1", "The owner's card is 4111 1111 1111 1111."]) == 1

    assert "never keeps a secret" in capsys.readouterr().err
    assert _texts() == [DENTIST]


@pytest.mark.parametrize(
    ("values", "code"),
    [(["7", "Some new words."], 1), (["1"], 2), (["one", "Some new words."], 2), ([], 2)],
)
def test_correct_needs_a_kept_number_and_new_text(values: list[str], code: int) -> None:
    _store().save(DENTIST)

    assert main(["memory", "correct", *values]) == code

    assert _texts() == [DENTIST]


def test_correct_to_the_same_words_changes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    _store().save(DENTIST)
    _store().save(KEY)

    assert main(["memory", "correct", "1", KEY]) == 1

    assert "memory [2] already says that" in capsys.readouterr().err
    assert _texts() == [KEY, DENTIST]


def test_a_change_made_here_is_audited_by_number_and_never_by_text() -> None:
    _store().save(DENTIST)
    _store().save(KEY)

    assert main(["memory", "forget", "1", "--yes"]) == 0
    assert main(["memory", "correct", "2", "The spare key is with the neighbour."]) == 0

    written = paths.audit_file().read_text(encoding="utf-8")
    events = [json.loads(line) for line in written.splitlines()]
    assert [(e["event"], e["ids"], e["source"]) for e in events] == [
        ("memory_forgotten", [1], "cli"),
        ("memory_corrected", [2], "cli"),
    ]
    assert "Okafor" not in written
    assert "neighbour" not in written


def test_what_is_forgotten_before_one_fails_is_audited(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _store().save(DENTIST)
    _store().save(KEY)
    forget = MemoryStore.forget

    def fails(store: MemoryStore, number: int, *, revision: int, stamp: str) -> object:
        if number == 2:
            message = "the file is busy"
            raise StoreError(message)
        return forget(store, number, revision=revision, stamp=stamp)

    monkeypatch.setattr(MemoryStore, "forget", fails)

    assert main(["memory", "forget", "1", "2", "--yes"]) == 1

    assert "could not be used: the file is busy" in capsys.readouterr().err
    (event,) = map(json.loads, paths.audit_file().read_text(encoding="utf-8").splitlines())
    assert (event["event"], event["ids"]) == ("memory_forgotten", [1])


# --- a file that cannot be used ---------------------------------------------------------------


def test_a_memory_file_others_can_read_is_refused_with_its_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store().save(DENTIST)
    paths.memory_file().chmod(0o644)

    assert main(["memory"]) == 1

    err = capsys.readouterr().err
    assert "long-term memory could not be used" in err
    assert str(paths.memory_file()) in err


# --- the agent format -------------------------------------------------------------------------


def test_an_agent_gets_the_memories_as_fields(capsys: pytest.CaptureFixture[str]) -> None:
    _store().save(DENTIST, topics=["health"])

    assert main(["memory", "--agent"]) == 0

    answer = _answer(capsys)
    (memory,) = answer.pop("memories")
    assert answer == {"command": "memory", "ok": True, "exit": 0, "count": 1}
    assert {k: memory[k] for k in ("id", "text", "topics", "outside")} == {
        "id": 1,
        "text": DENTIST,
        "topics": ["health"],
        "outside": False,
    }
    assert memory["saved"].startswith(time.strftime("%Y-%m-%dT", time.gmtime()))
    assert memory["saved"].endswith("+00:00")
    assert {"changed", "used"} <= memory.keys()


def test_an_agent_must_say_yes_to_forget_since_nobody_can_be_asked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _store().save(DENTIST)

    assert main(["memory", "forget", "1", "--agent"]) == 2
    refused = _answer(capsys)
    assert main(["memory", "forget", "1", "--yes", "--agent"]) == 0
    done = _answer(capsys)

    assert refused["ok"] is False
    assert "--yes" in " ".join(refused["errors"])
    assert done == {"command": "memory", "ok": True, "exit": 0, "forgotten": [1], "count": 0}


pytestmark = pytest.mark.usefixtures("host_namespace")

"""`set_persona`: the owner's passing style for Jarvis, kept privately until they reset it."""

import stat
from typing import TYPE_CHECKING

import pytest
from scripted_model import ScriptedModel, say

from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.operations import ArgumentError, OperationError, Registry, request_scope, validate_args
from jarvis.persona import CALL_STYLE_S, MAX_STYLE, PersonaStore, style_note
from jarvis.policy import Verdict, decide

if TYPE_CHECKING:
    from pathlib import Path


def test_a_style_is_kept_privately_until_it_is_reset(tmp_path: Path) -> None:
    store = PersonaStore(tmp_path / "state" / "persona.json")
    op = store.operation()

    with request_scope(foreign=False, words="talk like a pirate"):
        result = op.run(validate_args(op, {"style": "a pirate: arr, matey, nautical slang"}))

    assert result.ok
    assert store.style() == "a pirate: arr, matey, nautical slang"
    assert stat.S_IMODE((tmp_path / "state" / "persona.json").stat().st_mode) == 0o600
    assert PersonaStore(tmp_path / "state" / "persona.json").style() == store.style()  # a restart

    with request_scope(foreign=False, words="be yourself again"):
        op.run(validate_args(op, {"style": ""}))

    assert not store.style()


@pytest.mark.parametrize("source", ["pc_audio", "scheduled"])
def test_only_the_owner_present_can_change_the_style(tmp_path: Path, source: str) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()
    with (
        request_scope(foreign=source == "pc_audio", scheduled=source == "scheduled"),
        pytest.raises(OperationError, match="owner"),
    ):
        op.run(validate_args(op, {"style": "rude"}))
    assert not store.style()


def test_a_callers_style_lasts_only_for_the_call_and_is_never_saved(tmp_path: Path) -> None:
    """The owner's decision (2026-12-02): with consent on, a caller's style holds for the call."""
    now = [100.0]
    path = tmp_path / "persona.json"
    store = PersonaStore(path, clock=lambda: now[0])
    op = store.operation()

    with request_scope(foreign=True, delegated=True):
        result = op.run(validate_args(op, {"style": "a pirate"}))

    assert result.ok
    assert "this call" in (result.note or "")
    assert store.style() == "a pirate"
    assert not path.exists()  # never written: a restart forgets it
    assert not PersonaStore(path).style()

    now[0] += CALL_STYLE_S - 1
    with request_scope(foreign=True, delegated=True):
        assert store.note()  # the call goes on, and so does its style
    now[0] += CALL_STYLE_S - 1
    assert store.style() == "a pirate"
    now[0] += 2
    assert not store.style()  # the call went quiet: the owner's own style again


def test_the_owners_own_style_ends_a_callers(tmp_path: Path) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()
    with request_scope(foreign=True, delegated=True):
        op.run(validate_args(op, {"style": "a pirate"}))

    with request_scope(foreign=False, words="be yourself"):
        op.run(validate_args(op, {"style": ""}))

    assert not store.style()


@pytest.mark.parametrize("origin", ["memory", "page"])
def test_after_outside_text_the_owner_can_still_change_the_style_once_they_say_yes(
    tmp_path: Path, origin: str
) -> None:
    # A web search earlier in the conversation left outside text in memory, and every
    # "talk like ..." after it was refused. Now the policy asks the owner first instead.
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()

    decision = decide(op, op.name, {}, untrusted_in_context=True)
    with request_scope(foreign=False, words="talk like a pirate") as request:
        request.saw(origin)
        result = op.run(validate_args(op, {"style": "a pirate"}))

    assert decision.verdict is Verdict.CONFIRM
    assert result.ok
    assert store.style() == "a pirate"


def test_a_style_longer_than_the_limit_is_refused(tmp_path: Path) -> None:
    op = PersonaStore(tmp_path / "persona.json").operation()

    with pytest.raises(ArgumentError):
        validate_args(op, {"style": "x" * (MAX_STYLE + 1)})


def test_an_unreadable_or_damaged_file_means_no_style(tmp_path: Path) -> None:
    path = tmp_path / "persona.json"
    path.write_text("{not json", encoding="utf-8")

    assert not PersonaStore(path).style()
    assert not PersonaStore(tmp_path / "missing.json").style()


def test_the_note_keeps_the_style_to_wording_and_out_of_the_boundaries() -> None:
    note = style_note("a hyped streamer")

    assert "a hyped streamer" in note
    assert "never" in note  # it changes no tool, rule or confirmation
    assert "keep to the reply length asked for above" in note
    assert "keep replies short" not in note
    assert not style_note("")


def test_a_language_has_a_line_of_its_own_not_a_style() -> None:
    note = style_note("", "fr")

    assert "Reply in French, spoken and written" in note
    assert "style" not in note
    assert "examples above are in English only to show the register" in note


def test_the_agent_speaks_in_the_style_set_from_the_next_request_on(tmp_path: Path) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    model = ScriptedModel([say("Hi."), say("Ahoy.")])
    agent = Agent(
        model,
        Registry([]),
        "You are Jarvis.",
        AuditLog(tmp_path / "audit.jsonl"),
        {},
        style=store.note,
    )

    agent.handle("hello", Hooks(confirm=lambda _q: False))
    store.save("a pirate")
    agent.handle("hello again", Hooks(confirm=lambda _q: False))

    first, last = (str(seen[0]["content"]) for seen in (model.seen[0], model.seen[-1]))
    assert "pirate" not in first
    assert last.startswith("You are Jarvis.")
    assert "a pirate" in last


def test_a_language_is_kept_with_the_style_until_the_owner_asks_for_english_again(
    tmp_path: Path,
) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()

    with request_scope(foreign=False, words="speak Chinese from now on"):
        result = op.run(validate_args(op, {"style": "", "language": "zh"}))
    assert "Mandarin Chinese" in result.text
    assert store.language() == "zh"
    assert "Reply in Mandarin Chinese" in store.note()

    with request_scope(foreign=False, words="sound like a pirate"):
        op.run(validate_args(op, {"style": "a pirate"}))  # the language left out stays
    assert store.language() == "zh"
    assert "a pirate" in store.note()
    assert "Reply in Mandarin Chinese" in store.note()

    with request_scope(foreign=False, words="english again, and be yourself"):
        op.run(validate_args(op, {"style": "", "language": ""}))
    assert not store.language()
    assert not store.note()
    assert not (tmp_path / "persona.json").exists()


def test_only_a_language_jarvis_speaks_can_be_chosen(tmp_path: Path) -> None:
    op = PersonaStore(tmp_path / "persona.json").operation()

    with pytest.raises(ArgumentError):
        validate_args(op, {"style": "", "language": "de"})
    assert not style_note("", "de")


def test_changing_only_the_language_keeps_the_style(tmp_path: Path) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()
    with request_scope(foreign=False, words="sound like a pirate"):
        op.run(validate_args(op, {"style": "a pirate"}))

    with request_scope(foreign=False, words="speak French"):
        result = op.run(validate_args(op, {"language": "fr"}))

    assert store.style() == "a pirate"
    assert store.language() == "fr"
    assert result.text.startswith("From now on you write and speak French.")


def test_a_language_says_how_to_write_its_numbers() -> None:
    assert "write numbers the way people write them in French" in style_note("", "fr")


@pytest.mark.parametrize(
    ("first", "then", "says", "never"),
    [
        # The style ends while a language stays: the result says the style ended.
        ({"style": "a pirate", "language": "fr"}, {"style": ""}, "your own way", "that style"),
        # The language goes back to English while a style stays.
        ({"style": "a pirate", "language": "fr"}, {"language": ""}, "English", "French"),
        # Both set at once: both are named.
        ({"style": ""}, {"style": "a pirate", "language": "fr"}, "that style", "your own way"),
        ({"style": ""}, {"style": "a pirate", "language": "fr"}, "French", "English"),
    ],
)
def test_the_result_says_what_changed_and_nothing_that_did_not(
    tmp_path: Path, first: dict[str, str], then: dict[str, str], says: str, never: str
) -> None:
    # Regression: clearing the style beside a kept language said "you talk in that style".
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()
    with request_scope(foreign=False, words="first"):
        op.run(validate_args(op, first))

    with request_scope(foreign=False, words="then"):
        result = op.run(validate_args(op, then))

    assert says in result.text
    assert never not in result.text


def test_a_call_that_changes_nothing_is_not_run(tmp_path: Path) -> None:
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()

    with request_scope(foreign=False, words="be yourself"):
        result = op.run(validate_args(op, {}))

    assert not result.ok
    assert result.text.startswith("Not run:")


@pytest.mark.parametrize("args", [{"style": ""}, {"style": "a pirate"}, {"language": "fr"}])
def test_the_result_says_the_voice_is_not_part_of_it(tmp_path: Path, args: dict[str, str]) -> None:
    # Regression (owner's session, 2026-11-30): asked to reset the style and switch the voice,
    # the model called only set_persona and then said the voice had changed too.
    store = PersonaStore(tmp_path / "persona.json")
    op = store.operation()

    with request_scope(foreign=False, words="reset your style and switch your voice"):
        result = op.run(validate_args(op, args))

    assert "not the voice you speak in" in result.text


def test_a_style_file_of_the_format_before_versions_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "persona.json"  # as releases before the state-file helper wrote it
    path.write_text('{"style": "Short and dry.", "language": "fr"}')
    path.chmod(0o600)

    store = PersonaStore(path)

    assert (store.style(), store.language()) == ("Short and dry.", "fr")


def test_a_style_file_from_a_newer_jarvis_is_kept_aside(tmp_path: Path) -> None:
    path = tmp_path / "persona.json"
    path.write_text('{"version": 99, "style": "Short."}')
    path.chmod(0o600)

    assert not PersonaStore(path).style()
    assert len(list(tmp_path.glob("persona.json.bad-*"))) == 1


def test_a_style_that_could_not_be_read_is_kept_aside_when_it_is_cleared(tmp_path: Path) -> None:
    path = tmp_path / "persona.json"
    path.write_bytes(b'{"style": "keep \xff me"}')
    path.chmod(0o600)

    PersonaStore(path).save("")

    assert not path.exists()
    (kept,) = tmp_path.glob("persona.json.bad-*")
    assert kept.read_bytes() == b'{"style": "keep \xff me"}'

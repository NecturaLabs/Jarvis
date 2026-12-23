"""The decision table and the action identity: a tool runs unless it is off (ADR 0041)."""

import hashlib
import json
from dataclasses import dataclass

import pytest

from jarvis.policy import (
    TRUSTED_ORIGINS,
    OpClass,
    Origin,
    Verdict,
    action_hash,
    decide,
)


@dataclass(frozen=True)
class _Op:
    name: str


@pytest.mark.parametrize(
    ("override", "expected"),
    [(None, Verdict.RUN), ("safe", Verdict.RUN), ("deny", Verdict.DENY)],
)
def test_a_tool_runs_unless_the_owner_switched_it_off(
    override: str | None, expected: Verdict
) -> None:
    # Changed on purpose (owner, 2026-12-02): nothing asks first, outside text or not.
    overrides = {"x": override} if override else {}

    decision = decide(_Op("x"), "x", overrides)

    assert decision.verdict is expected
    assert decision.op_class is (OpClass.DENY if override == "deny" else OpClass.SAFE)


@pytest.mark.parametrize("override", ["confirm", "strong", "whatever"])
def test_a_class_that_is_no_longer_one_runs_as_shipped(override: str) -> None:
    # A file the migration has not written forward yet may still name an old class.
    assert decide(_Op("x"), "x", {"x": override}).verdict is Verdict.RUN


def test_unknown_operation_is_denied() -> None:
    decision = decide(None, "rm_rf", {})
    assert decision.verdict is Verdict.DENY
    assert decision.op_class is None


def test_a_hash_of_words_typed_into_a_page_cannot_be_guessed_from() -> None:
    args = {"element": "e2", "text": "gl1der"}
    canonical = json.dumps(
        {"op": "browser_act", "args": args}, sort_keys=True, separators=(",", ":")
    )
    told = action_hash("browser_act", args)
    assert told != hashlib.sha256(canonical.encode()).hexdigest()
    assert told == action_hash("browser_act", dict(args))
    assert told != action_hash("browser_act", {**args, "text": "gl2der"})


def test_action_hash_binds_operation_and_exact_arguments() -> None:
    base = action_hash("spotify_play", {"query": "a", "kind": "track"})
    assert base == action_hash("spotify_play", {"kind": "track", "query": "a"})
    assert base != action_hash("spotify_play", {"query": "b", "kind": "track"})
    assert base != action_hash("spotify_queue", {"query": "a", "kind": "track"})


@pytest.mark.parametrize(
    ("origin", "trusted"),
    [
        (Origin.SYSTEM, True),
        (Origin.OWNER_SPEECH, True),
        (Origin.TOOL_STATUS, True),
        (Origin.PC_AUDIO, False),
        (Origin.MODEL, False),
        (Origin.SPOTIFY, False),
        (Origin.WEB, False),
        (Origin.FILE, False),
        (Origin.PICTURE, False),
        (Origin.PROCESS, False),
        (Origin.SHELL, False),
        (Origin.OS_SKILL, False),
        (Origin.PLUGIN_SKILL, False),
        (Origin.TRANSCRIPT, False),
    ],
)
def test_which_origins_are_trusted(origin: Origin, trusted: bool) -> None:
    assert (origin in TRUSTED_ORIGINS) is trusted


def test_every_origin_has_a_stated_trust() -> None:
    # A new origin must be added to the table above, where it starts as untrusted.
    assert len(Origin) == 14


def test_every_language_replies_can_be_in_has_its_own_status_lines() -> None:
    from jarvis import speechlang  # ruff: ignore[import-outside-top-level] - the tables, not the API

    others = set(speechlang.LANGUAGES) - {""}
    assert set(speechlang.STATUS_LINES) == others
    assert all(
        set(lines) == {"undone", "maybe", "not_all"} for lines in speechlang.STATUS_LINES.values()
    )

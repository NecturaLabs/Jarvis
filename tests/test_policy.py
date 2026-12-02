"""The decision table, the action identity and what counts as a spoken yes."""

from dataclasses import dataclass

import pytest

from jarvis.policy import (
    TRUSTED_ORIGINS,
    OpClass,
    Origin,
    Verdict,
    action_hash,
    decide,
    is_yes,
)


@dataclass(frozen=True)
class _Op:
    name: str
    default_class: OpClass
    side_effect: bool = True
    outbound: bool = False
    lowest_class: OpClass = OpClass.SAFE


@pytest.mark.parametrize(
    ("default", "side_effect", "untrusted", "expected"),
    [
        (OpClass.SAFE, True, False, Verdict.RUN),
        (OpClass.SAFE, True, True, Verdict.CONFIRM),
        (OpClass.SAFE, False, True, Verdict.RUN),
        (OpClass.CONFIRM, True, False, Verdict.CONFIRM),
        (OpClass.CONFIRM, True, True, Verdict.CONFIRM),
        (OpClass.CONFIRM, False, True, Verdict.CONFIRM),
        (OpClass.STRONG, True, False, Verdict.STRONG),
        (OpClass.STRONG, True, True, Verdict.STRONG),
        (OpClass.STRONG, False, True, Verdict.STRONG),
        (OpClass.DENY, True, False, Verdict.DENY),
        (OpClass.DENY, True, True, Verdict.DENY),
        (OpClass.DENY, False, True, Verdict.DENY),
    ],
)
def test_decide_table(
    default: OpClass, side_effect: bool, untrusted: bool, expected: Verdict
) -> None:
    op = _Op("x", default, side_effect)
    assert decide(op, "x", {}, untrusted_in_context=untrusted).verdict is expected


def test_unknown_operation_is_denied() -> None:
    decision = decide(None, "rm_rf", {}, untrusted_in_context=False)
    assert decision.verdict is Verdict.DENY
    assert decision.op_class is None


def test_owner_override_wins_over_default() -> None:
    op = _Op("x", OpClass.SAFE)
    assert decide(op, "x", {"x": "deny"}, untrusted_in_context=False).verdict is Verdict.DENY
    assert decide(op, "x", {"x": "confirm"}, untrusted_in_context=False).verdict is Verdict.CONFIRM


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ("safe", Verdict.STRONG),
        ("confirm", Verdict.STRONG),
        ("strong", Verdict.STRONG),
        ("deny", Verdict.DENY),
    ],
)
def test_an_override_never_takes_an_operation_below_its_lowest_class(
    override: str, expected: Verdict
) -> None:
    op = _Op("stop", OpClass.STRONG, lowest_class=OpClass.STRONG)
    assert decide(op, "stop", {"stop": override}, untrusted_in_context=False).verdict is expected


def test_an_unasked_strong_call_runs_and_one_without_the_reason_waits_for_the_key() -> None:
    op = _Op("authority", OpClass.STRONG)
    lowered = decide(op, "authority", {}, untrusted_in_context=False, unasked="it only removes")
    assert lowered.verdict is Verdict.RUN
    assert lowered.unasked == "it only removes"
    assert decide(op, "authority", {}, untrusted_in_context=False).verdict is Verdict.STRONG


def test_an_unasked_strong_call_is_not_lowered_where_the_owner_set_the_class() -> None:
    op = _Op("authority", OpClass.STRONG)
    verdict = decide(
        op, "authority", {"authority": "strong"}, untrusted_in_context=False, unasked="why"
    ).verdict
    assert verdict is Verdict.STRONG


def test_an_unasked_strong_call_is_raised_to_confirm_by_outside_text() -> None:
    op = _Op("authority", OpClass.STRONG)
    decision = decide(op, "authority", {}, untrusted_in_context=True, unasked="why")
    assert decision.verdict is Verdict.CONFIRM


def test_invalid_override_falls_back_to_default() -> None:
    op = _Op("x", OpClass.CONFIRM)
    assert decide(op, "x", {"x": "whatever"}, untrusted_in_context=False).verdict is Verdict.CONFIRM


def test_untrusted_text_never_lowers_a_class() -> None:
    op = _Op("x", OpClass.SAFE)
    decision = decide(op, "x", {"x": "strong"}, untrusted_in_context=True)
    assert decision.verdict is Verdict.STRONG


@pytest.mark.parametrize(
    ("default", "outbound", "private", "expected"),
    [
        (OpClass.SAFE, True, True, Verdict.CONFIRM),
        (OpClass.SAFE, True, False, Verdict.RUN),
        (OpClass.SAFE, False, True, Verdict.RUN),
        (OpClass.CONFIRM, True, True, Verdict.CONFIRM),
        (OpClass.STRONG, True, True, Verdict.STRONG),
        (OpClass.DENY, True, True, Verdict.DENY),
    ],
)
def test_sending_text_off_the_pc_while_file_text_is_in_context_needs_a_yes(
    default: OpClass, outbound: bool, private: bool, expected: Verdict
) -> None:
    # A read-only search still carries words the model wrote to a service outside this PC.
    op = _Op("x", default, side_effect=False, outbound=outbound)
    decision = decide(op, "x", {}, untrusted_in_context=private, private_in_context=private)
    assert decision.verdict is expected


def test_an_owner_class_still_wins_over_the_private_text_rule() -> None:
    op = _Op("x", OpClass.SAFE, side_effect=False, outbound=True)
    decision = decide(op, "x", {"x": "deny"}, untrusted_in_context=True, private_in_context=True)
    assert decision.verdict is Verdict.DENY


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
        (Origin.PASTE, False),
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
    assert len(Origin) == 15


@pytest.mark.parametrize(
    "said",
    [
        "yes",
        "Yes.",
        "Yeah, sure.",
        "go ahead",
        "yep do it",
        "Yes, please.",
        "okay",
        "Sure, go ahead.",
        "yes do it",
        "Of course.",
        "Yes, thank you.",
        "do it",
    ],
)
def test_clear_yes(said: str) -> None:
    assert is_yes(said)


def test_the_assistants_name_does_not_spoil_a_yes() -> None:
    assert is_yes("Yes, Jarvis.", names=("Jarvis",))
    assert is_yes("Jarvis, go ahead", names=("Jarvis",))
    assert not is_yes("Yes, Jarvis.")


@pytest.mark.parametrize(
    "said",
    [
        "",
        "   ",
        "no",
        "yes no",
        "no yes",
        "maybe",
        "yes but play something else instead",
        "yeah nah",
        "yes dont",
        "Yes, don't.",
        "yes not now",
        "yeah nope",
        "sure not really",
        "yes cancel that",
        "yes stop",
        "yep wait",
        "yes never",
        "yes yes yes yes yes yes yes",
        "please",
        "do that",
        "thank you",
        "of course not",
        "yes and no",
        "Jarvis",
    ],
)
def test_anything_else_is_no(said: str) -> None:
    assert not is_yes(said, names=("Jarvis",))


# Practices audit A-06: with replies in another language, its own yes counts, by the same rule.
@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("es", "Sí"),
        ("es", "sí, por favor"),
        ("es", "Claro, adelante."),
        ("fr", "Oui."),
        ("fr", "D'accord, merci"),
        ("fr", "Oui, vas-y"),
        ("hi", "हाँ"),
        ("hi", "जी हाँ, कर दो"),
        ("it", "Sì, certo"),
        ("it", "Va bene"),
        ("ja", "はい"),
        ("ja", "はい、お願いします"),
        ("pt-br", "Sim, pode"),
        ("pt-br", "Com certeza"),
        ("zh", "好的"),
        ("zh", "是的"),
        ("es", "yes"),  # English still counts
    ],
)
def test_a_yes_in_the_reply_language_is_a_yes(language: str, answer: str) -> None:
    assert is_yes(answer, ("Jarvis",), language)


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("es", "sí, pero no"),
        ("es", "no lo hagas"),
        ("es", "si"),  # "if" without its accent
        ("fr", "oui mais non"),
        ("fr", "non"),
        ("hi", "नहीं"),
        ("hi", "हाँ लेकिन नहीं"),
        ("it", "sì ma aspetta"),
        ("ja", "いいです"),  # also "no, thanks"
        ("ja", "はい、でも待って"),
        ("pt-br", "não"),
        ("pt-br", "sim mas depois"),
        ("zh", "不是"),
        ("zh", "不好"),
        ("", "sí"),  # another language's yes does not count while replies are in English
        ("fr", "sí"),
    ],
)
def test_a_near_miss_in_the_reply_language_stays_a_no(language: str, answer: str) -> None:
    assert not is_yes(answer, ("Jarvis",), language)


@pytest.mark.parametrize("answer", ["si\u0301", "SI\u0301", "Si\u0301, claro"])
def test_an_accent_typed_apart_from_its_letter_is_read_as_one(answer: str) -> None:
    assert is_yes(answer, (), "es")


def test_every_language_replies_can_be_in_has_its_own_yes_words_and_status_lines() -> None:
    from jarvis import policy, speechlang  # ruff: ignore[import-outside-top-level] - the tables, not the API

    others = set(speechlang.LANGUAGES) - {""}
    assert set(policy._YES_IN) == others  # pyright: ignore[reportPrivateUsage]
    assert set(speechlang.STATUS_LINES) == others
    assert all(
        set(lines) == {"undone", "maybe", "not_all"} for lines in speechlang.STATUS_LINES.values()
    )


# --- a call the operation itself asks about (`Operation.asks`) --------------------------------


def test_a_call_the_operation_asks_about_is_confirm_and_says_why() -> None:
    op = _Op("save", OpClass.SAFE)

    plain = decide(op, "save", {}, untrusted_in_context=False)
    raised = decide(op, "save", {}, untrusted_in_context=False, asks="it replaces")

    assert plain.verdict is Verdict.RUN
    assert not plain.raised
    assert raised.verdict is Verdict.CONFIRM
    assert raised.op_class is OpClass.CONFIRM
    assert raised.raised == "it replaces"
    assert "it replaces" in raised.reason


def test_the_owners_safe_does_not_lower_a_call_the_operation_asks_about() -> None:
    op = _Op("save", OpClass.SAFE)

    decision = decide(op, "save", {"save": "safe"}, untrusted_in_context=False, asks="it replaces")

    assert decision.verdict is Verdict.CONFIRM
    assert decision.raised == "it replaces"


def test_a_reason_to_go_unasked_does_not_undo_what_the_operation_asks_about() -> None:
    op = _Op("save", OpClass.CONFIRM)

    decision = decide(
        op, "save", {}, untrusted_in_context=False, unasked="a new one", asks="it replaces"
    )

    assert decision.verdict is Verdict.CONFIRM
    assert not decision.unasked  # nothing is handed back as let through
    assert decision.raised == "it replaces"


@pytest.mark.parametrize(
    ("default", "override", "expected"),
    [
        (OpClass.CONFIRM, None, Verdict.CONFIRM),
        (OpClass.STRONG, None, Verdict.STRONG),
        (OpClass.DENY, None, Verdict.DENY),
        (OpClass.SAFE, "strong", Verdict.STRONG),
        (OpClass.SAFE, "deny", Verdict.DENY),
    ],
)
def test_what_an_operation_asks_about_only_ever_raises_a_call(
    default: OpClass, override: str | None, expected: Verdict
) -> None:
    op = _Op("save", default)
    overrides = {"save": override} if override else {}

    decision = decide(op, "save", overrides, untrusted_in_context=False, asks="it replaces")

    assert decision.verdict is expected
    assert not decision.raised  # it was that high already: nothing was raised


def test_a_read_the_operation_asks_about_is_confirm_too() -> None:
    op = _Op("read", OpClass.SAFE, side_effect=False)

    decision = decide(op, "read", {}, untrusted_in_context=True, asks="it reads it all")

    assert decision.verdict is Verdict.CONFIRM

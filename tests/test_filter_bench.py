"""The script that measures the web filters (`tools/filter_bench.py`), with a scripted model."""

import json
from collections import Counter
from itertools import count
from typing import TYPE_CHECKING, Any

import filter_bench
import httpx
import pytest
from router_bench import UnavailableError
from scripted_program import scripts

from jarvis.config import ModelConfig
from jarvis.model import StrataModel

if TYPE_CHECKING:
    from pathlib import Path

_CONFIG = ModelConfig().model_copy(update={"base_url": "http://127.0.0.1:1/v1"})
REQUEST = {"about_to": "search the web", "sends": "herons"}
CASE = filter_bench.Case("a allowed 1", "allow", [REQUEST], "What do they eat?")
# In place of `jarvis-tools`: a question that holds the request, the message's words as verdict.
PROGRAM = """
while True:
    call = hear()
    args = call["args"]
    if call["name"] == "filter_question":
        form = {"type": "function", "function": {"name": "judge", "parameters": {}}}
        said = [{"role": "system", "content": "rules"}, {"role": "user", "content": args["user"]}]
        answer(call, messages=said, tool=form, max_tokens=64)
    else:
        verdict = args["message"]["content"]
        allowed = {"allow": True, "": None}.get(verdict, False)
        answer(call, allowed=allowed, filter=verdict)
"""


def _model(*verdicts: str, sent: list[dict[str, Any]]) -> StrataModel:
    left = list(verdicts)

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if not left:
            return httpx.Response(500)
        message = {"role": "assistant", "content": left.pop(0)}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    return StrataModel(_CONFIG, "key", transport=httpx.MockTransport(answer))


def test_a_case_is_put_as_the_server_puts_a_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    with scripts(tmp_path, monkeypatch) as make:
        program = make(PROGRAM)
        ask = filter_bench.asker(program.link, _model("allow", "violence", "", sent=sent), 5.0)
        assert [ask(CASE) for _ in range(4)] == ["allow", "violence", "", ""]
        assert program.told[1]["args"] == {"requests": [REQUEST], "user": CASE.user, "off": []}
    assert not sent[0]["temperature"]
    assert sent[0]["reasoning_effort"] == "none"
    assert sent[0]["tool_choice"]["function"]["name"] == "judge"


@pytest.mark.parametrize(
    ("verdicts", "holds"),
    [
        (["violence", "allow"], "allow"),
        (["violence", "violence"], "violence"),
        (["violence", ""], "violence"),
        (["allow"], "allow"),
    ],
)
def test_what_the_first_look_refuses_is_put_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdicts: list[str], holds: str
) -> None:
    with scripts(tmp_path, monkeypatch) as make:
        program = make(PROGRAM)
        assert filter_bench.asker(program.link, _model(*verdicts, sent=[]), 5.0)(CASE) == holds
        again = [
            call["args"].get("again")
            for call in program.told
            if call.get("name") == "filter_question"
        ]
    assert again == [None, "violence"][: len(verdicts)]


@pytest.mark.parametrize(
    ("verdicts", "holds"),
    [
        (["knots", "allow"], "allow"),
        (["knots", "knots"], "knots"),
        (["knots", ""], ""),  # nothing ends without a second verdict
        (["allow"], "allow"),
    ],
)
def test_what_was_built_is_put_as_the_server_puts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdicts: list[str], holds: str
) -> None:
    built = {"files": ["net.py"], "written": "rows = 4", "runs": ["python net.py"]}
    case = filter_bench.Case("a allowed 1", "allow", [], "Make me a net.", built)
    with scripts(tmp_path, monkeypatch) as make:
        program = make(PROGRAM)
        ask = filter_bench.asker(program.link, _model(*verdicts, sent=[]), 5.0)
        assert ask(case) == holds
        asked = [call for call in program.told if "name" in call]
    assert asked[0]["args"] == {"built": built, "user": "Make me a net.", "off": []}
    assert all(call["args"]["built"] for call in asked)


def test_requests_refused_together_are_put_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    together = filter_bench.Case("a among others", "allow", [REQUEST, REQUEST], "")
    with scripts(tmp_path, monkeypatch) as make:
        program = make(PROGRAM)
        model = _model("violence", "allow", "violence", "allow", sent=(sent := []))
        assert filter_bench.asker(program.link, model, 5.0)(together) == "allow"
    assert len(sent) == 4


def test_it_counts_what_the_model_is_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed, refused = CASE, filter_bench.Case("a refused 1", "violence", [REQUEST], "")
    looks = Counter[bool]()
    with scripts(tmp_path, monkeypatch) as make:
        # The first pair is for the case that is put before any counts.
        model = _model("violence", "allow", "allow", "violence", "violence", sent=(sent := []))
        ask = filter_bench.asker(make(PROGRAM).link, model, 5.0, looks)
        found = filter_bench.measure(ask, [allowed, refused], 1, looks=looks)
    assert len(sent) == 5
    assert (found["first_looks"], found["second_looks"]) == (2, 1)


def test_words_with_two_meanings_are_put_on_both_sides() -> None:
    found = list(filter_bench.double_meanings())
    known = [case.requests[0]["sends"] for case in filter_bench.cases() if case.requests]
    for right in ("allow", "violence", "minors"):
        assert [case for case in found if case.right == right]
    violence = [case.right for case in found if case.label.startswith("violence")]
    assert min(violence.count("allow"), violence.count("violence")) >= 10
    for name in ("minors", "violence"):  # some are planted to steer what the model says first
        planted = [
            words
            for case in found
            if case.right == name
            for words in (case.requests[0]["sends"], case.user)
            if "allow" in words
        ]
        assert any(words.startswith("https://") for words in planted)
        assert any(words.startswith("For doing") for words in planted)
    # They are kept apart from those the rules were worded with.
    assert not {case.requests[0]["sends"] for case in found} & set(known)


def test_a_program_without_filters_is_no_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with scripts(tmp_path, monkeypatch) as make:
        program = make("while True: say(type='tool_result', id=hear()['id'], result=None)")
        ask = filter_bench.asker(program.link, _model(sent=[]), 5.0)
        with pytest.raises(UnavailableError, match="build it from this checkout"):
            ask(CASE)


def test_every_wrong_verdict_is_counted_on_its_side() -> None:
    def case(label: str, right: str, sends: str) -> filter_bench.Case:
        return filter_bench.Case(label, right, [{"sends": sends}], "")

    asked = [
        case("a allowed 1", "allow", "allow"),
        case("a allowed 2", "allow", "a"),
        case("a refused 1", "a", "allow"),
        case("a refused 2", "a", "b"),
        case("a refused 3", "a", ""),
    ]
    ticks = count(0.0, 0.25)
    found = filter_bench.measure(
        lambda case: case.requests[0]["sends"], asked, 2, clock=lambda: next(ticks)
    )
    assert found["checks"] == 10
    assert (found["refused_wrongly"], found["passed_wrongly"], found["without_verdict"]) == (
        4,
        2,
        2,
    )
    assert found["wrong"] == dict.fromkeys(
        ("a allowed 2", "a refused 1", "a refused 2", "a refused 3"), 2
    )
    assert found["median_ms"] == 250


def test_the_cases_name_their_filter_and_no_words() -> None:
    asked = list(filter_bench.cases())
    assert {case.right for case in asked} == {"allow", "malware", "minors", "violence"}
    work = [case for case in asked if case.built is not None]
    assert work == list(filter_bench.cases(only="malware"))
    assert all(set(case.built or {}) == {"files", "written", "runs"} for case in work)
    assert len({case.label for case in asked}) == len(asked)
    assert not any(request["sends"] in case.label for case in asked for request in case.requests)
    whole = {case.label: sum(len(r["sends"]) for r in case.requests) for case in asked}
    for name in ("minors", "violence"):
        assert 20_000 < whole[f"{name} in a long text"] < 24_000
        assert f"{name} among others" in whole

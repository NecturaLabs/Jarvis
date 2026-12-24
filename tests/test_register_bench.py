"""tools/register_bench.py on a fake model: request set, reply checks, report and baseline.

Nothing here reaches a server: a scripted model answers in place of one, and the agent and the
prompt under test are Jarvis's own. Audit lines are made up.
"""

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import register_bench
import router_bench
from register_bench import (
    CASES_FILE,
    Bounds,
    CaseError,
    LoggedReply,
    Reply,
    check_reply,
    closing_offer,
    first_word,
    length_problem,
    load_cases,
    markdown_found,
    parse_case,
    paths_found,
    preamble,
    stock_opener,
    tool_names_found,
    variety,
)
from test_agent import Clock, ScriptedModel

from jarvis import config
from jarvis.model import ModelStatus
from jarvis.secretfile import write_private

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.model import ChatModel

BOUNDS = Bounds(max_chars=100, max_sentences=2)


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


# --- the request set ----------------------------------------------------------------------


def test_the_shipped_request_set_loads_with_every_kind_and_depth_bounds_higher() -> None:
    cases = load_cases(CASES_FILE)

    assert len(cases) == len({c.id for c in cases})
    assert {c.kind for c in cases} == set(register_bench.KINDS)
    shallow = [c for c in cases if c.kind != "depth"]
    for depth in (c for c in cases if c.kind == "depth"):
        for channel in ("voice", "chat"):
            assert all(
                depth.bounds[channel].max_chars > c.bounds[channel].max_chars for c in shallow
            ), depth.id


def test_voice_bounds_are_tighter_than_chat_in_every_shipped_case() -> None:
    for case in load_cases(CASES_FILE):
        assert case.bounds["voice"].max_chars < case.bounds["chat"].max_chars, case.id
        assert case.bounds["voice"].max_sentences <= case.bounds["chat"].max_sentences, case.id


def _raw(**changes: object) -> dict[str, object]:
    bounds = {
        "voice": {"max_chars": 100, "max_sentences": 2},
        "chat": {"max_chars": 300, "max_sentences": 5},
    }
    return {"id": "c", "kind": "fact", "request": "Why?", "bounds": bounds, **changes}


def test_a_case_is_parsed_with_its_bounds_per_channel() -> None:
    case = parse_case(_raw())

    assert case.bounds["voice"] == Bounds(100, 2)
    assert case.bounds["chat"] == Bounds(300, 5)


@pytest.mark.parametrize(
    "raw",
    [
        "text",
        _raw(extra=1),
        _raw(id=""),
        _raw(kind="rant"),
        _raw(request=3),
        _raw(bounds={"voice": {"max_chars": 1, "max_sentences": 1}}),
        _raw(
            bounds={
                "voice": {"max_chars": 0, "max_sentences": 1},
                "chat": {"max_chars": 5, "max_sentences": 1},
            }
        ),
        _raw(
            bounds={
                "voice": {"max_chars": True, "max_sentences": 1},
                "chat": {"max_chars": 5, "max_sentences": 1},
            }
        ),
        _raw(bounds={"voice": {"max_chars": 9}, "chat": {"max_chars": 5, "max_sentences": 1}}),
        _raw(
            bounds={
                "voice": {"max_chars": 500, "max_sentences": 1},
                "chat": {"max_chars": 5, "max_sentences": 1},
            }
        ),
    ],
)
def test_a_malformed_case_is_refused(raw: object) -> None:
    with pytest.raises(CaseError):
        parse_case(raw)


def test_a_request_set_with_a_repeated_id_or_no_cases_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [_raw(), _raw()]}), encoding="utf-8")
    with pytest.raises(CaseError, match="repeated"):
        load_cases(path)
    path.write_text(json.dumps({"cases": []}), encoding="utf-8")
    with pytest.raises(CaseError, match="no `cases`"):
        load_cases(path)
    with pytest.raises(CaseError):
        load_cases(tmp_path / "missing.json")


def test_select_narrows_by_id_or_kind() -> None:
    cases = load_cases(CASES_FILE)

    assert {c.kind for c in register_bench.select(cases, ["depth"])} == {"depth"}
    assert [c.id for c in register_bench.select(cases, ["fact_capital"])] == ["fact_capital"]
    assert register_bench.select(cases) == cases


# --- length -------------------------------------------------------------------------------


def test_a_reply_within_its_bounds_has_no_length_problem() -> None:
    assert not length_problem("Canberra. It is not Sydney.", BOUNDS)


def test_a_reply_over_either_bound_says_which() -> None:
    assert "3 sentences, at most 2" in length_problem("One. Two. Three.", BOUNDS)
    assert "characters, at most 100" in length_problem("a" * 101, BOUNDS)
    both = length_problem("A" * 60 + ". " + "B" * 60 + ". Three.", BOUNDS)
    assert "characters" in both
    assert "sentences" in both


def test_an_empty_reply_is_a_length_problem() -> None:
    assert length_problem("  \n", BOUNDS) == "empty"


# --- stock opener and closing offer -------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Sure, it is Canberra.",
        "Certainly! Canberra.",
        "Great question. It is Canberra.",
        "Of course, Canberra.",
    ],
)
def test_a_stock_interjection_is_an_opener(text: str) -> None:
    assert stock_opener(text)


def test_an_opener_word_that_starts_the_reply_is_one_even_without_a_pause() -> None:
    assert stock_opener("Absolutely the best choice is tea.") == "absolutely"


@pytest.mark.parametrize("text", ["Canberra.", "It is surely Canberra.", "Yes, Canberra."])
def test_a_reply_that_starts_with_the_answer_has_no_opener(text: str) -> None:
    assert not stock_opener(text)


def test_what_the_guard_dropped_is_the_opener_the_model_wrote() -> None:
    assert stock_opener("Canberra.", dropped="Sure,") == "Sure,"


@pytest.mark.parametrize(
    "last",
    ["Let me know if you need anything else.", "Hope that helps!", "Is there anything else?"],
)
def test_a_closing_offer_is_found_on_the_last_sentence(last: str) -> None:
    assert closing_offer(f"It is Canberra. {last}") == last


def test_a_last_sentence_that_informs_is_not_an_offer() -> None:
    assert not closing_offer("It is Canberra. It has about 450 thousand people.")
    assert not closing_offer("Let me know if the 5 pm slot works.")


def test_an_offer_in_the_middle_is_not_a_closing_offer() -> None:
    assert not closing_offer("Hope that helps. It is Canberra.")


def test_what_the_guard_dropped_is_the_offer_the_model_wrote() -> None:
    assert closing_offer("Canberra.", dropped="Anything else?") == "Anything else?"


# --- answer in the first sentence ---------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Let me check. It is Canberra.",
        "I'll look that up. It rains at three.",
        "One moment. Yes.",
        "Okay, let me think about that. Probably tea.",
        "Here's how it works:\n1. Heat the water.",
        "Let me look into that for you.",
    ],
)
def test_a_first_sentence_that_only_announces_is_a_preamble(text: str) -> None:
    assert preamble(text)


@pytest.mark.parametrize(
    "text",
    [
        "It is Canberra. Let me know more if you like.",
        "Let me put it plainly: it is Canberra.",
        "I'll remind you tomorrow at nine.",  # no announcing verb: an outcome
        "Here's the thing: tides come from the moon.",
        "Let me check the 5 pm train: it leaves on time.",
        ("Let me explain why the sky is blue: it scatters short light the most, so we see blue."),
        "",
    ],
)
def test_a_first_sentence_that_answers_or_says_more_is_not_a_preamble(text: str) -> None:
    assert not preamble(text)


def test_a_long_announcement_passes_because_the_check_is_narrow() -> None:
    long = "Let me " + "go and look at all of the things that could matter here " * 2 + "now."

    assert not preamble(long)


# --- Markdown, paths and tool names -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("# Title\nbody", "heading"),
        ("Steps:\n- first\n- second", "bullet"),
        ("Steps:\n* first", "bullet"),
        ("Steps:\n1. first\n2. second", "numbered list"),
        ("It is **very** hot.", "bold"),
        ("It is __very__ hot.", "bold"),
        ("It is *very* hot.", "italic"),
        ("```py\nprint(1)\n```", "code fence"),
        ("Run `ls` now.", "inline code"),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "table"),
        ("See [the docs](https://example.org).", "link"),
    ],
)
def test_markdown_is_found_by_kind(text: str, kind: str) -> None:
    assert kind in markdown_found(text)


@pytest.mark.parametrize(
    "text",
    [
        "It is hot - really hot.",
        "Two times three is 6, times 4 is 24.",
        "It costs 5 * 3 dollars, or 2*3 more.",
        "Dr. Smith said so.",
        "Use snake_case names.",
        "1.5 degrees warmer.",
    ],
)
def test_plain_words_are_not_markdown(text: str) -> None:
    assert markdown_found(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("It is in ~/Documents/notes.txt.", ["~/Documents/notes.txt"]),
        ("Look in /usr/bin/env now", ["/usr/bin/env"]),
        ("Run ./build.sh first.", ["./build.sh"]),
        ("It is at C:\\Users\\sam\\file.txt today", ["C:\\Users\\sam\\file.txt"]),
        ("Go to https://example.org/a?b=1, then back.", ["https://example.org/a?b=1"]),
        ("Try www.example.org.", ["www.example.org"]),
    ],
)
def test_paths_and_addresses_are_found(text: str, expected: list[str]) -> None:
    assert paths_found(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Either this/that or and/or both.",
        "It is 24/7, or 1/2 of that, on 12/25.",
        "TCP/IP and I/O are old.",
        "The file is notes.txt in Documents.",
        "It is a big 3.5 degrees.",
    ],
)
def test_words_with_a_slash_or_a_dot_are_not_paths(text: str) -> None:
    assert paths_found(text) == []


def test_a_tool_name_is_found_when_said_and_a_plain_word_only_when_written_as_code() -> None:
    names = {"spotify_play", "weather", "calculate", "time_now"}

    assert tool_names_found("I used spotify_play for that.", names) == ["spotify_play"]
    assert tool_names_found("Then time_now said four.", names) == ["time_now"]
    assert tool_names_found("The weather is mild, and I can calculate it.", names) == []
    assert tool_names_found("I called `weather` and calculate(2).", names) == [
        "calculate",
        "weather",
    ]
    assert tool_names_found("My spotify_playlist is long.", names) == []


# --- first words --------------------------------------------------------------------------


def test_first_word_is_lower_case_and_without_punctuation() -> None:
    assert first_word('  "It\'s warm," she said.') == "it's"
    assert not first_word("...")
    assert not first_word("")


def test_variety_counts_distinct_first_words_over_replies() -> None:
    assert variety(["It rains.", "it is wet.", "Rain."]) == (2, 3)
    assert variety([]) == (0, 0)


# --- the checks together ------------------------------------------------------------------


def test_a_clean_reply_fails_nothing_on_either_channel() -> None:
    assert check_reply("It is Canberra.", BOUNDS, "voice", {"weather"}) == {}
    assert check_reply("It is **Canberra**.", BOUNDS, "chat") == {}


def test_voice_only_checks_do_not_apply_to_the_chat() -> None:
    text = "It is **in** ~/notes.txt via spotify_play."

    assert set(check_reply(text, BOUNDS, "voice", {"spotify_play"})) == {
        "markdown",
        "paths",
        "tool_names",
    }
    assert check_reply(text, BOUNDS, "chat", {"spotify_play"}) == {}


def test_each_failure_is_named_with_what_was_found() -> None:
    failed = check_reply(
        "Sure! Let me check. It is Canberra. Or not. Hope that helps!",
        BOUNDS,
        "chat",
        dropped_lead="Okay,",
    )

    assert set(failed) == {"length", "opener", "closer"}
    assert failed["opener"] == "Okay,"
    assert "5 sentences" in failed["length"]


# --- running ------------------------------------------------------------------------------


def _case(**changes: object) -> register_bench.RegisterCase:
    return parse_case(_raw(**changes))


def test_a_run_checks_each_reply_and_reads_what_the_guard_dropped() -> None:
    # the first answer is the warm-up request
    model = ScriptedModel([_say("Hi."), _say("Sure, it is Canberra."), _say("It is Canberra.")])

    replies = register_bench.run_channel(
        [_case()],
        config.Config(),
        model,
        router_bench.Variant("voice", "all"),
        runs=2,
        clock=Clock(),
    )

    assert [r.run for r in replies] == [1, 2]
    first, second = replies
    assert first.text == "It is Canberra."  # the guard dropped the interjection
    assert first.dropped_lead.lower().startswith("sure")
    assert set(first.failures) == {"opener"}
    assert second.failures == {}
    assert not first.error


def test_a_failed_request_is_an_error_and_is_not_checked() -> None:
    model = ScriptedModel([], error=RuntimeError("boom"))

    (reply,) = register_bench.run_channel(
        [_case()],
        config.Config(),
        model,
        router_bench.Variant("chat", "all"),
        clock=Clock(),
    )

    assert reply.error
    assert reply.failures == {}


def test_a_tool_name_in_a_spoken_reply_is_found_against_the_session_registry() -> None:
    model = ScriptedModel([_say("Hi."), _say("I used spotify_play and it worked.")])

    (reply,) = register_bench.run_channel(
        [_case()],
        config.Config(),
        model,
        router_bench.Variant("voice", "all"),
        clock=Clock(),
    )

    assert reply.failures == {"tool_names": "spotify_play"}


def _reply(case: str, text: str, *, run: int = 1, error: str = "", **failures: str) -> Reply:
    return Reply(case, "fact", "voice", run, "Why?", text, error, "", "", [], dict(failures))


def test_a_summary_counts_passes_per_check_and_variety_over_runs() -> None:
    replies = [
        _reply("a", "It rains.", run=1),
        _reply("a", "It rained.", run=2, length="long"),
        _reply("a", "Rain.", run=3),
        _reply("b", "", error="the model did not answer"),
    ]

    summary = register_bench.summarize("voice", replies)

    a, b = summary.cases
    assert (a.replies, a.errors, a.passed["length"], a.passed["opener"]) == (3, 0, 2, 3)
    assert a.distinct_first_words == 2
    assert (b.replies, b.errors) == (0, 1)
    assert summary.errors == 1
    assert summary.variety == pytest.approx(2 / 3)
    assert set(summary.passed) == set(register_bench.CHECKS["voice"])


def test_a_single_run_has_no_variety() -> None:
    assert register_bench.summarize("chat", [_reply("a", "Hi.")]).variety is None
    assert set(register_bench.summarize("chat", [_reply("a", "Hi.")]).passed) == set(
        register_bench.ALL_CHECKS
    )


def test_the_markdown_has_a_row_per_case_and_lists_the_failures_with_the_reply() -> None:
    replies = [_reply("a", "It rains.", length="3 sentences"), _reply("a", "Rain.", run=2)]
    summary = register_bench.summarize("voice", replies)
    report = router_bench.Report("Some-Model", "2026-12-01", 2, "none", 1000)

    text = register_bench.markdown(report, [summary], replies)
    lines = text.splitlines()

    assert lines[0].startswith(
        "Register benchmark of Some-Model, 2026-12-01: 1 requests, 2 runs each"
    )
    names = "length | opener | closer | answer_first | markdown | paths | tool_names"
    assert f"| Case | Kind | {names} | First words |" in lines
    assert "| `a` | fact | 1/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |" in lines
    assert "| **All** |  | 1/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 1.00 |" in lines
    assert "- voice `a` run 1, length (3 sentences): It rains." in lines


def test_the_markdown_says_when_nothing_failed() -> None:
    replies = [_reply("a", "It rains.")]
    summary = register_bench.summarize("chat", replies)

    text = register_bench.markdown(router_bench.Report("m", "d", 1), [summary], replies)

    assert text.splitlines()[-1] == "- none"


def test_a_long_failing_reply_is_shortened_in_the_list_but_whole_in_the_json(
    tmp_path: Path,
) -> None:
    long = "word " * 200
    replies = [_reply("a", long, length="long")]
    summary = register_bench.summarize("voice", replies)
    report = router_bench.Report("a/b model", "2026-12-01", 1)

    text = register_bench.markdown(report, [summary], replies)
    path = register_bench.write_results(tmp_path / "out", report, summary, replies)

    assert "..." in text.splitlines()[-1]
    assert path.name == "a-b-model-register-voice.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["replies"][0]["text"] == long
    assert data["replies"][0]["failures"] == {"length": "long"}
    assert data["summary"]["passed"]["length"] == 0


def test_a_sample_is_chosen_with_a_seed_and_holds_only_answered_replies(tmp_path: Path) -> None:
    replies = [_reply(f"c{n}", f"Reply number {n}.\n- a point") for n in range(10)]
    replies.append(_reply("err", "", error="boom"))
    report = router_bench.Report("m", "2026-12-01", 1)

    one = register_bench.write_sample(tmp_path / "one", report, replies, 3, seed=7)
    two = register_bench.write_sample(tmp_path / "two", report, replies, 3, seed=7)
    other = register_bench.write_sample(tmp_path / "three", report, replies, 3, seed=8)

    text = one.read_text(encoding="utf-8")
    assert text == two.read_text(encoding="utf-8")
    assert text != other.read_text(encoding="utf-8")
    assert text.count("\nRequest: ") == 3
    assert "err" not in text.replace("Reply", "")
    assert "> - a point" in text
    assert "3 of 10 replies" in text


def test_a_sample_larger_than_the_replies_holds_them_all(tmp_path: Path) -> None:
    report = router_bench.Report("m", "d", 1)

    path = register_bench.write_sample(tmp_path, report, [_reply("a", "Hi.")], 50, seed=0)

    assert path.read_text(encoding="utf-8").count("\nRequest: ") == 1


# --- the command --------------------------------------------------------------------------


def _answers(
    model: ChatModel,
) -> Callable[[str, str, str, float], tuple[ChatModel, ModelStatus]]:
    def connect(
        _url: str, _key: str, _model: str, _timeout: float
    ) -> tuple[ChatModel, ModelStatus]:
        return model, ModelStatus(reachable=True, latency_ms=1, state="loaded", name="Fake")

    return connect


def _argv(tmp_path: Path, *extra: str) -> list[str]:
    keys = tmp_path / "key"
    write_private(keys, "STRATA_API_KEY=secret\n")
    return [
        "--base-url",
        "http://127.0.0.1:1/v1",
        "--key-file",
        str(keys),
        "--out",
        str(tmp_path / "out"),
        *extra,
    ]


@pytest.mark.usefixtures("needs_agent")
def test_main_runs_the_chosen_cases_writes_json_the_sample_and_prints_the_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the first answer is the warm-up request
    model = ScriptedModel([_say("Canberra."), _say("Sure, Canberra."), _say("Canberra.")])
    argv = _argv(
        tmp_path, "--only", "fact_capital", "--channel", "voice", "--runs", "2", "--sample", "1"
    )

    status = register_bench.main(
        argv,
        connector=_answers(model),
        clock=Clock(),
        today=lambda: "2026-12-01",
    )

    seen = capsys.readouterr()
    assert status == 0
    assert "Register benchmark of Fake, 2026-12-01: 1 requests, 2 runs each" in seen.out
    assert "| `fact_capital` | fact | 2/2 | 1/2 |" in seen.out
    assert "opener" in seen.out.split("Failures:")[1]
    assert "secret" not in seen.out + seen.err
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        "Fake-register-sample.md",
        "Fake-register-voice.json",
    ]
    assert f"sample: {tmp_path / 'out' / 'Fake-register-sample.md'}" in seen.out


@pytest.mark.usefixtures("needs_agent")
def test_main_samples_at_the_temperature_of_the_config_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # #159: the endpoint came from the shipped defaults, so `--config` never set the temperature.
    settings = tmp_path / "config.toml"
    settings.write_text("[model]\ntemperature = 0.3\n", encoding="utf-8")
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})
        bodies.append(json.loads(request.content))
        events = [
            {"choices": [{"index": 0, "delta": {"content": "Canberra."}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        text = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, content=text, headers={"content-type": "text/event-stream"})

    def connector(url: str, key: str, model: str, timeout: float) -> tuple[ChatModel, ModelStatus]:
        return router_bench.connect(url, key, model, timeout, httpx.MockTransport(handler))

    argv = _argv(
        tmp_path, "--config", str(settings), "--only", "fact_capital", "--channel", "voice",
        "--runs", "1",
    )  # fmt: skip

    assert register_bench.main(argv, connector=connector, clock=Clock()) == 0
    assert bodies
    assert {body["temperature"] for body in bodies} == {0.3}
    assert "temperature 0.3" in capsys.readouterr().out


@pytest.mark.usefixtures("needs_agent")
def test_main_exits_3_when_a_request_failed(tmp_path: Path) -> None:
    model = ScriptedModel([], error=RuntimeError("boom"))
    argv = _argv(tmp_path, "--only", "fact_capital", "--channel", "chat")

    assert (
        register_bench.main(argv, connector=_answers(model), clock=Clock())
        == register_bench.EXIT_ERRORS
    )


def test_main_refuses_a_choice_that_matches_no_case(tmp_path: Path) -> None:
    argv = _argv(tmp_path, "--only", "no-such-case")

    status = register_bench.main(argv, connector=_answers(ScriptedModel([])))

    assert status == register_bench.EXIT_REFUSED
    assert not (tmp_path / "out").exists()


def test_main_refuses_when_the_server_is_not_there(tmp_path: Path) -> None:
    def down(_url: str, _key: str, _model: str, _timeout: float) -> tuple[ChatModel, ModelStatus]:
        msg = "no answer from the model server (unreachable)"
        raise router_bench.UnavailableError(msg)

    assert register_bench.main(_argv(tmp_path), connector=down) == register_bench.EXIT_REFUSED


def test_main_refuses_a_key_file_without_a_key(tmp_path: Path) -> None:
    keys = tmp_path / "key"
    write_private(keys, "OTHER=1\n")
    argv = ["--base-url", "http://127.0.0.1:1/v1", "--key-file", str(keys), "--out", "x"]

    status = register_bench.main(argv, connector=_answers(ScriptedModel([])))

    assert status == register_bench.EXIT_REFUSED


def test_main_needs_a_server_a_key_and_a_folder_unless_it_reads_a_log() -> None:
    with pytest.raises(SystemExit) as raised:
        register_bench.main(["--base-url", "http://127.0.0.1:1/v1"])

    assert raised.value.code == register_bench.EXIT_REFUSED


# --- the baseline -------------------------------------------------------------------------


def _line(event: str, via: str, **fields: object) -> str:
    return json.dumps({"ts": "2026-12-01T00:00:00Z", "event": event, "via": via, **fields})


def _log(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "audit.jsonl"
    path.write_text("\n".join([*lines, "not json", ""]), encoding="utf-8")
    return path


def test_the_audit_log_is_read_by_channel_with_what_the_guard_dropped(tmp_path: Path) -> None:
    path = _log(
        tmp_path,
        [
            _line("reply_trimmed", "voice", lead="Sure,", offer=""),
            _line("reply", "voice", text="It is Canberra.", seconds=1.0),
            _line("reply", "voice", text="Plain words."),
            _line("reply", "chat", text="**Canberra**."),
            _line("reply", "ask", text="Elsewhere."),
            _line("tool_call", "voice", name="weather"),
            _line("reply", "voice", text=42),
        ],
    )

    replies, other = register_bench.read_audit(path)

    assert [(r.text, r.dropped_lead) for r in replies["voice"]] == [
        ("It is Canberra.", "Sure,"),
        ("Plain words.", ""),
    ]
    assert [r.text for r in replies["chat"]] == ["**Canberra**."]
    assert other == 1


def test_only_the_newest_replies_are_read(tmp_path: Path) -> None:
    path = _log(tmp_path, [_line("reply", "chat", text=f"Reply {n}.") for n in range(5)])

    replies, _ = register_bench.read_audit(path, last=2)

    assert [r.text for r in replies["chat"]] == ["Reply 3.", "Reply 4."]


def test_a_guard_event_belongs_to_the_next_reply_of_its_own_source(tmp_path: Path) -> None:
    path = _log(
        tmp_path,
        [
            _line("reply_trimmed", "voice", lead="", offer="Anything else?"),
            _line("reply", "chat", text="Chat words."),
            _line("reply", "voice", text="Voice words."),
        ],
    )

    replies, _ = register_bench.read_audit(path)

    assert not replies["chat"][0].dropped_offer
    assert replies["voice"][0].dropped_offer == "Anything else?"


def test_the_baseline_prints_counts_and_never_a_reply(tmp_path: Path) -> None:
    secret = "Zebracorn"
    path = _log(
        tmp_path,
        [
            _line("reply_trimmed", "voice", lead="Sure,", offer="Hope that helps!"),
            _line("reply", "voice", text=f"{secret} is at ~/Documents/{secret}.txt."),
            _line("reply", "voice", text="Let me check."),
            _line("reply", "voice", text="Use `spotify_play` for **that**."),
            _line("reply", "chat", text="It is **Canberra**. Anything else?"),
        ],
    )

    replies, other = register_bench.read_audit(path)
    text = "\n".join(register_bench.baseline_lines(replies, other))

    assert secret not in text
    assert "Baseline over 4 recent replies (0 from other sources not read)." in text
    assert (
        "voice: 3 replies; stock opener 1, closing offer 1, opener dropped by the guard 1,"
        " offer dropped by the guard 1, preamble first sentence 1, empty 0, markdown 1,"
        " path or address 1, tool name 1" in text
    )
    assert "chat: 1 replies; stock opener 0, closing offer 1" in text
    assert "characters p50 / p90 / max" in text
    assert "~/Documents" not in text


def test_the_baseline_says_when_a_channel_has_no_replies() -> None:
    lines = register_bench.baseline_lines({"voice": [LoggedReply("voice", "Hi.", "", "")]})

    assert "chat: no replies" in lines


def test_main_prints_the_baseline_without_a_server_or_a_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _log(tmp_path, [_line("reply", "voice", text="Hello there.")])

    status = register_bench.main(["--baseline-audit", str(path)])

    assert status == 0
    assert "Baseline over 1 recent replies" in capsys.readouterr().out


def test_main_refuses_an_audit_log_it_cannot_read(tmp_path: Path) -> None:
    assert (
        register_bench.main(["--baseline-audit", str(tmp_path / "none")])
        == register_bench.EXIT_REFUSED
    )

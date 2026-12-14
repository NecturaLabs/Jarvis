"""Jarvis's thinking efforts routed to the ones the served model takes (#158)."""

import json
from pathlib import Path

import httpx
import pytest
from strata_fixture import engine_run_config

from jarvis import efforts
from jarvis.config import EFFORTS, Config, ModelConfig, StrataConfig
from jarvis.efforts import CLASSIC, Routing
from jarvis.model import StrataModel, Thinking
from jarvis_host import services as host_services
from jarvis_host.cli import doctor

# A template that checks the effort against its own words, as Qwen4's does.
FOUR_WORDS = (
    "{%- if reasoning_effort is not none and reasoning_effort not in "
    "('xhigh', 'high', 'low', 'off') -%}{{ raise_exception('bad effort') }}{%- endif -%}"
)
QWEN4_LIKE = Routing(("low", "high", "xhigh"))


def _config(tmp_path: Path, template: str | None = None, *, json_file: bool = False) -> Config:
    run_config = engine_run_config(tmp_path)
    tokenizer = Path(json.loads(run_config.read_text(encoding="utf-8"))["tokenizer"])
    tokenizer.mkdir(parents=True, exist_ok=True)
    if template is not None and json_file:
        (tokenizer / "tokenizer_config.json").write_text(
            json.dumps({"chat_template": template}), encoding="utf-8"
        )
    elif template is not None:
        (tokenizer / "chat_template.jinja").write_text(template, encoding="utf-8")
    return Config(strata=StrataConfig(run_config=run_config, vram_reserve_mib=12000))


def test_a_template_that_names_its_efforts_gives_its_thinking_ones_least_first() -> None:
    assert efforts.template_efforts(FOUR_WORDS) == ("low", "high", "xhigh")


@pytest.mark.parametrize(
    "template",
    [
        "",
        "{{ messages }}",
        "{% if enable_thinking %}<think>{% endif %}",
        "{% if reasoning_effort in ('off', 'turbo') %}{% endif %}",  # no thinking word known
    ],
)
def test_a_template_that_names_no_thinking_effort_gives_none(template: str) -> None:
    assert efforts.template_efforts(template) is None


@pytest.mark.parametrize(("level", "sent"), [("low", "low"), ("medium", "high"), ("high", "xhigh")])
def test_on_such_a_model_each_of_jarviss_efforts_is_a_distinct_one_of_its_own(
    level: str, sent: str
) -> None:
    assert QWEN4_LIKE.route(level) == sent


def test_a_model_with_the_same_three_efforts_gets_jarviss_words_as_they_are() -> None:
    assert CLASSIC.table() == {"low": "low", "medium": "medium", "high": "high"}
    assert Routing(("low", "medium", "high")) == CLASSIC


@pytest.mark.parametrize(
    ("words", "table"),
    [
        (("low", "high"), {"low": "low", "medium": "high", "high": "high"}),
        (("high",), {"low": "high", "medium": "high", "high": "high"}),
        (
            ("minimal", "low", "medium", "high", "xhigh"),
            {"low": "minimal", "medium": "medium", "high": "xhigh"},
        ),
    ],
)
def test_other_scales_spread_jarviss_efforts_from_the_least_to_the_most(
    words: tuple[str, ...], table: dict[str, str]
) -> None:
    assert Routing(words).table() == table


def test_a_word_that_is_not_a_thinking_effort_is_sent_as_it_is() -> None:
    assert QWEN4_LIKE.route("none") == "none"


def test_the_routing_comes_from_the_run_configs_template(tmp_path: Path) -> None:
    assert host_services.routing_of(_config(tmp_path, FOUR_WORDS)) == QWEN4_LIKE


def test_a_template_in_the_tokenizer_config_is_read_too(tmp_path: Path) -> None:
    assert host_services.routing_of(_config(tmp_path, FOUR_WORDS, json_file=True)) == QWEN4_LIKE


def test_a_model_whose_template_names_no_efforts_gets_jarviss_words(tmp_path: Path) -> None:
    assert host_services.routing_of(_config(tmp_path, "{{ messages }}")) == CLASSIC
    assert host_services.routing_of(_config(tmp_path / "bare")) == CLASSIC  # no template file


def test_without_a_usable_run_config_jarviss_words_are_sent(tmp_path: Path) -> None:
    assert host_services.routing_of(Config()) == CLASSIC  # run_config unset
    remote = StrataConfig(mode="remote", url="https://10.0.0.2:8080")
    assert host_services.routing_of(Config(strata=remote)) == CLASSIC
    missing = Config(strata=StrataConfig(run_config=tmp_path / "gone.json"))
    assert host_services.routing_of(missing) == CLASSIC


def test_a_remote_mode_config_naming_a_run_config_here_reads_it(tmp_path: Path) -> None:
    """The web chat's worker reaches the local Strata as a remote one, for its pictures."""
    cfg = _config(tmp_path, FOUR_WORDS)
    worker = cfg.model_copy(
        update={"strata": cfg.strata.model_copy(update={"mode": "remote", "remote_pictures": True})}
    )

    assert host_services.routing_of(worker) == QWEN4_LIKE


def test_a_changed_template_is_read_again(tmp_path: Path) -> None:
    cfg = _config(tmp_path, FOUR_WORDS)
    assert host_services.routing_of(cfg) == QWEN4_LIKE
    next(tmp_path.rglob("chat_template.jinja")).write_text("{{ messages }} more", encoding="utf-8")

    assert host_services.routing_of(cfg) == CLASSIC


def _sent_effort(client: StrataModel, thinking: Thinking | None) -> tuple[str, dict[str, object]]:
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        reply = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        return httpx.Response(200, json=reply)

    client = StrataModel(
        client.config,
        "key",
        transport=httpx.MockTransport(answer),
        efforts=client.efforts,
        efforts_of=client.efforts_of,
    )
    client.chat([{"role": "user", "content": "hi"}], [], thinking=thinking)
    body = bodies[-1]
    return str(body["reasoning_effort"]), body


def test_the_client_sends_the_models_effort_for_jarviss() -> None:
    client = StrataModel(ModelConfig(base_url="http://127.0.0.1:8080"), "key", efforts=QWEN4_LIKE)

    sent, body = _sent_effort(client, Thinking("medium", 512))

    assert sent == "high"
    assert body["reasoning_budget_tokens"] == 512
    assert _sent_effort(client, Thinking("high", 512))[0] == "xhigh"


def test_no_thinking_is_still_sent_as_none_with_thinking_off() -> None:
    client = StrataModel(ModelConfig(base_url="http://127.0.0.1:8080"), "key", efforts=QWEN4_LIKE)

    sent, body = _sent_effort(client, None)

    assert sent == "none"
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_a_client_that_follows_the_mode_asks_for_the_routing_each_call() -> None:
    now = [CLASSIC]
    client = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:8080"), "key", efforts_of=lambda: now[0]
    )

    assert _sent_effort(client, Thinking("high", 64))[0] == "high"
    now[0] = QWEN4_LIKE
    assert _sent_effort(client, Thinking("high", 64))[0] == "xhigh"


def test_doctor_says_how_jarviss_efforts_run_on_a_model_with_its_own(tmp_path: Path) -> None:
    notes = doctor.effort_notes(_config(tmp_path, FOUR_WORDS))

    normal = next(note for note in notes if "the normal mode" in note)
    assert "low, medium and high run as its low, high and xhigh" in normal


def test_doctor_says_nothing_when_the_model_takes_jarviss_words(tmp_path: Path) -> None:
    assert doctor.effort_notes(_config(tmp_path, "{{ messages }}")) == []


def test_the_owner_picks_from_jarviss_own_words_whatever_the_model() -> None:
    assert ("none", *efforts.LEVELS) == EFFORTS
    assert efforts.LEVELS == ("low", "medium", "high")

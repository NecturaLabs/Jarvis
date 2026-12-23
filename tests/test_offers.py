"""Who is offered which tool, and in which order, as `contracts/operations/` has it."""

import pytest

from jarvis import offers, operationdata
from jarvis_host import app

FRONTS = {"voice", "ask", "speech-test", "acp", "web"}


def test_every_operation_has_a_place_in_the_order() -> None:
    order = operationdata.INDEX["order"]
    assert sorted(order) == sorted(operationdata.NAMES)
    assert order[-1] == "no_action"


def test_rules_name_only_fronts_channels_and_flags_there_are() -> None:
    assert set(offers.FRONTS) == FRONTS
    assert set(offers.FRONTS.values()) == {"voice", "chat"}
    used = set[str]()
    for name, rule in offers.RULES.items():
        assert {*rule.only_to, *rule.not_to} <= FRONTS, name
        assert rule.channel in {"", "voice", "chat"}, name
        used |= rule.when
    assert used == offers.FLAGS


def test_a_rule_with_an_unknown_word_is_noticed() -> None:
    known = {"channel", "only_to", "not_to", "when", "always"}
    for group in operationdata.GROUPS.values():
        for raw in (group, *group["operations"].values()):
            assert raw.get("offered", {}).keys() <= known


@pytest.mark.parametrize(
    ("front", "has", "lacks"),
    [
        (
            "voice",
            {"sing", "stay_quiet", "pc_watch", "media_download"},
            {"todo_write", "show_image"},
        ),
        ("ask", {"stay_quiet", "weather"}, {"sing", "media_download", "site_manage"}),
        ("speech-test", {"set_voice"}, {"sing", "media_download"}),
        (
            "acp",
            {"todo_write", "artifact_create", "run_command"},
            {"sing", "show_image", "pc_watch"},
        ),
        ("web", {"site_manage", "create_document", "show_image"}, {"pc_volume", "schedule_add"}),
        (None, {"sing", "media_download"}, {"site_manage", "redact_pdf"}),
    ],
)
def test_each_front_has_what_it_can_use(front: str | None, has: set[str], lacks: set[str]) -> None:
    offered = offers.offer(front, app.channel_of(front))
    assert {name for name in has if name not in offered} == set()
    assert {name for name in lacks if name in offered} == set()


def test_a_flag_that_does_not_hold_takes_its_tools_away() -> None:
    usual = offers.offer("acp", "chat")
    without = offers.offer("acp", "chat", frozenset({"browser", "keeps"}))
    gone = {name for name in operationdata.NAMES if name in usual and name not in without}
    assert gone == {
        "browser_open", "browser_preview", "browser_act", "browser_screenshot", "stop_command"
    }  # fmt: skip
    assert offers.needing({"keeps"}) == {"stop_command"}


def test_tools_come_in_the_contracts_order_and_an_unknown_one_behind_its_neighbour() -> None:
    made = ["no_action", "weather", "extension", "time_now", "sing"]
    kept = offers.offer("ask", "voice").kept((name, name) for name in made)
    assert kept == ["time_now", "weather", "extension", "no_action"]


def test_the_shell_of_the_web_has_a_place_of_its_own() -> None:
    web = offers.offer("web", "chat", frozenset({"coding_shell"}))
    acp = offers.offer("acp", "chat")
    assert web.places["run_command"] < web.places["time_now"]
    assert acp.places["run_command"] > acp.places["time_now"]
    assert "run_command" not in offers.shut_out("web")

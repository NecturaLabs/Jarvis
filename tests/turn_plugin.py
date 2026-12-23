"""Run the tests of Jarvis Web's requests with the turn in Rust, unchanged.

    export JARVIS_ENGINE_PROGRAM=…/jarvis-engine PYTHONPATH=tests
    uv run pytest -p turn_plugin tests/test_webchat_engine_server.py

Each request that a test has an `EngineSandbox` answer is then answered by the program of
`turn_program.py`. The tests that replace or watch a part of Python that Rust does not have are left
out, each with what holds the same in Rust.
"""

import pytest
import turn_program

from jarvis_host.webchat.engine import EngineSandbox

FILTERS = "it breaks or watches Python's own filter program (filter/, turn/checks.rs)"
LIMITS = "it breaks or watches Python's `RequestLimits` (turn/allowed.rs, turn/actions.rs)"
TOOLS = "it watches Python's `HostTools` (work_that_may_have_gone_wrong… in turn/tests.rs)"
ROADS = "it changes what Python's filter knows of a tool (test_webchat_turn_tools.py)"
NETWORK = "it watches Python's own proxy for commands (engine/network.rs)"
SOON = "its stop comes between two lines, which only Python sees at once (turn/tests.rs)"
# By the file, what cannot run so, and why.
PYTHONS_OWN = {
    "test_webchat_engine.py": {
        "test_a_command_contacts_a_site_only_when_it_is_judged_harmless": NETWORK,
        "test_what_the_engine_and_its_tools_do_is_logged_under_the_request_without_its_words": (
            "it reads the log of this process (engine/childlog.rs)"
        ),
    },
    "test_webchat_engine_server.py": {
        "test_a_check_that_fails_is_a_no": LIMITS,
        "test_a_check_that_outlives_its_request_writes_nowhere": LIMITS,
        "test_a_judge_that_breaks_gives_no_yes": FILTERS,
        "test_a_tool_the_engine_does_not_have_gets_a_no_and_no_place_in_the_window": LIMITS,
        "test_a_yes_that_comes_with_the_stop_starts_nothing": LIMITS,
        "test_an_action_that_cannot_be_counted_is_a_no": LIMITS,
        "test_an_engine_that_only_says_it_is_there_ends_with_the_requests_time": (
            "it changes the time that Python gives a request (turn/tests.rs has a test of its name)"
        ),
        "test_nothing_begins_once_the_request_was_stopped": SOON,
        "test_nothing_goes_to_the_web_when_it_cannot_be_asked_about": FILTERS,
        "test_only_a_command_that_may_run_is_the_one_whose_hosts_are_judged": NETWORK,
        "test_the_model_is_asked_with_the_servers_settings_only": (
            "it watches the arguments of a function in Python (test_webchat_turn_program.py)"
        ),
        "test_the_owners_switch_holds_from_the_next_look_up": FILTERS,
        "test_what_a_search_listed_stays_after_a_call_that_was_refused": ROADS,
        "test_what_an_allowed_search_listed_is_free_in_the_same_request_too": ROADS,
        "test_words_the_user_adds_are_judged_too": NETWORK,
        "test_work_that_may_have_gone_wrong_is_not_told_as_complete": TOOLS,
    },
}


def pytest_configure() -> None:
    """Put the program in the place of Python's turn."""
    EngineSandbox.reply = turn_program.reply


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Leave out what cannot run so.

    Raises:
        UsageError: a whole file does not have a test that is named here.
    """
    whole = {arg.rpartition("/")[2] for arg in config.args if "::" not in arg}
    for file, named in PYTHONS_OWN.items():
        there = [item for item in items if item.path.name == file]
        found = {getattr(item, "originalname", item.name) for item in there}
        if file in whole and (gone := named.keys() - found):
            msg = f"{file} does not have {', '.join(sorted(gone))}"
            raise pytest.UsageError(msg)
        for item in there:
            if (why := named.get(getattr(item, "originalname", item.name))) is not None:
                item.add_marker(pytest.mark.skip(reason=why))

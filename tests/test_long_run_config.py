"""The budgets of a long run (owner, 2026-12-09): time is the ceiling on the written channel.

Coding mode in the chat and a thorough research request in the chat may run up to 4 h; the spoken
channel keeps its short limits. A guard against a run that goes nowhere replaces the step, call and
look-up caps (`no_progress_calls`).
"""

from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from jarvis import offers
from jarvis.agent import Limits
from jarvis.agent.constants import LONG_RUN_CEILING
from jarvis.config import AgentConfig, ChatConfig, CodingChatConfig, CodingVoiceConfig, Config
from jarvis_host import app
from jarvis_host import modes as mode_state

if TYPE_CHECKING:
    from pathlib import Path

FOUR_HOURS = 14400.0
DAY = 86400.0


def test_coding_mode_in_the_chat_may_run_four_hours_with_no_step_or_call_ceiling_before_it() -> (
    None
):
    coding = Config().coding.chat

    assert coding.max_seconds == FOUR_HOURS
    assert coding.max_steps is not None
    assert coding.max_tool_calls is not None
    assert coding.max_steps >= 5000  # far more calls than four hours of work make
    assert coding.max_tool_calls >= 5000
    assert CodingChatConfig(max_seconds=DAY).max_seconds == DAY
    with pytest.raises(ValidationError):
        CodingChatConfig(max_seconds=DAY + 1)


def test_a_thorough_written_request_may_run_four_hours_and_look_up_without_a_cap() -> None:
    chat = Config().chat

    assert chat.thorough_seconds == FOUR_HOURS
    assert chat.thorough_lookups == 0
    assert ChatConfig(thorough_seconds=DAY).thorough_seconds == DAY
    with pytest.raises(ValidationError):
        ChatConfig(thorough_seconds=DAY + 1)


def test_the_spoken_channel_keeps_its_short_limits() -> None:
    config = Config()

    assert config.agent.thorough_seconds == pytest.approx(300.0)
    assert config.agent.thorough_lookups == 15
    assert config.agent.max_seconds == pytest.approx(90.0)
    assert config.coding.voice.max_seconds == pytest.approx(300.0)
    assert config.coding.voice.max_steps == 20
    with pytest.raises(ValidationError):
        AgentConfig(thorough_seconds=3601)  # speech is never allowed hours


def test_the_no_progress_guard_has_a_setting_with_bounds() -> None:
    assert Config().chat.no_progress_calls == 12
    assert Config().agent.no_progress_calls == 12
    assert ChatConfig(no_progress_calls=3).no_progress_calls == 3
    assert CodingChatConfig().no_progress_calls is None  # unset: `[chat]`'s
    assert CodingVoiceConfig().no_progress_calls is None
    for bad in (2, 201):
        with pytest.raises(ValidationError):
            ChatConfig(no_progress_calls=bad)


def test_coding_mode_lays_its_guard_over_the_chat_s_when_set() -> None:
    config = Config(coding={"chat": {"no_progress_calls": 30}})

    chat = mode_state.effective(config, "coding").chat

    assert chat.no_progress_calls == 30
    assert mode_state.effective(Config(), "coding").chat.no_progress_calls == 12


def test_limits_carry_the_guard_and_time_alone_ends_a_thorough_written_request() -> None:
    written = Limits.of(Config().chat, 49152)
    spoken = Limits.of(Config().agent, 49152)

    assert written.no_progress_calls == 12
    assert written.thorough_seconds == FOUR_HOURS
    assert written.deeper == LONG_RUN_CEILING  # no look-up cap: steps and calls cannot end it
    assert spoken.deeper == 10  # 15 look-ups for a thorough one, 5 for a quick one: 10 more


def test_a_limit_that_names_a_look_up_cap_still_adds_only_as_many_steps_as_look_ups() -> None:
    limits = Limits.of(AgentConfig(max_lookups=2, thorough_lookups=6, thorough_seconds=300), 24576)

    assert limits.deeper == 4


@pytest.mark.parametrize("via", ["acp", "web"])
def test_the_todo_list_is_offered_to_every_written_front_end(via: str, tmp_path: Path) -> None:
    del tmp_path
    config: Any = Config()

    registry = app.offered_registry(
        config, [], "chat", coding=False, via=via, can_switch=False, voice_running=lambda: False
    )

    assert registry.get("todo_write") is not None
    assert "todo_write" in offers.offer("web", "chat")


def test_the_voice_still_has_no_todo_list() -> None:
    config: Any = Config()

    registry = app.offered_registry(
        config, [], "voice", coding=False, via=None, can_switch=False, voice_running=lambda: True
    )

    assert registry.get("todo_write") is None


def _web_prompt(*, coding: bool) -> str:
    config: Any = Config()
    registry = app.offered_registry(
        config, [], "chat", coding=coding, via="web", can_switch=False, voice_running=lambda: False
    )
    return app.system_prompt(config, "chat", coding=coding, registry=registry, via="web")


def test_the_web_coding_prompt_asks_for_a_todo_list_kept_current() -> None:
    prompt = _web_prompt(coding=True)

    assert "todo_write" in prompt
    assert "list current" in prompt  # coding mode names how it keeps the list


def test_the_web_research_prompt_asks_for_a_todo_list_on_long_work() -> None:
    prompt = _web_prompt(coding=False)

    assert "todo_write" in prompt
    assert "or long research: keep a todo list with todo_write" in prompt

"""Switching tools on and off (`jarvis_host.toolswitch`)."""

import functools
from typing import TYPE_CHECKING

from jarvis import offers
from jarvis.config import BoundariesConfig, Config, OpClassName, SpotifyConfig
from jarvis.policy import OpClass
from jarvis_host import app
from jarvis_host.app import spotify_operations
from jarvis_host.pc import coding_shell
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.toolswitch import ToolSetting, tool_settings, with_class

if TYPE_CHECKING:
    import pytest


def _config(**classes: OpClassName) -> Config:
    return Config(
        spotify=SpotifyConfig(client_id="id"), boundaries=BoundariesConfig(classes=classes)
    )


def _setting(config: Config, name: str) -> ToolSetting:
    return next(s for s in tool_settings(config, spotify_operations(config)) if s.name == name)


def test_every_tool_is_listed_but_how_jarvis_answers() -> None:
    config = _config()
    names = [s.name for s in tool_settings(config, spotify_operations(config))]

    assert {"web_search", "reddit_search", "spotify_play", "stop_process", "show_image"} <= set(
        names
    )
    assert not set(names) & offers.ALWAYS
    assert names == sorted(names)


def test_every_tool_is_on_or_off(  # Changed on purpose (owner, 2026-12-02): nothing asks first.
) -> None:
    config = _config()

    assert {s.choices for s in tool_settings(config, spotify_operations(config))} == {
        (OpClass.SAFE, OpClass.DENY)
    }


def test_the_setting_shown_is_the_one_in_the_config() -> None:
    setting = _setting(_config(reddit_search="deny"), "reddit_search")

    assert setting.state is OpClass.DENY
    assert setting.shipped is OpClass.SAFE
    assert setting.label == "off"


def test_setting_a_tool_writes_its_class_and_its_shipped_class_as_no_entry() -> None:
    config = _config()
    setting = _setting(config, "weather")

    off = with_class(config, setting, OpClass.DENY)
    back = with_class(off, _setting(off, "weather"), OpClass.SAFE)

    assert off.boundaries.classes == {"weather": "deny"}
    assert back.boundaries.classes == {}


def test_the_next_setting_and_the_one_before_turn_a_tool_over() -> None:
    config = _config()
    web = _setting(config, "web_search")

    assert web.following() is OpClass.DENY
    assert web.preceding() is OpClass.DENY
    off = _setting(with_class(config, web, OpClass.DENY), "web_search")
    assert off.following() is OpClass.SAFE
    assert off.label == "off"


def test_a_coding_only_tool_is_known_to_class_overrides_and_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `run_command` is offered only in coding mode, yet `boundaries.classes` may name it: an
    # unknown name refuses to start Jarvis, and the tools list is where its class is changed.
    monkeypatch.setattr(
        coding_shell, "CodingShell", functools.partial(CodingShell, bwrap="/bin/true")
    )
    config = _config(run_command="deny")

    assert app.unknown_overrides(config, []) == []
    setting = _setting(config, "run_command")
    assert setting.state is OpClass.DENY
    assert setting.shipped is OpClass.SAFE


def test_a_class_override_for_a_coding_only_tool_is_known_without_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coding_shell, "CodingShell", functools.partial(CodingShell, bwrap="/nonexistent")
    )

    assert app.unknown_overrides(_config(run_command="deny"), []) == []

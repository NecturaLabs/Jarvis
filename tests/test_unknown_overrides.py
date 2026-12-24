"""A class may be set for a tool that only coding mode offers (`[boundaries] classes`)."""

import functools
from typing import TYPE_CHECKING

from jarvis.config import BoundariesConfig, Config, OpClassName, SpotifyConfig
from jarvis_host import voicesetup
from jarvis_host.pc import coding_shell
from jarvis_host.pc.coding_shell import CodingShell

if TYPE_CHECKING:
    import pytest


def _config(**classes: OpClassName) -> Config:
    return Config(
        spotify=SpotifyConfig(client_id="id"), boundaries=BoundariesConfig(classes=classes)
    )


def test_a_coding_only_tool_is_known_to_class_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `run_command` is offered only in coding mode, yet `boundaries.classes` may name it: an
    # unknown name refuses to start Jarvis.
    monkeypatch.setattr(
        coding_shell, "CodingShell", functools.partial(CodingShell, bwrap="/bin/true")
    )
    config = _config(run_command="deny")

    assert voicesetup.unknown_overrides(config) == []


def test_a_class_override_for_a_coding_only_tool_is_known_without_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coding_shell, "CodingShell", functools.partial(CodingShell, bwrap="/nonexistent")
    )

    assert voicesetup.unknown_overrides(_config(run_command="deny")) == []


def test_a_class_may_name_what_the_settings_leave_out() -> None:
    """The program that answers takes the same names (`host-rs/agent/tests/start.rs`)."""
    config = _config(
        pc_shell="deny",
        open_app="deny",
        search_transcripts="deny",
        read_jarvis_file="deny",
        artifact_create="deny",
    )

    assert voicesetup.unknown_overrides(config) == []
    assert voicesetup.unknown_overrides(_config(odd="deny")) == ["odd"]

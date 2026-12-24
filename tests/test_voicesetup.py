"""How the voice service is put together: which tools of its own it has, and what it refuses.

Nothing is started: the program that answers begins with its first request.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

import pytest
from strata_key import make_key

from jarvis import paths
from jarvis.config import BoundariesConfig, Config, OpClassName, PrivacyConfig, StrataConfig
from jarvis_host import voiceagent, voicesetup
from jarvis_host.modelclient import SetupError
from jarvis_host.recording import OutputRecorder
from jarvis_host.voiceagent import VoiceAgent
from jarvis_host.voices import VoiceControl
from jarvis_host.voicesetup import Parts

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.audit import AuditLog
    from jarvis.operations import Registry

OWN = [  # `TOOLS` in host-rs/agent/src/groups/service.rs
    "pc_watch",
    "pc_watch_stop",
    "pc_watches",
    "set_voice",
    "sing",
    "voice_record",
]


class Service:
    """A voice service in a folder of its own."""

    def __init__(self, folder: Path) -> None:
        """Keep its recordings in `folder`."""
        super().__init__()
        self.parts = Parts(
            OutputRecorder(folder, on_saved=lambda _path: None),
            VoiceControl("jarvis", lambda _chosen: None),
        )

    def build(self, config: Config) -> voiceagent.Service:
        """Put it together, and return what its agent is told of it."""
        told: list[voiceagent.Service] = []

        def agent(path: Path, audit: AuditLog, service: voiceagent.Service) -> VoiceAgent:
            told.append(service)
            return VoiceAgent(path, audit, service)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(voiceagent, "VoiceAgent", agent)
            voicesetup.build(config, self.parts)
        return told[0]


@pytest.fixture
def service(tmp_path: Path) -> Service:
    """A voice service that is not put together yet."""
    return Service(tmp_path)


def _config(classes: dict[str, OpClassName] | None = None) -> Config:
    make_key()
    return Config(boundaries=BoundariesConfig(classes=classes or {}))


def _told(told: voiceagent.Service) -> tuple[Registry, dict[str, Any]]:
    """Return the tools that the program may ask for, and what it is told of the voice."""
    voice = told.about["voice"]
    assert isinstance(voice, dict)
    return told.tools(), voice


def _offered(tools: Registry) -> list[str]:
    ops = [op for name in tools.names() if (op := tools.get(name)) is not None]
    return sorted(op.name for op in ops if op.offered is None or op.offered())


def test_the_service_has_its_own_tools_and_no_other(service: Service) -> None:
    tools, voice = _told(service.build(_config()))

    assert _offered(tools) == OWN
    assert voice == {
        "records": True,
        "speaks": True,
        "watches": True,
    }


@pytest.mark.parametrize("name", OWN)
def test_a_tool_that_is_switched_off_is_not_there(service: Service, name: str) -> None:
    """Else a program that asked for it all the same would have it done."""
    tools, _voice = _told(service.build(_config({name: "deny"})))

    assert tools.get(name) is None
    assert _offered(tools) == [one for one in OWN if one != name]


@pytest.mark.parametrize(
    ("classes", "why"),
    [({"odd": "deny"}, "names no operation: odd"), ({"no_action": "deny"}, "switches off no_act")],
)
def test_a_class_that_cannot_be_keeps_the_service_from_starting(
    service: Service, classes: dict[str, OpClassName], why: str
) -> None:
    with pytest.raises(SetupError, match=why):
        service.build(_config(classes))


def test_a_computer_that_only_serves_the_model_has_no_voice(service: Service) -> None:
    with pytest.raises(SetupError, match="only serves the model"):
        service.build(Config(strata=StrataConfig(mode="backend")))


@pytest.mark.parametrize(("days", "stays"), [(30, False), (0, True)])
def test_starting_deletes_only_what_is_older_than_the_days_kept(days: int, *, stays: bool) -> None:
    make_key()
    folder = paths.recordings_dir()
    folder.mkdir(parents=True)
    old, recent = folder / "output-1.wav", folder / "output-2.wav"
    for path, age_days in ((old, 31), (recent, 29)):
        path.write_bytes(b"RIFF")
        then = time.time() - age_days * 86400
        os.utime(path, (then, then))
    config = Config(privacy=PrivacyConfig(keep_days=days))
    parts = Parts(OutputRecorder(folder), VoiceControl(config.audio.voice))

    voicesetup.build(config, parts)

    assert old.exists() is stays
    assert recent.exists()

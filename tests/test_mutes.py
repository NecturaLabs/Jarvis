"""The owner's mutes (`jarvis.mutes`): kept across restarts, one input at a time."""

import json
import logging
from typing import TYPE_CHECKING

import pytest

from jarvis import mutes
from jarvis.mutes import MuteError, Mutes, PcMute, Saved

if TYPE_CHECKING:
    from pathlib import Path


class Mic:
    """The microphone's mute as `PausableMic` answers it."""

    def __init__(self) -> None:
        super().__init__()
        self.muted = False

    def mute(self) -> bool:
        changed, self.muted = not self.muted, True
        return changed

    def unmute(self) -> bool:
        changed, self.muted = self.muted, False
        return changed


class Clock:
    def __init__(self) -> None:
        super().__init__()
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_no_file_is_no_mute() -> None:
    assert mutes.read() == Saved(mic=False, pc=False)


def test_the_mutes_are_kept_privately_for_the_next_start() -> None:
    mutes.save(Saved(mic=True, pc=False))

    assert mutes.read() == Saved(mic=True, pc=False)
    assert mutes.mutes_file().stat().st_mode & 0o077 == 0
    assert json.loads(mutes.mutes_file().read_text()) == {"version": 1, "mic": True, "pc": False}


def test_a_damaged_file_is_no_mute(caplog: pytest.LogCaptureFixture) -> None:
    mutes.mutes_file().parent.mkdir(parents=True, exist_ok=True)
    mutes.mutes_file().write_text("[1, 2]")
    mutes.mutes_file().chmod(0o600)

    with caplog.at_level(logging.WARNING):
        assert mutes.read() == Saved()


def test_a_linked_file_is_not_read_and_mutes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text('{"version": 1, "mic": true, "pc": true}')
    target.chmod(0o600)
    mutes.mutes_file().parent.mkdir(parents=True, exist_ok=True)
    mutes.mutes_file().symlink_to(target)

    assert mutes.read() == Saved()


def test_only_a_true_value_mutes() -> None:
    mutes.mutes_file().parent.mkdir(parents=True, exist_ok=True)
    mutes.mutes_file().write_text('{"version": 1, "mic": "yes", "pc": 1}')
    mutes.mutes_file().chmod(0o600)

    assert mutes.read() == Saved()


def test_a_restart_mutes_again_what_the_owner_had_muted() -> None:
    mutes.save(Saved(mic=True, pc=True))
    mic = Mic()

    pc = mutes.restore(mic, hears_pc=True)

    assert mic.muted
    assert pc.on


def test_a_restart_with_nothing_kept_mutes_nothing() -> None:
    mic = Mic()

    assert not mutes.restore(mic, hears_pc=True).on
    assert not mic.muted


def test_pc_audio_counts_as_heard_since_a_moment_only_when_never_muted_after_it() -> None:
    clock = Clock()
    pc = PcMute(clock=clock)

    assert pc.heard_since(None)
    assert pc.heard_since(0.0)  # never muted since the start
    assert pc.set(on=True)
    assert not pc.set(on=True)
    assert not pc.heard_since(None)
    clock.now = 200.0
    assert pc.set(on=False)
    assert pc.heard_since(None)
    assert pc.heard_since(200.0)
    assert not pc.heard_since(150.0)  # muted for part of that time


def test_a_mute_starts_on_when_kept_so() -> None:
    assert PcMute(on=True).on
    assert not PcMute(on=True).heard_since(None)


def test_each_change_is_kept_with_both_mutes_and_a_repeat_is_not() -> None:
    kept: list[Saved] = []
    mic, pc = Mic(), PcMute()
    muting = Mutes(mic, pc, hears_pc=True, keep=kept.append)

    assert muting.set("mic", on=True)
    assert muting.set("pc", on=True)
    assert not muting.set("pc", on=True)
    assert muting.set("mic", on=False)

    assert kept == [Saved(mic=True), Saved(mic=True, pc=True), Saved(mic=False, pc=True)]
    assert muting.status() == {"mic_muted": False, "pc_muted": True, "hears_pc": True}


def test_pc_audio_jarvis_does_not_listen_to_cannot_be_muted() -> None:
    kept: list[Saved] = []
    pc = PcMute()
    muting = Mutes(Mic(), pc, hears_pc=False, keep=kept.append)

    with pytest.raises(MuteError, match="listen_to_pc"):
        muting.set("pc", on=True)
    assert not pc.on
    assert kept == []


def test_a_mute_that_cannot_be_kept_still_holds(caplog: pytest.LogCaptureFixture) -> None:
    def broken(_saved: Saved) -> None:
        raise OSError("read-only file system")

    mic = Mic()
    muting = Mutes(mic, PcMute(), hears_pc=True, keep=broken)

    with caplog.at_level(logging.WARNING, logger="jarvis.mutes"):
        assert muting.set("mic", on=True)
    assert mic.muted
    assert "could not keep the mutes" in caplog.text

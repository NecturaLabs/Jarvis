"""Nothing is changed on the PC for a request that ended just before (`pc_volume`, `pc_media`,
`pc_power`), and a volume that the sound server did not confirm is uncertain."""

from typing import TYPE_CHECKING, Any

import pytest

from jarvis.operations import OperationStoppedError, UncertainOutcomeError, request_scope
from jarvis_host import audio
from jarvis_host.pc import soundcontrol
from jarvis_host.pc.media import MediaOps
from jarvis_host.pc.power import PowerOps, Ran
from jarvis_host.pc.volume import VolumeOps

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jarvis.operations import Operation


class Pc:
    """Stands in for `wpctl`, `playerctl` and systemd, and keeps what it was told to change."""

    def __init__(self) -> None:
        self.told: list[list[str]] = []

    def control(self, args: Sequence[str]) -> str:
        """Answer a question, or take a change."""
        if args[0] == "get-volume":
            return "Volume: 0.25\n"
        if args[0] == "-l":
            return "vlc\n"
        if args[-1] == "status":
            return "Playing\n"
        self.told.append(list(args))
        return ""

    def launch(self, args: Sequence[str]) -> Ran:
        """Take a power change."""
        self.told.append(list(args))
        return Ran(0, "")

    def operation(self, name: str) -> Operation:
        """Return one of the three tools over this PC."""
        ops = [
            *VolumeOps(self.control).operations(),
            *MediaOps(self.control).operations(),
            *PowerOps(self.launch).operations(),
        ]
        return next(op for op in ops if op.name == name)


CHANGES = pytest.mark.parametrize(
    ("name", "args"),
    [
        ("pc_volume", {"percent": 40}),
        ("pc_volume", {"delta": 10}),
        ("pc_volume", {"mute": True}),
        ("pc_media", {"action": "pause"}),
        ("pc_media", {"action": "next"}),
        ("pc_power", {"action": "restart"}),
        ("pc_power", {"action": "cancel"}),
    ],
)


@CHANGES
def test_nothing_is_changed_for_a_request_that_ended(name: str, args: dict[str, Any]) -> None:
    pc = Pc()
    op = pc.operation(name)
    ended = False

    with request_scope(foreign=False, cancelled=lambda: ended):
        assert op.prepare is not None
        bound = op.prepare(args)
        ended = True
        with pytest.raises(OperationStoppedError, match="was stopped before"):
            op.run(bound)

    assert pc.told == []


@CHANGES
def test_it_is_changed_for_one_that_goes_on(name: str, args: dict[str, Any]) -> None:
    pc = Pc()
    op = pc.operation(name)

    with request_scope(foreign=False):
        assert op.prepare is not None
        op.run(op.prepare(args))

    assert pc.told


@pytest.mark.parametrize("args", [{"percent": 40}, {"mute": True}])
def test_a_volume_that_the_sound_server_did_not_confirm_is_uncertain(
    args: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(_args: Sequence[str]) -> str:
        msg = "the sound server did not answer in time"
        raise audio.ControlTimeoutError(msg)

    monkeypatch.setattr(audio, "wpctl", slow)

    with pytest.raises(UncertainOutcomeError, match="did not answer in time"):
        VolumeOps(soundcontrol.wpctl).run(args)

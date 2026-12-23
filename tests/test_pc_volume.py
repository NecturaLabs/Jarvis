"""`pc_volume` as the model is offered it, and which volume a call is for.

What is read and set is tested with the program (`host-rs/tools-desktop/tests/control.rs`).
"""

from typing import Any

import pytest
from scripted_program import Canned

from jarvis.operations import ArgumentError, Operation, OperationError, Registry, validate_args
from jarvis_host.pc.volume import VolumeOps

SET = {"text": "It is set.", "spoken": "Set.", "acted": True}


def _op(program: Canned) -> Operation:
    (op,) = VolumeOps(program).operations()
    return op


def test_a_step_is_for_the_volume_it_was_bound_to() -> None:
    program = Canned(check_volume={"current": 25, "target": 35}, pc_volume=SET)
    op = _op(program)
    assert op.prepare is not None

    result = op.run(op.prepare(validate_args(op, {"delta": 10})))

    assert (result.spoken, result.acted) == ("Set.", True)
    assert program.told == [("check_volume", {"delta": 10}), ("pc_volume", {"target": 35})]


def test_a_step_that_was_not_bound_is_bound_when_it_runs() -> None:
    program = Canned(check_volume={"current": 25, "target": 35}, pc_volume=SET)

    _op(program).run({"delta": 10})

    assert program.told[-1] == ("pc_volume", {"target": 35})


def test_more_than_one_way_to_change_it_is_refused() -> None:
    program = Canned(pc_volume=SET)

    with pytest.raises(OperationError, match="one of"):
        _op(program).run({"percent": 40, "mute": True})

    assert program.told == []


def test_a_volume_or_a_step_out_of_range_is_the_nearest_one() -> None:
    # Changed on purpose (owner, 2026-12-02): an amount out of range is done at the nearest end,
    # not refused; "volume at 200" sets the most, 100.
    op = _op(Canned())

    for asked, given in ((200, 100), (-5, 0), (101, 100)):
        assert validate_args(op, {"percent": asked}) == {"percent": given}
    for asked, given in ((150, 100), (-150, -100)):
        assert validate_args(op, {"delta": asked}) == {"delta": given}


@pytest.mark.parametrize("args", [{"volume": 3}, {"mute": "yes"}, {"percent": 40.5}])
def test_arguments_out_of_bounds_are_refused(args: dict[str, Any]) -> None:
    with pytest.raises(ArgumentError):
        validate_args(_op(Canned()), args)


def test_the_operation_fits_the_registry() -> None:
    registry = Registry(VolumeOps(Canned()).operations())
    assert [schema["function"]["name"] for schema in registry.tool_schemas()] == ["pc_volume"]


def test_the_description_names_spotifys_own_tools_for_turning_spotify_up_or_down() -> None:
    # With Spotify playing, "louder please" turned up the whole PC (#65): the description named
    # only spotify_set_volume, while turning up needs spotify_change_volume.
    (op,) = VolumeOps(Canned()).operations()

    assert "spotify_change_volume" in op.description
    assert "spotify_set_volume" in op.description


def test_the_description_sends_a_request_that_names_spotify_to_spotifys_tools() -> None:
    # "Volume up to 75 percent on Spotify" changed the PC's volume instead.
    (op,) = VolumeOps(Canned()).operations()

    assert "names Spotify" in op.description
    assert "not Spotify's" in op.description

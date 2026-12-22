"""`wpctl` for `pc_volume`, and `playerctl` for `pc_media`: what went wrong, as the tools say it."""

from typing import TYPE_CHECKING

from jarvis.operations import OperationError, UncertainOutcomeError

if TYPE_CHECKING:
    from collections.abc import Sequence


def wpctl(args: Sequence[str]) -> str:
    """Run `wpctl` for `pc_volume`; a failure is said as an OperationError.

    A change that it did not answer in time may have been made: an UncertainOutcomeError.

    Raises:
        OperationError: the sound server could not be reached or refused the change.
    """
    from jarvis_host import audio  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which a typed request may never need

    try:
        return audio.wpctl(args)
    except audio.ControlTimeoutError as exc:
        kind = UncertainOutcomeError if args[0].startswith("set-") else OperationError
        raise kind(str(exc)) from exc
    except audio.AudioError as exc:
        raise OperationError(str(exc)) from exc


def playerctl(args: Sequence[str]) -> str:
    """Run `playerctl` for `pc_media`; a failure is said as an OperationError.

    Raises:
        UncertainOutcomeError: playerctl did not answer in time, so the command may have run.
        OperationError: no player answered, or playerctl is missing.
    """
    from jarvis_host import audio  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which a typed request may never need

    try:
        return audio.playerctl(args)
    except audio.ControlTimeoutError as exc:
        raise UncertainOutcomeError(str(exc)) from exc
    except audio.AudioError as exc:
        raise OperationError(str(exc)) from exc

"""The tools that only this voice service can do, for the program that answers (`voiceagent`).

The program decides whether a call may run (`host-rs/agent/src/groups/service.rs`). Here it is made
ready and done, inside a request as the program tells of it: whose it is, the owner's words in it
and what came into it from outside. A tool's own rules read that as in a request answered here.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis.jsonutil import obj
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from jarvis.hooks import Hooks
    from jarvis.operations import Operation, Registry, Result, Sound

log = logging.getLogger(__name__)

# The first that fits says how a call failed.
_WAYS: Final = (
    (OperationStoppedError, "stopped"),
    (OperationNudgeError, "nudged"),
    (OperationRefusedError, "refused"),
    (OperationError, "failed"),
    (UncertainOutcomeError, "uncertain"),
)
_NO_SOUND: Final = "nothing can be played here."


@dataclass(slots=True)
class VoiceTools:
    """What the program asks of the tools here, for one request."""

    registry: Callable[[], Registry]  # those of the mode that Jarvis is in now
    hooks: Hooks
    # What calls were bound to: JSON keeps no difference between some values that they compare.
    _bound: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])

    def answer(self, asked: Mapping[str, Any]) -> dict[str, object]:
        """Return what the program is told of one step of a call: what came of it, or why not."""
        steps: dict[object, Callable[[Operation, dict[str, Any]], object]] = {
            "facts": _facts,
            "prepare": self._prepared,
            "run": self._ran,
        }
        try:  # whatever goes wrong, the program waits for an answer
            op = self.registry().get(str(asked["name"]))
            if op is None:
                return _failed("broken", "no such tool")
            if op.offered is not None and not op.offered():  # switched off during the request
                return _failed("refused", "it was switched off.")
            with self._scope(obj(asked["about"])):
                return {"said": steps[asked["step"]](op, obj(asked["args"]))}
        except Exception as exc:
            for kind, how in _WAYS:
                if isinstance(exc, kind):
                    origin = getattr(exc, "origin", Origin.TOOL_STATUS)
                    return _failed(how, str(exc), origin, getattr(exc, "note", ""))
            log.exception("a tool of the voice service failed")
            return _failed("broken", type(exc).__name__)

    def start_of(self, name: str, cut: str) -> dict[str, Any] | None:
        """Return the arguments with which a call that was cut runs after all."""
        try:  # whatever goes wrong, the program waits for an answer
            op = self.registry().get(name)
            return None if op is None or op.cut_args is None else op.cut_args(cut)
        except Exception:
            log.exception("the start of a call could not be read")
            return None

    @contextlib.contextmanager
    def _scope(self, about: Mapping[str, Any]) -> Generator[None]:
        until = time.monotonic() + float(about["time_left"])
        with request_scope(
            foreign=about["foreign"] is not False,
            delegated=about["delegated"] is True,
            scheduled=about["scheduled"] is not False,
            noted=str(about["noted"]),
            words=str(about["words"]),
            said=str(about["said"]),
            pc_overlap=about["pc_overlap"] is not False,
            time_left=lambda: until - time.monotonic(),
            cancelled=self.hooks.cancelled,
            hushed=self.hooks.hushed,
            making_sound=self.hooks.making_sound,
        ) as request:
            for origin in about["outside"]:
                request.saw(str(origin))
            yield

    def _prepared(self, op: Operation, args: dict[str, Any]) -> dict[str, Any]:
        bound = args if op.prepare is None else op.prepare(args)
        self._bound[_key(op, bound)] = bound
        return bound

    def _ran(self, op: Operation, args: dict[str, Any]) -> dict[str, object]:
        result = op.run(self._bound.pop(_key(op, args), args))
        if result.sound is not None:
            self._play(result.sound)
        return _told(result)

    def _play(self, sound: Sound) -> None:
        if self.hooks.play is None:
            raise OperationError(_NO_SOUND)
        if not self.hooks.cancelled():
            self.hooks.play(sound)


def _key(op: Operation, args: Mapping[str, Any]) -> str:
    return f"{op.name} {json.dumps(args, sort_keys=True)}"


def _facts(op: Operation, args: dict[str, Any]) -> dict[str, object]:
    return {
        "serious": "" if op.serious is None else op.serious(args),
        "unsteered": op.unsteered is not None and op.unsteered(args),
        "withheld": [] if op.withheld is None else sorted(op.withheld(args)),
    }


def _told(result: Result) -> dict[str, object]:
    return {
        "text": result.text,
        "origin": result.origin.value,
        "ok": result.ok,
        "spoken": result.spoken,
        "note": result.note,
        "acted": result.acted,
        "uncertain": result.uncertain,
        "sound": result.sound is not None,
    }


def _failed(
    how: str, why: str, origin: Origin = Origin.TOOL_STATUS, note: str = ""
) -> dict[str, object]:
    return {"failed": {"how": how, "why": why, "origin": origin.value, "note": note}}

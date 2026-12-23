"""Spotify through the Rust program `jarvis-tools` (ADR 0075).

The program does each operation whole, from the search to the last look at the player, and reads and
renews the same saved login. Python keeps what an operation is (its schema, its spoken forms), who
may change a playlist, how names sound, and the operation itself for when there is no program.

What the program did is never done again here. A command it had when it ended may have run, so its
outcome is unknown; a read is made again in Python. What holds later requests back, a limit of
Spotify's and the songs queued lately, is told to Python as it changes, so it holds after a crash.
"""

from __future__ import annotations

import dataclasses
import functools
import itertools
import logging
import time
import weakref
from typing import TYPE_CHECKING, Any, Final, NoReturn, override

from jarvis import contract, wording
from jarvis.config import SpotifyConfig
from jarvis.operations import OperationError, Result, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host import espeak
from jarvis_host.spotify import auth
from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.errors import (
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
    say,
)
from jarvis_host.spotify.ops import SpotifyOps

if TYPE_CHECKING:
    import random
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Operation
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

# Every request has a limit of its own in the program. This one is for a program that hangs.
WITHIN_S: Final = 180.0
# How long a program that crashed may have had a read that Python then makes again with all of its
# own time. After longer the read has failed.
AGAIN_S: Final = 5.0
# Far more than any name's: what a line to the program must have room for.
SOUND_CHARS: Final[int] = contract.LIMITS["names_heard"]["sounds"]
_SESSIONS = itertools.count(1)
_FAILURES: Final[dict[str, type[SpotifyError]]] = {
    "spotify": SpotifyError,
    "no_device": NoDeviceError,
    "auth": SpotifyAuthError,
    "expired": SpotifyLoginExpired,
}


class RustSpotifyOps(SpotifyOps):
    """The Spotify operations, done by the program and by Python where there is none."""

    def __init__(  # ruff: ignore[too-many-parameters] - the last three are test seams
        self,
        api: SpotifyApi,
        settings: SpotifyConfig,
        login: tuple[str, Path],
        program: ToolProgram,
        *,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Use `program` with the saved `login` (client ID, token file) that `api` has, too."""
        super().__init__(api, settings, rng, clock, sleep)
        self._login = login
        self._program = program
        self._session = f"spotify-{next(_SESSIONS)}"
        weakref.finalize(self, program.forget, self._session).atexit = False

    @override
    def operations(self) -> list[Operation]:
        """Return the same operations with the program behind them."""
        return [self._through(op) for op in super().operations()]

    def _through(self, op: Operation) -> Operation:
        def run(args: dict[str, Any]) -> Result:
            self._may_run(op.name, args)
            said = self._ask(op.name, "run", args, reads=not op.side_effect)
            return op.run(args) if said is None else _result(said["answer"])

        def prepare(args: dict[str, Any]) -> dict[str, Any]:
            self._may_run(op.name, args)
            said = self._ask(op.name, "prepare", args, reads=True)
            if said is not None:
                return said["args"]
            return args if op.prepare is None else op.prepare(args)

        return dataclasses.replace(op, run=run, prepare=prepare if op.prepare else None)

    def _may_run(self, name: str, args: dict[str, Any]) -> None:
        """Refuse someone else's change to a playlist, as only Python knows whose words it is.

        A change that is switched off or not the owner's own request fails with an `OperationError`.
        """
        if name == "spotify_library" and args.get("change") != "unlike":
            self._refuse_playlist_change()

    def _ask(
        self,
        name: str,
        step: str,
        args: dict[str, Any],
        *,
        reads: bool,
        may_save: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any] | None:
        """Return what the program did, or None when Python must do it.

        What the program says went wrong is raised as Python raises it (`_fail`). `may_save` is for
        a new login, which it asks before it saves one.

        Raises:
            SpotifyError: a read took too long and ended without an answer.
            UncertainOutcomeError: a command may or may not have run.
        """
        started = time.monotonic()
        try:
            said = self._program.call(
                name,
                {"step": step, "args": args},
                session=self._session,
                within=WITHIN_S,
                setting=self._given(),
                back=functools.partial(self._back, may_save),
            )
        except TimeoutError:
            said = {}
        if said is None:
            return None
        if not said:  # it had the call, and ended or hung
            if not reads:
                raise UncertainOutcomeError(say("request", "uncertain"))
            if time.monotonic() - started > AGAIN_S:
                raise SpotifyError(say("request", "slow"))
            return None
        self._keep(said["kept"])
        if (failed := said.get("failed")) is not None:
            _fail(failed)
        return said

    def _given(self) -> dict[str, Any]:
        client_id, file = self._login
        settings, now = self._settings, self._clock()
        return {
            "client_id": client_id,
            "file": str(file.absolute()),  # the program has another working folder
            "device_name": settings.device_name,
            "close_match": settings.close_match,
            "loose_match": settings.loose_match,
            "queue_max": settings.queue_max,
            "search_pages": settings.search_pages,
            "library_refresh_s": settings.library_refresh_s,
            "playlist_changes": settings.playlist_changes,
            # The program sends no command after this, long before nobody waits for its answer any
            # more. The clock is the one that runs on while the program is stopped.
            "until": time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2,
            "before": {
                "blocked": self.api.held(),
                "queued": [
                    (song, now - at, length) for song, (at, length) in list(self._recent.items())
                ],
            },
        }

    def _back(self, may_save: Callable[[], bool], said: dict[str, Any]) -> dict[str, Any] | None:
        """Answer what the program asks, or note what it tells, while it works."""
        if said["type"] == "save":
            return {"go": may_save()}
        if said["type"] == "sounds":
            try:
                return {"sounds": [espeak.sounds(name)[:SOUND_CHARS] for name in said["names"]]}
            except Exception:  # names are then compared by their spelling alone
                log.exception("could not work out how names sound")
                return {"sounds": []}
        if said["type"] == "keep":
            self._keep(said["kept"])
        return None

    def _keep(self, kept: dict[str, Any]) -> None:
        """Hold later requests to what the program knows. It was told all that Python knew."""
        if kept["blocked"] is not None:
            seconds, quota = kept["blocked"]
            self.api.hold(seconds, quota=quota)
        now = self._clock()
        self._recent = {song: (now - age, length) for song, age, length in kept["queued"]}

    def sign_in(
        self, callback: str, code: str, verifier: str, may_save: Callable[[], bool]
    ) -> bool:
        """Save the login a finished consent page grants; False when Python must do it.

        `may_save` is asked right before the save.

        Raises:
            SpotifyAuthError: there is no usable grant or it may not be saved, or the program ended
                on the way: the code works once, so it is not sent again.
        """
        args = {"callback": callback, "code": code, "verifier": verifier}
        try:
            said = self._ask("spotify_sign_in", "run", args, reads=False, may_save=may_save)
        except UncertainOutcomeError as exc:
            raise SpotifyAuthError(say("login", "down", step=wording.NO_RETRY)) from exc
        return said is not None

    @override
    def _load_artists(self) -> list[str] | None:
        said = self._ask("spotify_refresh", "run", {}, reads=True)
        return super()._load_artists() if said is None else said["artists"]


def _result(answer: dict[str, Any]) -> Result:
    return Result(
        answer["text"],
        Origin.SPOTIFY if answer["outside"] else Origin.TOOL_STATUS,
        ok=answer["ok"],
        spoken=answer["spoken"],
        acted=answer["acted"],
        note=answer["note"],
    )


def _fail(failed: dict[str, Any]) -> NoReturn:
    """Raise what Python raises for a failure.

    Raises:
        OperationError: it could not be done as asked, or Spotify failed (`SpotifyError`).
        UncertainOutcomeError: a command may or may not have run.
    """
    text = failed["text"]
    origin = Origin.SPOTIFY if failed["outside"] else Origin.TOOL_STATUS
    if failed["kind"] == "uncertain":
        raise UncertainOutcomeError(text)
    if failed["kind"] == "operation":
        raise OperationError(text, origin=origin, note=failed["note"])
    failure = _FAILURES[failed["kind"]]
    raise failure(text, origin=origin, status=failed["status"], reason=failed["reason"])


def _program(tools: ToolsConfig) -> ToolProgram:
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return toolprogram.shared(toolprogram.chosen(tools))


def spotify_ops(
    client_id: str, token_file: Path, settings: SpotifyConfig, tools: ToolsConfig
) -> SpotifyOps:
    """Return the Spotify operations: Python's, or the program's when the settings choose it."""
    tokens = auth.TokenStore(client_id, token_file)
    api = SpotifyApi(tokens, library_ttl_s=settings.library_refresh_s)
    if tools.spotify != "rust":
        return SpotifyOps(api, settings)
    return RustSpotifyOps(api, settings, (client_id, token_file), _program(tools))


def save_callback(  # ruff: ignore[too-many-parameters] - one authorization code exchange
    tools: ToolsConfig,
    client_id: str,
    token_file: Path,
    *,
    callback: str,
    code: str,
    verifier: str,
    may_save: Callable[[], bool],
) -> None:
    """Exchange a verified callback and save the login, as `auth.save_callback` does.

    `may_save` is asked right before the save. Without a usable grant, or when it may not be saved,
    it fails with a `SpotifyAuthError`.
    """
    ops = spotify_ops(client_id, token_file, SpotifyConfig(), tools)
    if not isinstance(ops, RustSpotifyOps) or not ops.sign_in(callback, code, verifier, may_save):
        auth.save_callback(client_id, token_file, callback, code, verifier, may_save=may_save)

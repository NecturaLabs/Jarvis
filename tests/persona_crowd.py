"""One of many that change one file at once, through Python or through the Rust program.

`python persona_crowd.py <side> <folder> <field> <seconds> [kill]` changes only its own `field`: of
the style (`style`, `language`), of the details (`name`, ...) or, as another command does, one more
setting (`unit`). Nobody else changes that one, so after each change it must be there: a program
that wrote what it had read earlier would have put the old one back. It writes how many changes it
made to `<folder>/did-<field>`; `test_persona_program.py` starts them. With `kill` it also kills its
own program now and then, at any moment.
"""

import contextlib
import json
import os
import random
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

from rust_relay import Nowhere, Relay

from jarvis import config
from jarvis.operations import request_scope
from jarvis_host import toolprogram
from jarvis_host.owner import OwnerDetails
from jarvis_host.persona import PersonaStore
from jarvis_host.rustpersona import RustOwnerDetails, RustPersonaStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.operations import Operation

LONGER_S: Final = 30.0
CHANGES: Final = 5
LANGUAGES: Final = {"es": "Spanish", "fr": "French", "it": "Italian", "": "English"}


class CountedStore(RustPersonaStore):
    """The style of the program, with how many changes it answered itself."""

    answered = 0

    @override
    def _ask(self, args: dict[str, Any], words: str) -> dict[str, Any] | None:
        done = super()._ask(args, words)
        self.answered += bool(done)
        return done


class CountedDetails(RustOwnerDetails):
    """The details of the program, with how many changes it answered itself."""

    answered = 0

    @override
    def _ask(self, args: dict[str, Any]) -> dict[str, Any] | None:
        done = super()._ask(args)
        self.answered += bool(done)
        return done


def _unit(path: Path) -> tuple[Callable[[str], bool], Callable[[], str]]:
    """Change another setting, as `jarvisctl` does."""

    def change(value: str) -> bool:
        base = config.load(path)
        weather = base.weather.model_copy(update={"temperature_unit": value})
        config.save(base.model_copy(update={"weather": weather}), path, base=base)
        return True

    return change, lambda: config.load(path).weather.temperature_unit


def _changes(op: Operation, field: str) -> Callable[[str], bool]:
    """Return what changes `field`, and says whether that is certain."""

    def change(value: str) -> bool:
        with request_scope(foreign=False, words=LANGUAGES.get(value, "")):
            done = op.run({field: value})
        if not done.ok and not done.uncertain:
            sys.exit(done.text)
        return done.ok

    return change


def _kill(link: toolprogram.ToolProgram, until: float) -> None:
    while time.monotonic() < until:
        time.sleep(random.uniform(0.0, 0.1))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - any moment
        if pid := link.pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _part(
    side: str, folder: Path, field: str, link: toolprogram.ToolProgram
) -> tuple[Callable[[str], bool], Callable[[], str], list[str], Callable[[], int]]:
    """Return what changes `field`, what it is now, its values and how much the program did."""
    state, settings = folder / "state/persona.json", folder / "config/config.toml"
    if field == "unit":
        return (*_unit(settings), ["celsius", "fahrenheit"], lambda: 0)
    values = [f"{field} {side} {n}" for n in range(7)]
    if field in {"style", "language"}:
        store = PersonaStore(state) if side == "python" else CountedStore(state, link)
        now, values = (
            (store.style, values) if field == "style" else (store.language, list(LANGUAGES))
        )
        done = _changes(store.operation(), field)
        return done, now, values, lambda: getattr(store, "answered", 0)
    details = OwnerDetails(settings) if side == "python" else CountedDetails(link, settings)

    def written() -> str:
        return str(getattr(config.load(settings).owner, field))

    done = _changes(details.operation(), field)
    return done, written, values, lambda: getattr(details, "answered", 0)


def _look(now: Callable[[], str], known: set[str]) -> str:
    """Return what the field is now, and end this process when it is none of `known`."""
    if (found := now()) not in known:
        sys.exit(f"it is {found!r} and not {known}: a change was lost")
    return found


def _main(side: str, folder: str, field: str, seconds: str, *more: str) -> None:
    own = Path(folder) / f"relay-{field}"
    own.mkdir()
    relay = Relay(Nowhere(), own)
    change, now, values, answered = _part(side, Path(folder), field, relay.program)
    until = time.monotonic() + float(seconds)
    if "kill" in more:
        vars(toolprogram).update(CRASHES=10**9)  # it is started again however often it is killed
        threading.Thread(target=_kill, args=(relay.program, until), daemon=True).start()
    made = unsure = 0
    known = {now()}  # what it may be: more than one only after a change without an answer
    # On a busy PC one may need longer until it had its turns.
    while (at := time.monotonic()) < until or (made < CHANGES and at < until + LONGER_S):
        found, value = _look(now, known), values[made % len(values)]
        sure = change(value)
        known = {value} if sure else {value, found}
        made += sure
        unsure += not sure
    _look(now, known)
    did = {"made": made, "unsure": unsure, "answered": answered()}
    (Path(folder) / f"did-{field}").write_text(json.dumps(did), encoding="utf-8")
    relay.close()


if __name__ == "__main__":
    _main(*sys.argv[1:])

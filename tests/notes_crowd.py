"""One of many that change one file of notes at once, through Python or through the Rust program.

`python notes_crowd.py <side> <folder> <seed> <seconds> [kill]` keeps and removes notes, and forgets
some as the page does. It writes what it did, a JSON line each, to `<folder>/did-<seed>`:
`test_notes_program.py` starts them and compares that with the file. With `kill` it also kills its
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
from typing import Any, Final, override

from rust_relay import Nowhere, Relay

from jarvis.operations import handling, request_scope
from jarvis_host import toolprogram
from jarvis_host.notes import NotesStore
from jarvis_host.rustnotes import RustNotesStore

LONGER_S: Final = 30.0
CHANGES: Final = 5


class Counted(RustNotesStore):
    """The notes of the program, with how many changes it answered itself."""

    answered = 0

    @override
    def _ask(self, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        done = super()._ask(step, args)
        self.answered += step == "run" and bool(done)
        return done


def _change(store: NotesStore, chance: random.Random, name: str) -> dict[str, Any]:
    """Make one change, held to what it takes away, and return what came of it."""
    notes = store.notes()
    kind = chance.choice(("keep", "keep", "remove", "swap", "page"))
    if kind == "page":
        listed = [(at, text) for at, text in enumerate(notes, 1) if chance.random() < 0.1]  # ruff: ignore[magic-value-comparison] - of the notes on it
        gone, _changed = store.forget_listed(listed)
        return {"gone": [text for at, text in listed if at in gone]}
    args: dict[str, Any] = {}
    if kind != "remove":
        args["note"] = name
    if kind != "keep" and notes:
        args["remove"] = chance.randint(1, len(notes))
    op = store.operation()
    heard = chance.random() < 0.5  # ruff: ignore[magic-value-comparison] - every other one
    with request_scope(foreign=heard) as request, handling(request.as_contained()):
        held = op.prepare(args) if op.prepare is not None else args
        done = op.run(held)
    did = {"kept": args.get("note"), "gone": held["drops"]}
    if done.uncertain:
        return {"perhaps": did}
    return did if done.ok else {"refused": done.text}


def _main(side: str, folder: str, seed: str, seconds: str, *more: str) -> None:
    chance = random.Random(int(seed))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - so that a run can be repeated
    path = Path(folder) / "state" / "notes.json"
    own = Path(folder) / f"relay-{seed}"
    own.mkdir()
    relay = Relay(Nowhere(), own)
    link = relay.program
    store = NotesStore(path) if side == "python" else Counted(path, link)
    until = time.monotonic() + float(seconds)
    if "kill" in more:
        vars(toolprogram).update(CRASHES=10**9)  # it is started again however often it is killed

        def kill() -> None:
            while time.monotonic() < until:
                time.sleep(random.uniform(0.0, 0.1))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - any moment
                if pid := link.pid:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

        threading.Thread(target=kill, daemon=True).start()
    made = tried = 0
    with (Path(folder) / f"did-{seed}").open("w", encoding="utf-8") as told:
        # On a busy PC one may need longer until it had its turns.
        while (now := time.monotonic()) < until or (made < CHANGES and now < until + LONGER_S):
            tried += 1
            did = _change(store, chance, f"{side} {seed} {tried}")
            made += "gone" in did
            told.write(json.dumps(did) + "\n")
        if isinstance(store, Counted):
            told.write(json.dumps({"answered": store.answered}) + "\n")
    relay.close()


if __name__ == "__main__":
    _main(*sys.argv[1:])

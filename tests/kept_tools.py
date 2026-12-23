"""What Jarvis keeps of the user, changed by the program, for tests (ADR 0084).

Each class is Jarvis's own over a file of the test, with the program that a test starts. A test that
has the program do something needs it (`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools`)
and is skipped without. A call that gets no answer fails the test.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest

from jarvis import paths
from jarvis.longterm import store as longterm
from jarvis.operations import request_scope
from jarvis_host import notes, owner, persona, rustmemory, rustsessions
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis.longterm.ops import Recalled
    from jarvis_host.rustsessions import Whose

_HIT: Final = re.compile(r"^- (.*?) UTC \[(\w+)\]([^,]*), (.*?): (.*)$", re.MULTILINE)
PROGRAM: Final = os.environ.get("JARVIS_TOOLS_PROGRAM", "")


@dataclass(frozen=True)
class Hit:
    """One place a search found: when, the session's tag, who wrote it, and the words there."""

    when: str
    tag: str
    kind: str
    text: str


def _needs_program() -> None:
    if not PROGRAM:
        pytest.skip("needs the program (JARVIS_TOOLS_PROGRAM)")


class _Sure(ToolProgram):
    """The program, which must answer every call."""

    @override
    def call(self, name: str, args: dict[str, Any], **more: Any) -> dict[str, Any]:
        _needs_program()
        said = super().call(name, args, **more)
        assert said, f"{name} was not answered"
        return said


_RUNS: list[_Sure] = []


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks it
def kept_program() -> Iterator[None]:
    """Give a test a program of its own: it keeps the folders that it was started with."""
    _RUNS[:] = [_Sure(Path(PROGRAM or "/nonexistent"))]
    yield
    _RUNS.pop().close()


def at_work() -> ToolProgram:
    """Return the program of the test that runs."""
    return _RUNS[0]


class MemoryStore(longterm.MemoryStore):
    """The memories as `jarvisctl memory` reads and changes them, and where they are."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] = time.time,
        limit: int = longterm.MAX_ITEMS,
    ) -> None:
        """Keep the memories in `path`."""
        super().__init__(path, clock=clock, limit=limit)
        self.file = path


class MemoryOps(rustmemory.MemoryOps):
    """The tools over the file of a store."""

    def __init__(
        self, store: MemoryStore, *, web: bool = False, person: str = "", **_zone: object
    ) -> None:
        """Use the memories of `store`."""
        super().__init__(_RUNS[0], store.file, web=web, person=person)

    @override
    def recall(
        self, words: str, *, include_outside: bool = True, until: float = math.inf
    ) -> Recalled:
        """Look them up in a thread of its own, where a test could no longer be skipped."""
        _needs_program()
        return super().recall(words, include_outside=include_outside, until=until)


class NotesStore(notes.NotesStore):
    """The notes, with the program."""

    def __init__(self, path: Path, *, person: str = "owner") -> None:
        """Keep the notes in `path`."""
        super().__init__(path, _RUNS[0], person=person)


class PersonaStore(persona.PersonaStore):
    """The style, with the program."""

    def __init__(self, path: Path, *, person: str = "owner") -> None:
        """Keep the style in `path`."""
        super().__init__(path, _RUNS[0], person=person)

    def save(self, style: str, language: str = "", *, heard: bool = False) -> None:
        """Keep these as the program writes them; both empty removes the file."""
        kept = {"style": style.strip(), "language": language, "heard": heard and bool(style)}
        if kept := {name: value for name, value in kept.items() if value}:
            self._file.write({"style": "", **kept})
        else:
            self._file.remove()


class OwnerDetails(owner.OwnerDetails):
    """The user's details, with the program."""

    def __init__(
        self, path: Path | None = None, *, person: str = "owner", web: bool = False
    ) -> None:
        """Keep the details in the settings at `path`."""
        super().__init__(path, program=_RUNS[0], person=person, web=web)


class TranscriptSearch(rustsessions.SessionSearch):
    """The search of a test's folders, put where the program looks for whose they are."""

    def __init__(
        self, folder: Path, label: str = "", others: Sequence[tuple[str, Path]] = ()
    ) -> None:
        """Search `folder` and `others`."""
        whose: Whose = "sandbox"  # one folder, unmarked
        if others:
            whose = "owner"
        elif folder.parent.name == paths.USER_APP:
            whose = "account"
        super().__init__(folder, label, others, program=_RUNS[0], whose=whose)

    @override
    def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
        self._place()
        return super()._call(args, room)

    def _place(self) -> None:
        state = paths.xdg_state_home()
        own = state / paths.HOST_APP
        places = {
            "owner": [own, own / paths.SANDBOX],
            "sandbox": [own / paths.SANDBOX],
            "account": [state / paths.USER_APP],
        }[self.whose]
        folders = [self._folder, *(folder for _, folder in self._others)]
        if all(folder == at / "transcripts" for folder, at in zip(folders, places, strict=True)):
            return
        for app in paths.APPS:
            shutil.rmtree(state / app, ignore_errors=True)
        for folder, place in zip(folders, places, strict=True):
            place.mkdir(parents=True, exist_ok=True)
            if folder.is_dir() and not folder.is_symlink():
                shutil.copytree(folder, place / "transcripts", symlinks=True)
            elif folder.exists():
                shutil.copy(folder, place / "transcripts", follow_symlinks=False)


def search(folder: Path, query: str, *, skip: str = "") -> list[Hit]:
    """Return what the owner's search for `query` finds in `folder`, but in the session `skip`."""
    finder = TranscriptSearch(folder)
    finder.attach(lambda: skip)
    with request_scope(foreign=False, words="what did we say"):
        said = finder.operation().run({"query": query}).text
    return [Hit(when, tag, kind, text) for when, tag, _where, kind, text in _HIT.findall(said)]

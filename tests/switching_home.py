"""One Jarvis with a home of its own, whose mode the program switches (`switching_setups.py`)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import TYPE_CHECKING, Any, Never

import pytest
from rust_relay import Nowhere, Relay
from switching_setups import Machine, Setup, run_as_systemctl

from jarvis import config, paths
from jarvis.audit import AuditLog
from jarvis.operations import Request, handling
from jarvis_host import modes, services, switching
from jarvis_host.switching import Switcher

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path


def request_of(typed: str = "switch to the sandbox, to live", **about: Any) -> Request:  # ruff: ignore[any-type] - the fields of a request
    """Return a request of the user's own, but for what is given."""
    fields: dict[str, Any] = {"foreign": False, "typed": typed, **about}
    return Request(**fields)


class Asker:
    """A request that switches the mode, and holds the mark that one is answered around that."""

    def __init__(self, switcher: Switcher) -> None:
        """Switch by `switcher`."""
        super().__init__()
        self._switcher = switcher
        self.answering = modes.Answering()

    def switch(self, to: str, say: Callable[[str], None]) -> str:
        """Switch to `to` for the model; return "" when done, else what to tell the owner."""
        self.answering.release()  # this request's own mark would refuse its switch
        try:
            # Held again before another switch can begin: the request goes on in this mode.
            mode = "coding" if to == "coding" else "normal"
            return self._switcher.switch(mode, "model", say, rehold=self.answering.hold).error
        finally:
            self.answering.hold()

    def rest(self, say: Callable[[str], None]) -> None:
        """Go back to normal when coding mode idled too long; `say` gets the line for the owner."""
        if not self._switcher.idle():
            return  # the request keeps its mark: no other switch slips in before it
        self.answering.release()
        try:
            self._switcher.back_if_idle(say, rehold=self.answering.hold)
        finally:
            self.answering.hold()


class Home:
    """One Jarvis with a home of its own, whose mode is switched."""

    def __init__(self, folder: Path, stub: Callable[..., Path]) -> None:
        """Keep everything in `folder`; `stub` puts a stand-in on the path."""
        super().__init__()
        self.folder = folder
        self.machine = Machine(folder / "systemd")
        script = self.machine.script()
        stub("systemctl", script=script)
        self.stand_in = stub("stand-in-for-systemctl", script=script)
        self.started = 0
        self.relay: Relay[Never] | None = None
        self.start()
        self.homes = {
            "config": paths.config_dir(),
            "state": paths.state_dir(),
            "units": services.unit_dir(),
            "systemd": self.machine.folder,
        }
        self.lines: list[str] = []
        self.busy = False

    def start(self) -> None:
        """Start with a new program: one that crashed a few times is not started again."""
        if self.relay is not None:
            self.relay.close()
        self.started += 1
        relay = self.folder / f"relay{self.started}"
        relay.mkdir()
        self.relay = Relay(Nowhere(), relay)
        self.program = self.relay.program

    def close(self) -> None:
        """End the program and the server."""
        if self.relay is not None:
            self.relay.close()
        self.machine.close()

    def make(self, setup: Setup) -> None:
        """Begin from this home."""
        for folder in self.homes.values():
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
        self.machine.script()
        (self.folder / "home").mkdir(exist_ok=True)
        setup.make(self.folder / "home", self.machine)
        kept = self.folder / "before"
        shutil.rmtree(kept, ignore_errors=True)
        for name, folder in self.homes.items():
            shutil.copytree(folder, kept / name, symlinks=True)
        self.machine.requests.clear()
        self.lines.clear()

    def again(self) -> None:
        """Go back to the start."""
        for name, folder in self.homes.items():
            shutil.rmtree(folder)
            shutil.copytree(self.folder / "before" / name, folder, symlinks=True)
        self.machine.requests.clear()
        self.lines.clear()

    def switcher(self) -> Switcher:
        """Return what an agent switches with."""
        cfg = config.load()
        audit = AuditLog(paths.audit_file(), tags={"via": "voice"}, privacy=cfg.privacy)
        return Switcher(cfg, audit, busy=lambda: self.busy)

    def asker(self) -> Asker:
        """Return who switches during a request of theirs."""
        return Asker(self.switcher())

    def switch(self, to: str, request: Request | None = None) -> str:
        """Switch as an agent does during a request, and return what it is told."""
        agent = self.asker()
        with agent.answering, handling(request or request_of()):
            return agent.switch(to, self.lines.append)

    def left(self, error: str) -> dict[str, object]:
        """Look at what there is now."""
        files = {
            f"{kind}/{re.sub(r'[.]bad-.*', '.bad', path.name)}": path.read_text(encoding="utf-8")
            for kind in ("config", "state", "units")
            for path in sorted(self.homes[kind].glob("*"))
            if path.is_file()
            and path.suffix not in {".lock", ".jsonl", ".log"}
            and path.name != "mode.json"
        }
        state = modes.read_state()
        events = paths.audit_file()
        told = events.read_text(encoding="utf-8").splitlines() if events.exists() else []
        return {
            "error": re.sub(
                r"\d+(\.\d+)? (GiB|MiB)|(config \S+: ).*", r"\3why", error
            ),  # JSON's own words, and this PC's memory
            "lines": [*self.lines],
            "files": files,
            "state": (state.mode, state.by, state.pending, sorted(state.load_s)),
            "events": [_plain(json.loads(line)) for line in told],
            "changes": self.machine.changes(),
            "server": (self.machine.read("state"), self.machine.serves()),
            "requests": [*self.machine.requests],
        }


def _plain(event: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in event.items() if k not in {"ts", "seconds", "available", "credit"}}


@pytest.fixture
def home(
    host_namespace: None,
    tmp_path: Path,
    stub_program: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Home]:
    """Have a home whose switches the program makes."""
    del host_namespace
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    made = Home(tmp_path, stub_program)
    monkeypatch.setattr(subprocess, "run", run_as_systemctl(made.stand_in))
    monkeypatch.setattr(switching, "_program", lambda _tools: made.program)
    yield made
    made.close()

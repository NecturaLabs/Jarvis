"""The tools the Rust engine leaves to this server, run in a second sandbox of the same profile.

Web search, memory, documents and the rest need the network or the profile's files, which the
engine's sandbox does not have. `toolhost` runs them as the Python worker does, in the worker's
own sandbox. It is started once for a request, when first needed, and ends with it. What it says
is data, as a worker's lines are: it runs only the calls it was given, its questions are answered by
this server's own record of the request, and every other line passes the checks of a worker's line.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final

from jarvis import logfiles
from jarvis.agent.longrun import heard_row
from jarvis.jsonutil import json_line, obj, objs, read_json
from jarvis.model import ModelCancelledError
from jarvis_host.childlog import ChildLog
from jarvis_host.hostprogram import log_level
from jarvis_host.webchat.profilefiles import held
from jarvis_host.webchat.sandbox import WRITE_S, ended, open_sandbox, write_within
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jarvis.operations import Heard, Request
    from jarvis_host.webchat.sandbox import Process

log = logging.getLogger(__name__)

TOOLS: Final = "web-tools"  # its name in the logs
START_S: Final = 60.0  # to start Python and read the profile's settings
END_S: Final = 1.0
DESCRIBED: Final = 64  # profiles whose tools and instructions are remembered
LONGEST: Final = 16 * 1024 * 1024
REQUEST_ONLY: Final = frozenset({"words", "run_id", "sites", "web_state", "describe", "began"})
MOST_WAITING: Final = 8  # calls of one request
FINISH_S: Final = 60.0  # to compare a finished site and ask the model once whether it is done


@dataclass(slots=True)
class Described:
    """What the profile's Jarvis is told and may do, remembered until something of it changes."""

    kept: OrderedDict[str, dict[str, Any]] = field(default_factory=OrderedDict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def find(self, key: str) -> dict[str, Any] | None:
        """Return what was said for `key`."""
        with self.lock:
            if key in self.kept:
                self.kept.move_to_end(key)
            return self.kept.get(key)

    def keep(self, key: str, said: dict[str, Any]) -> None:
        """Remember it, and forget the one unused longest."""
        with self.lock:
            self.kept[key] = said
            while len(self.kept) > DESCRIBED:
                self.kept.popitem(last=False)


def _marks(file: Path, name: str) -> list[list[object]]:
    try:
        found = file.lstat()
    except FileNotFoundError:  # it was only there for a moment
        return []
    return [[name, found.st_mtime_ns, found.st_size]] if stat.S_ISREG(found.st_mode) else []


def fingerprint(profile: Path, setup: Mapping[str, object]) -> str:
    """Return a mark that changes with the day, the server's settings and the profile's files."""
    marks: list[object] = [profile.name, datetime.now().astimezone().date().isoformat()]
    marks.append({k: v for k, v in setup.items() if k not in REQUEST_ONLY})
    for part, below in (("config", True), ("state/jarvis", False)):
        with (
            contextlib.suppress(FileNotFoundError),
            held(profile, profile / part, make=False) as at,
        ):
            for file in sorted(at.rglob("*") if below else at.iterdir()):
                if file.suffix not in {".jsonl", ".lock", ".log"}:
                    marks += _marks(file, f"{part}/{file.relative_to(at)}")
    return sha256(json.dumps(marks, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(slots=True)
class HostTools:
    """One request's tool host, seen from the server. `results` is read by the request's thread."""

    command: Callable[[], list[str]]
    setup: dict[str, object]
    scope: Callable[[], tuple[str, dict[str, str]]]  # what the user's words allow
    verify: Callable[[str], bool]  # whether a reply says that all of a site is done
    # Why addresses that no call named may not be reached, or "" for each that may.
    follow: Callable[[list[str]], list[str]] = lambda addresses: [""] * len(addresses)
    wake: Callable[[], None] = lambda: None  # tells the request's thread to look here
    names: frozenset[str] = frozenset()  # the tools it was offered with
    acting: frozenset[str] = frozenset()  # those that change something
    relayed: queue.SimpleQueue[bytes] = field(default_factory=queue.SimpleQueue)
    results: queue.SimpleQueue[tuple[str, str, dict[str, object]]] = field(
        default_factory=queue.SimpleQueue
    )
    _process: Process | None = None
    _log: ChildLog | None = None
    _ready: threading.Event = field(default_factory=threading.Event)
    _said: dict[str, Any] = field(default_factory=dict[str, Any])
    _asked: dict[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    _together: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])  # for `begin`
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _writing: threading.Lock = field(default_factory=threading.Lock)
    _finished: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)
    _verified: bool = False
    _gone: bool = False  # it ended: what is asked now gets no answer

    @property
    def running(self) -> bool:
        """Whether the host was needed so far."""
        return self._process is not None

    def describe(self) -> dict[str, Any]:
        """Start the host and return the instructions and tools it offers.

        Raises:
            WorkspaceError: it did not start.
        """
        self.setup["describe"] = True
        self.warm()
        if not self._ready.wait(START_S) or not self._said:
            raise WorkspaceError
        return self._said

    def warm(self) -> None:
        """Start the host, unless it runs: a call of it is about to come.

        Raises:
            WorkspaceError: it did not start.
        """
        if self._process is not None:
            return
        command = self.command()
        self._log = ChildLog(TOOLS, trusted=False, labels=logfiles.current())
        process = self._process = open_sandbox(command, self._log)
        if process.stdin is None:
            raise WorkspaceError
        os.set_blocking(process.stdin.fileno(), False)
        threading.Thread(
            target=logfiles.carrying(self._read),
            args=(process,),
            name="jarvis-web-tools",
            daemon=True,
        ).start()
        self.write({**self.setup, "log_level": log_level()})

    def write(self, message: Mapping[str, object]) -> None:
        """Send one message."""
        self.write_line(json_line(message))

    def write_line(self, line: bytes) -> None:
        """Send one line; a host that does not read its input is ended."""
        process = self._process
        if process is None or process.stdin is None:
            return
        with self._writing:
            try:
                if not write_within(process.stdin.fileno(), line, WRITE_S):
                    process.kill()
            except OSError, ValueError:
                pass  # it ended: `_read` tells

    def start(
        self,
        question: str,
        call: Mapping[str, object],
        heard: list[Heard],
        request: Request,
        barred: Callable[[str, bool], tuple[str, str]],
    ) -> None:
        """Have a call ready for `begin`. Its result, or that nobody knows it, comes in `results`.

        `read` in `call` is the revision at which the engine read all of the file it changes.
        `heard` is the outside text of `request` that the tools do not know yet, by this server's
        record. It is emptied once they are told. `barred` says why a tool may not run
        now, and the reason in one word; it gets the name and whether the tool changes something.

        Raises:
            WorkspaceError: more calls wait than the engine ever makes at once.
        """
        name = str(call.get("name", ""))
        with self._lock:
            if len(self._asked) >= MOST_WAITING:
                raise WorkspaceError
            self._asked[question] = (str(call.get("call") or ""), name)
        if name not in self.names:
            self._over(question, failed("Not run: there is no such tool.", started=False))
            return
        text, reason = barred(name, name in self.acting)
        if text:
            self._over(question, failed(text, started=False, reason=reason))
            return
        self.warm()
        with self._lock:
            gone = self._gone
        if gone:  # a call begun before it ended is answered by `_read`
            self._over(question, failed("Not run: the tools ended early.", started=False))
            return
        asked = {"id": question, "name": name, "args": call.get("args")}
        if read := call.get("read"):
            asked["read"] = read
        marks = {
            "outside": sorted(request.outside),
            "first": request.first_outside,
            "lost": sorted(request.lost_sources),
        }
        self._together.append(
            {**asked, "heard": [heard_row(text) for text in heard], "marks": marks}
        )
        heard.clear()

    def begin(self) -> None:
        """Run the calls that are ready. All of them are decided there before the first one runs."""
        together, self._together = self._together, []
        for sent, call in enumerate(together, 1):
            self.write({"call": {**call, "following": len(together) - sent}})

    def added(self, words: str) -> None:
        """Tell the host what the user added: a place named in it is the user's."""
        self.setup["words"] = f"{self.setup.get('words', '')}\n{words}"
        self.write({"words": words})

    def cancel(self, question: str) -> None:
        """Have one call stop, or never begin if it still waits there."""
        if question in self._asked:
            self.write({"cancel": question})

    def stop(self) -> None:
        """Have whatever runs there stop, and nothing begin any more."""
        if self._asked:
            self.write({"stop": True})

    def finish(self, reply: str, *, complete: bool, site: bool) -> None:
        """Have the host say how its work went and, with `site`, what becomes of one it built.

        `finished` returns it.
        """
        self.warm()
        self.write({"finish": reply, "complete": complete, "site": site})

    def finished(self, seconds: float) -> dict[str, Any] | None:
        """Return what `finish` came to, or None while it is not known after `seconds`.

        Raises:
            WorkspaceError: the host ended first.
        """
        try:
            said = self._finished.get(timeout=seconds)
        except queue.Empty:
            return None
        if said is None:
            raise WorkspaceError
        return said

    def close(self) -> None:
        """End the host, and with its sandbox all it started."""
        process = self._process
        if process is None:
            return
        self.write({"stop": True})
        with self._writing:
            if process.stdin is not None and not process.stdin.closed:
                with contextlib.suppress(OSError):
                    process.stdin.close()
        ended(process, END_S)
        if self._log is not None:
            self._log.close()

    def _read(self, process: Process) -> None:
        output = process.stdout
        try:
            while output is not None and (line := output.readline(LONGEST)):
                self._line(line)
        except ValueError, OSError, ModelCancelledError:
            log.warning("The tools of a web request sent a line that is not theirs.")
            process.kill()
        finally:
            if output is not None:
                output.close()
            self._ready.set()
            self._finished.put(None)
            with self._lock:
                self._gone = True
                left = list(self._asked)
            for question in left:  # nobody knows what became of them
                self._over(
                    question,
                    failed(
                        "The tools ended early. What this call did is unknown.",
                        started=True,
                        reason="cancelled",
                    ),
                )

    def _line(self, line: bytes) -> None:
        message = obj(read_json(line))
        if "ready" in message:
            self._said = obj(message["ready"])
            self._ready.set()
        elif "result" in message:
            result = obj(message["result"])
            self._over(str(result.pop("id", "")), result)
        elif "finished" in message:
            self._finished.put(obj(message["finished"]))
        elif "scope" in message:
            label, task = self.scope()
            self.write({"scoped": {"label": label, "task": task}})
        elif "verify" in message:
            asked, self._verified = self._verified, True  # once: each one is a model call
            self.write({"verified": not asked and self.verify(str(message["verify"]))})
        elif "leaves" in message:
            asked = message["leaves"]
            named = [str(one) for one in asked] if isinstance(asked, list) else []
            self.write({"left": self.follow(named)})
        elif message:
            self.relayed.put(line)
            self.wake()

    def _over(self, question: str, result: dict[str, Any]) -> None:
        with self._lock:
            asked = self._asked.pop(question, None)
        if asked is None:
            return  # no such call was made
        self.results.put((question, asked[0], result))
        self.wake()


def failed(text: str, *, started: bool, reason: str = "denied") -> dict[str, Any]:
    """Return the result of a call that did not run, or of which nobody knows what it did."""
    return {
        "ok": False,
        "started": started,
        "uncertain": started,
        "reason": reason,
        "text": text,
        "origin": "own",
    }


def named(tools: object, *, acting: bool = False) -> frozenset[str]:
    """Return the names of the described tools, with `acting` of those that change something."""
    asked = [tool for tool in objs(tools) if tool.get("effect") is True or not acting]
    functions = (obj(obj(tool.get("schema")).get("function")) for tool in asked)
    return frozenset(str(function.get("name", "")) for function in functions)

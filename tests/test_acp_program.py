"""The server of `jarvisctl acp` in Python and in Rust, given the same conversations.

Each line one of them writes the other has to write, too. `JARVIS_ACP_TALKS` says how many
conversations; `JARVIS_ACP_SEED` where they begin.
"""

import functools
import io
import json
import os
import queue
import random
import re
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest
import test_acp
from rust_acp_plugin import PROGRAM, RustServer
from test_acp import WAIT_S, Client, FakeFeed, KeptAgent, pending, png_block, text
from waiting import wait_until

from jarvis import paths
from jarvis.agent import Hooks, Progress
from jarvis_host import acp, t3push
from jarvis_host.acp import AcpServer
from jarvis_host.announce import Announcement
from jarvis_host.t3push import T3Push

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis.pictures import Picture

TALKS = int(os.environ.get("JARVIS_ACP_TALKS", "8"))
SEED = int(os.environ.get("JARVIS_ACP_SEED", "1"))
STEPS = 40
MANY = 1500  # events of one request
MODELS = (
    acp.ModelChoice("normal", "example-model-a", "Everyday requests", "none"),
    acp.ModelChoice("coding", "example-model-b", "Programming work", "medium"),
)
SESSION = re.compile(r"jarvis-[0-9a-f]{12}")
WORDS = (
    "tea",
    "Read the file",
    "",
    "  spaces\t",
    "line\nbreak",
    "ünïcode 🙂",
    'a "quote" \\',
    "\u2028",
    "\x00\x1b[31m",
    "/path/to/file",
    *("x" * length for length in (59, 60, 61, 199, 200, 201, 399, 400, 401)),
    "\xa0",
    "{words}",
)
EVENTS = (
    "tool_call",
    "tool_result",
    "tool_failed",
    "tool_denied",
    "tool_rejected",
    "tool_uncertain",
    "tool_repeated",
    "request",
)
OPS = ("read_file", "spotify_play", "reply", "no_action", "", "_odd__name", "ß", "Über_x")
VALUES = (None, True, False, 0, 1, -3, 2.5, 1e22, "", "words", [], [1, "a"], {}, {"a": None})

pytestmark = pytest.mark.skipif(
    not PROGRAM.is_file() and not os.environ.get("JARVIS_ACP_PROGRAM"),
    reason="build the program first: cargo build -p jarvis-acp --example served",
)


def _chance(seed: int | str) -> random.Random:
    """Return the same chances for the same seed."""
    return random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]


class Talker(KeptAgent):
    """An agent that does the same for the same words."""

    def __init__(self) -> None:
        super().__init__()
        self.script = self._answer
        self.release = queue.Queue[None]()

    def set_folder(self, folder: str) -> None:
        self.turns.append(("folder", folder))

    @override
    def set_effort(self, level: str) -> None:
        self.turns.append(("effort", level))

    def forget(self) -> None:
        self.turns.clear()

    def _answer(self, words: str, hooks: Hooks, pictures: Sequence[Picture]) -> str:
        if words == "hold":
            self.release.get(timeout=WAIT_S)
            return "Let go."
        chance = _chance(f"{words} {len(pictures)}")
        if words == "steps":
            for _ in range(MANY):
                _called(hooks.recorded)(_event(chance))
        said = ""
        for _ in range(chance.randrange(7)):
            said = self._hook(hooks, chance, said)
        end = chance.random()
        if end < 0.1:
            raise chance.choice([ValueError, OSError, KeyError])(words)
        if end < 0.3:
            return chance.choice(["", " \n", said])
        return said + chance.choice(WORDS) if end < 0.7 else chance.choice(WORDS)

    @staticmethod
    def _hook(hooks: Hooks, chance: random.Random, said: str) -> str:
        what = chance.randrange(6)
        if what < 2:
            said = chance.choice(WORDS) + (said if chance.random() < 0.2 else "")
            _called(hooks.draft)(said)
        elif what == 2:
            _called(hooks.recorded)(_event(chance))
        elif what == 3:
            doing = chance.choice(["thinking", *OPS])
            tokens, seconds = chance.choice([0, 999, 1000, 1050, 123456]), chance.random() * 9
            _called(hooks.progress)(Progress(doing, tokens, seconds))
        elif what == 4:
            _called(hooks.condensed)(chance.choice(WORDS))
        else:
            _called(chance.choice([hooks.waking, hooks.still_waiting]))()
        return said


def _called(hook: Callable[..., Any] | None) -> Callable[..., Any]:
    assert hook is not None
    return hook


def _event(chance: random.Random) -> dict[str, object]:
    event: dict[str, object] = {"event": chance.choice(EVENTS), "op": chance.choice(OPS)}
    for name in ("text", "ok", "acted", "reason", "error", "text_sha256"):
        if chance.random() < 0.5:
            event[name] = chance.choice([*VALUES, *WORDS])
    if chance.random() < 0.2:
        del event["op"]
    if chance.random() < 0.2:
        event["verdict"] = "deny"
    names = ["path", "query", "text", "location", "n"]
    args = {name: chance.choice([*VALUES, *WORDS]) for name in chance.sample(names, 3)}
    event["args"] = chance.choice([args, args, args, None, "words"])
    return event


def _plain(line: str) -> str:
    """Return `line`, with an ID that has other escapes in Python's own.

    Rust gives an ID back as it was written.
    """
    message = json.loads(line)
    if message.get("id") == 0 or re.search(r"[^a-z0-9]", str(message.get("id", ""))):
        return json.dumps(message, separators=(",", ":")) + "\n"
    return line


class Side:
    """One of the two servers, with what it wrote."""

    def __init__(self, server: Callable[..., Any], folder: Path, feed: FakeFeed) -> None:
        self.agents = {"normal": Talker(), "coding": Talker()}
        self.feed = feed
        self.store = folder
        self.audited: list[tuple[str, dict[str, object]]] = []
        self.known: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(test_acp, "AcpServer", server)
            self.client = Client(
                version="1.2",
                follow=lambda: feed,
                pusher=T3Push(enabled=False),
                record=lambda event, **fields: self.audited.append((event, fields)),
                models=MODELS,
                agents=cast("Any", self.agents),
                store=folder,
            )

    def named(self, line: str) -> str:
        """Return `line` with each session by its number: each server has its own IDs."""
        for found in SESSION.findall(line):
            if found not in self.known:
                self.known.append(found)
        return SESSION.sub(lambda found: f"session-{self.known.index(found[0])}", line)

    def meant(self, line: str) -> str:
        """Return `line` with this server's ID for each session."""
        for number, session in enumerate(self.known):
            line = line.replace(f"session-{number}~", session)
        return line

    def tell(self, line: str, wanted: Sequence[object] = ()) -> list[str]:
        """Send `line`; return what is written until the answers to `wanted` are there."""
        began = len(self.client.raw)
        self.client.line(self.meant(line))
        return self.until(began, wanted)

    def until(self, began: int, wanted: Sequence[object]) -> list[str]:
        self.client.line('{"id": "barrier", "method": "initialize", "params": {}}')
        missing = [*wanted, "barrier"]
        while missing:
            message = self.client.messages.get(timeout=WAIT_S)
            if "method" not in message and message["id"] in missing:
                missing.remove(message["id"])
        written = [line for line in self.client.raw[began:] if '"barrier"' not in line]
        return [self.named(_plain(line)) for line in written]

    def files(self) -> dict[str, object]:
        """Return what is kept, but for when."""
        kept: dict[str, object] = {}
        for path in sorted(self.store.glob("*")):  # it is made with the first that is kept
            found = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(found, dict):
                assert abs(found.pop("at") - time.time()) < 60
            assert path.stat().st_mode & 0o777 == 0o600 or "memory" in path.name
            kept[self.named(path.name)] = found
        return dict(sorted(kept.items()))


class Talk:
    """The next line, one after another."""

    def __init__(self, seed: int) -> None:
        self.chance = _chance(seed)
        self.number = 0
        self.sessions = 0

    def id(self) -> object:
        self.number += 1
        return self.chance.choice(
            [self.number, f"r{self.number}", f"ü/{self.number}", -self.number]
        )

    def session(self) -> str:
        if not self.sessions or self.chance.random() < 0.05:
            return self.chance.choice(["jarvis-0123456789ab", "none", ""])
        return f"session-{self.chance.randrange(self.sessions)}~"

    def line(self) -> tuple[str, list[object]]:
        """Return a line, with the ID of its answer when that may come late."""
        what = self.chance.random()
        if what < 0.12 or not self.sessions:
            return self._open(), []
        if what < 0.62:
            return self._prompt()
        if what < 0.72:
            option = self.chance.choice(["model", "effort", "mode", 3, None])
            value = self.chance.choice(["normal", "coding", "low", "high", "extreme", 5, None])
            params = {"sessionId": self.session(), "configId": option, "value": value}
            return self.request("session/set_config_option", params), []
        if what < 0.76:
            return self.request("session/close", {"sessionId": self.session()}), []
        if what < 0.8:
            return json.dumps(
                {"method": "session/cancel", "params": {"sessionId": self.session()}}
            ), []
        return self._odd(), []

    def request(self, method: str, params: object) -> str:
        message = {"jsonrpc": "2.0", "id": self.id(), "method": method, "params": params}
        # As an app writes it: not every one escapes what is no ASCII.
        return json.dumps(message, ensure_ascii=self.chance.random() < 0.5)

    def _open(self) -> str:
        folder = self.chance.choice(
            ["/work", "/work/ü b", "relative", "/a\nb", None, 3, "/" * 5000]
        )
        if self.chance.random() < 0.6:
            self.sessions += 1
            return self.request("session/new", {"cwd": folder, "mcpServers": []})
        return self.request("session/load", {"sessionId": self.session(), "cwd": folder})

    def _prompt(self) -> tuple[str, list[object]]:
        blocks: list[object] = [
            self._block() for _ in range(self.chance.choice([0, 1, 1, 1, 1, 2, 3, 6]))
        ]
        if self.chance.random() < 0.06:
            blocks = [text(self.chance.choice(["/clear", " /CLEAR\n"]))]
        prompt = self.chance.choice(["words", None, {}]) if self.chance.random() < 0.04 else blocks
        line = self.request("session/prompt", {"sessionId": self.session(), "prompt": prompt})
        return line, [json.loads(line)["id"]]

    def _block(self) -> object:
        words = self.chance.choice(WORDS) + str(self.chance.randrange(50))
        if self.chance.random() < 0.75:
            return text(words)
        return self.chance.choice(
            [
                png_block(self.chance.randrange(1, 5)),
                {"type": "image", "mimeType": "IMAGE/PNG", "data": "AAAA"},
                {"type": "image", "mimeType": "image/png", "data": "AAA"},
                {"type": "image", "mimeType": "image/png", "data": "AA=="},
                {"type": "image", "mimeType": "image/png", "data": "AB=="},
                {"type": "image", "mimeType": "image/png", "data": "AA==AA=="},
                {"type": "image", "mimeType": "image/png", "data": "AA\nAA"},
                {"type": "image", "mimeType": "image/png", "data": "ünï"},
                {"type": "image", "mimeType": "image/png", "data": ""},
                {"type": "image", "mimeType": "image/png"},
                {"type": "image", "mimeType": 3, "data": "AAAA"},
                {"type": "image", "mimeType": "image/tiff", "data": "AAAA"},
                {"type": "audio", "data": "AAAA"},
                {"type": "resource_link", "uri": "file:///etc/passwd", "name": "x"},
                {"type": "text"},
                {"type": "text", "text": self.chance.choice(VALUES)},
                {"type": self.chance.choice(VALUES)},
                {},
                "words",
                None,
            ]
        )

    def _odd(self) -> str:
        whole = self.request("session/new", [])
        return self.chance.choice(
            [
                "",
                "   ",
                "words",
                "[]",
                "3",
                "null",
                "[" * 5000,
                '{"a":' * 5000,
                whole[: self.chance.randrange(len(whole))],
                whole + "}",
                "\ufeff" + whole,
                '{"id": 1, "id": "two", "method": "x", "method": "y"}',
                '{"id": -0, "method": "x"}',
                '{"id": 1.0, "method": "x"}',
                '{"id": 1e3, "method": "x"}',
                '{"id": NaN, "method": "x"}',
                '{"id": true, "method": "x"}',
                '{"id": null, "method": "x"}',
                '{"id": [1], "method": "x"}',
                '{"id": 123456789012345678901234567890, "method": "x"}',
                '{"id": ' + "9" * 5000 + ', "method": "x"}',
                '{"id": "a\\/\\u00fc\\n", "method": "\\u00fc\\"{method}"}',
                '{"id": 4, "method": 3}',
                '{"id": 4, "result": {}}',
                '{"id": 01, "method": "x"}',
                '{"id": 5, "method": "initialize", "params": {"protocolVersion": true}}',
                '{"id": 5, "method": "initialize", "params": {"protocolVersion": 9.0}}',
                '{"id": 5, "method": "initialize", "params": {"protocolVersion": 99}}',
                '{"id": 5, "method": "initialize"}',
                '{"id": 6, "method": "session/close", "params": "x"}',
                '{"id": 6, "method": "session/close", "params": {"sessionId": [1, "a", null]}}',
                '{"method": "session/cancel"}',
                '{"method": "session/cancel", "params": {"sessionId": {}}}',
                '{"method": "session/prompt", "params": {}}',
                "\u2028{}",
                '{"id": 7, "method": "session/new", "params": {"cwd": "/a\\u0000"}',
            ]
        )


@pytest.fixture(name="sides")
def _sides(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Side, Side]]:
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    monkeypatch.setattr(acp, "MAX_SESSIONS", 5)
    monkeypatch.setattr(acp, "MAX_LINE", 200_000)
    # With T3 Code's side in Rust, too: both have the one key.
    rust = functools.partial(
        RustServer, more={"t3_state": str(paths.state_dir()), "t3_home": str(tmp_path)}
    )
    python = Side(AcpServer, tmp_path / "python", FakeFeed())
    program = Side(rust, tmp_path / "rust", FakeFeed())
    yield python, program
    python.client.close()
    program.client.close()


@pytest.mark.parametrize("seed", range(SEED, SEED + TALKS))
def test_both_write_the_same_in_the_same_conversation(sides: tuple[Side, Side], seed: int) -> None:
    talk = Talk(seed)
    for _ in range(STEPS):
        line, wanted = talk.line()
        python, rust = (side.tell(line, wanted) for side in sides)
        assert rust == python, line
        if talk.chance.random() < 0.1:
            _announce(sides, talk.chance)
        if talk.chance.random() < 0.1:
            _hold(sides, talk)
        if talk.chance.random() < 0.05:
            _push(sides, talk)
    python, rust = sides
    assert rust.files() == python.files()
    assert [(e, rust.named(str(f))) for e, f in rust.audited] == [
        (e, python.named(str(f))) for e, f in python.audited
    ]
    for mode, agent in python.agents.items():
        # The words with their pictures, in the bytes the model is given.
        assert rust.agents[mode].calls == agent.calls


def test_both_show_the_same_of_each_step(sides: tuple[Side, Side]) -> None:
    for side in sides:
        side.tell('{"id": 1, "method": "session/new"}')
    params = {"sessionId": "session-0~", "prompt": [text("steps")]}
    line = json.dumps({"id": 2, "method": "session/prompt", "params": params})
    python, rust = (side.tell(line, [2]) for side in sides)
    assert rust == python
    assert len(python) > MANY / 2


def _waits(side: Side) -> list[list[str] | None]:
    """Return what waits in each session, and None for one that is closed."""
    waits: list[list[str] | None] = []
    for session in side.known:
        try:
            waits.append(pending(side.client, session))
        except KeyError:
            waits.append(None)
    return waits


def _announce(sides: tuple[Side, Side], chance: random.Random) -> None:
    python, rust = sides
    if not any(waits is not None for waits in _waits(python)):
        return  # nobody would say when it had come
    label = chance.choice(["Reminder: ", "Reminder:  ", ""])
    words = f"{label}{chance.choice(WORDS)} {chance.random()}"  # none is there twice
    kind = chance.choice(["reminder", "watch"])
    for side in sides:
        side.feed.push(words, kind)
    assert wait_until(lambda: _heard(python, words) and _heard(rust, words), WAIT_S)
    assert _waits(rust) == _waits(python)


def _heard(side: Side, words: str) -> bool:
    return any(waits and waits[-1] == f"Jarvis: {words}" for waits in _waits(side))


def _push(sides: tuple[Side, Side], talk: Talk) -> None:
    """Send a prompt that Jarvis made, or one that was changed on the way."""
    chance = talk.chance
    item = Announcement(chance.randrange(1, 4), 1.0, "reminder", chance.choice(WORDS) or "x")
    words = t3push.message(item)
    if chance.random() < 0.4:
        at = chance.randrange(len(words))
        words = words[:at] + chance.choice("7a \n") + words[at + 1 :]
    if chance.random() < 0.3:
        words = f"\n {words} "
    block = {"sessionId": talk.session(), "prompt": [text(words)]}
    line = talk.request("session/prompt", block)
    python, rust = (side.tell(line, [json.loads(line)["id"]]) for side in sides)
    assert rust == python, line


def _held(talk: Talk) -> tuple[list[str], list[object]]:
    """Return a request that goes on, what is sent meanwhile, and the IDs of the late answers."""
    chance, session = talk.chance, talk.session()
    lines: list[str] = []
    wanted: list[object] = []

    def asks(words: str) -> None:
        params = {"sessionId": session, "prompt": [text(words)]}
        lines.append(talk.request("session/prompt", params))
        wanted.append(json.loads(lines[-1])["id"])

    stop = json.dumps({"method": "session/cancel", "params": {"sessionId": session}})
    asks("hold")
    for _ in range(chance.randrange(3)):  # all of these find it busy
        if chance.random() < 0.5:
            option = {"sessionId": session, "configId": "effort", "value": "low"}
            lines.append(talk.request("session/set_config_option", option))
        else:
            asks(chance.choice(["/clear", "tea"]))
    if chance.random() < 0.7:  # these wait for its end, in the one order that is sure
        lines.append(stop)
        for words in ["/clear"] * chance.randrange(3) + ["tea"] * chance.randrange(2):
            asks(words)
        lines += [stop] * chance.randrange(2)
    return lines, wanted


def _hold(sides: tuple[Side, Side], talk: Talk) -> None:
    """Talk to a session that answers a request."""
    lines, wanted = _held(talk)
    first = wanted[0]
    written = []
    for side in sides:
        before = {id(agent): len(agent.calls) for agent in side.agents.values()}
        began = len(side.client.raw)
        side.client.line(side.meant(lines[0]))

        def begins(side: Side = side, before: dict[int, int] = before, began: int = began) -> bool:
            answered = any(json.loads(line).get("id") == first for line in side.client.raw[began:])
            return answered or any(len(a.calls) > before[id(a)] for a in side.agents.values())

        assert wait_until(begins, WAIT_S)
        for line in lines[1:]:
            side.client.line(side.meant(line))
        side.client.line('{"id": "all", "method": "initialize", "params": {}}')
        assert wait_until(
            lambda side=side, began=began: '"all"' in "".join(side.client.raw[began:]), WAIT_S
        )
        for agent in side.agents.values():
            agent.release.put(None)
        lines_written = side.until(began, wanted)
        for agent in side.agents.values():
            agent.release = queue.Queue()
        written.append(sorted(lines_written))  # two that end at once may end in either order
    assert written[1] == written[0], lines


# What else runs in it


def test_nothing_the_program_starts_has_the_apps_input_or_output(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    monkeypatch.setattr(test_acp, "AcpServer", RustServer)
    with Client() as client:
        client.ask("initialize", {"protocolVersion": 1})
        process = Path(f"/proc/{cast('RustServer', client.server).program.pid}")
        # What a new program gets: the three every one has, and no other.
        assert (process / "fd/0").readlink() == Path("/dev/null")
        assert (process / "fd/1").readlink() == (process / "fd/2").readlink()
        for one in (process / "fd").iterdir():
            flags = (process / "fdinfo" / one.name).read_text(encoding="utf-8").split()[3]
            assert int(one.name) < 3 or int(flags, 8) & os.O_CLOEXEC, one.readlink()


# Nobody reads


def test_a_stop_and_the_end_do_not_wait_for_an_app_that_reads_nothing(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    agent, begun = KeptAgent(), threading.Event()

    def much(_words: str, hooks: Hooks, _pictures: Sequence[Picture]) -> str:
        begun.set()
        _called(hooks.draft)("x" * 1_000_000)  # more than the pipe holds
        return "done"

    agent.script = much
    server = RustServer(lambda _session, _mode: agent, io.StringIO(), more={"close_s": 0.3})
    into, back = server.program.stdin, server.program.stdout
    assert into is not None
    assert back is not None
    with into, back:
        into.write(b'{"id": 1, "method": "session/new"}\n')
        into.flush()
        session = json.loads(back.readline())["result"]["sessionId"]
        params = {"sessionId": session, "prompt": [text("go")]}
        into.write(json.dumps({"id": 2, "method": "session/prompt", "params": params}).encode())
        into.write(b"\n")
        into.flush()
        assert begun.wait(WAIT_S)
        time.sleep(0.2)  # the pipe is full now
        stop = {"method": "session/cancel", "params": {"sessionId": session}}
        into.write(json.dumps(stop).encode() + b"\n")
        into.close()
        try:
            assert server.program.wait(WAIT_S) == 0
        finally:
            server.kill()


@pytest.mark.parametrize("folder", ["/work/\\ud800x", "\\udc00/work", "/work\\ufdd0"])
def test_a_folder_with_half_a_character_is_none(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    monkeypatch.setattr(test_acp, "AcpServer", RustServer)
    agent = Talker()
    with Client(agent) as client:
        client.line(f'{{"id": 1, "method": "session/new", "params": {{"cwd": "{folder}"}}}}')
        client.response(1)
    assert not [turn for turn in agent.turns if turn[0] == "folder"]


# Ended in the middle


def test_a_program_that_is_killed_leaves_sessions_that_open(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    monkeypatch.setattr(test_acp, "AcpServer", RustServer)
    chance, session = _chance(3), ""
    store = tmp_path / "acp"
    for number in range(8):
        client = Client(KeptAgent(), store=store, models=MODELS)
        client.ask("initialize", {"protocolVersion": 1})
        if session:
            answer = client.ask("session/load", {"sessionId": session, "cwd": "/"})
            assert "result" in answer
        else:
            session = client.start()
        client.response(client.prompt(session, text(f"whole {number}")))
        client.prompt(session, text("cut off"))
        time.sleep(chance.random() / 200)
        cast("RustServer", client.server).kill()
        client.close()
        meta = json.loads((store / f"{session}.json").read_text(encoding="utf-8"))
        assert meta["model"] == "normal"
    assert not [path for path in store.iterdir() if ".bad-" in path.name]


# Into T3 Code, a stand-in for it


def test_an_announcement_is_sent_once_by_the_two_programs(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "userdata").mkdir(parents=True)
    config = {"commandPath": "/usr/bin/jarvisctl", "commandArgs": ["acp"]}
    settings = {"providerInstances": {"mine": {"config": config}}}
    (home / "userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    threads = [{"threadId": "one", "providerInstanceId": "mine", "settled": False}]
    (home / "threads").write_text(json.dumps(threads), encoding="utf-8")
    command = home / "t3"
    shell = shutil.which("sh")
    command.write_text(
        f'#!{shell}\nif [ "$2" = list ]; then cat "{home}/threads"; else cat >>"{home}/told"; fi\n',
        encoding="utf-8",
    )
    command.chmod(0o700)
    monkeypatch.setenv("T3CODE_HOME", str(home))
    monkeypatch.setattr(RustServer, "folders", tmp_path_factory, raising=False)
    more = {
        "t3_state": str(paths.state_dir()),
        "t3_home": str(home),
        "t3_command": str(command),
        "t3_is_on": True,
    }
    monkeypatch.setattr(test_acp, "AcpServer", functools.partial(RustServer, more=more))
    feed, words = FakeFeed(), "Reminder: tea"
    python = T3Push(str(command))
    with Client(follow=lambda: feed, pusher=python) as client:
        session = client.start("/work")
        feed.push(words)
        told = home / "told"
        assert wait_until(told.exists, WAIT_S)
        item = Announcement(1, 1.0, "reminder", words)
        assert wait_until(lambda: told.read_text(encoding="utf-8") == t3push.message(item), WAIT_S)
        assert python.push(item, ["/work"]) == {"/work"}  # it is told that this was done
        assert told.read_text(encoding="utf-8") == t3push.message(item)

        # The other way: what Python sent, Rust does not send again, and shows when it comes.
        second = Announcement(2, 1.0, "reminder", words)
        assert python.push(second, ["/work"]) == {"/work"}
        both = told.read_text(encoding="utf-8")
        feed.push(words)
        feed.push(words)
        assert wait_until(lambda: len(told.read_text(encoding="utf-8")) > len(both), WAIT_S)
        assert told.read_text(encoding="utf-8").count("announcement 2-") == 1
        client.response(client.prompt(session, text(t3push.message(second))))
        assert client.said() == "tea"
        assert client.agent.calls == []

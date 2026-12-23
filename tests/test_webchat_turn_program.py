"""Whole requests of Jarvis Web, each answered twice: by the turn in Python and by the one in Rust.

Both start the real engine and ask a model server that says what a test has it say. Whatever comes
of a request has to be the same: what the model is asked, to the byte, what the page is told, the
transcript, the audit log, the files, and what the chat keeps.
"""

import io
import itertools
import json
import re
import sys
import threading
from dataclasses import dataclass, field, fields, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast, override

import pytest
import turn_program
from PIL import Image
from webchat_engine import called, engine_sandbox, said

from jarvis import logfiles
from jarvis.config import ChatConfig, Config, ModelConfig
from jarvis.longterm.store import MemoryStore
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis.pictures import Picture
from jarvis.transcript import Transcript
from jarvis_host.notes import NotesStore
from jarvis_host.webchat import engine
from jarvis_host.webchat.attachments import UNREAD_PICTURES
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.proof import INTERRUPTED
from jarvis_host.webchat.sandbox import Limits
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

RUN = "ab" * 16
PLAN: dict[str, Any] = {"todos": [{"content": "Look it up", "status": "completed"}]}
LABELS = {"channel": "web", "source": "typed", "request": "ab12cd34", "account": "u1"}
CHAT = "20261222-101500-aaaaaa"
SUMMARY = {"summary": "They met at the harbour.", "folded": 1}
STOPPED = {"request": "And the pier?", "reply": "At the", "unfinished": "stopped"}
BIAS = {"1234": -4.0, "99": 2.5}
USAGE = {
    "prompt_tokens": 900,
    "completion_tokens": 20,
    "prompt_tokens_details": {"cached_tokens": 7},
}
TIMINGS = {"predicted_n": 20, "predicted_ms": 400.0}


# In place of the profile's own Jarvis, which takes long to start: two tools and few words.
TOOLS = """
import json, sys
def tool(name, effect):
    function = {"name": name, "description": f"The {name}.", "parameters": {"type": "object"}}
    schema = {"type": "function", "function": function}
    return {"schema": schema, "group": "core", "effect": effect, "origin": "web"}
for line in sys.stdin:
    asked = json.loads(line)
    if asked.get("describe"):
        tools = [tool("tide_table", False), tool("tide_save", True)]
        said = {"ready": {"prompt": "You are Jarvis.", "tools": tools, "described": {}}}
    elif "finish" in asked:
        said = {"finished": {"reply": asked["finish"], "notes": [], "checked": True}}
    else:
        continue
    print(json.dumps(said), flush=True)
"""


class _Strata(ThreadingHTTPServer):
    """A model server that gives its answers in order and keeps each question as it came."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.answers: list[Any] = []
        self.asked: list[bytes] = []
        self.missing = 0

    @property
    def model(self) -> StrataModel:
        url = f"http://127.0.0.1:{self.server_port}/v1"
        cfg = ModelConfig(base_url=url, model="fixture", request_timeout_s=30)
        return StrataModel(cfg, "a-key", logit_bias=BIAS)


class _Handler(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        strata = cast("_Strata", self.server)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        strata.asked.append(body)
        # A 400 is not asked again, and the test that asks for more than it has fails.
        strata.missing += not strata.answers
        answer = strata.answers.pop(0) if strata.answers else 400
        if isinstance(answer, int):
            words = json.dumps({"error": {"message": "It exceeds nothing."}}).encode()
            self._send(answer, "application/json", words)
            return
        answer = {**answer, "usage": answer.get("usage", USAGE), "timings": TIMINGS}
        if not json.loads(body).get("stream"):
            message = {name: answer.pop(name) for name in ("role", "content") if name in answer}
            reason = answer.pop("finish_reason")
            whole = {"choices": [{"message": message, "finish_reason": reason}], **answer}
            self._send(200, "application/json", json.dumps(whole).encode())
            return
        self._send(200, "text/event-stream", b"".join(_pieces(answer)))

    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _pieces(answer: dict[str, Any]) -> Generator[bytes]:
    """A streamed answer: its thinking, its words in two parts, its calls, and its counts."""
    beside = {name: answer.pop(name) for name in ("usage", "timings")}
    reason, text = answer.pop("finish_reason"), answer.get("content") or ""
    deltas: list[dict[str, Any]] = [{"role": "assistant", "content": None}]
    if thought := answer.get("reasoning_content"):
        deltas.append({"reasoning_content": thought})
    deltas += [{"content": part} for part in (text[:5], text[5:]) if part]
    calls = [{**call, "index": index} for index, call in enumerate(answer.get("tool_calls", ()))]
    if calls:
        deltas.append({"tool_calls": calls})
    for delta in deltas:
        yield _event({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    yield _event({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
    yield _event({"choices": [], **beside})
    yield b"data: [DONE]\n\n"


def _event(chunk: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(chunk)}\n\n".encode()


@dataclass
class Told:
    """All that came of a request, but for its times and the names nobody chose."""

    ended: str = ""
    asked: list[str] = field(default_factory=list)
    events: list[tuple[str, object]] = field(default_factory=list)
    saved: list[object] = field(default_factory=list)
    # The checkpoints as they came, to go on from.
    whole: list[dict[str, Any]] = field(default_factory=list, compare=False)
    stats: object = None
    spent: Spent | None = None
    memory: object = None
    summary: object = None
    audit: list[object] = field(default_factory=list)
    transcript: dict[str, object] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)

    @property
    def first(self) -> dict[str, Any]:
        """The first question to the model."""
        return json.loads(self.asked[0])

    def of(self, kind: str) -> list[Any]:
        """The events of this kind."""
        return [value for name, value in self.events if name == kind]


NAMED = re.compile(r"[0-9a-f]{32}\.(png|jpg)")
CHANGING = {
    "seconds",
    "ts",
    "at",
    "when",
    "uid",
    "attempt",
    "elapsed_ms",
    "began",
    "tps",
    "timestamp",
    "uuid",
    "parentUuid",
}


def _plain(value: object) -> Any:  # ruff: ignore[any-type] - as it was
    """`value` without what is another at each run."""
    match value:
        case dict():
            kept = cast("dict[str, object]", value)
            return {name: "" if name in CHANGING else _plain(it) for name, it in kept.items()}
        case list():
            return [_plain(it) for it in cast("list[object]", value)]
        case str():
            return NAMED.sub(r"\1", value)
        case _:
            return value


def _differences(one: Any, other: Any, at: str) -> list[str]:  # ruff: ignore[any-type] - JSON
    """Where two results differ, and how."""
    match one, other:
        case {}, {}:
            names = sorted({*one, *other}, key=str)
            pairs = [(one.get(name, "-"), other.get(name, "-"), f"{at}.{name}") for name in names]
        case [*_], [*_] if len(one) == len(other):
            pairs = [(a, b, f"{at}[{n}]") for n, (a, b) in enumerate(zip(one, other, strict=True))]
        case str(), str() if one != other:
            same = itertools.takewhile(
                lambda both: both[0] == both[1], zip(one, other, strict=False)
            )
            start = max(sum(1 for _ in same) - 60, 0)
            return [f"{at}: {one[start:][:300]} != {other[start:][:300]}"]
        case _:
            return [] if one == other else [f"{at}: {one} != {other}"]
    return [line for pair in pairs for line in _differences(*pair)]


def _files(folder: Path) -> list[tuple[str, Path]]:
    found = sorted(file for file in folder.rglob("*") if file.is_file())
    return [(NAMED.sub(r"\1", str(file.relative_to(folder))), file) for file in found]


def _is_tick(event: object) -> bool:
    return isinstance(event, dict) and event.get("kind") == "progress"


def _rows(file: Path) -> list[object]:
    if not file.is_file():
        return []
    return [_plain(json.loads(line)) for line in file.read_text(encoding="utf-8").splitlines()]


def _answered(  # ruff: ignore[too-many-positional-parameters] - all that one side needs
    sandbox: EngineSandbox,
    reply: Callable[..., str],
    answers: tuple[Any, ...],
    more: dict[str, Any],
    place: Callable[[Path, Path], None] | None,
    turn: WebTurn,
) -> Told:
    """Have one side answer, and return what came of it."""
    workspace, told, stats = sandbox.workspaces.mount("p1"), Told(), dict[str, object]()
    profile = workspace.parents[1] / "profiles" / "p1"
    for part in ("home", "config/jarvis", "state/jarvis", "data"):
        (profile / part).mkdir(parents=True, exist_ok=True)
    if place is not None:
        place(profile, workspace)

    def saves(state: dict[str, object]) -> None:
        told.whole.append(state)
        told.saved.append(_plain(state))

    def hears(kind: str) -> Callable[[object], None]:
        return lambda value: told.events.append((kind, _plain(value)))

    kinds = ("step", "context", "compacted", "todos", "steered", "model_wait")
    given = {"session": CHAT, "history": [], **{kind: hears(kind) for kind in kinds}, **more}
    with _Strata() as strata, logfiles.request_labels(**LABELS):
        strata.answers = list(answers)
        threading.Thread(target=strata.serve_forever, daemon=True).start()
        try:
            told.ended = reply(
                sandbox, profile, strata.model, given.pop("history"), given.pop("words"),
                cancelled=lambda: False, draft=lambda _text: None, web_turn=turn, stats=stats,
                checkpoint=saves, **given,
            )  # fmt: skip
        except (ModelError, ModelCancelledError, WorkspaceError) as error:
            told.ended = type(error).__name__
        finally:
            strata.shutdown()
    assert not strata.missing
    told.asked = [NAMED.sub(r"\1", body.decode()) for body in strata.asked]
    # How far an answer is depends on the moment it is looked at.
    told.events = [event for event in told.events if not _is_tick(event[1])]
    told.spent = cast("Spent | None", stats.pop("spent", None))
    told.stats, told.memory, told.summary = _plain(stats), _plain(turn.memory), turn.summary
    state = profile / "state" / "jarvis"
    told.audit = _rows(state / "audit.jsonl")
    for name, file in _files(state / "transcripts"):
        told.transcript[name] = _rows(file) if file.suffix == ".jsonl" else file.read_bytes()
    told.files = {name: file.read_bytes() for name, file in _files(workspace)}
    return told


@dataclass
class Both:
    """A place for each side, and the engine in it."""

    root: Path
    monkeypatch: pytest.MonkeyPatch
    # What is another at this server than usual.
    limits: Limits | None = None
    program: Path | None = None
    # Whether the profile's own Jarvis says what the model is told. Else a small script does.
    has_own_tools: bool = False
    count: int = 0

    def ask(
        self,
        *answers: Any,  # ruff: ignore[any-type] - an answer, or the number of an error
        words: str = "When is high water?",
        place: Callable[[Path, Path], None] | None = None,
        turn: Callable[[], WebTurn] = lambda: WebTurn(run_id=RUN),
        **more: Any,  # ruff: ignore[any-type] - whatever `reply` takes
    ) -> Told:
        """Have both sides answer the same, and return what came of it."""
        self.count += 1
        python, rust = (
            _answered(self._sandbox(side), reply, answers, {**more, "words": words}, place, turn())
            for side, reply in (("python", EngineSandbox.reply), ("rust", turn_program.reply))
        )
        for part in (part for part in fields(Told) if part.compare):
            one, other = getattr(rust, part.name), getattr(python, part.name)
            differences = _differences(one, other, part.name)
            assert not differences
            assert one == other
        return python

    def _sandbox(self, side: str) -> EngineSandbox:
        """What answers the requests of a side, in a place of its own."""
        root = self.root / side / str(self.count)
        sandbox = engine_sandbox(root, self.monkeypatch)
        if not self.has_own_tools:
            root.mkdir(parents=True)
            (root / "tools.py").write_text(TOOLS, encoding="utf-8")
            beside = [sys.executable, str(root / "tools.py")]
            self.monkeypatch.setattr(engine, "worker_command", lambda *_a, **_k: beside)
        limits = self.limits or sandbox.setup.limits
        setup = replace(sandbox.setup, limits=limits)
        return replace(sandbox, setup=setup, program=self.program or sandbox.program)


def _exchange(words: str, reply: str, **more: object) -> list[dict[str, Any]]:
    return [{"role": "user", "content": words}, {"role": "assistant", "content": reply, **more}]


@pytest.fixture(name="both")
def _both(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Both:
    turn_program.require_turn()
    return Both(tmp_path, monkeypatch)


def test_a_first_request_is_answered(both: Both) -> None:
    both.has_own_tools = True
    told = both.ask(said("At noon."))
    assert told.ended == "At noon."
    assert {tool["function"]["name"] for tool in told.first["tools"]} >= {"read_file", "web_search"}
    assert told.first["logit_bias"] == BIAS
    assert told.spent == Spent(900, 20, 7)
    assert told.audit
    assert told.transcript
    assert told.saved


def test_what_the_chat_holds_stands_before_the_request(both: Both) -> None:
    read = {"request": "The page.", "reply": "Boats.", "outside": "web", "private": False}
    history = [
        *_exchange("What does the page say?", "It is about boats.", memory=read),
        *_exchange("And the pier?", "At the", stopped=True, memory=STOPPED),
        *_exchange("Thanks.", "You're welcome."),
    ]
    thinks = {**said("At noon."), "reasoning_content": "The page says so."}
    told = both.ask(thinks, history=history)
    assert "It is about boats." in told.asked[0] or "Boats." in told.asked[0]
    assert told.memory is not None
    assert cast("dict[str, object]", told.memory)["outside"] == "memory"
    # Its thinking may repeat the page as Jarvis's own words, so only a clean turn keeps it.
    assert "thought" not in cast("dict[str, object]", told.memory)
    assert cast("dict[str, object]", both.ask(thinks).memory)["thought"]


def test_a_summary_stands_for_the_exchanges_it_covers(both: Both) -> None:
    history = [*_exchange("Hello.", "Hello."), *_exchange("Which pier?", "The north one.")]
    told = both.ask(
        said("At noon."),
        history=history,
        turn=lambda: WebTurn(run_id=RUN, prior_summary=SUMMARY),
    )
    assert "They met at the harbour." in told.asked[0]
    assert "The north one." in told.asked[0]
    assert "Hello." not in told.asked[0]


@pytest.mark.parametrize("effort", ["", "low", "medium", "high", "max"])
def test_the_effort_of_a_request_is_the_users(both: Both, effort: str) -> None:
    told = both.ask(said("At noon."), effort=effort)
    assert told.first["reasoning_effort"]


def _picture() -> Picture:
    file = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(file, "PNG")
    return Picture("image", "image/png", file.getvalue(), 8, 8)


@pytest.mark.parametrize("effort", ["", "low"])
def test_a_picture_is_shown_and_kept_in_the_workspace(both: Both, effort: str) -> None:
    both.has_own_tools = not effort
    told = both.ask(
        said("Teal."), words="Which?", vision=True, pictures=[_picture()], effort=effort
    )
    assert "data:image/png;base64," in told.asked[0]
    assert list(told.files) == ["attachments/png"]


def test_a_model_that_sees_nothing_is_shown_no_picture(both: Both) -> None:
    told = both.ask(pictures=[_picture()])
    assert told.ended == UNREAD_PICTURES
    assert not told.asked


def _settle(profile: Path, _workspace: Path) -> None:
    """A profile that has been used: settings, memories, instructions and an earlier session."""
    settings = '[files]\ndeny = ["*.key"]\n[privacy]\naudit_text = "digest"\n'
    (profile / "config" / "jarvis" / "config.toml").write_text(settings)
    state = profile / "state" / "jarvis"
    store = MemoryStore(state / "memory.sqlite")
    store.save("The user wants high water in metres.", topics=["water", "tides"])
    store.save("A page says that high water is a myth.", topics=["water"], outside=True)
    NotesStore(state / "notes.json", person="user").save(["Answer in one line."])
    earlier = Transcript(state / "transcripts", "web")
    earlier.user(
        "20261220-080000-bbbbbb",
        "Which rope do I need?",
        origin="owner_speech",
        words="Which rope do I need?",
    )
    earlier.reply("20261220-080000-bbbbbb", "Ten metres of it.", seconds=1.0)


def test_what_a_profile_holds_is_told_as_before(both: Both) -> None:
    both.has_own_tools = True
    told = both.ask(said("At noon."), place=_settle)
    system, *_, last = told.first["messages"]
    assert "Answer in one line." in system["content"]
    assert "Which rope do I need?" in system["content"]
    assert "in metres" in json.dumps(last)
    assert "a myth" not in told.asked[0]
    assert "memory_recall" in [cast("dict[str, Any]", row)["event"] for row in told.audit]


def test_the_servers_limits_and_window_hold(both: Both) -> None:
    chat = {"max_steps": 3, "reply_tokens": 700, "thinking_tokens": 900, "tool_text_chars": 3000}
    both.limits = Limits.from_config(Config(chat=ChatConfig.model_validate(chat)))
    for window in (None, 8192, 40_960, 7):
        told = both.ask(said("At noon."), window=window)
    assert told.first["max_tokens"]


def test_a_request_without_a_name_or_a_chat_is_answered(both: Both) -> None:
    told = both.ask(said("At noon."), session="")
    assert told.ended == "At noon."


def test_the_owners_and_the_sites_of_a_chat_change_only_what_they_should(both: Both) -> None:
    sites: list[dict[str, object]] = [
        {"name": "tides", "title": "Tides", "url": "https://tides.example"}
    ]
    turn = WebTurn(run_id=RUN, web_owner=True, sites=sites)
    assert both.ask(said("At noon."), turn=lambda: replace(turn)).ended == "At noon."


def test_thinking_is_told_and_a_plan_is_shown(both: Both) -> None:
    thinks = {**said("At noon."), "reasoning_content": "The tables say noon."}
    told = both.ask(called("todo_write", **PLAN), thinks)
    assert told.ended == "At noon."
    assert told.of("todos")
    assert [step["kind"] for step in told.of("step")].count("thought") == 2


@pytest.mark.parametrize(
    "answers",
    [
        (500, said("At noon.")),
        (400,),
        ({**said("At"), "finish_reason": "length"}, said("At noon.")),
        (said(""), said("At noon.")),
        (said(""),) * 6,
    ],
)
def test_a_model_that_fails_ends_the_request_in_the_same_words(
    both: Both, answers: tuple[Any, ...]
) -> None:
    assert both.ask(*answers).ended


def test_what_a_restart_cut_is_gone_on_with_or_told(both: Both) -> None:
    cut = {"version": ENGINE_CHECKPOINT, "run": RUN, "state": None, "finished": {}}
    more = {"steers": ["At the pier."], "provenance": {"outside": ["web"], "private": True}}
    told = both.ask(said("At noon."), resume={**cut, **more})
    assert "At the pier." in told.asked[0]
    assert cast("dict[str, object]", told.memory)["outside"] == "web"
    assert "request" not in [cast("dict[str, Any]", row)["event"] for row in told.audit]
    first = both.ask(called("todo_write", **PLAN), said("At noon."))
    *_, halfway, _ = (one for one in first.whole if one["state"])
    goes_on = both.ask(said("At one."), resume=halfway)
    assert goes_on.ended == "At one."
    for resume in ({"version": 1, "words": "x"}, None):
        lost = both.ask(resume=resume, turn=lambda: WebTurn(run_id=RUN, recovering=True))
        assert lost.ended == INTERRUPTED
        assert not lost.asked


def test_nothing_is_asked_while_the_engine_is_missing(both: Both) -> None:
    both.program = both.root / "gone"
    told = both.ask()
    assert told.ended == ModelError.__name__
    assert not told.audit


def test_a_long_chat_is_made_smaller(both: Both) -> None:
    history = [
        message
        for number in range(12)
        for message in _exchange(
            f"What of tide {number}?", f"Tide {number}: " + "high water " * 700
        )
    ]
    kept = json.dumps({"summary": "They spoke of tides."})
    told = both.ask(said(kept), said(kept), said("At noon."), history=history, window=16_384)
    assert told.of("compacted")
    assert len(told.asked) > 1

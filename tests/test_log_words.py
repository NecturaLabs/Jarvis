"""No log holds what anyone wrote, said, heard or read: whole requests, with every word marked."""

import json
import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import pytest
from test_voice import CFG, REQUEST, SILENCE, Idle, Mic, PcAudio, Speaker, Vad, Wake
from test_voice import Agent as VoiceAgent
from turn_program import RustEngine
from waiting import wait_until
from webchat_engine import PROGRAM, require_sandbox

from jarvis import logfiles, logline, steplog
from jarvis.agent import Hooks
from jarvis.agent.turn import Cues
from jarvis.audit import AuditLog
from jarvis.config import ModelConfig, ToolsConfig
from jarvis.model import StrataModel
from jarvis_host.audio import Speaker as RealSpeaker
from jarvis_host.audioerror import AudioError
from jarvis_host.logsetup import quiet_libraries
from jarvis_host.schedule import Due, Job
from jarvis_host.voice import PcListener, VoiceLoop
from jarvis_host.webchat import sandbox, weblog
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.chaterrors import ChatStoppedError
from jarvis_host.webchat.server import Handler, Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from contextlib import AbstractContextManager
    from pathlib import Path

    from test_voice import Step

    from jarvis.policy import Origin

type Logs = Callable[[], list[dict[str, Any]]]

ASKED = "marzipan"  # in what the user says or writes
ANSWERED = "quagmire"  # in what the model answers
READ = "zeppelin"  # in a tool's arguments and what comes back
DIGEST = "c0" * 32  # of the browser's sign-in cookie
WORDS = (ASKED, ANSWERED, READ, DIGEST)
REQUEST_ID = "a1" * 16


@pytest.fixture
def sandboxed() -> None:
    """Skip a test of the engine where it cannot run, before `logs` wants something logged."""
    require_sandbox()


@pytest.fixture
def logs(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Logs]:
    """Log everything there is to files; at the end no word may be in one, nor on stderr."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    level, folder = root.level, tmp_path / "logs"
    root.setLevel(logging.DEBUG)
    stderr = os.fdopen(os.dup(2), "w")
    shown = logging.StreamHandler(stderr)
    shown.setFormatter(logline.PlainFormatter())
    root.addHandler(shown)
    quiet_libraries()
    files = logfiles.LogFiles(folder, "test", max_bytes=1 << 24, keep_days=7)
    files.setFormatter(logfiles.JsonFormatter("test"))
    root.addHandler(files)

    def written() -> str:
        return "".join(file.read_text(encoding="utf-8") for file in sorted(folder.glob("*/*")))

    printed = [""]

    def lines() -> list[dict[str, Any]]:
        """Return what this process logged, and what the program for a web request did."""
        printed[0] += capfd.readouterr().err
        program = [line for line in printed[0].splitlines() if line.startswith('{"ts"')]
        said = [json.loads(line) for line in written().splitlines()]
        return said + [{"process": "jarvis-web", **json.loads(line)} for line in program]

    try:
        yield lines
        everything = written() + printed[0] + capfd.readouterr().err
        assert everything
        assert not [word for word in WORDS if word in everything.casefold()]
    finally:
        root.removeHandler(files)
        root.removeHandler(shown)
        root.setLevel(level)
        files.close()
        stderr.close()


def _speak(
    agent: VoiceAgent, *steps: Step, heard: str = "Hi.", speaker: Speaker | None = None
) -> AuditLog:
    """Run a voice loop over a microphone that hears `steps`; return its audit log."""
    audit = AuditLog(None)
    ears = (Mic(*steps), Wake(), Vad())
    loop = VoiceLoop(agent, *ears, speaker or Speaker(), CFG, lambda _samples: heard, audit=audit)
    loop.run(lambda: False)
    return audit


def _named(logs: Logs, name: str) -> list[dict[str, Any]]:
    return [line for line in logs() if line.get("event") == name]


def test_a_spoken_request_is_followed_by_one_id_and_without_its_words(logs: Logs) -> None:
    agent = VoiceAgent(lambda _text, _hooks, _origin: f"The {ANSWERED} is done.")

    audit = _speak(agent, *REQUEST, heard=f"Buy {ASKED}.")

    assert agent.calls
    (ended,) = _named(logs, "voice.request.ended")
    assert (ended["outcome"], ended["answered"], ended["channel"]) == ("ok", True, "voice")
    (timing,) = (e for e in _named(logs, "agent.noted") if e["what"] == "voice_timing")
    assert timing["stt_s"] >= 0
    assert timing["request"] == ended["request"]
    assert {e["request_id"] for e in audit.events if e["event"] == "voice_timing"} == {
        ended["request"]
    }


def test_two_spoken_requests_have_two_ids(logs: Logs) -> None:
    _speak(VoiceAgent(), *REQUEST, *REQUEST)

    first, second = _named(logs, "voice.request.ended")
    assert first["request"] != second["request"]


def test_a_spoken_request_that_fails_says_how_and_where_without_its_words(logs: Logs) -> None:
    def fail(text: str, _hooks: Hooks, _origin: Origin) -> str:
        msg = f"cannot do {text}"
        raise ValueError(msg)

    class Broken(Speaker):
        @override
        def say(self, text: str) -> None:
            msg = f"cannot say {text}"
            raise RuntimeError(msg)

    _speak(VoiceAgent(fail), *REQUEST, heard=f"Buy {ASKED}.", speaker=Broken())

    (ended,) = _named(logs, "voice.request.ended")
    assert (ended["outcome"], ended["error"]) == ("failed", "ValueError")
    failed = next(line for line in logs() if "ValueError" in line.get("exc", ""))
    assert failed["request"] == ended["request"]
    assert "in fail" in failed["exc"]


class _Strata(ThreadingHTTPServer):
    """A model server on this PC that calls a tool with marked words, then answers with others."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Answers)
        self.asked: list[dict[str, Any]] = []
        self.fails = False

    def model(self) -> StrataModel:
        url = f"http://127.0.0.1:{self.server_address[1]}/v1"
        return StrataModel(ModelConfig(base_url=url, model="fixture"), "fixture", pin_prefix=False)


class _Answers(BaseHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        return

    def _answer(self, body: bytes, status: int = 200, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        model = {"id": "fixture", "status": {"value": "loaded"}, "context_length": 49152}
        self._answer(json.dumps({"data": [model]}).encode())

    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "messages" not in asked:
            self._answer(b"{}")
            return
        strata = cast("_Strata", self.server)
        strata.asked.append(asked)
        if strata.fails:
            self._answer(json.dumps({"error": {"message": f"no {ASKED}"}}).encode(), 400)
            return
        if len(strata.asked) == 1:
            wanted = {"path": f"{READ}.txt"}
            call = {"name": "read_file", "arguments": json.dumps(wanted)}
            delta: dict[str, Any] = {
                "tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": call}]
            }
            finish = "tool_calls"
        else:
            delta, finish = {"content": f"The {ANSWERED} is ready."}, "stop"
        piece = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        self._answer(
            f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n".encode(), kind="text/event-stream"
        )


@pytest.fixture
def strata() -> Iterator[_Strata]:
    server = _Strata()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


class _Folders(Workspaces):
    """Workspaces that are plain folders: no disk image is made or mounted."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, root)

    @override
    def mount(self, profile: str) -> Path:
        folder = self.root / profile / "workspace"
        folder.mkdir(parents=True, exist_ok=True)
        return folder


def _at_rest(before: set[threading.Thread]) -> bool:
    """Whether no request is worked on and no chat is being named, which begins as one ends.

    `before` holds the threads from before the test: another test may have left some.
    """
    busy = {"jarvis-web-run", "jarvis-web-titles"}
    return not busy & {thread.name for thread in set(threading.enumerate()) - before}


def _send(
    tmp_path: Path,
    strata: _Strata,
    monkeypatch: pytest.MonkeyPatch,
    ids: tuple[str, ...] = (REQUEST_ID,),
) -> list[dict[str, Any]]:
    """Send messages to a whole Jarvis Web on the real engine; return the last one's events."""
    monkeypatch.setattr(Handler, "_session_key", lambda _self: DIGEST)
    python = sandbox.Sandbox(_Folders(tmp_path / "workspaces"))
    engine = RustEngine(python, PROGRAM, tools=ToolsConfig.without_program())
    service = ChatService(strata.model(), sandbox=engine)
    server = Server(0, Site("", tmp_path / "web", service))
    before = set(threading.enumerate())
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    body, events = {"message": f"Buy {ASKED}."}, []
    try:
        with httpx.Client(
            base_url=origin, headers={"Origin": origin}, timeout=60, trust_env=False
        ) as client:
            client.post("/api/consent", json={"version": TERMS_VERSION})
            for request in ids:
                with client.stream("POST", "/api/send", json=body | {"request": request}) as reply:
                    events = [json.loads(line) for line in reply.iter_lines() if line]
                # Not only until the run is over: naming the chat asks the model server after it,
                # and the test closes that server.
                assert wait_until(lambda: _at_rest(before)), "the run or the naming never ended"
    finally:
        server.shutdown()
        server.server_close()
    return events


@pytest.mark.usefixtures("sandboxed")
def test_a_web_message_is_followed_by_the_pages_own_id_through_its_engine(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _send(tmp_path, strata, monkeypatch)

    assert events[-1]["type"] == "done", events[-1]
    assert ANSWERED in json.dumps(events)
    lines = [line for line in logs() if line.get("request") == REQUEST_ID]
    names = [line.get("event") for line in lines]
    assert names.count("web.run.ended") == 1
    by_process: dict[str, set[str | None]] = {}
    for line in lines:
        by_process.setdefault(line["process"], set()).add(line.get("event"))
    # It passes on what the engine and the tools log, too.
    from_all = {"model.call.ended", "engine.request.ended", "program.refused"}
    assert from_all <= by_process["jarvis-web"]
    assert len({line["account"] for line in lines if "account" in line}) == 1

    def naming() -> set[str]:  # the call that names the chat, which starts once the answer is out
        ended = _named(logs, "model.call.ended")
        return {line["request"] for line in ended if line["process"] == "test"}

    assert wait_until(lambda: bool(naming())), "the chat got no name"
    assert naming() == {REQUEST_ID}


@pytest.mark.usefixtures("sandboxed")
def test_a_web_message_the_model_fails_says_so_under_the_same_id(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strata.fails = True

    _send(tmp_path, strata, monkeypatch)

    calls = [line for line in _named(logs, "model.call.ended") if line.get("request") == REQUEST_ID]
    (failed,) = (line for line in calls if line["process"] == "jarvis-web")  # asked once
    assert failed["outcome"] == "failed"
    (ended,) = _named(logs, "web.run.ended")  # the page shows a reply that says so, not an error
    assert (ended["outcome"], ended["error"], ended["level"]) == ("failed", "ModelError", "WARNING")


@pytest.mark.usefixtures("sandboxed")
def test_a_web_message_that_fails_is_found_by_the_reference_the_page_shows(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> str:
        msg = f"cannot answer: Buy {ASKED}."
        raise RuntimeError(msg)

    monkeypatch.setattr(RustEngine, "reply", fail)

    events = _send(tmp_path, strata, monkeypatch)

    (error,) = (event for event in events if event["type"] == "error")
    assert REQUEST_ID.startswith(error["reference"])
    lines = [line for line in logs() if str(line.get("request", "")).startswith(error["reference"])]
    (ended,) = (line for line in lines if line.get("event") == "web.run.ended")
    assert (ended["outcome"], ended["error"]) == ("failed", "RuntimeError")
    assert any("in fail" in line.get("exc", "") for line in lines)


def test_a_web_request_that_breaks_has_its_id_beside_the_traceback(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: Handler) -> None:
        msg = f"cannot show {READ}"
        raise ValueError(msg)

    monkeypatch.setattr(Handler, "do_GET", fail)
    server = Server(0, Site("", tmp_path / "web", ChatService(strata.model())))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://127.0.0.1:{server.server_address[1]}/api/me", trust_env=False)
    finally:
        server.shutdown()
        server.server_close()

    (ended,) = _named(logs, "web.request.ended")
    (broken,) = (line for line in logs() if "in fail" in line.get("exc", ""))
    assert (ended["outcome"], broken["request"]) == ("failed", ended["request"])


@pytest.mark.usefixtures("sandboxed")
def test_a_message_stopped_in_line_does_not_show_the_waits_of_the_one_before(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seated = cast("Callable[..., AbstractContextManager[float]]", ChatService.seated)
    turns: list[None] = []

    @contextmanager
    def once(*where: object) -> Generator[float]:
        turns.append(None)
        if len(turns) > 1:
            raise ChatStoppedError
        with seated(*where) as waited:
            yield waited

    monkeypatch.setattr(ChatService, "seated", once)

    _send(tmp_path, strata, monkeypatch, (REQUEST_ID, "b2" * 16))

    first, second = _named(logs, "web.run.ended")
    assert (first["outcome"], second["outcome"]) == ("ok", "stopped")
    assert "waited_ms" in first
    assert "waited_ms" not in second


def test_a_client_that_goes_quiet_in_its_request_is_a_timeout(
    logs: Logs, strata: _Strata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def quiet(_self: Handler) -> None:
        raise TimeoutError

    monkeypatch.setattr(Handler, "do_GET", quiet)
    server = Server(0, Site("", tmp_path / "web", ChatService(strata.model())))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://127.0.0.1:{server.server_address[1]}/api/me", trust_env=False)
    finally:
        server.shutdown()
        server.server_close()

    assert [line["outcome"] for line in _named(logs, "web.request.ended")] == ["timeout"]


def test_what_pc_audio_asked_is_told_from_the_microphone(logs: Logs) -> None:
    pc = PcListener(PcAudio(*[SILENCE] * 3, *REQUEST, *[SILENCE] * 8), Wake(), Vad())
    agent = VoiceAgent()
    ears = (Mic(Idle(agent.called.is_set), *[SILENCE] * 3), Wake(), Vad())
    audit = AuditLog(None)
    loop = VoiceLoop(agent, *ears, Speaker(), CFG, lambda _samples: "Hi.", audit=audit, pc=pc)
    loop.run(lambda: False)

    assert wait_until(lambda: _named(logs, "voice.request.ended") != [])
    assert {line["source"] for line in _named(logs, "voice.request.ended")} == {"pc"}


def test_what_fails_while_a_reply_is_spoken_has_the_requests_id(logs: Logs) -> None:
    def voice(_text: str) -> tuple[bytes, int]:
        raise RuntimeError

    speaker = RealSpeaker(voice, player=lambda _rate: ["true"])
    for request in ("0f3c5a7e", "1f3c5a7e"):  # the speaker's one thread serves both
        with logfiles.request_labels(channel="voice", source="mic", request=request):
            speaker.queue("Done.")
            with pytest.raises(AudioError):
                speaker.wait()

    failed = [line["request"] for line in logs() if "speech synthesis failed" in line["msg"]]
    assert failed == ["0f3c5a7e", "1f3c5a7e"]


def test_a_waiting_line_that_fails_has_the_requests_id(logs: Logs) -> None:
    def fail() -> None:
        raise RuntimeError

    with logfiles.request_labels(channel="voice", source="mic", request="0f3c5a7e"):
        lines = Cues(Hooks(waking=fail, still_waiting=fail), still_waiting_s=0.0)
        lines.start()
        assert wait_until(lambda: len(logs()) == 2)
        lines.settle()

    assert {line["request"] for line in logs()} == {"0f3c5a7e"}


def test_connections_turned_away_get_one_line_for_many(logs: Logs) -> None:
    now = [100.0]
    turned_away = weblog.TurnedAway(lambda: now[0])
    for _ in range(500):
        turned_away.one_more()
    turned_away.rest()  # a connection that was let in, too soon for a line
    now[0] += weblog.FLOOD_S
    turned_away.rest()
    turned_away.one_more()
    turned_away.rest(at_the_end=True)

    assert [line["times"] for line in _named(logs, "web.refused")] == [1, 499, 1]


def test_a_reminder_is_no_spoken_request(logs: Logs) -> None:
    job = Job(3, "remind", f"take the {READ} out", "none", "", (), 0, 1000.0)
    due = iter([[Due(job, 5.0)]])
    audit = AuditLog(None)
    ears = (Mic(*[SILENCE] * 3), Wake(), Vad())
    loop = VoiceLoop(
        VoiceAgent(),
        *ears,
        Speaker(),
        CFG,
        lambda _samples: "",
        audit=audit,
        due=lambda: next(due, []),
    )
    loop.run(lambda: False)

    (ended,) = _named(logs, "voice.request.ended")
    assert ended["source"] == "job"


def test_what_the_agent_notes_is_logged_as_names_and_numbers(logs: Logs) -> None:
    steplog.noted("tool_call", {"op": "read_file", "verdict": "run", "args": {"path": READ}})
    steplog.noted("tool_denied", {"op": READ, "reason": f"unknown operation {READ!r}"})
    steplog.noted("tool_denied", {"op": "open_app", "reason": "not available in the sandbox"})
    steplog.noted("model_call", {"level": 3, "name": 4, "message": ASKED, "prompt_tokens": 12})
    steplog.noted("sound_not_played", {"reason": READ, "stopped": True})

    started, unknown, denied, call, sound = logs()
    assert (started["event"], started["op"], started["verdict"]) == (
        "tool.call.started",
        "read_file",
        "run",
    )
    assert "op" not in unknown
    assert (denied["op"], denied["reason"]) == ("open_app", "not-available-in-the-sandbox")
    assert (call["what"], call["prompt_tokens"]) == ("model_call", 12)
    assert (sound["reason"], sound["stopped"]) == ("other", True)


def test_what_a_sandboxed_engine_says_of_itself_is_logged_only_by_its_own_lines(
    logs: Logs, tmp_path: Path
) -> None:
    AuditLog(None).record("request")

    for audit in (AuditLog(None), AuditLog(tmp_path)):  # a folder: nothing can be written there
        audit.record(READ, by="engine", op=READ, verdict=ANSWERED, **{READ: 1})

    assert any("could not be written" in line["msg"] for line in logs())
    assert [line["what"] for line in _named(logs, "agent.noted")] == ["request"]


def test_a_library_is_quoted_without_the_values_it_logs(logs: Logs) -> None:
    logging.getLogger("trafilatura.core").warning("not a page: %s", f"https://example.com/{READ}")
    logging.getLogger("hpack.hpack").debug("Decoded %s", READ)

    (line,) = logs()
    assert line["msg"] == "not a page: %s"

"""What Python still does of the web server's end of the engine, the same as in Rust.

`contracts/cases/web_engine.json` holds what went in and what came of it. The Rust tests of the same
file are in `host-rs/web/src/engine/`.
"""

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx

from jarvis.config import ModelConfig
from jarvis.efforts import LEVELS, Routing
from jarvis.jsonutil import obj, unbroken_json
from jarvis.model import ModelError, StrataModel
from jarvis.policy import Origin
from jarvis.redact import TYPING, typed
from jarvis.transcript import Transcript, index_note
from jarvis_host.enginelink import ask_model, completion, failure
from jarvis_host.webchat import sandbox, seccomp, usrview
from jarvis_host.webchat.webfilter import known, leaving

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

    from jarvis.model import Delta
    from jarvis_host.webchat.store import Message

CASES = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/web_engine.json").read_text(encoding="utf-8")
)


def _cases(part: str) -> list[dict[str, Any]]:
    """Return the cases of one part, with `<long>` in each as long as the case says."""
    return [
        json.loads(json.dumps(case).replace("<long>", "x" * case.get("long", 0)))
        for case in CASES[part]
    ]


def _history(turns: list[dict[str, Any]]) -> list[Message]:
    lines: list[Any] = []
    for turn in turns:
        kept = {key: turn[key] for key in ("stopped", "memory") if key in turn}
        lines += [
            {"role": "user", "content": turn["request"]},
            {"role": "assistant", "content": turn["reply"], **kept},
        ]
    return lines


def _grow(tree: dict[str, str], root: Path) -> None:
    """Make the files, folders and links (`-> target`) of a case."""
    for name, kind in tree.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "folder":
            path.mkdir(exist_ok=True)
        elif kind.startswith("-> "):
            path.symlink_to(kind.removeprefix("-> "))
        else:
            path.write_text(kind)


def test_a_sandbox_shows_of_the_programs_what_the_shared_cases_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number, case in enumerate(CASES["views"]):
        _grow(case["tree"], root := tmp_path / str(number))
        monkeypatch.setattr(usrview, "REA_PACKAGE", root / "rea")
        view = usrview.build(root / "usr", root / "records")
        assert [part.replace(str(root), "") for part in view] == case["options"], case["name"]


def test_the_filter_of_a_command_is_the_one_in_the_shared_cases() -> None:
    assert seccomp.program().hex() == CASES["seccomp"]


SESSION = "20260102-030405-0a1b2c"
OWN = Origin.OWNER_SPEECH.value


@dataclass
class _Sent:
    """A picture sent with a request."""

    name: str
    mime: str
    data: bytes


def _kept(transcript: Transcript, how: str, what: dict[str, Any]) -> None:
    """Keep one part of a request."""
    match how:
        case "request":
            sent = [_Sent(p["name"], p["mime"], bytes.fromhex(p["data"])) for p in what["pictures"]]
            words = what["words"]
            transcript.user(SESSION, words, origin=OWN, words=words, pictures=sent)
        case "added":
            transcript.user(SESSION, what["words"], origin=OWN, steering=True)
        case "answer":
            step, seconds = what["step"], what["seconds"]
            transcript.assistant(SESSION, what["answer"], step=step, seconds=seconds, mode="normal")
        case "result":
            key, name, text = what["key"], what["name"], what["text"]
            shown = {"ok": what["ok"], "origin": what["origin"]}
            transcript.tool_result(SESSION, key, name, text, **shown)
        case "typed":
            typed(what["args"][TYPING[what["name"]]], password=what["password"])
        case _:
            transcript.reply(SESSION, what["text"], seconds=what["seconds"])


def _transcript(case: dict[str, Any]) -> str:
    """Return a transcript after what a case keeps, with a number for each name in it."""
    with TemporaryDirectory() as folder:
        file = Path(folder, f"{SESSION}.jsonl")
        cold = Path(folder, f"{SESSION}.jsonl.zst")
        if case["before"]:
            file.write_text(case["before"], encoding="utf-8")
        if case["cold"]:
            cold.write_bytes(bytes.fromhex(case["cold"]))
        transcript = Transcript(Path(folder), "web")
        for how, what in case["writes"]:
            _kept(transcript, how, what)
        assert not cold.exists()
        text = file.read_text(encoding="utf-8")
    for number, line in enumerate(text.rstrip("\n").split("\n")):
        with contextlib.suppress(ValueError, TypeError):
            read = json.loads(line)
            text = text.replace(read["uuid"], f"<{number}>").replace(read["timestamp"], "<time>")
    return text


def test_a_transcript_keeps_a_request_as_the_shared_cases_say() -> None:
    for case in CASES["transcripts"]:
        assert _transcript(case) == case["after"], case


def _earlier(case: dict[str, Any]) -> str:
    with TemporaryDirectory() as folder:
        for name, text in case["files"].items():
            packed = text.removeprefix("hex:")
            data = text.encode() if packed == text else bytes.fromhex(packed)
            Path(folder, name).write_bytes(data)
        zone = ZoneInfo(case["zone"])
        return index_note(Path(folder), case["but"], zone=zone).for_web().text


def test_earlier_chats_are_named_as_the_shared_cases_say() -> None:
    for case in CASES["earlier"]:
        assert _earlier(case) == case["told"], case


def _leaves(case: dict[str, Any]) -> dict[str, str] | None:
    found = leaving(case["name"], case["args"], known(case["web_state"]))
    return {"about_to": found.about_to, "sends": found.sends} if found is not None else None


def test_a_tool_sends_what_the_shared_cases_say() -> None:
    for case in CASES["leaving"]:
        assert _leaves(case) == case["leaves"], case


def _toolbox(monkeypatch: pytest.MonkeyPatch, *, whole: bool) -> list[str]:
    """Return the command that starts a request's other tools, for places that are the same
    everywhere.
    """
    monkeypatch.setattr(sandbox, "view", lambda: ("--tmpfs", "/usr", "--remount-ro", "/usr"))
    monkeypatch.setattr(sandbox, "SOURCE", Path("/packages/jarvis-host/src"))
    monkeypatch.setattr(sandbox.contract, "FOLDER", Path("/contracts"))
    monkeypatch.setattr("jarvis.__file__", "/packages/jarvis/src/jarvis/__init__.py")
    monkeypatch.setattr(sandbox.sys, "prefix", "/venv")
    with TemporaryDirectory() as folder:
        (profile := Path(folder, "profile")).mkdir()
        command = sandbox.worker_command(
            profile,
            Path("/files"),
            agent_browser=Path("/agent-browser") if whole else None,
            tool_program=Path("/jarvis-tools") if whole else None,
        )
    resolver = str(Path("/etc/resolv.conf").resolve())
    parts = [part.replace(folder, "") for part in command]
    # The first place is this computer's own.
    return [
        "/resolv.conf" if part == resolver and parts[at - 1] == "--ro-bind-try" else part
        for at, part in enumerate(parts)
    ]


def test_the_tools_sandbox_holds_what_the_shared_cases_say(monkeypatch: pytest.MonkeyPatch) -> None:
    for case in CASES["toolbox"]:
        assert _toolbox(monkeypatch, whole=case["all"]) == case["command"]


def _served(case: dict[str, Any], answer: Callable[[httpx.Request], httpx.Response]) -> StrataModel:
    """Return the model as a case has it, with `answer` in place of the server."""
    config = ModelConfig(
        base_url="http://127.0.0.1:1/v1",
        model="served",
        temperature=case.get("temperature"),
        thinking_temperature=case.get("thinking_temperature", "model"),
    )
    return StrataModel(
        config,
        "k",
        httpx.MockTransport(answer),
        logit_bias=case.get("logit_bias", {}),
        efforts=Routing(tuple(case.get("efforts", LEVELS))),
        pin_prefix=False,
    )


def _sent(case: dict[str, Any]) -> dict[str, Any]:
    """Return what the model server is sent for a case."""
    seen: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(500)

    with contextlib.suppress(ModelError):
        ask_model(
            _served(case, answer),
            json.loads(json.dumps(case["body"])),
            seconds=5,
            cancelled=lambda: False,
            on_delta=(lambda _piece: None) if case["body"].get("stream") is True else None,
        )
    return seen[0]


def test_the_model_is_asked_as_the_shared_cases_say() -> None:
    for case in CASES["asked"]:
        assert _sent(case) == case["sent"], case


def _answered(case: dict[str, Any]) -> dict[str, Any]:
    """Return what comes of an answer of the model server, and what the engine is told of it."""
    heard: list[list[object]] = []

    def hear(piece: Delta) -> None:
        doing = "thinking" if piece.thinking else piece.name or ("reply" if piece.text else None)
        parts = (piece.text, piece.name, piece.arguments)
        heard.append([doing, piece.thought + sum(map(len, parts))])

    model = _served(case, lambda _: httpx.Response(case["status"], content=case["said"].encode()))
    try:
        answer = ask_model(
            model,
            {"messages": []},
            seconds=5,
            cancelled=lambda: False,
            on_delta=hear if case["streams"] else None,
        )
    except ModelError as exc:
        return {"heard": heard, "failed": failure(exc)}
    answer = obj(unbroken_json(answer))
    return {"heard": heard, "answer": answer, "told": completion(json.loads(json.dumps(answer)))}


def test_an_answer_of_the_model_is_read_as_the_shared_cases_say() -> None:
    for case in CASES["answered"]:
        assert _answered(case) == case["comes"], case

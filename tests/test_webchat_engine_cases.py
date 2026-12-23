"""What the web server's end of the engine must do, the same in Python as in Rust.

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

from jarvis.model import ModelError
from jarvis.operations import Heard
from jarvis.policy import Origin
from jarvis.transcript import Transcript, index_note
from jarvis_host.webchat import engine_sandbox, seccomp, usrview
from jarvis_host.webchat.engine_chat import chat_data, kept_summary, kept_turn, marks
from jarvis_host.webchat.engine_receipts import Receipts
from jarvis_host.webchat.engine_shut import Shut
from jarvis_host.webchat.engine_turn import (
    cut_short,
    how_it_ended,
    read_by_engine,
    without_reply,
)
from jarvis_host.webchat.turn_memory import clean_summary
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    import pytest

    from jarvis_host.webchat.store import Message

CASES = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/web_engine.json").read_text(encoding="utf-8")
)


def test_a_reply_says_what_its_tools_came_to_as_the_shared_cases_say() -> None:
    for case in CASES["receipts"]:
        receipts = Receipts(acting=case["acting"])
        for name, args, code, exit_code in case["ended"]:
            receipts.ended(name, args, code, exit_code)
        again = Receipts(acting=case["acting"])
        again.restore(json.loads(json.dumps(receipts.kept())))
        for one in (receipts, again):  # a restart changes nothing
            told = one.told(case["reply"], case["beside"], checked=case["checked"])
            assert told == case["told"], case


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


def test_a_kept_chat_is_read_as_the_shared_cases_say() -> None:
    for case in _cases("chats"):
        data = chat_data(_history(case["turns"]), case["summary"])
        for turn, expected in zip(data["turns"], case["data"]["turns"], strict=True):
            if "uid" not in expected:  # Rust leaves it out where Python makes one up
                del turn["uid"]
        assert data == case["data"], case["name"]
        assert marks(data) == case["marks"], case["name"]


def test_what_a_chat_keeps_of_a_request_is_what_the_shared_cases_say() -> None:
    for case in _cases("kept_turns"):
        assert kept_turn(case["turn"]) == case["kept"], case["name"]
    for case in _cases("kept_summaries"):
        assert kept_summary(case["chat"], case["sent"]) == case["kept"], case["name"]
    for case in _cases("summaries"):
        assert clean_summary(case["raw"]) == case["clean"], case["name"]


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


def _masked(options: list[str]) -> dict[str, bool]:
    """Return each path that is masked, true for a folder."""
    found: dict[str, bool] = {}
    while options:
        folder = options[0] == "--perms"
        hide = ["--perms", "0000", "--tmpfs"] if folder else ["--ro-bind", "/dev/null"]
        assert options[: len(hide)] == hide
        found[options[len(hide)]] = folder
        options = options[len(hide) + 1 :]
    return found


def test_what_the_user_shut_is_masked_as_the_shared_cases_say(tmp_path: Path) -> None:
    for number, case in enumerate(CASES["shut"]):
        (place := tmp_path / str(number)).mkdir()
        _grow(case["tree"], place)
        shut = Shut.of(case["deny"], place)
        assert shut.told() == case["told"], case
        options, whole = shut.masks(place)
        assert whole
        assert _masked(options) == case["masks"], case


def test_a_sandbox_shows_of_the_programs_what_the_shared_cases_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number, case in enumerate(CASES["views"]):
        _grow(case["tree"], root := tmp_path / str(number))
        monkeypatch.setattr(usrview, "REA_PACKAGE", root / "rea")
        view = usrview.build(root / "usr", root / "records")
        assert [part.replace(str(root), "") for part in view] == case["options"], case["name"]


def _sandbox(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Return what an engine and its commands get, for places that are the same everywhere."""
    whole = ("--tmpfs", "/usr", "--remount-ro", "/usr")
    monkeypatch.setattr(engine_sandbox, "view", lambda: whole)
    monkeypatch.setattr("PIL.__file__", "/packages/PIL/__init__.py")
    places = map(Path, ("/engine", "/profile/engine", "/files", "/shared"))
    command = engine_sandbox.engine_command(*places, 3)
    at = command.index("--chdir")
    command[at:at] = ["{masks}"]
    # Rust has the contents of these two built in, and puts them in the shared folder.
    own = {
        str(engine_sandbox.GITCONFIG): "/shared/gitconfig",
        str(engine_sandbox.HOSTS): "/shared/hosts",
    }
    hidden = [f"/proc/{name}" for name in usrview.HOST_PROC]
    return {
        "command": [own.get(part, part) for part in command],
        "commands": engine_sandbox.commands_file() | {"unreadable": hidden},
    }


def test_a_sandbox_holds_what_the_shared_cases_say(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _sandbox(monkeypatch) == CASES["sandbox"]


def test_the_filter_of_a_command_is_the_one_in_the_shared_cases() -> None:
    assert seccomp.program().hex() == CASES["seccomp"]


def test_a_listings_names_are_kept_apart_as_the_shared_cases_say() -> None:
    for case in _cases("listings"):
        heard = read_by_engine(case["name"], Heard("file", case["text"]), case["args"])
        entries = [[entry.path, entry.spelling] for entry in heard.entries]
        told = {"entries": entries, "prose": heard.prose} if heard.listing else None
        assert told == case["told"], case


def _ends(code: str, error: str) -> dict[str, str]:
    try:
        return {"told": without_reply(code, error)}
    except WorkspaceError:
        return {"raises": "start"}
    except ModelError as exc:
        return {"raises": "ended", "words": str(exc)}


def test_a_call_and_a_request_end_as_the_shared_cases_say() -> None:
    for case in _cases("categories"):
        event = case["event"]
        assert how_it_ended(event, str(event.get("outcome", ""))) == case["code"], case
    for case in _cases("failures"):
        assert _ends(case["code"], case["error"]) == case["ends"], case
    for case in _cases("cut_short"):
        assert cut_short(case["turn"], case["receipts"], case["how"]) == case["kept"], case


SESSION = "20260102-030405-0a1b2c"
OWN = Origin.OWNER_SPEECH.value


@dataclass
class _Sent:
    """A picture sent with a request."""

    name: str
    mime: str
    data: bytes


def _kept(transcript: Transcript, how: str, what: dict[str, Any]) -> None:
    """Keep one part of a request as `engine.py` and `engine_turn.py` do."""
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
        for how, what in case["writes"]:
            _kept(Transcript(Path(folder), "web"), how, what)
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

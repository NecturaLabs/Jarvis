"""The shared cases of `search_transcripts`, in `contracts/cases/session_search.json`.

`host-rs/tools-memory/src/sessions/tests.rs` holds Rust to the same ones.
"""

import json
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, paths
from jarvis.operations import OperationError, OperationRefusedError, request_scope
from jarvis.policy import Origin

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.rustsessions import SessionSearch as TranscriptSearch

CASES: Final[dict[str, Any]] = json.loads(
    (contract.FOLDER / "cases" / "session_search.json").read_text(encoding="utf-8")
)
OWN: Final = {"owner_asked": True, "heard": False, "scheduled": False}


def put(state: Path, kept: str) -> None:
    """Put what a case names into a state folder: a text, bytes, a link or a folder."""
    for name, held in CASES["kept"][kept].items():
        path = state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(held, str):
            path.write_text(held, encoding="utf-8", newline="")
        elif "hex" in held:
            path.write_bytes(bytes.fromhex(held["hex"]))
        elif "link" in held:
            path.symlink_to(state / held["link"])
        else:
            path.mkdir()


def folders(state: Path, whose: str) -> list[Path]:
    """Return the folders that hold `whose` sessions."""
    own = state / paths.HOST_APP
    sandbox = own / paths.SANDBOX / "transcripts"
    if whose == "account":
        return [state / paths.USER_APP / "transcripts"]
    return [sandbox] if whose == "sandbox" else [own / "transcripts", sandbox]


def answer(finder: TranscriptSearch, call: dict[str, Any]) -> dict[str, object]:
    """Return what `finder` answers or refuses, as the cases write it."""
    facts = call.get("request", OWN)
    finder.attach(lambda: call.get("current", ""))
    noted = "" if facts["owner_asked"] or facts["heard"] else "closed"
    with request_scope(foreign=facts["heard"], scheduled=facts["scheduled"], noted=noted):
        try:
            said = finder.operation(room=call.get("room", 8000)).run(call["args"])
        except OperationError as exc:
            refused = isinstance(exc, OperationRefusedError)
            return {"kind": "refused" if refused else "failed", "text": str(exc)}
    return {"text": said.text, "outside": said.origin is Origin.TRANSCRIPT}

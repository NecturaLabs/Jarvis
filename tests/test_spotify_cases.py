"""What Spotify's rules must give, in Python and in Rust (`host-rs/tools-spotify`, ADR 0075)."""

import email.utils
import json
import operator
import shutil
import threading
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import httpx
import pytest

from jarvis import contract, wording
from jarvis.operations import OperationError, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis.secretfile import read_private, write_private
from jarvis_host.spotify import api as api_rules
from jarvis_host.spotify import ops as op_rules
from jarvis_host.spotify.api import API, SpotifyApi
from jarvis_host.spotify.auth import TokenStore, save_callback
from jarvis_host.spotify.errors import (
    NoDeviceError,
    SpotifyAuthError,
    SpotifyError,
    SpotifyLoginExpired,
)

if TYPE_CHECKING:
    from collections.abc import Callable

CASES: Final = Path(__file__).parent.parent / "contracts" / "cases"
NAMES: Final[dict[str, Any]] = json.loads((CASES / "spotify_names.json").read_text("utf-8"))
RULES: Final[dict[str, Any]] = json.loads((CASES / "spotify_requests.json").read_text("utf-8"))
KINDS: Final[dict[type[OperationError], str]] = {
    SpotifyError: "spotify",
    NoDeviceError: "no_device",
    SpotifyAuthError: "auth",
    SpotifyLoginExpired: "expired",
}
FAULTS: Final[dict[str, Exception]] = {
    "refused": httpx.ConnectError("no route"),
    "slow": httpx.ReadTimeout("slow"),
    "broken": httpx.RemoteProtocolError("cut off"),
}


def test_the_next_steps_are_the_ones_every_tool_gives() -> None:
    said = contract.SPOTIFY["said"]["step"]

    assert said["which"] == wording.ASK_WHICH
    assert said["tell"] == wording.TELL_OWNER
    assert said["no_retry"] == wording.NO_RETRY
    assert said["go_on"] == wording.GO_ON


def test_names_are_as_alike_as_the_cases_say() -> None:
    found = [[a, b, op_rules.similarity(a, b)] for a, b, _ in NAMES["alike"]]

    assert found == NAMES["alike"]  # to the last bit: which song plays hangs on it


RULE: Final[dict[str, Callable[[Any], str]]] = {
    "letters": op_rules.letters,
    "spoken": op_rules.spoken_name,
    "base_title": op_rules.base_title,
    "unquoted": op_rules.unquoted,
    "wait": lambda seconds: api_rules.wait_words(float(seconds)),
    "clock": lambda seconds: op_rules.clock_words(int(seconds)),
}


@pytest.mark.parametrize("rule", RULE)
def test_names_are_read_as_the_cases_say(rule: str) -> None:
    assert {given: RULE[rule](given) for given in NAMES[rule]} == NAMES[rule]


@dataclass
class Service:
    """Answers as a case says, and notes what it was asked."""

    answers: list[Any]
    seen: list[httpx.Request] = field(default_factory=list[httpx.Request])

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            raise FAULTS[answer]
        content = json.dumps(answer["json"]) if "json" in answer else answer.get("text", "")
        headers = {name: _header(value) for name, value in answer.get("headers", {}).items()}
        return httpx.Response(
            answer["status"], headers=headers, stream=httpx.ByteStream(content.encode())
        )

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=API, transport=httpx.MockTransport(self.handle))


def _header(value: str) -> str:
    """Return a header's value; `in N seconds` is a date that far from now."""
    if not value.startswith("in "):
        return value
    ahead = timedelta(seconds=int(value.split()[1]))
    return email.utils.format_datetime(datetime.now(UTC) + ahead, usegmt=True)


def _failure(asked: Callable[[], object]) -> dict[str, Any] | None:
    """Return what went wrong as the cases write it, or None when nothing did."""
    try:
        asked()
    except UncertainOutcomeError as exc:
        return {"kind": "uncertain", "text": str(exc)}
    except SpotifyError as exc:
        said: dict[str, Any] = {"kind": KINDS[type(exc)], "text": str(exc)}
        said |= {"outside": True} if exc.origin is Origin.SPOTIFY else {}
        said |= {"status": exc.status} if exc.status is not None else {}
        return said | ({"reason": exc.reason} if exc.reason else {})
    return None


@pytest.mark.parametrize("case", RULES["requests"], ids=operator.itemgetter("about"))
def test_a_request_goes_as_the_case_says(tmp_path: Path, case: dict[str, Any]) -> None:
    now, slept = [0.0], list[float]()
    spotify, accounts = Service([]), Service([])
    login = {"access_token": "acc-0", "refresh_token": "ref-0", "expires_at": 1e9}
    write_private(tmp_path / "token.json", json.dumps(login))
    tokens = TokenStore("client", tmp_path / "token.json", accounts.client(), clock=lambda: now[0])

    def sleep(seconds: float) -> None:
        slept.append(round(seconds))  # a date has whole seconds
        slept[-1] = seconds if seconds < 1 else slept[-1]
        now[0] += seconds

    api = SpotifyApi(tokens, spotify.client(), sleep=sleep, clock=lambda: now[0])
    for step in case["steps"]:
        now[0] += step.get("after", 0)
        slept.clear()
        spotify.seen.clear()
        spotify.answers = list(step["answers"])
        accounts.answers = list(step.get("grants", []))
        method, path = step["ask"].split(" ")
        got: list[object] = []

        failed = _failure(lambda to=(method, path), got=got: got.append(api.request(*to)))

        assert failed == step.get("fails")
        assert got == ([] if failed else [step["gives"]])
        assert len(spotify.seen) == step["asks"]
        assert slept == step["slept"]
        assert spotify.answers == accounts.answers == []
        if "tokens" in step:
            assert [r.headers["Authorization"] for r in spotify.seen] == [
                f"Bearer {token}" for token in step["tokens"]
            ]


def _sent(accounts: Service) -> list[dict[str, str]]:
    return [dict(urllib.parse.parse_qsl(request.content.decode())) for request in accounts.seen]


def _write(path: Path, file: object) -> None:
    if isinstance(file, list):  # a file that is not text, as its bytes
        write_private(path, "")
        path.write_bytes(bytes(file))
    elif file is not None:
        write_private(path, file if isinstance(file, str) else json.dumps(file))


@pytest.mark.parametrize("case", RULES["logins"], ids=operator.itemgetter("about"))
def test_a_login_gives_the_token_the_case_says(tmp_path: Path, case: dict[str, Any]) -> None:
    path, accounts = tmp_path / "token.json", Service(list(case["grants"]))
    _write(path, case["file"])
    store = TokenStore("client", path, accounts.client(), clock=lambda: 0.0)
    got: list[str] = []

    failed = _failure(
        lambda: got.append(store.access_token(force_refresh=case.get("forced", False)))
    )

    assert failed == case.get("fails")
    assert got == ([] if failed else [case["gives"]])
    assert accounts.answers == []
    if "sent" in case:
        assert _sent(accounts) == case["sent"]
    if "kept" in case:
        assert json.loads(read_private(path) or "null") == case["kept"]


@pytest.mark.parametrize("case", RULES["exchanges"], ids=operator.itemgetter("about"))
def test_a_finished_login_is_saved_as_the_case_says(tmp_path: Path, case: dict[str, Any]) -> None:
    path, accounts = tmp_path / "of an account" / "token.json", Service(list(case["grants"]))
    path.parent.mkdir()
    _write(path, case["file"])
    meanwhile = case.get("meanwhile")
    forgets = threading.Thread(target=TokenStore("client", path).forget)

    def may_save() -> bool:
        if meanwhile == "taken away":
            forgets.start()
            forgets.join(0.2)
            assert forgets.is_alive(), "it waits for the save"
        elif meanwhile == "deleted":
            shutil.rmtree(path.parent)
        return meanwhile != "refused"

    failed = _failure(
        lambda: save_callback(
            "client",
            path,
            "http://127.0.0.1:1/callback",
            "c",
            "v",
            http=accounts.client(),
            clock=lambda: 0.0,
            may_save=may_save,
        )
    )
    if meanwhile == "taken away":
        forgets.join(5)

    assert failed == case.get("fails")
    assert _sent(accounts) == case["sent"]
    assert json.loads(read_private(path) or "null") == case["kept"]
    assert path.parent.exists() == (meanwhile != "deleted")

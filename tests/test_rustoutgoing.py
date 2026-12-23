"""A search and a place are checked in Python first, whatever the Rust program says of them."""

from typing import TYPE_CHECKING

import httpx
import pytest
from scripted_program import scripts

from jarvis.config import Config, OwnerConfig
from jarvis.operations import OperationRefusedError
from jarvis.web.page import PageReader
from jarvis_host.web.arctic import ArcticShift
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import Clients, WebOps
from jarvis_host.web.rustclients import RustTools
from jarvis_host.web.searxng import Searxng

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

_CARD = "4111 1111 " + "1111 1111"
_KEPT = "The bike lock code is kept in the hallway drawer."


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _web(script: Scripted, sent: list[str]) -> WebOps:
    """Return web tools whose queries `script` checks; `sent` gets what reaches the search."""

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["q"])
        return httpx.Response(200, json={"results": []})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    search = Searxng("http://127.0.0.1:9", http)
    clients = Clients(
        search, OpenMeteo(http), ArcticShift(http), PageReader(http), RustTools(script.link)
    )
    config = Config(owner=OwnerConfig(name="Avery Quinlan", birthday="12 March"))
    return WebOps(config, clients, memories=lambda _query: [_KEPT])


# Answers of a program that is older, broken or wrong about what it was asked.
_NONSENSE = (
    {"ok": True, "text": 0},
    {"ok": True, "text": []},
    {"ok": False, "text": ""},
    {"ok": True, "text": "", "spoken": None, "note": None},
    {},
)


@pytest.mark.parametrize("said", _NONSENSE)
def test_python_checks_first_whatever_the_program_says(
    program: Make, said: dict[str, object]
) -> None:
    script = program(
        f"while True:\n    call = hear()\n    if 'id' in call: answer(call, **{said})\n"
    )
    sent: list[str] = []
    web = _web(script, sent)
    searches = (web.web_search, web.image_search, web.reddit_search)

    for query in (_CARD, "avery quinlan", "bike lock code is kept"):
        for search in searches:
            with pytest.raises(OperationRefusedError, match="the search was not sent"):
                search({"query": query})
    for look_up in (web.time, web.weather):
        with pytest.raises(OperationRefusedError, match="not looked up"):
            look_up({"place": _CARD})

    assert sent == []
    assert [call for call in script.told if "id" in call] == []  # and the program had none of it

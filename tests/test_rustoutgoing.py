"""A search is checked by the Rust program before it leaves, and by Python when it has no answer."""

from typing import TYPE_CHECKING

import httpx
import pytest
from scripted_program import scripts

from jarvis.config import Config, OwnerConfig
from jarvis.operations import OperationRefusedError, request_scope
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


def test_the_program_is_told_what_a_query_is_measured_by_and_its_word_counts(
    program: Make,
) -> None:
    script = program(
        "answer(hear(), ok=True, text='it holds a bird', origin='tool')\n"
        "answer(hear(), ok=True, text='', origin='tool')\nhear()\n"
    )
    sent: list[str] = []
    web = _web(script, sent)

    with pytest.raises(OperationRefusedError, match="because it holds a bird and it would go"):
        web.web_search({"query": "owl"})
    assert sent == []
    with request_scope(foreign=False, words="find owls"):
        web.image_search({"query": "owl"})

    assert sent == ["owl"]
    _, first, second = script.told
    assert (first["name"], second["name"]) == ("may_search", "may_search")
    assert first["args"] == {  # outside any request counts as after outside text
        "query": "owl",
        "outside": True,
        "mine": ["Avery Quinlan", "12 March", ""],
        "kept": [_KEPT],
        "said": "",
    }
    assert second["args"] == first["args"] | {"outside": False, "kept": [], "said": "find owls"}


@pytest.mark.parametrize("body", ["hear()\n", "while True: hear()\n", None])
def test_python_checks_a_query_the_program_has_no_answer_to(
    program: Make, monkeypatch: pytest.MonkeyPatch, body: str | None
) -> None:
    monkeypatch.setattr("jarvis_host.web.rustclients._CHECK_S", 0.2)
    script = program(body or "")
    if body is None:
        script.path.unlink()
    sent: list[str] = []
    web = _web(script, sent)

    for query in (_CARD, "avery quinlan", "bike lock code is kept"):
        with pytest.raises(OperationRefusedError, match="the search was not sent"):
            web.reddit_search({"query": query})
    assert sent == []
    web.web_search({"query": "owl"})

    assert sent == ["owl"]

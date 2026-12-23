# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""What is asked of the model server and what is said when it gives no answer, as in Rust.

`host-rs/model/src/pc/tests.rs` runs the same cases.
"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from jarvis.agent.claims import model_failure
from jarvis.config import Config, ModelConfig
from jarvis.jsonutil import obj
from jarvis.model import ModelContextError, ModelError, StrataModel
from jarvis.replyguard import opener_bias
from jarvis_host import enginelink, ramguard

GIB = 1 << 30
CASES: dict[str, list[dict[str, Any]]] = json.loads(
    Path("contracts/cases/model_server.json").read_text(encoding="utf-8")
)
WHY = [case["why"] for case in CASES["failures"]]


def _client(answer: httpx.MockTransport, *, remote: bool = False) -> StrataModel:
    moments = iter(range(10_000))
    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:1/v1"),
        "k",
        answer,
        sleep=lambda _seconds: None,
        clock=lambda: next(moments) / 100,
        remote=remote,
    )


@pytest.mark.parametrize("case", CASES["marks"])
def test_the_beginning_of_the_prompt_is_marked_as_the_shared_cases_say(
    case: dict[str, Any],
) -> None:
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hi"}}]})

    _client(httpx.MockTransport(answer)).chat(case["messages"], case["tools"])

    assert sent[0].get("strata_prefix") == case["mark"]


@pytest.mark.parametrize("case", CASES["openers"])
def test_the_openers_are_made_less_likely_as_the_shared_cases_say(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    if case["vocabulary"] is not None:
        (tmp_path / "vocab.json").write_text(case["vocabulary"], encoding="utf-8")
    assert opener_bias(tmp_path) == case["bias"]


@pytest.mark.parametrize("case", CASES["seen"])
def test_what_the_server_serves_is_read_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    said = httpx.Response(case["status"], text=case["said"])
    model = _client(httpx.MockTransport(lambda _: said))
    status = model.probe()
    seen = {name: getattr(status, name) for name in ("state", "name", "context", "pictures")}
    assert {"is_there": status.reachable, **seen} == case["seen"]
    assert model.is_loaded() == case["is_loaded"]


@pytest.mark.parametrize("case", CASES["failures"], ids=WHY)
def test_why_there_is_no_answer_is_said_as_the_shared_cases_say(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: dict[str, Any]
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if "status" not in case:
            raise httpx.ConnectError("refused", request=request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(case["status"], text=case["said"])

    file = tmp_path / "model.gguf"
    if size := case.get("file", 1):
        with file.open("wb") as made:
            made.truncate(size * GIB)
    free = tmp_path / "meminfo"
    free.write_text(f"MemAvailable: {case.get('free', 100) * GIB // 1024} kB\n", encoding="utf-8")
    monkeypatch.setattr(ramguard, "MEMINFO", free)
    monkeypatch.setattr(ramguard, "CGROUP_ROOT", tmp_path)
    model = replace(
        _client(httpx.MockTransport(answer), remote=case.get("remote", False)),
        model_file=file,
        ram_guard=lambda asked: ramguard.server_verdict(asked, Config().strata),
        server_off=lambda: case.get("off", False),
    )

    with pytest.raises(ModelError) as failed:
        model.chat([], [], load_s=1.0 if case.get("loads") else 0.0)

    error = failed.value
    assert str(error).startswith(case["kept"].replace("FILE", str(file)))
    assert enginelink.failure(error).get("passing") == case["passing"]
    if isinstance(error, ModelContextError):
        assert case["words"] is None
        assert error.prompt_tokens == case.get("prompt_tokens")
    else:
        assert model_failure(error) == case["words"]
    if case["kept"].startswith("not enough free memory"):
        said = [json.loads(line) for line in ramguard.paths.audit_file().read_text().splitlines()]
        assert [obj(event)["where"] for event in said] == ["model load"]

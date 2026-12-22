"""`jarvisctl --agent`: every command answers an agent with one line of JSON; people get text."""

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from jarvis import cliout, config
from jarvis.model import StrataModel
from jarvis_host import cli
from jarvis_host.cli import doctor as cli_doctor
from jarvis_host.cli import main, performance, status
from jarvis_host.cli import settings as cli_settings

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test starts as a person would
def _human_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cliout.AGENT_ENV, raising=False)
    monkeypatch.setattr(cli_settings, "restart_if_running", lambda: True)
    monkeypatch.setattr(cli_doctor, "_user_memlock_limit", lambda: "")
    config.save(config.Config())


def _answer(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out  # one line, nothing else around it
    return json.loads(out)


def test_archive_reports_its_path_and_counts_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "export.zip"

    assert main(["archive", "--agent", str(dest)]) == 0

    assert _answer(capsys) == {
        "command": "archive",
        "ok": True,
        "exit": 0,
        "path": str(dest),
        "transcripts": 0,
        "user_recordings": 0,
        "jarvis_recordings": 0,
    }


@pytest.mark.parametrize(
    "argv",
    [["--agent", "speed"], ["speed", "--agent"], ["speed", "--agent-format"]],
    ids=["before", "after", "long-name"],
)
def test_the_agent_flag_works_before_or_after_the_command(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 0

    answer = _answer(capsys)
    assert answer == {
        "command": "speed",
        "ok": True,
        "exit": 0,
        "speech_speed": 1.0,
        "default": 1.0,
    }


def test_the_environment_asks_for_the_agent_format_once_for_every_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(cliout.AGENT_ENV, "1")

    assert main(["speed"]) == 0

    answer = _answer(capsys)
    assert answer == {
        "command": "speed",
        "ok": True,
        "exit": 0,
        "speech_speed": 1.0,
        "default": 1.0,
    }


def test_people_get_text_without_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["speed"]) == 0

    assert capsys.readouterr().out == "speech speed: 1\n"


def test_tools_give_an_agent_every_tool_with_its_whole_description(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["tools", "--agent"]) == 0

    tools = {tool["name"]: tool for tool in _answer(capsys)["tools"]}
    calculate = tools["calculate"]
    assert set(calculate) == {"name", "setting", "state", "shipped", "changed", "description"}
    assert calculate["changed"] is False
    assert not any(tool["description"].endswith("…") for tool in tools.values())


def test_a_command_without_its_own_fields_still_answers_in_one_json_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["pc-audio", "--agent"]) == 0

    answer = _answer(capsys)
    assert answer["command"] == "pc-audio"
    assert answer["ok"] is True
    assert answer["output"][0].startswith("pc audio: ")
    assert answer["errors"] == []


def test_a_failed_command_says_so_and_carries_its_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["tools", "no_such_tool", "on", "--agent"]) == 2

    answer = _answer(capsys)
    assert answer["ok"] is False
    assert answer["exit"] == 2
    assert any("no_such_tool" in line for line in answer["errors"])


@pytest.mark.parametrize(
    "argv",
    [["acp"], ["-p", "hello"], ["logs"], ["run"], ["spotify-login"], ["forget", "--everything"]],
    ids=["acp", "print", "logs", "run", "spotify-login", "forget"],
)
def test_an_interactive_command_refuses_the_agent_format(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*argv, "--agent"]) == 2

    answer = _answer(capsys)
    assert answer["ok"] is False
    assert "interactive" in answer["errors"][0]


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["tools", "--agent", "--no-such-flag"], 2), (["--agent", "--help"], 0)],
    ids=["refused", "help"],
)
def test_even_a_command_line_argparse_answers_itself_comes_back_as_one_json_line(
    argv: list[str], code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == code

    answer = _answer(capsys)
    assert answer["ok"] is (code == 0)
    assert answer["exit"] == code
    assert answer["output"] if code == 0 else any("--no-such-flag" in e for e in answer["errors"])


def test_a_command_that_crashes_still_answers_with_its_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def crash(_args: object) -> int:
        message = "the config could not be read"
        raise RuntimeError(message)

    monkeypatch.setitem(cli.COMMANDS, "pc-audio", crash)

    assert main(["pc-audio", "--agent"]) == 1

    answer = _answer(capsys)
    assert answer["ok"] is False
    assert any("RuntimeError: the config could not be read" in line for line in answer["errors"])


def test_voice_marks_the_current_voice_and_the_default_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--agent", "voice"]) == 0

    voices = _answer(capsys)["voices"]
    assert isinstance(voices, list)
    defaults = [v["id"] for v in voices if v["default"]]
    assert defaults == ["af_heart"]  # config's own default, `kokoro:af_heart`
    assert [v["id"] for v in voices if v["current"]] == ["af_heart"]


def test_performance_reports_only_measurements_on_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[str] = []

    def metrics(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(
            200,
            json={
                "engine": {"max_context": 8192, "drafting": "mtp"},
                "requests": [
                    {
                        "prompt": "private request",
                        "first_engine_token_s": 0.25,
                        "prompt_tokens": 100,
                        "reused": 80,
                        "output_tokens": 10,
                        "decode_ms": 200,
                        "prompt_ms": 40,
                        "drafts_offered": 8,
                        "drafts_accepted": 6,
                    }
                ],
                "hardware": {"ram_used": 4 * 2**30, "gpu_mem_used": 2**30},
            },
        )

    client = StrataModel(
        config.ModelConfig(base_url=config.Config().model_base_url()),
        "",
        transport=httpx.MockTransport(metrics),
    )
    monkeypatch.setattr(status, "strata_client", lambda _cfg: client)
    monkeypatch.setattr(
        status.control, "send", lambda _: {"ok": True, "state": "idle", "model": "loaded"}
    )
    assert main(["status", "--agent"]) == 0
    assert "performance" not in _answer(capsys)
    assert not seen
    assert main(["status", "--performance", "--agent"]) == 0
    answer = _answer(capsys)
    assert seen == ["GET /metrics"]
    perf = answer["performance"]
    assert "private request" not in json.dumps(answer)
    assert perf["context"] == 8192
    assert perf["first_token_ms"] == 250
    assert perf["reuse_percent"] == 80
    assert perf["draft_acceptance_percent"] == 75
    assert perf["tokens_per_second"] == 50
    assert perf["ram_mib"] == 4096
    assert perf["vram_mib"] == 1024


def test_performance_omits_bad_metrics_and_distinguishes_zero_from_missing() -> None:
    data = performance.snapshot(
        {
            "engine": {"drafting": ["private"], "max_context": True},
            "requests": [{"prompt_tokens": 0, "reused": 0, "decode_ms": -1, "output_tokens": 9}],
        }
    )
    assert data["drafting"] is None
    assert data["context"] is None
    assert data["reused_tokens"] == 0
    assert data["reuse_percent"] is None
    assert data["tokens_per_second"] is None
    assert all(value is None for value in performance.snapshot({}).values())
    assert "private" not in " ".join(performance.lines(data))

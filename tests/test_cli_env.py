"""`jarvis env`, and where `jarvis status`, the chat footer and the sandbox's commands show it."""

import json
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest
from rich.text import Text

from jarvis import app, cliout, config, environment, paths
from jarvis.chat.widgets import fit_footer, footer_items
from jarvis.cli import env as cli_env
from jarvis.cli import main

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - `main` selects the environment, and it must not outlive the test
def _live_after(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(cliout.AGENT_ENV, raising=False)
    yield
    paths.select_environment(paths.LIVE)


@pytest.fixture
def restarts(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Fake the voice service's restart; the list holds one entry for each one asked for."""
    asked: list[bool] = []
    monkeypatch.setattr(cli_env, "restart_if_running", lambda: asked.append(True) or True)
    return asked


def _answer(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    return json.loads(out)


def test_env_without_an_argument_shows_the_environment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["env"]) == 0
    assert capsys.readouterr().out == "environment: live\n"


def test_env_switches_to_the_sandbox_and_restarts_the_voice_service_once_idle(
    capsys: pytest.CaptureFixture[str], restarts: list[bool]
) -> None:
    assert main(["env", "sandbox"]) == 0

    assert capsys.readouterr().out == "environment: sandbox\n"
    assert environment.chosen() == paths.SANDBOX
    assert restarts == [True]
    assert not paths.restart_pending_file().exists()
    assert paths.sandbox_state_dir().is_dir()
    for folder in (paths.live_state_dir(), paths.sandbox_state_dir()):
        assert '"to": "sandbox"' in (folder / "audit.jsonl").read_text(encoding="utf-8")


def test_env_leaves_a_note_for_the_voice_service_while_a_request_is_under_way(
    capsys: pytest.CaptureFixture[str], restarts: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextmanager
    def busy() -> Generator[bool]:
        yield False

    monkeypatch.setattr(cli_env.modes, "voice_idle", busy)

    assert main(["env", "sandbox"]) == 0

    assert restarts == []
    assert paths.restart_pending_file().is_file()
    assert "restarts once it is idle" in capsys.readouterr().out


def test_env_says_when_the_voice_service_did_not_restart(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_env, "restart_if_running", lambda: False)

    assert main(["env", "sandbox"]) == 1

    assert "did not restart" in capsys.readouterr().err


def test_env_for_the_environment_in_use_changes_nothing(
    capsys: pytest.CaptureFixture[str], restarts: list[bool]
) -> None:
    assert main(["env", "live"]) == 0
    assert capsys.readouterr().out == "environment: live\n"
    assert restarts == []
    assert not paths.environment_file().exists()


def test_env_answers_an_agent_in_one_line_with_where_jarvis_runs_and_the_choice(
    capsys: pytest.CaptureFixture[str], restarts: list[bool]
) -> None:
    assert main(["env", "sandbox", "--agent"]) == 0

    assert _answer(capsys) == {
        "command": "env",
        "ok": True,
        "exit": 0,
        "environment": "live",
        "switching_to": "sandbox",
        "chosen": "sandbox",
    }
    assert restarts == [True]


@pytest.mark.usefixtures("restarts")
def test_the_next_command_runs_in_the_environment_chosen(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["env", "sandbox"])
    capsys.readouterr()

    assert main(["env", "--agent"]) == 0

    assert _answer(capsys)["environment"] == "sandbox"
    assert paths.environment() == paths.SANDBOX


@pytest.mark.usefixtures("restarts")
@pytest.mark.parametrize("command", ["setup", "start", "update", "model", "unload"])
def test_the_sandbox_refuses_the_commands_that_manage_the_model_server(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["env", "sandbox"])
    capsys.readouterr()

    assert main([command]) == 2

    captured = capsys.readouterr()
    assert "jarvis env live" in captured.err
    assert not captured.out


@pytest.mark.usefixtures("restarts")
def test_the_sandbox_refuses_them_for_an_agent_too(capsys: pytest.CaptureFixture[str]) -> None:
    main(["env", "sandbox"])
    capsys.readouterr()

    assert main(["start", "--agent"]) == 2

    answer = _answer(capsys)
    assert (answer["command"], answer["ok"], answer["exit"]) == ("start", False, 2)
    assert "jarvis env live" in " ".join(answer["errors"])


class _IdleModel:
    def __init__(self, *_args: object, **_known: object) -> None:
        super().__init__()

    @staticmethod
    def status() -> str:
        return "unloaded"


@pytest.fixture
def idle_model(monkeypatch: pytest.MonkeyPatch) -> None:
    config.save(config.Config())
    monkeypatch.setattr(app, "StrataModel", _IdleModel)  # the client `jarvis status` builds


@pytest.mark.usefixtures("idle_model")
def test_status_shows_the_environment_in_the_line_and_the_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["status"]) == 0
    assert capsys.readouterr().out.strip().endswith("environment: live")

    assert main(["status", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["environment"] == "live"
    assert "switching_to" not in shown


def test_status_says_where_jarvis_is_going_while_the_service_has_not_switched() -> None:
    environment.switch(paths.SANDBOX, source="test")  # the voice service still runs in live

    assert environment.status_fields("live") == {"environment": "live", "switching_to": "sandbox"}


def test_the_chat_footer_names_the_environment_in_colour_for_the_sandbox() -> None:
    sandbox = footer_items("qwen", "", None, "", "sandbox")
    live = footer_items("qwen", "", None, "", "live")

    assert [i.long.plain for i in sandbox] == ["qwen", "sandbox"]
    assert [i.long.plain for i in live] == ["qwen", "live"]
    assert sandbox[1].long.style == "yellow"
    assert live[1].long.style == "bright_black"
    left, _right = fit_footer(sandbox, width=40)
    assert isinstance(left, Text)
    assert "sandbox" in left.plain


def test_the_footer_without_an_environment_is_as_it_was() -> None:
    assert [i.long.plain for i in footer_items("qwen", "high", None, "")] == ["qwen", "effort high"]

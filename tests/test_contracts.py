"""`contracts/`: what Rust, Python and the web page share is written there and nowhere else."""

import ast
import base64
import html
import json
import operator
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import messages
import numpy as np
import pytest
from rust_reports import MadeReports

import jarvis
from jarvis import config, config_migrate, contract, model, todos
from jarvis.artifacts import ArtifactOps
from jarvis_host import activity
from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.ops import SpotifyOps
from jarvis_host.webchat import (
    artifact_store,
    artifact_view,
    devices,
    gateway,
    sandbox,
    speech,
    steps,
    titles,
    usage,
)
from jarvis_host.webchat.workspaces import WorkspaceError

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = ROOT / "contracts"
PACKAGE = ROOT / "packages/jarvis/src/jarvis"


def _cases(name: str) -> list[dict[str, Any]]:
    return json.loads((CONTRACTS / f"cases/{name}.json").read_text(encoding="utf-8"))


def _links() -> list[Path]:
    return sorted(file for file in PACKAGE.rglob("*") if file.is_symlink())


def test_the_package_links_only_into_the_contracts() -> None:
    links = _links()

    assert PACKAGE / "contracts/limits.json" in links
    assert contract.FOLDER == CONTRACTS
    for link in links:
        assert not link.readlink().is_absolute(), link
        assert link.resolve().is_relative_to(CONTRACTS), link
        assert link.resolve().is_file(), link


def test_the_links_hold_in_the_web_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "view", list)  # the PC's own programs, slow to look up
    command = sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace")
    binds = {
        command[at + 2]: Path(command[at + 1])
        for at, word in enumerate(command)
        if word == "--ro-bind"
    }
    inside = "/jarvis/packages/jarvis/src"
    assert binds[inside] == Path(jarvis.__file__).resolve().parents[1]

    for link in _links():
        shown = Path(inside, link.relative_to(PACKAGE.parent)).parent / link.readlink()
        folder, name = os.path.normpath(shown).split("/contracts/", 1)
        assert binds[f"{folder}/contracts"] / name == link.resolve()


def test_the_web_sandbox_shows_no_other_folder_as_the_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "view", list)
    monkeypatch.setattr(contract, "FOLDER", tmp_path)
    with pytest.raises(WorkspaceError, match="not the contracts folder"):
        sandbox.worker_command(tmp_path / "profile", tmp_path / "workspace")


def test_python_types_name_the_shared_choices() -> None:
    # A type checker reads these from the code, so they are the one place a list is written twice.
    choices = contract.CHOICES
    assert get_args(config.Effort.__value__) == tuple(choices["effort"])
    assert get_args(devices.GrantError.__value__) == tuple(choices["sign_in_error"][:5])
    assert contract.LIMITS["settings"]["schema_version"] == config_migrate.SCHEMA_VERSION
    assert tuple(choices["usage_tier"]) == usage.TIERS
    assert get_args(artifact_store.ShareMode) == tuple(choices["artifact_share"])
    assert get_args(artifact_store.ViewerProvider) == tuple(choices["share_provider"])
    assert [status.value for status in todos.Status] == list(choices["todo_status"])


def test_every_artifact_extension_belongs_to_one_kind() -> None:
    kinds = contract.CHOICES["kind_extension"]
    assert set(kinds) < set(contract.CHOICES["artifact_kind"])
    known = [extension for extensions in kinds.values() for extension in extensions]
    assert len(known) == len(set(known))


def test_the_prompt_names_the_settings_the_page_takes() -> None:
    prompt = (PACKAGE / "prompts/chat-web.md").read_text(encoding="utf-8")
    line = next(line for line in prompt.splitlines() if line.startswith("- Web settings:"))
    lists = {
        name: set(values.split("/"))
        for name, values in re.findall(r"(\w+) ([a-z0-9]+(?:/[a-z0-9]+)+)", line)
    }
    switches = re.search(r"booleans ([\w/]+)", line)

    assert lists == {
        name: set(values)
        for name, values in {
            **contract.CHOICES["web_setting"],
            "effort": contract.CHOICES["effort"],
        }.items()
    }
    assert switches is not None
    assert switches[1].split("/") == list(contract.CHOICES["web_switch"])


def test_the_client_catalog_agrees_with_the_shared_limits() -> None:
    catalog = json.loads((CONTRACTS / "catalog.json").read_text(encoding="utf-8"))
    tools = {
        tool["schema"]["function"]["name"]: tool["schema"]["function"]["parameters"]["properties"]
        for tool in catalog["tools"]
    }
    limits, choices = contract.LIMITS, contract.CHOICES

    assert tools["todo_write"]["todos"]["maxItems"] == limits["todo"]["items"]
    status = tools["todo_write"]["todos"]["items"]["properties"]["status"]
    assert status["enum"] == list(choices["todo_status"])
    # The same as Jarvis Web's own tools: what a report is made from, and no HTML of the model's.
    ours = {op.name: op for op in ArtifactOps.operations_for(Path("/none"), MadeReports())}
    for name in ("artifact_create", "artifact_update"):
        assert tools[name] == ours[name].parameters["properties"]
    assert tools["artifact_create"]["kind"]["enum"] == list(choices["artifact_made"])
    assert tools["workspace_write"]["content"]["maxLength"] == limits["artifact"]["bytes"]
    hours = tools["site_change"]["ttl_hours"]
    assert (hours["minimum"], hours["maximum"]) == (
        limits["site"]["hours_min"],
        limits["site"]["hours_max"],
    )
    assert f"Default {limits['site']['hours_default']}." in hours["description"]
    assert tools["site_change"]["title"]["maxLength"] == limits["site"]["title_characters"]


def _error_codes(function: str) -> set[str]:
    """Return the codes the server passes to `error(words, code)` or `_error(code)`."""
    at = {"error": 1, "_error": 0}[function]
    names = "gateway*.py" if function == "error" else "device_api.py"
    calls = [
        node
        for file in (ROOT / "packages/jarvis-host/src/jarvis_host/webchat").glob(names)
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).removeprefix("gateway.") == function
    ]
    given = [call.args[at] for call in calls if len(call.args) > at]
    return {str(code.value) for code in given if isinstance(code, ast.Constant)}


def test_the_server_gives_only_the_error_codes_the_client_knows() -> None:
    standing = {kind for _status, kind, _words in gateway.STANDING_REFUSALS.values()}
    assert _error_codes("error") | standing == set(contract.CHOICES["gateway_error"])
    assert _error_codes("_error") <= set(contract.CHOICES["sign_in_error"])

    cases = _cases("gateway_errors")
    bodies = [case["body"]["error"] for case in cases if case["code"] in _error_codes("error")]
    assert bodies == [gateway.error(body["message"], body["type"])["error"] for body in bodies]
    waits = {case["retry_s"] for case in cases} - {None}
    assert waits == {gateway.BUSY_RETRY_S}


@pytest.mark.parametrize("case", _cases("step_log"), ids=operator.itemgetter("about"))
def test_saved_steps_read_as_the_page_showed_them(case: dict[str, Any]) -> None:
    trace = steps.StepTrace()
    for event in case["events"]:
        trace.observe(sandbox.clean_step(event) or {})
    assert json.loads(trace.saved(stopped=case.get("end") == "stopped")) == case["rows"]


def test_every_message_in_the_contract_has_a_sender() -> None:
    webchat = ROOT / "packages/jarvis-host/src/jarvis_host/webchat"
    source = "\n".join(file.read_text(encoding="utf-8") for file in webchat.glob("*.py"))
    sent = set(re.findall(r'(?:emit|send|_event|_finished|_send)\(\s*"([a-z_]+)"', source))
    sent |= set(re.findall(r'"type":"([a-z_]+)"', source))  # sent as text as it is
    told = [name for name in messages.MESSAGES if name != "answer" and not name.endswith("_up")]
    assert {kind for channel in told for kind in messages.MESSAGES[channel]} == sent


def test_the_server_runs_every_spotify_tool_the_client_offers(tmp_path: Path) -> None:
    api = SpotifyApi(TokenStore("id", tmp_path / "token.json"))
    served = {operation.name for operation in SpotifyOps(api, config.SpotifyConfig()).operations()}
    catalog = json.loads((CONTRACTS / "catalog.json").read_text(encoding="utf-8"))
    offered = {tool["schema"]["function"]["name"] for tool in catalog["tools"]}
    offered = {name for name in offered if name.startswith("spotify_")}
    assert offered
    assert offered <= served


def test_the_contract_has_every_spotify_operation_as_python_offers_it(tmp_path: Path) -> None:
    """The Rust web server checks a call by the contract: a new argument must be in both."""
    api = SpotifyApi(TokenStore("id", tmp_path / "token.json"))
    here: dict[str, dict[str, Any]] = {}
    for operation in SpotifyOps(api, config.SpotifyConfig()).operations():
        fields = operation.parameters["properties"]
        amounts = {name for name, field in fields.items() if field["type"] == "integer"}
        assert operation.clamped == amounts  # Rust brings each number into its range
        assert not operation.verbatim | operation.agent_args()
        here[operation.name] = {
            "arguments": {
                name: {key: value for key, value in field.items() if key != "description"}
                for name, field in fields.items()
            },
            "required": operation.parameters.get("required", []),
            "prepares": operation.prepare is not None,
            "reads": not operation.side_effect,
        }

    there = contract.SPOTIFY["operations"]

    unsaid = {"required": [], "prepares": False, "reads": False}
    assert {name: unsaid | one for name, one in there.items()} == here
    for name, one in there.items():  # an unknown argument is told in their order
        assert list(one["arguments"]) == list(here[name]["arguments"])


@pytest.mark.parametrize(
    ("kind", "message", "wrong"),
    [
        ("steered", {"count": 2}, ""),
        ("steered", {}, "run steered: no ['count']"),
        ("steered", {"count": True}, "run steered: count is True, unlike 1"),
        ("steered", {"count": 2, "more": 1}, "run steered: 'more' is not in the contract"),
        ("arrived", {}, "run has no 'arrived'"),
    ],
)
def test_a_message_unlike_the_contract_is_found(
    kind: str, message: dict[str, Any], wrong: str
) -> None:
    assert messages.problem("run", kind, message) == wrong


def test_numbers_dates_and_notes_read_as_in_the_client_and_on_the_page() -> None:
    words = json.loads((CONTRACTS / "cases/words.json").read_text(encoding="utf-8"))

    for count, text in words["tokens"]:
        if count < 1_000_000:  # one answer never writes more
            assert activity.progress_parts("reply", count, 0).tokens == text
    for seconds, text in words["wait"]:
        assert usage.in_words(seconds) == text
    for case in words["said"]:
        at, now = (datetime.fromisoformat(case[name]) for name in ("at", "now"))
        assert activity.when_said(at, now, UTC, twelve_hour=case["clock"] == "12h") == case["text"]
    for case in words["note"]:
        trace = steps.StepTrace()
        trace.observe(case["event"])
        assert [row["label"] for row in trace.rows.values()] == [case["text"]]
    for message, title in words["title"]:
        assert titles.provisional_title(message) == title


def test_models_stars_and_recordings_read_as_in_the_client_and_on_the_page() -> None:
    words = json.loads((CONTRACTS / "cases/words.json").read_text(encoding="utf-8"))
    for name, label in words["model"]:
        assert model.short_model_name(name) == label
    for text, shown in words["stars"]:
        page = html.unescape(artifact_view.render_markdown_html(text))
        assert page.strip() == f"<p>{shown}</p>"
    wav = json.loads((CONTRACTS / "cases/wav.json").read_text(encoding="utf-8"))
    samples = np.array(wav["samples"], dtype=np.int16)
    recording = speech.wav_bytes(samples.tobytes(), wav["rate"])
    assert base64.b64encode(recording).decode() == wav["base64"]


def test_the_client_knows_the_settings_there_are() -> None:
    shared = json.loads((CONTRACTS / "help.json").read_text(encoding="utf-8"))
    host = set(config.Config.model_fields) | set(config_migrate.NOT_READ)
    assert set(shared["config_fields"]) == host


def test_the_prompt_names_every_chart_the_page_draws() -> None:
    prompt = (PACKAGE / "prompts/chat-web.md").read_text(encoding="utf-8")
    assert f"({'/'.join(contract.CHOICES['chart'])}," in prompt

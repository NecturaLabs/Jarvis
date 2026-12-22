"""`contracts/`: what Rust, Python and the web page share is written there and nowhere else."""

import json
import os
import re
from pathlib import Path
from typing import get_args

import jarvis
from jarvis import config, contract, todos
from jarvis_host.webchat import artifact_store, sandbox

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = ROOT / "contracts"
PACKAGE = ROOT / "packages/jarvis/src/jarvis"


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


def test_the_links_hold_in_the_web_sandbox(tmp_path: Path) -> None:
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


def test_python_types_name_the_shared_choices() -> None:
    # A type checker reads these from the code, so they are the one place a list is written twice.
    choices = contract.CHOICES
    assert get_args(config.Effort.__value__) == tuple(choices["effort"])
    assert get_args(config.TimeFormat.__value__) == tuple(choices["time_format"])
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
    assert tools["artifact_create"]["category"]["enum"] == list(choices["artifact_category"])
    assert tools["artifact_create"]["kind"]["enum"] == list(choices["artifact_kind"])
    assert tools["workspace_write"]["content"]["maxLength"] == limits["artifact"]["bytes"]
    hours = tools["site_change"]["ttl_hours"]
    assert (hours["minimum"], hours["maximum"]) == (
        limits["site"]["hours_min"],
        limits["site"]["hours_max"],
    )
    assert f"Default {limits['site']['hours_default']}." in hours["description"]
    assert tools["site_change"]["title"]["maxLength"] == limits["site"]["title_characters"]

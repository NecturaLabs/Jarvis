"""The terminal client that testers install carries nothing of the host (ADR 0061)."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "cli-rs"
# Text written for both, and the only file the client takes from outside its own folder.
SHARED = {ROOT / "packages/jarvis/src/jarvis/prompts/skills/security-guidance.md"}
TEXT = {".js", ".json", ".md", ".ps1", ".sh", ".sql", ".xml"}
MODELS = {".bin", ".gguf", ".onnx", ".pt", ".rten", ".safetensors", ".table", ".tflite"}
# Commands that control the host's voice service, its web server or its settings.
HOST_COMMANDS = {"pc-audio", "plugins", "profile", "restart", "run", "say", "setup", "start"}
HOST_COMMANDS |= {"stop", "voice", "webchat"}
_EMBEDS = re.compile(r"include_(?:str|bytes)!\(\s*([^)]*?)\s*,?\s*\)")
_PATH = re.compile(r'\bpath\s*=\s*"([^"]+)"')


def _files(pattern: str) -> list[Path]:
    # `target` and `dist` hold what a build made, not what goes into one.
    built = {CLIENT / "target", CLIENT / "dist"}
    return [
        file for file in CLIENT.rglob(pattern) if file.is_file() and built.isdisjoint(file.parents)
    ]


def _embedded() -> list[tuple[Path, str]]:
    return [
        (source, argument)
        for source in _files("*.rs")
        for argument in _EMBEDS.findall(source.read_text(encoding="utf-8"))
    ]


def test_the_client_embeds_only_its_own_text() -> None:
    found = _embedded()
    assert found
    for source, argument in found:
        assert re.fullmatch(r'"[^"]+"', argument), f"{source}: name the file {argument} directly"
        file = (source.parent / argument.strip('"')).resolve()
        assert file.is_relative_to(CLIENT) or file in SHARED, f"{source} embeds {file}"
        assert file.suffix in TEXT, f"{source} embeds {file}"


def test_the_client_builds_from_its_own_folder() -> None:
    manifests = _files("Cargo.toml")
    assert CLIENT / "Cargo.toml" in manifests
    for manifest in manifests:
        for path in _PATH.findall(manifest.read_text(encoding="utf-8")):
            assert (manifest.parent / path).resolve().is_relative_to(CLIENT), f"{manifest}: {path}"


def test_the_client_folder_holds_no_model() -> None:
    assert [file for file in _files("*") if file.suffix in MODELS] == []


@pytest.mark.parametrize("name", ["catalog.json", "help.json"])
def test_the_client_offers_no_host_command(name: str) -> None:
    contract = json.loads((CLIENT / "contracts" / name).read_text(encoding="utf-8"))
    if name == "help.json":
        assert HOST_COMMANDS.isdisjoint(contract["commands"])
        assert set(contract["help"]) == {"", *contract["commands"]}
        return
    offered = {tool["schema"]["function"]["name"] for tool in contract["tools"]}
    assert "read_file" in offered
    assert not {tool for tool in offered if tool.startswith("pc_")}


def test_the_catalog_and_the_client_share_one_prompt() -> None:
    catalog = json.loads((CLIENT / "contracts/catalog.json").read_text(encoding="utf-8"))
    guide = (CLIENT / "local/guides/system.md").read_text(encoding="utf-8")
    assert catalog["system"] == guide.rstrip()

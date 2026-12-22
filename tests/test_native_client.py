"""The terminal client that testers install carries nothing of the host (ADR 0061)."""

import json
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "cli-rs"
# Text written for both, and the only file the client takes from outside its own folder.
SHARED = {ROOT / "packages/jarvis/src/jarvis/prompts/skills/security-guidance.md"}
TEXT = {".js", ".json", ".md", ".ps1", ".sh", ".sql", ".xml"}
MODELS = {".bin", ".gguf", ".onnx", ".ort", ".pt", ".rten", ".safetensors", ".table", ".tflite"}
# Commands that control the host's voice service, its web server or its settings.
HOST_COMMANDS = {"pc-audio", "plugins", "profile", "restart", "run", "say", "setup", "start"}
HOST_COMMANDS |= {"stop", "voice", "webchat", "spotify-login", "speech-test", "speed", "language"}
_EMBEDS = re.compile(r"\binclude(?:_str|_bytes)?!\s*[(\[{]\s*([^)\]}]*?)\s*,?\s*[)\]}]")
_MODULE_PATH = re.compile(r"#\[(?:cfg_attr\(.*?)?\bpath\s*=\s*([^\]]+?)\)?\]")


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
        for pattern in (_EMBEDS, _MODULE_PATH)
        for argument in pattern.findall(source.read_text(encoding="utf-8"))
    ]


def _paths(table: dict[str, object]) -> Iterator[str]:
    """Yield every file or folder a Cargo manifest takes in, wherever it is named."""
    for key, value in table.items():
        if key in {"path", "build"} and isinstance(value, str):
            yield value
        for inner in value if isinstance(value, list) else [value]:
            if isinstance(inner, dict):
                yield from _paths(inner)


@pytest.mark.parametrize(
    "line",
    [
        'const A: &str = include_str!("../../x.md");',
        'const A: &[u8] = include_bytes!["../../x.md"];',
        'include!("../../x.md");',
        '#[path = "../../x.md"]',
        '#[cfg_attr(unix, path = "../../x.md")]',
    ],
)
def test_every_way_to_embed_a_file_is_seen(line: str) -> None:
    assert [*_EMBEDS.findall(line), *_MODULE_PATH.findall(line)] == ['"../../x.md"']


def test_every_way_to_build_from_a_folder_is_seen() -> None:
    manifest = (
        "package.build = '../x.rs'\nbin = [{ path = 'a' }]\ndependencies.b = { path = \"../b\" }"
    )
    assert list(_paths(tomllib.loads(manifest))) == ["../x.rs", "a", "../b"]


def test_the_client_embeds_only_its_own_text() -> None:
    found = _embedded()
    assert found
    for source, argument in found:
        assert re.fullmatch(r'"[^"]+"', argument), f"{source}: name the file {argument} directly"
        file = (source.parent / argument.strip('"')).resolve()
        assert file.is_relative_to(CLIENT) or file in SHARED, f"{source} embeds {file}"
        assert file.suffix in TEXT or file.suffix == ".rs", f"{source} embeds {file}"
        file.read_text(encoding="utf-8")  # a model renamed to a text file is not text


def test_the_client_builds_from_its_own_folder() -> None:
    manifests = _files("Cargo.toml")
    assert CLIENT / "Cargo.toml" in manifests
    for manifest in manifests:
        for path in _paths(tomllib.loads(manifest.read_text(encoding="utf-8"))):
            assert (manifest.parent / path).resolve().is_relative_to(CLIENT), f"{manifest}: {path}"


def test_the_client_has_one_build_script() -> None:
    # A build script can write any file into the program, where the checks above do not look. This
    # one only names the build's target and update site.
    assert _files("build.rs") == [CLIENT / "distribution/build.rs"]


def test_the_client_folder_holds_no_model() -> None:
    assert [file for file in _files("*") if file.suffix.casefold() in MODELS] == []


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

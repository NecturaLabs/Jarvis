"""`contracts/settings.json` says what every setting of the host is, for Python and Rust alike.

The Rust reader runs from it. The models in `jarvis.config` are the old reader, which checks the new
one for a release, so both must have the same rules and answer the shared cases alike
(`host-rs/settings/tests/cases.rs`). The page and the example people read are held against it here.
"""

import json
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import settings_shape

from jarvis import addresses, config, config_migrate, contract, paths, voiceconfig

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

ROOT = Path(__file__).resolve().parent.parent
DEFINITION: dict[str, Any] = json.loads(
    (ROOT / "contracts" / "settings.json").read_text(encoding="utf-8")
)
CASES: dict[str, list[Any]] = json.loads(
    (ROOT / "contracts" / "cases" / "settings.json").read_text(encoding="utf-8")
)
SETTINGS: dict[str, Any] = DEFINITION["settings"]


pytestmark = pytest.mark.usefixtures("_as_the_host")


@pytest.fixture
def _as_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paths, "_app", [paths.HOST_APP])


def _keys(section: Mapping[str, Any], above: str = "") -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Every key with the way to it, those of a voice or a program under `<name>`."""
    for name, node in section["keys"].items():
        way = f"{above}.{name}" if above else name
        if node["type"] == "section":
            yield from _keys(node, way)
            continue
        yield way, node
        if node["type"] == "named" and node["of"]["type"] == "section":
            yield from _keys(node["of"], f"{way}.<name>")


def _rules(node: object) -> object:
    """A part of the definition as `settings_shape` gives it: without what it does."""
    if isinstance(node, list):
        return [_rules(one) for one in cast("list[object]", node)]
    if not isinstance(node, dict):
        return node
    entries = cast("dict[str, object]", node).items()
    # A key can be called `about`, too.
    kept = {k: _rules(value) for k, value in entries if k != "about" or isinstance(value, dict)}
    usual = kept.get("default")
    if isinstance(usual, dict) and set(usual) == {"data_home"}:
        kept["default"] = str(paths.xdg_data_home() / usual["data_home"])
    elif kept.get("type") == "path" and not usual and "default" in kept:
        kept["default"] = "."
    return kept


def test_the_old_reader_has_the_same_rules() -> None:
    ours = {"type": "section", **settings_shape.whole()}
    assert json.loads(json.dumps(ours)) == _rules(SETTINGS)


def test_what_the_old_reader_knows_beside_its_models_is_the_same() -> None:
    assert tuple(DEFINITION["not_read"]) == config_migrate.NOT_READ
    retired = {section: list(keys) for section, keys in config_migrate.RETIRED.items()}
    assert DEFINITION["retired"] == retired
    assert set(DEFINITION["bluetts_voices"]) == voiceconfig.STOCK_BLUETTS_VOICES
    assert SETTINGS["keys"]["schema_version"]["default"] == config.SCHEMA_VERSION
    assert contract.LIMITS["settings"]["schema_version"] == config.SCHEMA_VERSION
    with pytest.raises(ValueError, match="control") as refused:
        addresses.no_control("\n")
    assert str(refused.value) == DEFINITION["words"]["no_control"]


def test_every_key_says_what_it_does_in_a_sentence() -> None:
    for way, node in _keys(SETTINGS):
        about = node.get("about", "")
        assert about.endswith("."), f"{way} has no sentence"
        assert len(about) <= 110, f"{way}: {about} is long; docs/configuration.md has the room"


def _numbered(kind: str) -> list[str]:
    return [f"{kind}-{place}" for place in range(len(CASES[kind]))]


def _whole(node: Mapping[str, Any], usual: object, changes: object) -> object:
    """`changes` laid over the defaults: key by key in a section, and whole anywhere else."""
    if node["type"] != "section":
        return changes
    before, new = cast("dict[str, object]", usual), cast("dict[str, object]", changes)
    return before | {key: _whole(node["keys"][key], before[key], new[key]) for key in new}


@pytest.mark.parametrize("case", CASES["read"], ids=_numbered("read"))
def test_the_old_reader_answers_the_shared_cases(case: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(case["file"], encoding="utf-8")
    if "refused" in case:
        with pytest.raises(config.ConfigError) as refused:
            config.load(path)
        assert str(refused.value) == f"{path}: {case['refused']}"
        return
    usual = config.Config().model_dump(mode="json")
    assert config.load(path).model_dump(mode="json") == _whole(SETTINGS, usual, case["is"])
    raw = tomllib.loads(case["file"])
    done = config_migrate.migrate(raw)
    assert (done.found, done.notes) == (
        case.get("found", config.SCHEMA_VERSION),
        case.get("notes", []),
    )


@pytest.mark.parametrize("file", CASES["newer_toml"], ids=_numbered("newer_toml"))
def test_the_old_reader_refuses_a_newer_toml(file: str, tmp_path: Path) -> None:
    """Once Python reads TOML 1.1, this fails: then the Rust reader need not refuse it either."""
    path = tmp_path / "config.toml"
    path.write_text(file, encoding="utf-8")

    with pytest.raises(config.ConfigError):
        config.load(path)


@pytest.mark.parametrize("case", CASES["write"], ids=_numbered("write"))
def test_the_old_reader_writes_the_shared_cases(case: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(case["file"], encoding="utf-8")

    def written() -> str:
        values = config.load(path).model_dump()
        for *sections, key, value in case["set"]:
            table = values
            for section in sections:
                table = table[section]
            table[key] = value
        return config.dumps(config.Config.model_validate(values), case["file"])

    if "refused" in case:
        assert _refused_words(written).removeprefix(f"{path}: ") == case["refused"]
    else:
        assert written() == case["becomes"]


def _refused_words(does: Callable[[], object]) -> str:
    with pytest.raises((ValueError, config.ConfigError)) as refused:
        does()
    return str(refused.value)


# The example file.


def test_the_example_config_names_every_setting() -> None:
    named: set[str] = set()
    section = ""
    for line in (ROOT / "config.example.toml").read_text(encoding="utf-8").splitlines():
        if head := re.match(r"(?:# )?\[([\w.<>-]+)\]", line):
            section = head[1].replace("some-voice", "<name>").replace("some-program", "<name>")
        elif key := re.match(r"(?:# )?(\w+)(?: =|: default)", line):
            named.add(f"{section}.{key[1]}" if section else key[1])
    # A voice's further keys are on the page. A table of names shows as the section itself.
    asked = {
        way for way, node in _keys(SETTINGS) if "<name>" not in way and node["type"] != "named"
    }
    assert sorted(asked - named) == []


# The page.


def _tables() -> Iterator[tuple[int, str, list[str], list[str]]]:
    """Each row of a table of keys in docs/configuration.md: its line, section, head and cells."""
    page = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section, head = "", []
    for number, line in enumerate(page.splitlines(), 1):
        if found := re.match(r"(#{2,3}) .*?`\[([\w.]+)\]`", line):
            section = found[2]
        elif line == "## Top level":
            section = ""
        elif re.match(r"##? ", line):
            section = "-"
        if not line.startswith("|"):
            head = []
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if not head:
            head = cells
        elif not set(line) <= set("|- :") and re.match(r"Key|`\[[\w.<>]+\]` key", head[0]):
            own = re.search(r"\[([\w.<>]+)\]", head[0])
            yield number, own[1] if own else section, head, cells


def _documented() -> Iterator[tuple[int, str, str | None, str | None]]:
    """Each key the page has in a table: its line, the way to it, its default and what it allows."""
    for number, section, head, cells in _tables():
        for key in re.findall(r"`([a-z_0-9.<>]+)`", cells[0]):
            columns = dict(zip(head, cells, strict=True))
            by_section = [(name[2:-2], columns[name]) for name in head[1:] if name[:2] == "`["]
            if by_section:  # a column for each section
                for own, cell in by_section:
                    yield number, f"{own}.{key}", cell, None
                continue
            way = f"{section}.{key}" if section else key
            yield number, way, columns.get("Default"), columns.get("Allowed", columns.get("Range"))


def test_the_page_has_only_settings_there_are_with_their_limits() -> None:
    known = dict(_keys(SETTINGS))
    wrong: list[str] = []
    for number, way, _default, allowed in _documented():
        if way not in known:
            wrong.append(f"docs/configuration.md:{number}: there is no setting {way}")
            continue
        node = known[way]
        if allowed is None:
            continue
        numbers = {
            float(text.replace(",", "")) for text in re.findall(r"-?\d[\d,]*(?:\.\d+)?", allowed)
        }
        limits = {node[name] for name in ("min", "max", "above", "below") if name in node}
        if node["type"] == "int" and node.get("above") == 0:
            limits = (limits - {0}) | {1}
        wrong.extend(
            f"docs/configuration.md:{number}: {way} is limited by {limit:g}, not {allowed}"
            for limit in sorted(limits - numbers)
        )
        choices = node["of"] if node["type"] == "choice" else []
        wrong.extend(
            f"docs/configuration.md:{number}: {way} may be {choice}, not only {allowed}"
            for choice in choices
            if choice and choice not in allowed
        )
    assert wrong == [], "\n".join(wrong)


def test_the_page_names_every_setting() -> None:
    page = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    named = {way for _number, way, _default, _allowed in _documented()}
    named |= {way.partition(".<name>")[0] for way in named}
    for block in re.findall(r"```toml\n(.*?)```", page, re.DOTALL):
        section = ""
        for line in block.splitlines():
            if head := re.match(r"\[([\w.-]+)\]", line):
                own = r"^((?:apps\.programs|audio\.\w+\.voices)\.)[\w-]+"
                section = re.sub(own, r"\1<name>", head[1])
                named.add(section.removesuffix(".<name>"))
            elif key := re.match(r"(\w+) *=", line):
                named.add(f"{section}.{key[1]}" if section else key[1])
    missing = {way for way, _node in _keys(SETTINGS)} - named
    assert missing == set(), "docs/configuration.md does not have " + ", ".join(sorted(missing))

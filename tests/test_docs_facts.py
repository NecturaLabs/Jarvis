"""The defaults the kept-true docs quote are the defaults the code ships.

`docs/configuration.md` lists every key with its default, and a few other documents quote one in
a sentence. A default that changes without its doc fails here, naming the line to fix.
"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePath

import pytest
from pydantic import BaseModel

from jarvis.config import Config

ROOT = Path(__file__).resolve().parent.parent
CONFIGURATION = ROOT / "docs" / "configuration.md"

_HEADING = re.compile(r"(#{2,3}) .*?`\[([a-z0-9_.]+)\]`")
_TABLE_ROW = re.compile(r"\|\s*`([a-z_]+)`\s*\|(.*)\|\s*$")
_TABLE_HEADER = re.compile(r"\|\s*(Key|`\[([a-z0-9_.<>]+)\]` key)\s*\|(.*)\|\s*$")
_SECTION_COLUMN = re.compile(r"`\[([a-z0-9_.]+)\]`")
_DEFAULT_CELL = re.compile(r"`([^`]*)`(?: \(.*\))?|unset|empty")


@dataclass(frozen=True)
class Quote:
    """One default as a document writes it."""

    where: str
    section: str
    key: str
    written: str


def _section_model(section: str) -> type[BaseModel] | None:
    """The settings model of `[section]`, or None for a table that is no model (`classes`)."""
    model: type[BaseModel] = Config
    for part in section.split("."):
        field = model.model_fields.get(part)
        annotation = field.annotation if field is not None else None
        if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
            return None
        model = annotation
    return model


def _default(section: str, key: str) -> object:
    value: object = Config()
    for part in (*section.split("."), key):
        value = getattr(value, part)
    return value


def configuration_quotes() -> list[Quote]:
    """Every default `docs/configuration.md` lists in a key table under a `[section]` heading.

    A table whose header names its own section (`[audio.rvc]` key) is that section's; one with
    a column per section (`[coding.chat]` beside `[coding.voice]`) gives one quote per column. A
    default written as prose (`automatic`, `required`) is no quote; `empty` is one.
    """
    quotes: list[Quote] = []
    section: str | None = None
    columns: list[str] = []
    table_section: str | None = None
    for number, line in enumerate(CONFIGURATION.read_text(encoding="utf-8").splitlines(), 1):
        heading = _HEADING.match(line)
        if heading:
            section = heading[2]
        elif line.startswith("#"):
            section = section if line.startswith("###") else None
        header = _TABLE_HEADER.match(line)
        if header:
            table_section = header[2]
            columns = _SECTION_COLUMN.findall(header[3])
            continue
        row = _TABLE_ROW.match(line)
        if row is None:
            if not line.startswith("|"):
                columns, table_section = [], None
            continue
        cells = [cell.strip() for cell in row[2].split("|")]
        targets = columns or [table_section or section or ""]
        for target, cell in zip(targets, cells, strict=False):
            default = _DEFAULT_CELL.fullmatch(cell)
            if default and target:
                written = default[1] if default[1] is not None else default[0]
                quotes.append(Quote(f"docs/configuration.md:{number}", target, row[1], written))
    return quotes


def _literal(written: str) -> object:
    """A quoted default as a value: `unset` is None, a TOML literal as itself, else a bare word."""
    if written == "unset":
        return None
    try:
        return tomllib.loads(f"value = {written}")["value"]
    except tomllib.TOMLDecodeError:
        return written


def _matches(written: str, shipped: object) -> bool:
    """Whether the default as the doc writes it is the shipped value; `empty` is any empty one."""
    if written == "empty":
        return shipped in ("", [], {})
    value = _literal(written)
    if isinstance(value, bool) or isinstance(shipped, bool):
        return value is shipped
    return value == shipped


def _id(quote: Quote) -> str:
    return f"{quote.section}.{quote.key}"


QUOTES = [q for q in configuration_quotes() if _section_model(q.section) is not None]


def test_the_key_tables_were_read() -> None:
    assert len(QUOTES) > 150
    assert {"audio.follow_up_s", "audio.working_line_s", "audio.end_silence_s"} <= {
        _id(q) for q in QUOTES
    }
    assert {"audio.acknowledge", "agent.max_lookups", "coding.voice.max_steps"} <= {
        _id(q) for q in QUOTES
    }


@pytest.mark.parametrize("quote", QUOTES, ids=_id)
def test_configuration_md_quotes_the_shipped_default(quote: Quote) -> None:
    model = _section_model(quote.section)
    assert model is not None
    assert quote.key in model.model_fields, f"{quote.where}: [{quote.section}] has no {quote.key}"
    shipped = _default(quote.section, quote.key)
    if isinstance(shipped, PurePath):  # the doc writes the unexpanded path
        return
    assert _matches(quote.written, shipped), (
        f"{quote.where}: `{_id(quote)}` is documented as {quote.written} but ships as {shipped!r}"
    )


# A default said in a sentence outside configuration.md: the document, a pattern whose one group is
# the figure as written, the setting it names and the unit the document writes it in (the setting's
# own unit when 1).
PROSE_QUOTES = [
    ("docs/plan.md", r"`audio\.follow_up_s`, (\d+) s by default", "audio", "follow_up_s", 1),
    (
        "docs/plan.md",
        r"`strata\.min_free_ram_mib` \((\d+) GiB\)",
        "strata",
        "min_free_ram_mib",
        1024,
    ),
    ("docs/plan.md", r"`strata\.idle_unload_s` defaults to (\d+)", "strata", "idle_unload_s", 1),
    (
        "docs/reference/voice-and-audio.md",
        r"`audio\.working_line_s` \((\d+) s\)",
        "audio",
        "working_line_s",
        1,
    ),
    ("docs/privacy.md", r"`chat\.history_size` \((\d+)\)", "chat", "history_size", 1),
    ("docs/privacy.md", r"`chat\.archive_keep` \((\d+)\)", "chat", "archive_keep", 1),
    ("SECURITY.md", r"`boundaries\.max_actions` \((\d+)\)", "boundaries", "max_actions", 1),
]


@pytest.mark.parametrize(
    ("document", "pattern", "section", "key", "unit"),
    PROSE_QUOTES,
    ids=[f"{section}.{key}" for _, _, section, key, _ in PROSE_QUOTES],
)
def test_a_default_quoted_in_a_sentence_is_the_shipped_one(
    document: str, pattern: str, section: str, key: str, unit: int
) -> None:
    text = (ROOT / document).read_text(encoding="utf-8")
    found = re.findall(pattern, text)
    assert found, f"{document}: no longer says `{section}.{key}` in the form {pattern!r}"
    shipped = _default(section, key)
    for figure in found:
        assert int(figure) * unit == shipped, (
            f"{document}: `{section}.{key}` is quoted as {figure} but ships as {shipped!r}"
        )

"""Writing a config onto its TOML file and merging two saves: no schema of its own.

Owns: making a TOML table say a model with as little written as can be, and taking only what one
save changed onto what the file says now. Must not: know `Config`, read or write files.
"""

from collections.abc import MutableMapping
from typing import Any, cast

import tomlkit
from pydantic import BaseModel


def merge_toml(
    table: MutableMapping[str, Any],
    model: BaseModel,
    default: BaseModel,
    *,
    keep: frozenset[str] = frozenset(),
) -> None:
    """Make the TOML `table` say `model`, writing as little as `dumps` says.

    A section is merged key by key, since loading fills what it lacks from the defaults. Any
    other value, a mapping included (`apps.programs`), is written whole, since it is read whole.
    A key in `keep` stays when it goes back to its default, or when `model` does not know it.
    """
    values = model.model_dump(mode="json")
    defaults = default.model_dump(mode="json")
    for key in [key for key in table if key not in values and key not in keep]:
        del table[key]  # a key this version no longer has
    for key, value in values.items():
        section = getattr(model, key)
        if isinstance(section, BaseModel):
            if key not in table and value == defaults[key]:
                continue
            if not isinstance(table.get(key), MutableMapping):
                table[key] = tomlkit.table()
            merge_toml(table[key], section, cast("BaseModel", getattr(default, key)))
        elif key in table:
            if plain_value(table[key]) == value:
                continue
            if value == defaults[key] and key not in keep:
                del table[key]
            else:
                table[key] = value
        elif value != defaults[key]:
            table[key] = value


def plain_value(item: object) -> object:
    """Return a TOML item's plain value."""
    unwrap = getattr(item, "unwrap", None)
    return unwrap() if callable(unwrap) else item


def changed_since(current: BaseModel, base: BaseModel, config: BaseModel) -> BaseModel:
    """Return `current` with what `config` changed from `base`, and nothing else.

    A section is merged key by key, and so is a table (`boundaries.classes`): an entry `config`
    did not touch keeps what `current` holds. Any other value `config` changed is taken whole.
    """
    updates: dict[str, object] = {}
    for key in type(config).model_fields:
        mine, was = getattr(config, key), getattr(base, key)
        if mine == was:
            continue
        here = getattr(current, key)
        if (
            isinstance(mine, BaseModel)
            and isinstance(was, BaseModel)
            and isinstance(here, BaseModel)
        ):
            updates[key] = changed_since(here, was, mine)
        elif isinstance(mine, dict) and isinstance(was, dict) and isinstance(here, dict):
            updates[key] = changed_entries(
                cast("dict[object, object]", here),
                cast("dict[object, object]", was),
                cast("dict[object, object]", mine),
            )
        else:
            updates[key] = mine
    return current.model_copy(update=updates)


def changed_entries(
    current: dict[object, object], base: dict[object, object], config: dict[object, object]
) -> dict[object, object]:
    """Return `current` with the entries `config` added, changed or took out since `base`."""
    merged = dict(current)
    merged.update(
        {key: value for key, value in config.items() if key not in base or base[key] != value}
    )
    for key in base:
        if key not in config:
            merged.pop(key, None)
    return merged

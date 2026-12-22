"""The rules of the Python settings models, written as `contracts/settings.json` writes them.

The definition is what Rust reads; the models in `jarvis.config` are the old reader. While both
exist, `test_settings_definition.py` holds them against each other with this.
"""

import functools
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from jarvis.config import MAX_PERSONALITY, Config

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from types import FunctionType

    type Node = Mapping[str, Any]

# What a number, a text or a list may be, by the name the definition gives it.
_LIMITS = {
    "ge": "min",
    "le": "max",
    "gt": "above",
    "lt": "below",
    "min_length": "min_length",
    "max_length": "max_length",
    "pattern": "pattern",
    "strict": "strict",
}
# The rules of the models that several keys share, or whose number is in the function: the
# definition's name for each. Every other rule is called as its function is.
_SHARED: dict[str, object] = {
    "no_control_path": "no_control",
    "safe_path": "no_control",
    "check_root": "root",
    "check_deny": "deny",
    "check_marketplace": "marketplace",
    "check_window": "window",
    "speech_server_url": "speech_server",
    "reserve_or_unset": {"zero_or_from": 100},
    "streamed_or_unset": {"zero_or_from": 20480},
}
_ONE_LINE: dict[tuple[str, str], list[object]] = {
    ("PersonaConfig", "name"): [{"one_line": 40}, "not_empty"],
    ("PersonaConfig", "personality"): [{"one_line": MAX_PERSONALITY}],
    ("PersonaConfig", "address"): [{"one_line": 30}],
    ("PersonaConfig", "tone"): [{"one_line": MAX_PERSONALITY}],
    ("PersonaConfig", "traits"): [{"at_most": 8}, {"each_one_line": 100}],
    ("OwnerConfig", "name"): [{"one_line": 60}],
    ("OwnerConfig", "pronouns"): [{"one_line": 30}],
    ("OwnerConfig", "birthday"): [{"one_line": 30}],
    ("OwnerConfig", "about"): [{"one_line": 300}],
}
_KINDS = {"int": "int", "float": "float", "bool": "bool", "str": "text"}


def _limits(node: Node) -> dict[str, object]:
    return {ours: node[theirs] for theirs, ours in _LIMITS.items() if node.get(theirs) is not None}


def _rules(made: Callable[..., object]) -> list[object]:
    """What one function of a model asks of a value, as the definition says it."""
    if isinstance(made, functools.partial):  # Pydantic's own: a limit after another rule
        return [dict(made.keywords)]
    where, _, name = cast("FunctionType", made).__qualname__.rpartition(".")
    if (where, name.strip("_")) in _ONE_LINE:
        return _ONE_LINE[where, name.strip("_")]
    return [_SHARED.get(name.strip("_"), name.strip("_"))]


def _follow(node: Node, definitions: Mapping[str, Node]) -> Node:
    while node["type"] == "definition-ref":
        node = definitions[node["schema_ref"]]
    return node


def _inner(node: Node, definitions: Mapping[str, Node]) -> dict[str, object]:
    node = _follow(node, definitions)
    kind = node["type"]
    if kind in _KINDS:
        return {"type": _KINDS[kind], **_limits(node)}
    if kind == "literal":
        return {"type": "choice", "of": list(node["expected"])}
    if kind == "lax-or-strict":  # Pydantic's own, for a path
        return {"type": "path"}
    return _around(node, definitions)


def _around(node: Node, definitions: Mapping[str, Node]) -> dict[str, object]:
    """A kind made of others.

    Raises:
        NotImplementedError: `contracts/settings.json` has no such kind.
    """

    def inner(of: Node) -> dict[str, object]:
        return _inner(of, definitions)

    made: dict[str, object]
    match node["type"]:
        case "nullable":
            made = {**inner(node["schema"]), "optional": True}
        case "union":
            made = {"type": "either", "of": [inner(one) for one in node["choices"]]}
        case "list":
            made = {"type": "list", "of": inner(node["items_schema"]), **_limits(node)}
        case "tuple":
            made = {"type": "list", "of": inner(node["items_schema"][0])}
        case "dict":
            name = inner(node["keys_schema"])
            named = {"name": name} if name != {"type": "text"} else {}
            of = inner(node["values_schema"])
            made = {"type": "named", **named, "of": of, **_limits(node)}
        case "model":
            made = {"type": "section", **shape(node["cls"])}
        case "function-after" | "function-before" | "function-plain":
            made = inner(node["schema"])
            if made["type"] != "section":  # `shape` has a model's own rules
                before = cast("list[object]", made.get("rules", []))
                made = {**made, "rules": [*before, *_rules(node["function"]["function"])]}
        case other:
            msg = f"the definition has no kind {other}"
            raise NotImplementedError(msg)
    return made


def _plain(value: object) -> object:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {name: _plain(one) for name, one in value.items()}
    return list(value) if isinstance(value, tuple) else value


def shape(model: type[BaseModel]) -> dict[str, object]:
    """Return a settings model as the definition writes a section, without what a key does."""
    core: Any = model.__pydantic_core_schema__
    definitions: dict[str, Node] = {}
    if core["type"] == "definitions":
        definitions = {one["ref"]: one for one in core["definitions"]}
        core = core["schema"]
    rules: list[object] = []
    while core["type"] != "model":
        rules = [*_rules(core["function"]["function"]), *rules]
        core = core["schema"]
    fields = core["schema"]
    while fields["type"] != "model-fields":
        rules = [*_rules(fields["function"]["function"]), *rules]
        fields = fields["schema"]
    keys: dict[str, object] = {}
    for name, field in fields["fields"].items():
        node = field["schema"]
        given: dict[str, object] = {}
        if node["type"] == "default":
            made = model.model_fields[name].get_default(call_default_factory=True)
            if isinstance(made, BaseModel):
                # What a section holds when the file does not name it, if that is not what each of
                # its keys has when the file names the section without them.
                own = made.model_dump(mode="json", exclude_defaults=True)
                given = {"default": own} if own else {}
            elif made is not None:
                given = {"default": _plain(made)}
            node = node["schema"]
            keys[name] = {**_inner(node, definitions), **given}
        else:
            keys[name] = {**_inner(node, definitions), "required": True}
    return {
        "called": model.__name__,
        **({"strict": True} if core.get("config", {}).get("strict") else {}),
        **({"rules": rules} if rules else {}),
        "keys": keys,
    }


def whole() -> dict[str, object]:
    """Return every setting of the Python reader."""
    return shape(Config)

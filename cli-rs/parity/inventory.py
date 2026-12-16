"""Check the tester parity matrix against Python source, without importing Jarvis."""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .cases import CASES, COMMANDS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / "packages/jarvis/src/jarvis"


@dataclass(frozen=True)
class Row:
    """A row from the human-readable matrix."""

    case: str
    surface: str
    source: str
    tests: str
    fixture: str
    targets: str
    acceptance: str


def rows(markdown: str) -> list[Row]:
    """Read the seven-column tables.

    Raises:
        ValueError: the input contains a broken row or an empty cell.
    """
    result = []
    for line, text in enumerate(markdown.splitlines(), 1):
        if not text.startswith("|") or text.startswith(("| Case |", "|---")):
            continue
        cells = [cell.strip() for cell in text.split("|")[1:-1]]
        if len(cells) != len(Row.__annotations__) or not all(cells):
            raise ValueError(f"line {line}: malformed matrix row")
        result.append(Row(*cells))
    return result


@cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_bytes(), str(path))


def _references(refs: str, *, tests: bool = False) -> list[str]:
    missing = []
    for ref in refs.split():
        module, _, symbol = ref.partition("#")
        if tests:
            path = ROOT / "tests" / f"test_{module}.py"
            symbol = f"test_{symbol}"
        elif module.startswith("tools/"):
            path = ROOT / f"{module}.py"
        else:
            path = SOURCE / f"{module}.py"
        if not path.is_file() or not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == symbol
            for node in _tree(path).body
        ):
            missing.append(ref)
    return missing


def _strings(tree: ast.AST) -> set[str]:
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _values(module: str, name: str) -> set[str]:
    for stmt in _tree(SOURCE / f"{module}.py").body:
        if isinstance(stmt, ast.AnnAssign) and ast.unparse(stmt.target) == name and stmt.value:
            return _strings(stmt.value)
        if isinstance(stmt, ast.Assign) and ast.unparse(stmt.targets[0]) == name:
            return _strings(stmt.value)
    raise ValueError(f"missing {module}.{name}")


def _parser() -> set[str]:
    parser = _tree(SOURCE / "cli/parser.py")
    commands = {
        ast.literal_eval(node.args[0])
        for node in ast.walk(parser)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "sub.add_parser"
    }
    if commands != set(COMMANDS):
        raise ValueError(f"subcommand help cases differ: {commands ^ set(COMMANDS)}")
    tokens = commands | {"-h", "--help"}
    scopes = {"parser": "", "trust_p": "trust", "acp": "acp"}
    for tree, default in ((parser, ""), (_tree(SOURCE / "longterm/cli.py"), "memory")):
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "add_argument":
                continue
            owner = ast.unparse(call.func.value)
            scope = default or scopes.get(owner, owner)
            prefix = f"{scope}." if scope else ""
            tokens.update(prefix + ast.literal_eval(arg) for arg in call.args)
            for keyword in call.keywords:
                if keyword.arg == "choices":
                    tokens.update(prefix + choice for choice in _choices(keyword.value))
    return tokens


def _choices(value: ast.expr) -> set[str]:
    match ast.unparse(value):
        case "config.EFFORTS":
            return {"--effort=" + item for item in _values("config", "EFFORTS")}
        case "ACTIONS":
            return _values("longterm/cli", "ACTIONS")
        case _:
            return set(ast.literal_eval(value))


def _tools() -> set[str]:
    # The printed catalog omits no_action and serve_site. Also inspect the operation factories.
    names = set()
    commands = _tree(SOURCE / "cli/commands.py")
    command = next(
        n for n in commands.body if isinstance(n, ast.FunctionDef) and n.name == "cmd_tools"
    )
    for node in ast.walk(command):
        if isinstance(node, (ast.List, ast.Set)) or (
            isinstance(node, ast.Call) and ast.unparse(node.func) == "tool_names.append"
        ):
            names.update(_strings(node))
    for path in [
        *SOURCE.glob("client/*.py"),
        *(SOURCE / f"{m}.py" for m in ("artifacts", "calc", "noaction", "todos")),
    ]:
        for call in ast.walk(_tree(path)):
            if not isinstance(call, ast.Call) or ast.unparse(call.func) not in {
                "Operation",
                "project.WriteFile",
            }:
                continue
            name = (
                call.args[0]
                if call.args
                else next(k.value for k in call.keywords if k.arg == "name")
            )
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                names.add(name.value)
            elif isinstance(name, ast.Name):
                names.update(_values(path.stem, name.id))
    return names


def _surfaces() -> dict[str, set[str]]:
    slash = _tree(SOURCE / "tui/slash.py")
    dispatch = next(
        n for n in slash.body if isinstance(n, ast.FunctionDef) and n.name == "handle_slash"
    )
    return {
        "cli": _parser(),
        "tool": _tools(),
        "slash": {
            s
            for s in _strings(dispatch) | _values("tui/composer", "SLASH_COMMANDS")
            if s.startswith("/")
        },
        "rpc": {
            s
            for path in SOURCE.glob("client/acp*.py")
            for s in _strings(_tree(path))
            if s.startswith(("session/", "elicitation/")) or s == "initialize"
        },
    }


def validate(matrix: list[Row]) -> list[str]:
    """Find drift in references, fixture IDs, scoped options, aliases and tool names."""
    errors = []
    seen: set[str] = set()
    expected = _surfaces()
    actual: dict[str, set[str]] = {family: set() for family in expected}
    for row in matrix:
        if row.case in seen:
            errors.append(f"duplicate case {row.case}")
        seen.add(row.case)
        if row.targets not in {"LMW", "L", "M", "W", "LW", "LM"}:
            errors.append(f"{row.case}: unknown platforms")
        missing = _references(row.source) + _references(row.tests, tests=True)
        errors.extend(f"{row.case}: unresolved {ref}" for ref in missing)
        if row.case in CASES:
            if row.fixture != CASES[row.case].seed:
                errors.append(f"{row.case}: incorrect fixture")
            family = "cli"
        elif row.case.startswith("gap."):
            family = row.case.split(".")[1]
        else:
            errors.append(f"{row.case}: unknown executable case")
            continue
        if family in actual and row.surface != "—":
            actual[family].update(row.surface.split())
    for family, required in expected.items():
        if required != actual[family]:
            errors.append(
                f"{family}: missing {sorted(required - actual[family])}, "
                f"extra {sorted(actual[family] - required)}"
            )
    errors.extend(f"undocumented workflow {name}" for name in sorted(CASES.keys() - seen))
    return errors


def main() -> int:
    """Report coverage of names only. No application or Rust test runs here."""
    matrix = rows((HERE / "MATRIX.md").read_text(encoding="utf-8"))
    errors = validate(matrix)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(
            f"{len(matrix)} rows, {len(CASES)} offline workflows, {len(matrix) - len(CASES)} gaps"
        )
        print(", ".join(f"{key} {len(items)}" for key, items in _surfaces().items()))
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())

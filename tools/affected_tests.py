#!/usr/bin/env python3
# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Print the tests changed paths or the Git index can affect, from the repository root.

A test is affected when it imports a changed file or reaches it through another module. Modules
can also depend on packaged data, test fixtures and tools they name by path. A fixed set of fast
contract tests is added to every selection. The count goes to stderr, the names to stdout.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

TESTS = Path("tests")
FIXTURES = TESTS / "fixtures"
TOOLS = Path("tools")
PACKAGES = (
    (Path("packages/jarvis/src/jarvis"), Path("packages/jarvis/src")),
    (Path("packages/jarvis-host/src/jarvis_host"), Path("packages/jarvis-host/src")),
)
CI_ONLY = {
    TESTS / "conftest.py",
    Path("pyproject.toml"),
    Path("packages/jarvis/pyproject.toml"),
    Path("packages/jarvis-host/pyproject.toml"),
    Path("uv.lock"),
}
CONTRACTS = Path("contracts")  # what Rust, Python and the page share, linked into the package
HOST_PROGRAMS = Path("host-rs")
# What the tests that start a host program import. Without a built program they are skipped.
HOST_PROGRAM_FINDER = TESTS / "front_program.py"
WORKFLOWS = Path(".github/workflows")
WORKFLOW_CHECKS = TESTS / "test_workflows.py"  # permissions, pins, expressions of every workflow
WEBCHAT_UI = Path("webchat-ui")
WEBCHAT_TESTS = TESTS / "test_webchat_service.py"
# Tests that run with every selection, in seconds: the product rules, the docs check and the tree
# guards read the whole tree rather than import it, and the hermetic guards, policy and operations
# hold what no change may break. A change that reaches no test through imports still runs these.
CONTRACT = tuple(
    TESTS / f"test_{name}.py"
    for name in (
        "product_rules",
        "check_docs",
        "contract_copies",
        "guards",
        "hermetic",
        "policy",
        "operations",
    )
)


def _staged_paths(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
        cwd=root,
        stdout=subprocess.PIPE,
        check=True,
    )
    return os.fsdecode(result.stdout).split("\0")


def _existing_paths(root: Path, names: Iterable[str]) -> set[Path]:
    paths: set[Path] = set()
    for name in names:
        candidate = root / name
        if candidate.is_relative_to(root):
            path = candidate.relative_to(root)
            if ".." not in path.parts and candidate.is_file():
                paths.add(path)
    return paths


def _is_test(path: Path) -> bool:
    return path.parent == TESTS and path.name.startswith("test_") and path.suffix == ".py"


def _module(path: Path) -> str:
    parts = path.parent.parts if path.name == "__init__.py" else path.with_suffix("").parts
    return ".".join(parts)


def _imports(path: Path, source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level <= len(path.parent.parts):
            package = path.parts[: -node.level] if node.level else ()
            module = ".".join((*package, node.module)) if node.module else ".".join(package)
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def _mentions_module(imports: set[str], modules: set[str]) -> bool:
    return any(
        name == module or name.startswith(f"{module}.") for name in imports for module in modules
    )


def _loaders(root: Path, assets: set[Path]) -> set[str]:
    """Return the modules that name a changed data file's top folder.

    A module that names it as a string (`"prompts"`, `"prompts/skills"`) reads it, so its tests
    are affected.
    """
    folders = {path.parts[1] for path in assets if len(path.parts) > 2}  # ruff: ignore[magic-value-comparison] - jarvis/<folder>/<file>
    if not folders:
        return set()
    named = re.compile(rf"""["']({"|".join(map(re.escape, sorted(folders)))})(/[^"']*)?["']""")
    return {
        _module(file.relative_to(root / base))
        for folder, base in PACKAGES
        if (root / folder).is_dir()
        for file in sorted((root / folder).rglob("*.py"))
        if named.search(file.read_text(encoding="utf-8"))
    }


def _linked(root: Path, contracts: set[Path]) -> set[Path]:
    """Return the packaged files that are links to these, outside the folder of such links."""
    targets = {(root / path).resolve() for path in contracts}
    return {
        file.relative_to(root)
        for folder, _base in PACKAGES
        if targets and (root / folder).is_dir()
        for file in sorted((root / folder).rglob("*"))
        if file.is_symlink() and file.resolve() in targets and file.parent.name != CONTRACTS.name
    }


def _graph(root: Path) -> dict[Path, tuple[set[str], set[str], str]]:
    """Return each Python file of the packages, tools and tests with its names, imports and text.

    Package files use their `jarvis.*` or `jarvis_host.*` name. Tools and test helpers can be
    imported from the repository root or with their own folder on the import path.
    """
    graph: dict[Path, tuple[set[str], set[str], str]] = {}
    package_folders = {folder for folder, _ in PACKAGES}
    for folder, base in (*PACKAGES, (TOOLS, TOOLS), (TESTS, TESTS)):
        if not (root / folder).is_dir():
            continue
        for file in sorted((root / folder).rglob("*.py")):
            path = file.relative_to(root)
            if path in CI_ONLY or not file.is_file() or file.is_symlink():
                continue
            source = file.read_text(encoding="utf-8")
            relative = path.relative_to(base)
            anchored = relative if folder in package_folders else path
            names = {_module(relative)}
            if folder not in package_folders:
                names.add(_module(path))
            names.discard("")
            graph[path] = (names, _imports(anchored, source), source)
    return graph


def _reaching(graph: dict[Path, tuple[set[str], set[str], str]], changed: set[str]) -> set[Path]:
    """Return the files that import a changed module, directly or through other files."""
    reached: set[Path] = set()
    while True:
        more = {
            path
            for path, (_names, imports, _source) in graph.items()
            if path not in reached and _mentions_module(imports, changed)
        }
        if not more:
            return reached
        reached |= more
        changed |= {name for path in more for name in graph[path][0]}


def _filename_patterns(names: Iterable[str]) -> list[re.Pattern[str]]:
    return [
        re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)") for name in sorted(set(names))
    ]


def _fixture_patterns(fixtures: set[Path]) -> list[re.Pattern[str]]:
    """Match files and fixture directories that a test or its helper can read."""
    patterns = _filename_patterns(path.name for path in fixtures)
    # The config migration tests glob a directory built with pathlib's slash operator.
    separator = r"""(?:/|["']\s*/\s*["'])"""
    for folder in sorted({path.parent.relative_to(TESTS) for path in fixtures}):
        name = separator.join(map(re.escape, folder.parts))
        patterns.append(re.compile(rf"""["'](?:tests/)?{name}(?=["'/])"""))
    return patterns


def _select_tests(root: Path, changed: set[Path]) -> list[Path]:
    """Return the tests the changed files can affect, and the contract tests with them."""
    if not changed:
        return []
    contract = {path for path in CONTRACT if (root / path).is_file()}
    shared = {path for path in changed if path.is_relative_to(CONTRACTS)}
    changed |= _linked(root, shared)
    graph = _graph(root)
    if any(path.is_relative_to(HOST_PROGRAMS) for path in changed):
        changed.add(HOST_PROGRAM_FINDER)
    source_paths = {
        path.relative_to(base)
        for path in changed
        for folder, base in PACKAGES
        if path.is_relative_to(folder)
    }
    assets = {path for path in source_paths if path.suffix != ".py"}
    # Every changed Python file is a module its importers depend on (a new test file is not in the
    # graph's imports but is itself selected below).
    modules = {name for path in changed if path in graph for name in graph[path][0]}
    packages = {".".join(path.parent.parts) for path in assets}
    modules.update(packages)
    modules.update(_loaders(root, assets))
    named = {path.name for path in assets} | {
        path.name for path in changed if path.is_relative_to(TOOLS) or path in shared
    }
    mentions = [re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)") for name in sorted(packages)]
    mentions.extend(_filename_patterns(named))
    # `jarvis/contract.py` reads limits.json as `contract.LIMITS`.
    mentions.extend(
        re.compile(rf"\bcontract\.{re.escape(path.stem.upper())}\b") for path in sorted(shared)
    )
    fixtures = _fixture_patterns({path for path in changed if path.is_relative_to(FIXTURES)})
    # A helper that reads data or runs a script carries that dependency to its importers.
    readers = {
        path
        for path, (_names, _imports, source) in graph.items()
        if any(pattern.search(source) for pattern in mentions)
        or (path.is_relative_to(TESTS) and any(pattern.search(source) for pattern in fixtures))
    }
    modules.update(name for path in readers for name in graph[path][0])
    selected = {
        path
        for path in _reaching(graph, modules) | (changed & graph.keys()) | readers
        if _is_test(path)
    }
    if (
        any(path.is_relative_to(WORKFLOWS) for path in changed)
        and (root / WORKFLOW_CHECKS).is_file()
    ):
        selected.add(WORKFLOW_CHECKS)
    if (
        any(path.is_relative_to(WEBCHAT_UI) or path in shared for path in changed)
        and (root / WEBCHAT_TESTS).is_file()
    ):
        selected.add(WEBCHAT_TESTS)
    return sorted(selected | contract, key=Path.as_posix)


def main(argv: Sequence[str] | None = None) -> None:
    """Print the selected files and describe CI-only changes on stderr."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", metavar="path", help="changed files")
    parser.add_argument(
        "--staged", action="store_true", help="read changed paths from the Git index"
    )
    parser.add_argument(
        "--null", action="store_true", help="end each result with NUL for shell use"
    )
    args = parser.parse_args(argv)
    if args.staged and args.paths:
        parser.error("pass changed paths or --staged")

    root = Path.cwd()
    changed = _existing_paths(root, _staged_paths(root) if args.staged else args.paths)
    if ci_only := changed & CI_ONLY:
        files = ", ".join(sorted(path.as_posix() for path in ci_only))
        print(
            f"affected tests: CI covers {files}. These paths add no pre-commit tests.",
            file=sys.stderr,
        )

    selected = _select_tests(root, changed - CI_ONLY)
    for path in selected:
        print(path.as_posix(), end="\0" if args.null else "\n")
    print(f"affected tests: {len(selected)} files chosen.", file=sys.stderr)


if __name__ == "__main__":
    main()

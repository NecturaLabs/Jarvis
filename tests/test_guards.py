"""Guards read from the tree: private access in the tests, and the threads Jarvis starts.

Each guard is a scanner function that takes one file's source and returns what it found, so it is
tested on small snippets (it flags what it should and passes what it should), and one test per
guard runs it over the tree.
"""

import ast
import io
import json
import re
import tokenize
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

REPOSITORY = Path(__file__).resolve().parent.parent
TESTS = REPOSITORY / "tests"
SOURCE = REPOSITORY / "src" / "jarvis"

# Threads that are not daemons because their starter always joins them, each as "file.py:name" under
# src/jarvis with why. Every other thread is a daemon, so none can keep Jarvis from exiting.
JOINED_THREADS: dict[str, str] = {}

# The `reportPrivateUsage` suppressions in tests/. It only falls: give a test a public name to go
# through, remove the suppressions that frees and set this to the new count.
PRIVATE_USAGE_CEILING = 259

# Lines a module under src/jarvis may hold (#95): past it, split the module along a seam (the
# split-module skill). The modules above it today each have their own ceiling, which only falls:
# none may grow, and one that shrinks well below its number gets the number lowered, or its line
# removed once it is under the shared ceiling.
MODULE_LINES = 1500
MODULE_LINES_ABOVE: dict[str, int] = {
    "pc/files.py": 1932,
    "spotify/ops.py": 1880,
    "app.py": 1677,
    "config.py": 1652,
    "pluginsync.py": 1548,
}
MODULE_LINES_SLACK = 100  # how far a listed module may shrink before its ceiling must follow

# Pyright's own pattern for an ignore comment, at the start of a comment or after another hash.
# Without rule names it silences every rule on its line, private usage among them.
_IGNORE = re.compile(r"#\s*pyright:\s*ignore(?:\s*\[(?P<rules>[^\]]*)\]|(?=\s|$))")
# Any other pyright comment sets rules for the whole file.
_FILE_SETTINGS = re.compile(r"#\s*pyright:(?!\s*ignore\b)(?P<settings>[^#]*)")
# What turns private usage off there: the rule itself, or a looser checking mode.
_SILENCING = re.compile(r"\b(?:reportPrivateUsage|basic|standard)\b")
# Keys of pyrightconfig.json that can silence private usage in tests with no comment to count.
_SILENCING_KEYS = frozenset(
    {
        "reportPrivateUsage",
        "executionEnvironments",
        "typeCheckingMode",
        "enableTypeIgnoreComments",
        "ignore",
        "exclude",
    }
)


def _comments(source: str) -> Iterator[tuple[int, str]]:
    """Yield each comment with its line; a string that looks like one is not a comment."""
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def scan_private_ignores(source: str) -> list[int]:
    """Return the line of each `# pyright: ignore` that silences `reportPrivateUsage`."""
    found: list[int] = []
    for line, comment in _comments(source):
        for match in _IGNORE.finditer(comment):
            rules = match["rules"]
            if rules is None or "reportPrivateUsage" in (rule.strip() for rule in rules.split(",")):
                found.append(line)
    return found


def scan_private_switches(source: str) -> list[int]:
    """Return the line of each comment that turns `reportPrivateUsage` off for the whole file."""
    return [
        line
        for line, comment in _comments(source)
        if any(_SILENCING.search(m["settings"]) for m in _FILE_SETTINGS.finditer(comment))
    ]


@pytest.mark.parametrize(
    "source",
    [
        "a._b  # pyright: ignore[reportPrivateUsage]",
        "a._b  # pyright: ignore[reportPrivateUsage] - the seam under test",
        "a._b = 1  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]",
        "a._b = 1  # pyright: ignore[reportAttributeAccessIssue,reportPrivateUsage]",
        "from a import _b  # ruff: ignore[a-rule] # pyright: ignore[reportPrivateUsage]",
        "a._b  #pyright:ignore[reportPrivateUsage]",
        "a._b  # pyright: ignore",
        "a._b  # pyright: ignore - why",
    ],
)
def test_a_suppression_of_private_usage_is_counted(source: str) -> None:
    assert scan_private_ignores(source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "a.b  # pyright: ignore[reportAttributeAccessIssue]",
        "a.b  # the reportPrivateUsage rule",
        'text = "a._b  # pyright: ignore[reportPrivateUsage]"',
        '"""\n# pyright: ignore[reportPrivateUsage]\n"""',
    ],
)
def test_another_comment_or_a_string_is_not_counted(source: str) -> None:
    assert scan_private_ignores(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "# pyright: reportPrivateUsage=false",
        "# pyright: reportUnknownMemberType=false, reportPrivateUsage = none",
        "# pyright: basic",
        "# pyright: standard",
    ],
)
def test_a_file_wide_switch_is_flagged(source: str) -> None:
    assert scan_private_switches(source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "# pyright: strict",
        "# pyright: reportUnknownMemberType=false",
        "a._b  # pyright: ignore[reportPrivateUsage] - the standard seam",
        'text = "# pyright: basic"',
    ],
)
def test_a_comment_that_keeps_private_usage_checked_passes(source: str) -> None:
    assert scan_private_switches(source) == []


def test_private_usage_suppressions_in_the_tests_only_fall() -> None:
    count = sum(
        len(scan_private_ignores(path.read_text(encoding="utf-8"))) for path in TESTS.rglob("*.py")
    )

    assert count <= PRIVATE_USAGE_CEILING, (
        f"tests/ has {count} `reportPrivateUsage` suppressions, over the ceiling of "
        f"{PRIVATE_USAGE_CEILING}. Test through a public name, or give the module one, instead of "
        "reaching into a private one."
    )
    assert count == PRIVATE_USAGE_CEILING, (
        f"tests/ is down to {count} `reportPrivateUsage` suppressions: lower "
        f"PRIVATE_USAGE_CEILING in tests/test_guards.py to {count}, so they cannot come back."
    )


def test_no_test_file_turns_private_usage_off_as_a_whole() -> None:
    switched = [
        f"{path.relative_to(REPOSITORY).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        for line in scan_private_switches(path.read_text(encoding="utf-8"))
    ]

    assert not switched, (
        "suppress `reportPrivateUsage` on the line that needs it, where it is counted: "
        + ", ".join(switched)
    )


def test_the_type_checker_config_keeps_private_usage_checked_in_the_tests() -> None:
    config = json.loads((REPOSITORY / "pyrightconfig.json").read_text(encoding="utf-8"))

    assert config["extends"] == ".lint/pyrightconfig.json"  # strict mode comes from it
    assert "tests" in config["include"]
    assert not _SILENCING_KEYS & config.keys(), (
        "these keys can silence `reportPrivateUsage` in tests/ with no comment to count"
    )


def _thread_classes(tree: ast.Module) -> dict[str, str]:
    """Return each way this module writes `threading.Thread` or `threading.Timer`, and which."""
    classes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "threading":
                    module = alias.asname or alias.name
                    classes |= {f"{module}.{kind}": kind for kind in ("Thread", "Timer")}
        elif isinstance(node, ast.ImportFrom) and node.module == "threading":
            classes |= {
                alias.asname or alias.name: alias.name
                for alias in node.names
                if alias.name in {"Thread", "Timer"}
            }
    return classes


def _scope_nodes(tree: ast.Module) -> Iterator[list[ast.AST]]:
    """Yield the nodes of the module and of each function, without those of functions inside it."""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for scope in (tree, *(node for node in ast.walk(tree) if isinstance(node, functions))):
        nodes: list[ast.AST] = []
        pending = list(ast.iter_child_nodes(scope))
        while pending:
            node = pending.pop()
            if not isinstance(node, functions):
                nodes.append(node)
                pending.extend(ast.iter_child_nodes(node))
        yield nodes


def _is_name(value: ast.expr | None) -> bool:
    """Return whether the expression can name a thread: it is there, and not None or empty."""
    return value is not None and not (isinstance(value, ast.Constant) and not value.value)


def _is_true(value: ast.expr | None) -> bool:
    return isinstance(value, ast.Constant) and value.value is True


def _thread_faults(path: str, call: ast.Call, joined: Mapping[str, str]) -> Iterator[str]:
    given = {keyword.arg: keyword.value for keyword in call.keywords}
    name = given.get("name")
    if not _is_name(name):
        yield "a thread without a name="
    key = f"{path}:{name.value}" if isinstance(name, ast.Constant) else None
    if not _is_true(given.get("daemon")) and key not in joined:
        yield "a thread that is neither daemon=True nor listed in JOINED_THREADS"


def _timer_faults(call: ast.Call, nodes: list[ast.AST]) -> Iterator[str]:
    """A timer takes no name or daemon argument, so both are set on it where it is made."""
    assigned = [node for node in nodes if isinstance(node, ast.Assign | ast.AnnAssign)]
    kept = {
        ast.unparse(target)
        for node in assigned
        if node.value is call
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    }
    given = {
        target.attr: node.value
        for node in assigned
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and ast.unparse(target.value) in kept
    }
    if not _is_name(given.get("name")):
        yield "a timer whose .name is not set"
    if not _is_true(given.get("daemon")):
        yield "a timer whose .daemon is not set to True"


def _undoes_daemon(node: ast.Assign) -> bool:
    """Whether `x.daemon = False` is set: a thread made a daemon must stay one."""
    return (
        isinstance(node.value, ast.Constant)
        and node.value.value is False
        and any(isinstance(t, ast.Attribute) and t.attr == "daemon" for t in node.targets)
    )


def _defaults(tree: ast.AST, classes: Mapping[str, str]) -> list[int]:
    """Return the lines of a default argument that is a thread class (`make=threading.Timer`)."""
    return [
        default.lineno
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for default in (*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None))
        if ast.unparse(default) in classes
    ]


def scan_threads(path: str, source: str, joined: Mapping[str, str]) -> list[str]:
    """Return `file:line: fault` for each thread without a name, or that can outlive the exit."""
    if "threading" not in source:
        return []
    tree = ast.parse(source)
    classes = _thread_classes(tree)
    found: list[tuple[int, str]] = []
    for nodes in _scope_nodes(tree):
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                found.extend(
                    (node.lineno, "a thread subclass, which this scan cannot check")
                    for base in node.bases
                    if ast.unparse(base) in classes
                )
            elif isinstance(node, ast.Assign) and _undoes_daemon(node):
                found.append((node.lineno, "a thread's daemon flag turned off after it was made"))
            elif isinstance(node, ast.Assign) and ast.unparse(node.value) in classes:
                found.append((node.lineno, "a thread class under another name, unchecked"))
            elif isinstance(node, ast.Call):
                kind = classes.get(ast.unparse(node.func))
                if kind == "Thread":
                    found.extend((node.lineno, f) for f in _thread_faults(path, node, joined))
                elif kind == "Timer":
                    found.extend((node.lineno, f) for f in _timer_faults(node, nodes))
    found.extend(
        (line, "a thread class as a default argument, unchecked")
        for line in _defaults(tree, classes)
    )
    return [f"src/jarvis/{path}:{line}: {fault}" for line, fault in sorted(found)]


@pytest.mark.parametrize(
    "source",
    [
        "import threading\nthreading.Thread(target=f, daemon=True)",
        "import threading\nthreading.Thread(target=f, name=None, daemon=True)",
        'import threading\nthreading.Thread(target=f, name="", daemon=True)',
        'import threading\nthreading.Thread(target=f, name="x")',
        'import threading\nthreading.Thread(target=f, name="x", daemon=False)',
        'import threading\nthreading.Thread(target=f, name="x", daemon=quick)',
        "import threading as t\nt.Thread(target=f, daemon=True)",
        "from threading import Thread\nThread(target=f, daemon=True)",
        "from threading import Thread as Worker\nWorker(target=f, daemon=True)",
        'import threading\nclass Worker(threading.Thread):\n    name = "x"',
        'import threading\nmake = threading.Thread\nmake(target=f, name="x", daemon=True)',
        "import threading\ndef go(make=threading.Timer):\n    pass",
        'import threading\nt = threading.Thread(target=f, name="x", daemon=True)\nt.daemon = False',
    ],
)
def test_a_thread_without_a_name_or_that_may_outlive_the_exit_is_flagged(source: str) -> None:
    assert len(scan_threads("a.py", source, {})) == 1


@pytest.mark.parametrize(
    ("body", "faults"),
    [
        ("threading.Timer(1, f).start()", 2),
        ("t = threading.Timer(1, f)", 2),
        ('t = threading.Timer(1, f)\n    t.name = "x"', 1),
        ("t = threading.Timer(1, f)\n    t.daemon = True", 1),
        ('t = threading.Timer(1, f)\n    other.name = "x"\n    other.daemon = True', 2),
    ],
)
def test_a_timer_without_a_name_or_a_daemon_flag_is_flagged(body: str, faults: int) -> None:
    source = f"import threading\ndef start():\n    {body}"

    assert len(scan_threads("a.py", source, {})) == faults


@pytest.mark.parametrize(
    "source",
    [
        'import threading\nthreading.Thread(target=f, name="x", daemon=True)',
        'import threading\nthreading.Thread(target=f, name=f"x-{n}", daemon=True)',
        "import threading\nthreading.Thread(target=f, name=label, daemon=True)",
        "import threading\nworker: threading.Thread | None = None",
        "from elsewhere import Thread\nThread()",
        (
            "import threading\nclass A:\n    def start(self):\n"
            "        self._timer = threading.Timer(1, f)\n"
            '        self._timer.name = "x"\n        self._timer.daemon = True'
        ),
    ],
)
def test_a_named_daemon_thread_passes(source: str) -> None:
    assert scan_threads("a.py", source, {}) == []


def test_a_listed_joined_thread_may_stay_a_non_daemon() -> None:
    source = 'import threading\nthreading.Thread(target=f, name="x")'

    assert scan_threads("a.py", source, {"a.py:x": "its starter joins it"}) == []
    assert scan_threads("b.py", source, {"a.py:x": "its starter joins it"}) != []


def test_every_thread_in_the_tree_is_named_and_a_daemon_or_joined() -> None:
    found = [
        fault
        for path in sorted(SOURCE.rglob("*.py"))
        for fault in scan_threads(
            path.relative_to(SOURCE).as_posix(),
            path.read_text(encoding="utf-8"),
            JOINED_THREADS,
        )
    ]

    assert not found, "\n".join(found)


def test_the_joined_threads_name_real_threads() -> None:
    for key in JOINED_THREADS:
        path, name = key.split(":", 1)
        assert f'name="{name}"' in (SOURCE / path).read_text(encoding="utf-8"), key


def _module_lines() -> dict[str, int]:
    """Return each module under src/jarvis, by its path there, with its line count."""
    return {
        path.relative_to(SOURCE).as_posix(): len(path.read_text(encoding="utf-8").splitlines())
        for path in sorted(SOURCE.rglob("*.py"))
    }


def test_no_module_grows_past_its_ceiling() -> None:
    over = {
        name: lines
        for name, lines in _module_lines().items()
        if lines > MODULE_LINES_ABOVE.get(name, MODULE_LINES)
    }

    assert not over, f"split these along a seam (the split-module skill): {over}"


def test_a_listed_ceiling_follows_its_module_down() -> None:
    lines = _module_lines()
    stale = {
        name: (ceiling, lines.get(name))
        for name, ceiling in MODULE_LINES_ABOVE.items()
        if ceiling <= MODULE_LINES or lines.get(name, 0) < ceiling - MODULE_LINES_SLACK
    }

    assert not stale, f"lower each ceiling to its module's size, or remove it: {stale}"

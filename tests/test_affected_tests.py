# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""The affected-test selector follows imports through the whole tree without importing tests."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "affected_tests.py"


def _select(root: Path, files: dict[str, str], *changes: str) -> tuple[list[str], str]:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), *changes],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines(), result.stderr


def test_selects_direct_importers_and_changed_tests(tmp_path: Path) -> None:
    module = "packages/jarvis-host/src/jarvis_host/pc/watch.py"
    changed_test = "tests/test_changed.py"
    files = {
        module: "",
        changed_test: "",
        "tests/test_import.py": "import os, jarvis_host.pc.watch as watcher\n",
        "tests/test_from_module.py": "from jarvis_host.pc.watch import ScreenWatch\n",
        "tests/test_from_package.py": "from jarvis_host.pc import (\n    watch as watcher,\n)\n",
        "tests/test_nested.py": "def test_local_import():\n    from jarvis_host.pc import watch\n",
        "tests/test_unrelated.py": (
            "import jarvis_host.pc.watchdog\n# import jarvis_host.pc.watch\n"
        ),
    }

    selected, stderr = _select(tmp_path, files, module, changed_test, module)

    assert selected == [
        changed_test,
        "tests/test_from_module.py",
        "tests/test_from_package.py",
        "tests/test_import.py",
        "tests/test_nested.py",
    ]
    assert stderr == "affected tests: 5 files chosen.\n"


@pytest.mark.parametrize("helper", ["test_windows", "windows_fixture"])
def test_selects_tests_that_import_changed_helpers(tmp_path: Path, helper: str) -> None:
    helper_path = f"tests/{helper}.py"
    files = {
        helper_path: "",
        "tests/__init__.py": "",
        "tests/screenshot_fixture.py": f"from {helper} import FakeDesktop\n",
        "tests/test_direct.py": f"from . import {helper}\n",
        "tests/test_qualified.py": f"from tests import {helper}\n",
        "tests/test_relative.py": f"from .{helper} import FakeDesktop\n",
        "tests/test_screenshot.py": "from screenshot_fixture import Capture\n",
        "tests/test_unrelated.py": f"import {helper}_extra\n",
    }

    selected, _ = _select(tmp_path, files, helper_path)

    expected = [
        "tests/test_direct.py",
        "tests/test_qualified.py",
        "tests/test_relative.py",
        "tests/test_screenshot.py",
    ]
    if helper.startswith("test_"):
        expected.append(helper_path)
    assert selected == sorted(expected)


def test_selects_tests_that_import_nested_helpers(tmp_path: Path) -> None:
    helper = "tests/helpers/desktop.py"
    files = {
        helper: "",
        "tests/helpers/__init__.py": "",
        "tests/test_desktop.py": "from helpers.desktop import FakeDesktop\n",
    }

    selected, _ = _select(tmp_path, files, helper)

    assert selected == ["tests/test_desktop.py"]


def test_selects_tests_that_mention_packaged_data(tmp_path: Path) -> None:
    prompt = "packages/jarvis/src/jarvis/prompts/core.md"
    files = {
        prompt: "",
        "tests/test_filename.py": 'name = "prompts/core.md"\n',
        "tests/test_package.py": "from jarvis import prompts\n",
        "tests/test_resource.py": 'package = "jarvis.prompts"\n',
        "tests/test_unrelated.py": 'package = "jarvis.prompts_extra"\n',
        "tests/test_unrelated_data.py": 'names = ["extra-core.md", "core.md.bak"]\n',
    }

    selected, _ = _select(tmp_path, files, prompt)

    assert selected == ["tests/test_filename.py", "tests/test_package.py", "tests/test_resource.py"]


def test_ignores_docs_and_missing_files(tmp_path: Path) -> None:
    changes = ["docs/plan.md", "CHANGELOG.md", "README.md", ".github/workflows/ci.yml"]
    files = dict.fromkeys(changes, "")
    files["tests/test_gone.py"] = "import jarvis.gone\n"

    selected, stderr = _select(
        tmp_path, files, *changes, "packages/jarvis/src/jarvis/gone.py", "tests/test_lost.py"
    )

    assert selected == []
    assert stderr == "affected tests: 0 files chosen.\n"


def test_ci_only_paths_are_reported_without_selecting_tests(tmp_path: Path) -> None:
    changes = ["uv.lock", "tests/conftest.py", "pyproject.toml"]
    files = dict.fromkeys(changes, "")
    files["tests/test_only.py"] = "import conftest\n"

    selected, stderr = _select(tmp_path, files, *changes)

    assert selected == []
    assert "CI" in stderr
    assert all(path in stderr for path in changes)
    assert "0 files chosen" in stderr


def test_a_packaged_file_selects_the_tests_of_the_modules_that_load_its_folder(
    tmp_path: Path,
) -> None:
    """Regression: a changed prompt selected no test, the pinned prompt digests included."""
    files = {
        "packages/jarvis/src/jarvis/prompts/core.md": "Be brief.\n",
        "packages/jarvis-host/src/jarvis_host/app.py": (
            'prompts = files("jarvis").joinpath("prompts")\n'
        ),
        "packages/jarvis-host/src/jarvis_host/skills.py": (
            'folder = files("jarvis").joinpath("prompts/skills")\n'
        ),
        "packages/jarvis/src/jarvis/unrelated.py": 'name = "promptsy"\n',
        "tests/test_router.py": "from jarvis_host.app import build\n",
        "tests/test_skills.py": "import jarvis_host.skills\n",
        "tests/test_unrelated.py": "import jarvis.unrelated\n",
    }

    selected, _ = _select(tmp_path, files, "packages/jarvis/src/jarvis/prompts/core.md")

    assert selected == ["tests/test_router.py", "tests/test_skills.py"]


CONTRACT = [
    "tests/test_check_docs.py",
    "tests/test_contract_copies.py",
    "tests/test_guards.py",
    "tests/test_hermetic.py",
    "tests/test_operations.py",
    "tests/test_policy.py",
    "tests/test_product_rules.py",
]


@pytest.mark.parametrize(
    "change",
    ["packages/jarvis/src/jarvis/new_tool.py", "docs/architecture.md", "tools/new_check.py"],
)
def test_every_selection_carries_the_contract_tests(tmp_path: Path, change: str) -> None:
    # Regression: a new module passed every selected test and failed CI's product-rule and docs
    # scans, which read the whole tree and import none of it.
    files = {change: "", "tests/test_other.py": "import os\n"}
    files.update(dict.fromkeys(CONTRACT, "import ast\n"))

    selected, stderr = _select(tmp_path, files, change)

    assert selected == CONTRACT
    assert "tests/test_other.py" not in selected
    assert "7 files chosen" in stderr


def test_a_missing_contract_test_is_left_out(tmp_path: Path) -> None:
    selected, _ = _select(
        tmp_path,
        {"packages/jarvis/src/jarvis/a.py": "", "tests/test_policy.py": ""},
        "packages/jarvis/src/jarvis/a.py",
    )

    assert selected == ["tests/test_policy.py"]


def test_a_change_two_imports_away_selects_the_test(tmp_path: Path) -> None:
    """Regression: a test of the code that uses a changed module was not run, and failed in CI."""
    files = {
        "packages/jarvis-host/src/jarvis_host/ramguard.py": "",
        "packages/jarvis-host/src/jarvis_host/pc/__init__.py": "",
        "packages/jarvis-host/src/jarvis_host/pc/watch.py": "from jarvis_host import ramguard\n",
        "packages/jarvis-host/src/jarvis_host/app.py": (
            "from jarvis_host.pc.watch import ScreenWatch\n"
        ),
        "packages/jarvis-host/src/jarvis_host/cli.py": "def run():\n    from . import app\n",
        "packages/jarvis/src/jarvis/standalone.py": "import json\n",
        "tests/test_cli.py": "import jarvis_host.cli\n",
        "tests/test_standalone.py": "import jarvis.standalone\n",
    }

    selected, _ = _select(tmp_path, files, "packages/jarvis-host/src/jarvis_host/ramguard.py")

    assert selected == ["tests/test_cli.py"]


def test_a_changed_package_file_selects_what_imports_any_module_in_it(tmp_path: Path) -> None:
    files = {
        "packages/jarvis-host/src/jarvis_host/pc/__init__.py": "",
        "packages/jarvis-host/src/jarvis_host/pc/watch.py": "",
        "packages/jarvis/src/jarvis/other.py": "",
        "tests/test_watch.py": "import jarvis_host.pc.watch\n",
        "tests/test_other.py": "import jarvis.other\n",
    }

    selected, _ = _select(tmp_path, files, "packages/jarvis-host/src/jarvis_host/pc/__init__.py")

    assert selected == ["tests/test_watch.py"]


def test_an_import_cycle_ends(tmp_path: Path) -> None:
    files = {
        "packages/jarvis/src/jarvis/a.py": "import jarvis.b\n",
        "packages/jarvis/src/jarvis/b.py": "import jarvis.a\n",
        "tests/test_a.py": "import jarvis.a\n",
    }

    selected, _ = _select(tmp_path, files, "packages/jarvis/src/jarvis/b.py")

    assert selected == ["tests/test_a.py"]


def test_a_changed_source_file_selects_the_tests_of_the_helpers_that_import_it(
    tmp_path: Path,
) -> None:
    files = {
        "packages/jarvis/src/jarvis/strata.py": "",
        "tests/strata_fixture.py": "from jarvis import strata\n",
        "tests/test_server.py": "from strata_fixture import Fake\n",
        "tests/test_other.py": "import os\n",
    }

    selected, _ = _select(tmp_path, files, "packages/jarvis/src/jarvis/strata.py")

    assert selected == ["tests/test_server.py"]


def test_a_changed_tool_selects_the_tests_that_import_or_run_it(tmp_path: Path) -> None:
    files = {
        "tools/check_docs.py": "",
        "tools/helper.py": "import check_docs\n",
        "tests/test_check.py": "import check_docs\n",
        "tests/test_helper.py": "import helper\n",
        "tests/test_runs_it.py": 'SCRIPT = ROOT / "tools" / "check_docs.py"\n',
        "tests/test_unrelated.py": "import check_docs_extra\n",
    }

    selected, _ = _select(tmp_path, files, "tools/check_docs.py")

    assert selected == ["tests/test_check.py", "tests/test_helper.py", "tests/test_runs_it.py"]


def test_a_changed_tool_selects_qualified_importers(tmp_path: Path) -> None:
    changed = "tools/check_docs.py"
    files = {
        changed: "",
        "tools/driver.py": "from . import check_docs\n",
        "tests/test_direct.py": "from tools import check_docs\n",
        "tests/test_driver.py": "from tools.driver import run\n",
        "tests/test_unrelated.py": "from tools import check_docs_extra\n",
    }

    selected, _ = _select(tmp_path, files, changed)

    assert selected == ["tests/test_direct.py", "tests/test_driver.py"]


def test_a_tool_run_by_a_helper_selects_the_helpers_importers(tmp_path: Path) -> None:
    changed = "tools/check_docs.py"
    files = {
        changed: "",
        "tests/runner.py": 'SCRIPT = ROOT / "tools" / "check_docs.py"\n',
        "tests/test_runner.py": "from runner import run\n",
        "tests/test_unrelated.py": "import other_runner\n",
    }

    selected, _ = _select(tmp_path, files, changed)

    assert selected == ["tests/test_runner.py"]


@pytest.mark.parametrize(
    "reference",
    ['"fixture.json"', '"tests/fixtures/config"', 'ROOT / "fixtures" / "config"'],
    ids=["file", "directory", "joined-directory"],
)
def test_a_changed_fixture_selects_the_tests_that_load_it(tmp_path: Path, reference: str) -> None:
    changed = "tests/fixtures/config/fixture.json"
    files = {
        changed: "{}",
        "tests/helper.py": f"FIXTURE = {reference}\n",
        "tests/test_direct.py": f"FIXTURE = {reference}\n",
        "tests/test_helper.py": "from helper import read_fixture\n",
        "tests/test_unrelated.py": 'FILES = ["fixture.json.bak", "fixtures/config_extra"]\n',
    }

    selected, _ = _select(tmp_path, files, changed)

    assert selected == ["tests/test_direct.py", "tests/test_helper.py"]


def test_a_changed_hook_selects_the_tests_that_name_it(tmp_path: Path) -> None:
    files = {
        "tools/hooks/pre-commit": "",
        "tests/test_hooks.py": 'HOOK = ROOT / "tools" / "hooks" / "pre-commit"\n',
        "tests/test_other.py": 'HOOK = "pre-commit-extra"\n',
    }

    selected, _ = _select(tmp_path, files, "tools/hooks/pre-commit")

    assert selected == ["tests/test_hooks.py"]


def test_null_output_ends_each_name_with_nul_and_keeps_the_count_on_stderr(
    tmp_path: Path,
) -> None:
    (tmp_path / "packages/jarvis/src/jarvis").mkdir(parents=True)
    (tmp_path / "packages/jarvis/src/jarvis/a.py").write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("import jarvis.a\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--null", "packages/jarvis/src/jarvis/a.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stdout == "tests/test_a.py\0"
    assert result.stderr == "affected tests: 1 files chosen.\n"


def test_a_changed_workflow_selects_the_workflow_checks(tmp_path: Path) -> None:
    """A workflow edit alone ran none of the checks on its permissions, pins and expressions."""
    files = {
        ".github/workflows/weekly.yml": "on: workflow_dispatch\n",
        "tests/test_workflows.py": "import yaml\n",
        "tests/test_other.py": "import os\n",
    }

    selected, _ = _select(tmp_path, files, ".github/workflows/weekly.yml")

    assert selected == ["tests/test_workflows.py"]


def test_a_changed_host_program_selects_the_tests_that_start_it(tmp_path: Path) -> None:
    files = {
        "host-rs/web/src/main.rs": "fn main() {}\n",
        "tests/front_program.py": "BUILT = 1\n",
        "tests/test_front.py": "from front_program import BUILT\n",
        "tests/test_other.py": "import os\n",
    }

    selected, _ = _select(tmp_path, files, "host-rs/web/src/main.rs")

    assert selected == ["tests/test_front.py"]


def test_a_changed_contract_selects_what_reads_it_or_links_to_it(tmp_path: Path) -> None:
    files = {
        "contracts/limits.json": "{}",
        "contracts/texts.json": "{}",
        "contracts/guides/safe.md": "Be careful.\n",
        "packages/jarvis/src/jarvis/sizes.py": "from jarvis import contract\nA = contract.LIMITS\n",
        "packages/jarvis/src/jarvis/words.py": "from jarvis import contract\nB = contract.TEXTS\n",
        "packages/jarvis/src/jarvis/skills.py": 'folder = files("jarvis") / "prompts/skills"\n',
        "tests/test_sizes.py": "from jarvis import sizes\n",
        "tests/test_words.py": "from jarvis import words\n",
        "tests/test_skills.py": "from jarvis import skills\n",
        "tests/test_page.py": 'FILE = "contracts/limits.json"\n',
    }
    link = tmp_path / "packages/jarvis/src/jarvis/prompts/skills/safe.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "contracts/guides/safe.md")

    selected, _ = _select(tmp_path, files, "contracts/limits.json")
    assert selected == ["tests/test_page.py", "tests/test_sizes.py"]

    selected, _ = _select(tmp_path, files, "contracts/guides/safe.md")
    assert selected == ["tests/test_skills.py"]

"""The published archive of the Rust programs, and the workflow that makes it (ADR 0077)."""

import os
import shutil
import subprocess
import tarfile
from fnmatch import fnmatch
from pathlib import Path

import pack_host_programs
import pytest
from program_site import NAMES, write_programs, write_sources
from test_workflows import Mapping, Scalar, Sequence, jobs, parse, steps, unquote

from jarvis_host import hostprogram, programbuilds

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / ".github" / "workflows" / programbuilds.WORKFLOW.rsplit("/", 1)[1]


def test_a_pack_holds_the_programs_and_the_licences(tmp_path: Path) -> None:
    write_sources(tmp_path)
    write_programs(tmp_path / "built", hostprogram.digest(tmp_path))
    pack_host_programs.pack(tmp_path, tmp_path / "built", tmp_path / "out", "the crates")
    with tarfile.open(tmp_path / "out" / programbuilds.ARCHIVE) as files:
        assert files.getnames() == [*NAMES, "SHA256SUMS", "LICENSE", "THIRD-PARTY.txt"]
        assert {(one.uid, one.mtime, one.uname) for one in files} == {(0, 0, "")}
        files.extractall(tmp_path / "unpacked", filter="data")
    check = [
        shutil.which("sha256sum", path=os.defpath) or "sha256sum",
        "--check",
        "--strict",
        "SHA256SUMS",
    ]
    done = subprocess.run(
        check, cwd=tmp_path / "unpacked", check=True, capture_output=True, text=True, timeout=10
    )
    assert done.stdout.splitlines() == [f"{name}: OK" for name in NAMES]


def test_a_build_of_other_sources_is_not_packed(tmp_path: Path) -> None:
    write_sources(tmp_path)
    write_programs(tmp_path / "built", "0" * 64)
    with pytest.raises(programbuilds.BuildError, match="not one of these sources"):
        pack_host_programs.pack(tmp_path, tmp_path / "built", tmp_path / "out", "")


def test_the_digest_of_a_commit_is_the_one_of_its_checkout(tmp_path: Path, git: Path) -> None:
    """An update works it out from `git archive`, a build from the checkout."""
    packed = tmp_path / "sources.tar"
    folders = ("host-rs", "cli-rs", "contracts")
    # A file that was only touched counts as changed until git has looked at it again.
    subprocess.run([git, "-C", str(ROOT), "update-index", "-q", "--refresh"], check=False)
    tree = subprocess.run(
        [git, "-C", str(ROOT), "stash", "create"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        [git, "-C", str(ROOT), "archive", f"--output={packed}", tree or "HEAD", "--", *folders],
        check=True,
        timeout=20,
    )
    with tarfile.open(packed) as files:
        files.extractall(tmp_path / "sources", filter="data")
    assert hostprogram.digest(tmp_path / "sources") == hostprogram.digest(ROOT)


def _workflow() -> tuple[Mapping, dict[str, Mapping]]:
    whole = parse(FILE.read_text(encoding="utf-8"))
    return whole, jobs(whole)


def _paths(whole: Mapping) -> list[str]:
    node = whole
    for key in ("on", "push"):
        found = node.items[key]
        assert isinstance(found, Mapping)
        node = found
    paths = node.items["paths"]
    assert isinstance(paths, Sequence)
    return [unquote(one.text) for one in paths.items if isinstance(one, Scalar)]


def test_a_change_of_any_source_starts_a_build() -> None:
    paths = _paths(_workflow()[0])
    wanted = [path for path in paths if not path.startswith("!")]
    for source in hostprogram.programs(ROOT).sources:
        inside = f"{source}/a" if (ROOT / source).is_dir() else source
        assert any(fnmatch(inside, path) for path in wanted), source
    left_out = {path.split("/")[-2] for path in paths if path.startswith("!")}
    assert left_out <= hostprogram.programs(ROOT).left_out


def test_only_dev_publishes_and_only_once_it_is_switched_on() -> None:
    _, found = _workflow()
    condition = found["attest"].items["if"]
    assert isinstance(condition, Scalar)
    assert f"github.ref == '{programbuilds.BRANCH}'" in condition.text
    assert "vars.PUBLISH_HOST_PROGRAMS == 'true'" in condition.text
    needs = {name: job.items.get("needs") for name, job in found.items()}
    texts = {name: node.text if isinstance(node, Scalar) else "" for name, node in needs.items()}
    assert texts == {"build": "", "attest": "build", "check": "attest", "publish": "[build, check]"}


def test_what_may_sign_or_write_runs_nothing_that_was_built() -> None:
    allowed: dict[str, set[str]] = {}
    for name, job in _workflow()[1].items():
        node = job.items["permissions"]
        assert isinstance(node, Mapping)
        allowed[name] = {
            key
            for key, value in node.items.items()
            if isinstance(value, Scalar) and value.text == "write"
        }
        runs = [one.text for step in steps(job) if isinstance(one := step.items.get("run"), Scalar)]
        if allowed[name]:
            assert not any(word in run for run in runs for word in ("uv ", "cargo", "python"))
            assert not any("checkout" in str(step.items.get("uses")) for step in steps(job))
    assert allowed == {
        "build": set(),
        "attest": {"attestations", "id-token"},
        "check": set(),
        "publish": {"contents"},
    }


def test_the_workflow_names_the_files_an_update_asks_for() -> None:
    text = FILE.read_text(encoding="utf-8")
    assert text.count(f"{programbuilds.ARCHIVE}\n") >= 2
    assert programbuilds.ATTESTATION in text
    assert '"${ARCHIVE}.sha256" "${ARCHIVE}.sigstore.json"' in text
    assert f"{programbuilds.ARCHIVE}.sha256" == programbuilds.SUM

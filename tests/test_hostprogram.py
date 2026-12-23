"""Which build of a Rust program is used (ADR 0070, ADR 0072)."""

import json
import tomllib
from pathlib import Path

import pytest

from jarvis_host import hostprogram

NAME = "jarvis-tools"
ROOT = Path(__file__).parents[1]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Return a checkout with a few sources and no program."""
    folder = tmp_path / "checkout"
    for name in (
        "Cargo.lock",
        "Cargo.toml",
        "ctl/a",
        "model/a",
        "operations/a",
        "pictures/a",
        "records/a",
        "program/a",
        "reader/a",
        "schedule/a",
        "acp/a",
        "services/a",
        "serving/a",
        "accounts/a",
        "settings/a",
        "speech/a",
        "tools/src/lib.rs",
        "toolbox/a",
        "system/a",
        "tools-about/a",
        "tools-artifacts/a",
        "tools-desktop/a",
        "tools-guides/a",
        "tools-media/a",
        "tools-memory/a",
        "tools-pc/a",
        "tools-processes/a",
        "tools-spotify/a",
        "tools-web/a",
        "agent/a",
        "engine/a",
        "filter/a",
        "gate/a",
        "line/a",
        "logs/a",
        "reports/a",
        "web/a",
    ):
        _write(folder / "host-rs" / name, name)
    for name in (
        "cli-rs/Cargo.toml",
        "cli-rs/contracts/src/lib.rs",
        "cli-rs/disks/a",
        "cli-rs/documents/a",
        "cli-rs/engine/a",
        "cli-rs/grounding/a",
        "cli-rs/local/a",
        "cli-rs/log/src/lib.rs",
        "cli-rs/process/a",
        "cli-rs/memory/a",
        "cli-rs/outgoing/a",
        "cli-rs/secrets/a",
        "contracts/a.json",
    ):
        _write(folder / name, name)
    _write(folder / hostprogram.LIST, (ROOT / hostprogram.LIST).read_text(encoding="utf-8"))
    return folder


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def _program(path: Path, sources: str) -> Path:
    said = f"{path.name} 0.1.0 protocol 1{sources and f' sources {sources}'}"
    _write(path, f"#!/bin/sh\necho {said}\n")
    path.chmod(0o755)
    return path


def _built(checkout: Path, sources: str) -> Path:
    return _program(checkout / "host-rs/target/release" / NAME, sources)


def test_a_sandbox_that_has_the_packages_has_no_checkout_and_no_program() -> None:
    module = Path(hostprogram.__file__)
    assert hostprogram.checkout_above(module) == hostprogram.CHECKOUT == ROOT
    inside = Path("/jarvis/src/jarvis_host/hostprogram.py")  # as `webchat/sandbox.py` mounts it
    assert hostprogram.checkout_above(inside) == Path("/")


def test_the_digest_is_the_one_the_build_works_out(tmp_path: Path) -> None:
    case = json.loads((ROOT / "contracts/cases/sources.json").read_text(encoding="utf-8"))
    for name, content in case["files"].items():
        _write(tmp_path / name, content)
    assert hostprogram.digest(tmp_path) == case["digest"]


def test_the_list_names_what_there_is() -> None:
    listed = hostprogram.programs(ROOT)
    for source in listed.sources:
        assert (ROOT / source).exists(), source
    assert hostprogram.digest(ROOT)
    crates = [path.parents[1] for path in ROOT.glob("host-rs/*/src/main.rs")]
    said = [tomllib.loads((one / "Cargo.toml").read_text(encoding="utf-8")) for one in crates]
    built = [one.get("bin", [one["package"]])[0]["name"] for one in said]
    assert sorted(built) == sorted(listed.names)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("host-rs/tools/src/lib.rs", "changed"),
        ("host-rs/tools/src/more.rs", ""),
        ("host-rs/tools/src/lib.rs", None),
        ("contracts/a.json", "changed"),
        ("cli-rs/contracts/src/lib.rs", "changed"),
        ("cli-rs/log/src/lib.rs", "changed"),
        ("cli-rs/Cargo.toml", None),
    ],
)
def test_a_program_of_the_checkout_is_used_only_while_its_sources_are_the_same(
    checkout: Path, name: str, content: str | None
) -> None:
    path = _built(checkout, hostprogram.digest(checkout))
    assert not hostprogram.problem(path, NAME, 1)
    if content is None:
        (checkout / name).unlink()
    else:
        _write(checkout / name, content)
    assert "built from other sources than" in hostprogram.problem(path, NAME, 1)


def test_every_crate_a_program_is_made_of_is_among_the_sources() -> None:
    host = ROOT / "host-rs"
    members = tomllib.loads((host / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]
    left = [host / member for member in members["members"]]
    seen: set[Path] = set()
    while left:
        crate = left.pop().resolve()
        if crate not in seen:
            seen.add(crate)
            manifest = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8"))
            left += [
                crate / made["path"]
                for kind in ("dependencies", "build-dependencies")
                for made in manifest.get(kind, {}).values()
                if isinstance(made, dict) and "path" in made
            ]
    assert {str(crate.relative_to(ROOT)) for crate in seen} <= set(
        hostprogram.programs(ROOT).sources
    )


def test_what_no_program_is_built_from_changes_nothing(checkout: Path) -> None:
    path = _built(checkout, hostprogram.digest(checkout))
    for name in (
        "host-rs/README.md",
        "host-rs/deny.toml",
        "host-rs/tools/tests/a.rs",
        "contracts/cases/a.json",
        "cli-rs/src/main.rs",
    ):
        _write(checkout / name, "new")
    assert not hostprogram.problem(path, NAME, 1)


def test_a_program_that_names_no_sources_is_an_old_one(checkout: Path) -> None:
    assert "other sources" in hostprogram.problem(_built(checkout, ""), NAME, 1)


def test_a_program_outside_a_checkout_is_judged_by_the_protocol_alone(tmp_path: Path) -> None:
    path = _program(tmp_path / "bin" / NAME, "0" * 64)
    assert not hostprogram.problem(path, NAME, 1)
    assert "another version" in hostprogram.problem(path, NAME, 2)


def test_a_damaged_program_is_not_even_asked_what_it_is(checkout: Path, tmp_path: Path) -> None:
    now, ran = hostprogram.digest(checkout), tmp_path / "ran"
    build = checkout / "host-rs/target/programs" / now
    program = _program(build / NAME, now)
    _write(program, program.read_text(encoding="utf-8") + f': >"{ran}"\n')
    program.chmod(0o755)
    sums = build / hostprogram.SUMS
    sums.write_text(hostprogram.sum_of(program), encoding="ascii")
    link = checkout / "host-rs/target/release" / NAME
    link.parent.mkdir()
    link.symlink_to(program)
    assert not hostprogram.problem(link, NAME, 1)
    assert NAME not in hostprogram.outdated(checkout)
    ran.unlink()

    with program.open("ab") as opened:
        opened.write(b"#")

    assert "is damaged" in hostprogram.problem(link, NAME, 1)
    assert NAME in hostprogram.outdated(checkout)
    assert not ran.exists()
    sums.unlink()  # one from before the sums counts as whole
    assert not hostprogram.problem(link, NAME, 1)


def test_a_link_hides_no_checkout_on_either_side(checkout: Path, tmp_path: Path) -> None:
    link = tmp_path / "bin" / NAME
    link.parent.mkdir()
    link.symlink_to(_built(checkout, "0" * 64))
    assert "other sources" in hostprogram.problem(link, NAME, 1)

    moved = tmp_path / "elsewhere"
    (checkout / "host-rs/target").rename(moved)
    (checkout / "host-rs/target").symlink_to(moved)
    path = checkout / "host-rs/target/release" / NAME
    assert "other sources" in hostprogram.problem(path, NAME, 1)
    assert "other sources" in hostprogram.problem(link, NAME, 1)  # over the checkout and out of it
    _built(checkout, hostprogram.digest(checkout))
    assert not hostprogram.problem(path, NAME, 1)
    beside = checkout / ".." / "elsewhere" / "release" / NAME
    assert not hostprogram.checkouts_of(beside)


def test_it_says_why_the_script_never_starts_its_program(tmp_path: Path) -> None:
    """`is_own` in `scripts/jarvisctl` refuses these; `tests/test_jarvisctl_script.py` tries it."""
    checkout = tmp_path / "check out"
    program = _program(checkout / "host-rs" / "target" / "release" / "jarvis-ctl", "")
    places = [program, *program.parents][:5]
    for place in places:
        place.chmod(0o755)
    environment = checkout / ".venv"

    assert hostprogram.never_started(environment) == ("", "")

    for place in places:
        place.chmod(0o775)
        why, fix = hostprogram.never_started(environment)
        assert str(place) in why
        assert f"chmod go-w '{place}'" in fix
        place.chmod(0o755)
    why, _ = hostprogram.never_started(checkout / "venv")
    assert str(checkout / "venv") in why

    target = checkout / "host-rs" / "target"
    target.rename(tmp_path / "elsewhere")
    target.symlink_to(tmp_path / "elsewhere")
    why, fix = hostprogram.never_started(environment)
    assert str(tmp_path / "elsewhere") in why
    assert str(target) in fix


def test_a_program_of_somebody_else_is_never_started(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _program(checkout / "host-rs" / "target" / "release" / "jarvis-ctl", "")
    monkeypatch.setattr(hostprogram.os, "getuid", lambda: 12345)

    assert str(program) in hostprogram.never_started(checkout / ".venv")[0]

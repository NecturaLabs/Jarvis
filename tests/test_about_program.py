"""Python and the Rust program say the same of Jarvis, and of its settings files.

`JARVIS_TOOLS_RELAYED` names the program's test build (`host-rs/tools/examples/relayed.rs`).
`JARVIS_ABOUT_HOMES` is how many made-up homes are compared (40), `JARVIS_ABOUT_SEED` the first.
"""

import functools
import os
import re
from typing import TYPE_CHECKING, Any, override

import pytest
from about_homes import PRIVATE, Home, Homes
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import paths, profiles
from jarvis.agent import Limits
from jarvis.config import Config, StrataConfig
from jarvis.operations import OperationError
from jarvis_host.about import HIDDEN, AboutOps, jarvis_files
from jarvis_host.app import files_boundary
from jarvis_host.rustabout import RustAboutOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Result
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

HOMES = int(os.environ.get("JARVIS_ABOUT_HOMES", "40"))
SEED = int(os.environ.get("JARVIS_ABOUT_SEED", "1"))
NAMES = ("config", "strata_run_config", "strata_profile", "voxtype", "voice_unit", "strata_unit")
SECTIONS = ("", "audio", "[files]", "Service", " a ", "none", "[]", "boundaries")


@pytest.fixture(scope="module")
def program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of all tests: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


class Sure(RustAboutOps):
    """What the program says, never Python in its place."""

    @override
    def _ask(self, name: str, args: dict[str, Any], setting: dict[str, Any]) -> str:
        said = super()._ask(name, args, setting)
        assert said is not None, f"the program has no answer to {name}"
        return said


def _said(ask: Callable[[], Result]) -> tuple[str, object]:
    try:
        said = ask()
    except OperationError as exc:
        return "no", str(exc)
    return said.origin, said.text


def _both(made: Home, program: ToolProgram, *, web: bool = False) -> tuple[AboutOps, Sure]:
    boundary = files_boundary(made.config)
    python = AboutOps(
        made.config,
        made.channel,
        made.limits,
        refused=profiles.own_files_refused(boundary),
        session_file=lambda: made.session,
        reported_model=made.model,
        web=web,
    )
    rust = Sure(
        lambda: made.config,
        made.channel,
        made.limits,
        program,
        boundary,
        session_file=lambda: made.session,
        reported_model=made.model,
        web=web,
    )
    return python, rust


def _live(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name, folder in (("CONFIG", ".config"), ("STATE", ".state"), ("DATA", ".data")):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(home / folder))
    monkeypatch.setenv("PATH", f"/nonexistent::{home / 'bin'}")
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    monkeypatch.chdir(home)


@pytest.mark.parametrize("seed", range(SEED, SEED + HOMES))
def test_both_say_the_same(
    seed: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: ToolProgram
) -> None:
    home = tmp_path / "home"
    _live(monkeypatch, home)
    homes = Homes(seed)
    if homes.maybe(0.15):
        monkeypatch.setattr(paths, "_selected", [paths.SANDBOX])
    made = homes.home(home)
    python, rust = _both(made, program)

    ours, theirs = _said(lambda: python.about({})), _said(lambda: rust.about({}))
    if made.broken_run_config:  # each says in its own words why JSON cannot be read
        why = re.compile(r"(?<=Why the model is not usable: ).*")
        ours, theirs = ((said[0], why.sub("", str(said[1]))) for said in (ours, theirs))
    assert theirs == ours

    for name in NAMES:
        for section in SECTIONS:
            args = {"file": name, "section": section}
            ours, theirs = (_said(functools.partial(ops.read, args)) for ops in (python, rust))
            if name == "config" and made.unknown:
                assert theirs[0] == ours[0] or "broken" in made.unknown
                known = "broken" in made.unknown or PRIVATE not in str(theirs[1])
                assert known, theirs
                continue
            assert theirs == ours, (name, section)
    ours, theirs = (_said(lambda ops=ops: ops.about({})) for ops in _both(made, program, web=True))
    assert theirs == ours


def test_a_value_whose_key_no_setting_has_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: ToolProgram
) -> None:
    _live(monkeypatch, tmp_path / "home")
    paths.config_dir().mkdir(parents=True)
    text = '[audio]\nvoice = "af_heart"\napi_kye = "{0}"\n[new]\nplain = "{0}"\n{1}'
    made = Home(Config(), "chat", Limits(tool_text_chars=3000), None, None)
    _, rust = _both(made, program)
    for broken in ("", "voice ==\n"):
        paths.config_file().write_text(text.format(PRIVATE, broken), encoding="utf-8")

        said = rust.read({"file": "config"}).text

        assert PRIVATE not in said
        assert 'voice = "af_heart"' in said
        assert said.count(HIDDEN) >= 2


def test_the_program_reads_the_same_files_by_the_same_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: ToolProgram
) -> None:
    _live(monkeypatch, tmp_path / "home")
    run = tmp_path / "home/run.json"
    made = Home(
        Config(strata=StrataConfig(run_config=run)),
        "chat",
        Limits(tool_text_chars=3000),
        None,
        None,
    )
    _, rust = _both(made, program)
    for name, path in jarvis_files(made.config).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# this is {name}\n", encoding="utf-8")

        assert rust.read({"file": name}).text == f"{path}:\n# this is {name}\n"

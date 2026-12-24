"""What the program never reads as a guide, and how little it holds of a folder with very many.

`JARVIS_TOOLS_RELAYED` names the program's test build (`host-rs/tools/examples/relayed.rs`).
"""

import dataclasses
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import router_bench
from plugins_program import address, dir_name
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.config import Config, PluginsConfig
from jarvis.operations import OperationError
from jarvis_host import osskills, rustguides
from jarvis_host.rustguides import Guides, Places

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.operations import Result
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

ME = os.getuid()


@pytest.fixture(scope="module")
def program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of all tests: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


def _said(read: Callable[[], Result | None]) -> object:
    try:
        said = read()
    except OperationError as exc:
        return str(exc)
    return None if said is None else dataclasses.asdict(said)


SECRET = "---\ndescription: Not to be read.\n---\nThe secret.\n"
GOOD = "---\ndescription: To be read.\n---\nThe guide.\n"


class _Swapped:
    """Puts a link in the place of a file or a folder, and it back, for as long as a test reads."""

    def __init__(self, path: Path, secret: Path) -> None:
        self._path = path
        self._link = path.with_name(".link")
        self._link.symlink_to(secret)
        self._over = threading.Event()
        self._work = threading.Thread(target=self._swap)

    def _swap(self) -> None:
        kept = self._path.with_name(".kept")
        while not self._over.is_set():
            self._path.rename(kept)
            self._link.rename(self._path)
            self._path.rename(self._link)
            kept.rename(self._path)

    def __enter__(self) -> None:
        self._work.start()

    def __exit__(self, *_error: object) -> None:
        self._over.set()
        self._work.join()


@pytest.mark.parametrize("swapped", ["file", "folder"])
def test_what_is_swapped_for_a_link_is_never_read(
    program: ToolProgram, tmp_path: Path, swapped: str
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "SKILL.md").write_text(SECRET, encoding="utf-8")
    root, own = tmp_path / "omarchy", tmp_path / "own"
    for folder in (root / "extra", own):
        folder.mkdir(parents=True)
    (root / "extra" / "SKILL.md").write_text(GOOD, encoding="utf-8")
    (own / "mine.md").write_text(GOOD, encoding="utf-8")
    listed = (osskills.OsSkill("extra", "To be read.", ("SKILL.md",)),)
    read = rustguides.os_reader(program, listed, 3000, root, ME)
    theirs, mine = secret / "SKILL.md", own / "mine.md"
    first = (root / "extra", secret) if swapped == "folder" else (root / "extra/SKILL.md", theirs)
    second = (own, secret) if swapped == "folder" else (mine, theirs)
    places = Places(own, tmp_path, PluginsConfig().model_dump_json(), root, ME)
    seen: set[str] = set()

    with _Swapped(*first), _Swapped(*second):
        for turn in range(20_000):
            if turn >= 400 and {"The guide.\n", "To be read."} <= seen and len(seen) > 3:
                break  # a busy PC meets each state of the swap later
            seen.add(str(_said(lambda: read("extra/SKILL.md", 1, None))))
            found = rustguides.everything(program, places)
            assert found is not None
            seen.update(guide.body for guide in found.desktop if guide.owner)
            seen.update(guide.description for guide in found.omarchy)

    assert not [text for text in seen if "secret" in text or "Not to be" in text]
    assert "The guide.\n" in seen
    assert "To be read." in seen
    assert len(seen) > 3  # the swaps were met: the file was not there at times


def test_a_folder_of_another_user_is_not_read(program: ToolProgram, tmp_path: Path) -> None:
    settings = PluginsConfig(enabled=["tidy@one"]).model_dump_json()
    (tmp_path / "SKILL.md").write_text(GOOD, encoding="utf-8")
    (tmp_path / "plugins").symlink_to("/usr")

    found = rustguides.everything(
        program, Places(Path("/usr"), tmp_path, settings, tmp_path, ME + 1)
    )

    assert found is not None
    assert found.left_out == ["/usr is not yours alone; its skills are not read"]
    assert found.omarchy == ()
    assert found.plugins.skills == ()


def _held(program: ToolProgram, what: str) -> int:
    """Return how much memory the program holds (`VmRSS`), or held at most (`VmHWM`), in KiB."""
    lines = Path(f"/proc/{program.pid}/status").read_text(encoding="ascii").splitlines()
    return next(int(line.split()[1]) for line in lines if line.startswith(what))


def test_a_folder_with_very_many_names_costs_no_memory(tmp_path: Path) -> None:
    """The program goes on for other tools, so what a plugin's author made must not fill it."""
    settings = PluginsConfig(marketplaces=["acme/market"], enabled=["tidy@one"])
    market = (tmp_path / "plugins").joinpath("marketplaces", dir_name(address("acme/market")))
    (market / ".claude-plugin").mkdir(parents=True)
    listed = '{"name": "one", "plugins": [{"name": "tidy", "source": "./"}]}'
    (market / ".claude-plugin/marketplace.json").write_text(listed, encoding="utf-8")
    (market / "skills" / "a").mkdir(parents=True)
    (market / "skills/a/SKILL.md").write_text(GOOD, encoding="utf-8")
    for path in (tmp_path / "plugins", *(tmp_path / "plugins").rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    for number in range(30_000):
        (market / "skills" / f"{number:05}{'b' * 200}").symlink_to("a")
    (tmp_path / "relay").mkdir()
    relay = Relay(Nowhere(), tmp_path / "relay")
    none = tmp_path / "none"
    places = Places(none, tmp_path, PluginsConfig().model_dump_json(), none, ME)
    assert rustguides.everything(relay.program, places) is not None
    before = _held(relay.program, "VmRSS")

    places = dataclasses.replace(places, settings=settings.model_dump_json())
    found = rustguides.everything(relay.program, places)
    most = _held(relay.program, "VmHWM")
    relay.close()

    assert found is not None
    assert found.plugins.skills == ()  # none of the first names can be one
    assert len(found.plugins.notes) == 31
    assert found.plugins.notes[0].startswith("tidy:00000b")
    assert found.plugins.notes[-1] == "tidy: only 30 skills are read"
    assert most - before < 8 * 1024


def test_a_benchmark_offers_its_fixed_guides_of_omarchy(
    program: ToolProgram, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    with router_bench.offering_everything():
        guides = Guides(Config(data_dir=tmp_path), program)
        found = guides.catalog()

    assert found == router_bench.GUIDES

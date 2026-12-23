"""Python and the Rust program read the same guides, and say the same of each.

`JARVIS_TOOLS_RELAYED` names the program's test build (`host-rs/tools/examples/relayed.rs`).
`JARVIS_GUIDE_TREES` is how many random folders of guides are compared (20), and
`JARVIS_GUIDE_SEED` the first of them.
"""

import dataclasses
import os
import shutil
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import router_bench
from guide_trees import KNOWN, SHIPPED, TOOLS, Trees
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.config import Config, PluginsConfig
from jarvis.operations import OperationError
from jarvis_host import app, osskills, plugins, rustguides, skills
from jarvis_host.rustguides import Given, Places, Prompt, RustGuides

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from guide_trees import Tree

    from jarvis.operations import Result
    from jarvis_host.osskills import OsSkill
    from jarvis_host.skills import Skill
    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

TREES = int(os.environ.get("JARVIS_GUIDE_TREES", "20"))
SEED = int(os.environ.get("JARVIS_GUIDE_SEED", "1"))
ME = os.getuid()
VALUES = {"read_folders": "`~/` and {hot_c}", "hot_c": "", "x": "\n\n\n"}
ROOMS = (None, 1, 100, 500, 900, 1499, 1500, 3000, 6000, 40_000)


@pytest.fixture(scope="module")
def program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of all tests: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


def _places(tree: Tree) -> Places:
    return Places(tree.own, tree.data, tree.settings.model_dump_json(), tree.omarchy, ME)


def _said(read: Callable[[], Result | None]) -> object:
    try:
        said = read()
    except OperationError as exc:
        return str(exc)
    return None if said is None else dataclasses.asdict(said)


def _section(
    prompt: Prompt, found: tuple[Skill, ...], catalog: tuple[OsSkill, ...], on: tuple[str, ...]
) -> str:
    has = None if prompt.offered is None else prompt.offered.__contains__
    listed = tuple(s for s in skills.usable(found, has) if s.name not in on) if prompt.reads else ()
    if prompt.web:
        return skills.web_section(listed)
    offered = osskills.available(catalog, prompt.channel, coding=prompt.coding)
    return skills.prompt_section(listed) + osskills.prompt_section(offered)


class _Compared:
    """One tree, read by both."""

    def __init__(self, trees: Trees, program: ToolProgram, folder: Path) -> None:
        self.rng, self.program = trees.rng, program
        self.tree = trees.tree(folder)
        read = rustguides.everything(program, _places(self.tree))
        assert read is not None
        self.read = read

    def lists(self) -> None:
        """Compare what is read, what is left out and why."""
        tree, read = self.tree, self.read
        own, left_out = skills.owner_skills(tree.own)
        loaded = plugins.load(tree.settings, tree.data)
        assert read.left_out == left_out
        assert read.plugins == loaded
        assert read.desktop == skills.available(tree.own, extra=loaded.skills)
        assert tuple(skill for skill in read.desktop if skill.owner) == own
        assert read.web == skills.guides((), web=True)
        assert read.omarchy == osskills.installed(tree.omarchy, ME)

    def prompts(self) -> None:
        """Compare the list in some prompts."""
        for _ in range(6):
            offered = frozenset(self.rng.sample(TOOLS, 4)) | {"web_search", "browser_preview"}
            web = self.rng.random() < 0.3
            prompt = Prompt(
                self.rng.choice(("voice", "chat")),
                web=web,
                coding=self.rng.choice((True, False)),
                offered=self.rng.choice((None, offered)),
                reads=self.rng.randrange(9) > 0,
            )
            found = self.read.web if web else self.read.desktop
            catalog = () if web else self.read.omarchy
            on = self.read.plugins.always_on(prompt.slot)
            said = rustguides.section(self.program, prompt, found, catalog, on)
            assert said == _section(prompt, found, catalog, on), prompt

    def guides(self) -> None:
        """Compare parts of some guides, and what is said of one there is not."""
        every = (*self.read.desktop, *self.read.web)
        chosen = self.rng.sample(every, min(len(every), 12))
        for skill in (None, *chosen):
            room, part = self.rng.choice(ROOMS), self.rng.choice((1, 1, 1, 2, 3, 9))
            offered = self.rng.choice((None, frozenset(self.rng.sample(TOOLS, 4))))
            values = self.rng.choice((None, VALUES))
            give = Given(room, values, offered)
            shown = skill
            if skill is not None and offered is not None:
                text = app.offered_lines(skill.body, offered)
                own = skill.owner or skill.plugin
                shown = skill if own else dataclasses.replace(skill, body=text)
            theirs = _said(lambda: rustguides.read_guide(self.program, skill, part, give))  # ruff: ignore[function-uses-loop-variable] - called at once
            ours = _said(lambda: skills.read_part(shown, part, max_chars=room, values=values))  # ruff: ignore[function-uses-loop-variable] - called at once
            assert theirs == ours, (skill, give)

    def omarchy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Compare parts of some of Omarchy's files, one of them gone since it was listed."""
        files = [(s, file) for s in self.read.omarchy for file in s.files]
        for skill, file in self.rng.sample(files, min(len(files), 8)):
            key = f"{skill.name}/{file}"
            room, part = self.rng.choice(ROOMS[3:]), self.rng.choice((1, 1, 1, 2, 3, 9))
            assert room is not None
            if self.rng.randrange(9) == 0:
                (self.tree.omarchy / key).unlink()
            place = osskills.Place(room, self.tree.omarchy, ME)
            ours = _said(lambda: osskills.read_part(key, part, None, place))  # ruff: ignore[function-uses-loop-variable] - called at once
            text = ours["text"] if isinstance(ours, dict) else ""
            named = text.rsplit("version ", 1)[1][:8] if "version " in text else "0" * 8
            for version in (None, named, "0" * 8):
                ours = _said(lambda: osskills.read_part(key, part, version, place))  # ruff: ignore[function-uses-loop-variable] - called at once
                with monkeypatch.context() as patch:
                    patch.setattr(osskills, "read_part", _python)
                    read = rustguides.os_reader(
                        self.program, self.read.omarchy, room, place.root, ME
                    )
                    theirs = _said(lambda: read(key, part, version))  # ruff: ignore[function-uses-loop-variable] - called at once
                assert theirs == ours, (key, part, room)


def _python(*asked: object) -> None:
    pytest.fail(f"the program did not answer for {asked}")


def test_random_folders_of_guides_are_read_the_same(
    program: ToolProgram, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, read = 0, [0, 0, 0]
    for seed in range(SEED, SEED + TREES):
        trees = Trees(seed)
        folder = tmp_path / str(seed)
        compared = _Compared(trees, program, folder)
        compared.lists()
        compared.prompts()
        compared.guides()
        compared.omarchy(monkeypatch)
        made += trees.made
        listed = compared.read
        for at, kind in enumerate((listed.desktop, listed.plugins.skills, listed.omarchy)):
            read[at] += len(kind)
        shutil.rmtree(folder, ignore_errors=True)
    assert min(read) > TREES  # what is refused everywhere agrees as well
    print(f"{made} folders and files in {TREES} trees, {read} guides read")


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
        for _ in range(400):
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
    assert found.left_out == skills.owner_skills(Path("/usr"))[1] != []
    assert found.omarchy == ()
    assert found.plugins.skills == ()


def _held(program: ToolProgram, what: str) -> int:
    """Return how much memory the program holds (`VmRSS`), or held at most (`VmHWM`), in KiB."""
    lines = Path(f"/proc/{program.pid}/status").read_text(encoding="ascii").splitlines()
    return next(int(line.split()[1]) for line in lines if line.startswith(what))


def test_a_folder_with_very_many_names_costs_no_memory(tmp_path: Path) -> None:
    """The program goes on for other tools, so what a plugin's author made must not fill it."""
    settings = PluginsConfig(marketplaces=["acme/market"], enabled=["tidy@one"])
    market = (tmp_path / "plugins").joinpath(*plugins.marketplace_parts("acme/market"))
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
    assert found.plugins == plugins.load(settings, tmp_path)
    assert found.plugins.notes[-1] == "tidy: only 30 skills are read"
    assert most - before < 8 * 1024


def test_a_benchmark_offers_its_fixed_guides_of_omarchy(
    program: ToolProgram, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    with router_bench.offering_everything():
        guides = RustGuides(Config(data_dir=tmp_path), app.offered_lines, program)
        found = guides.catalog()

    assert found == router_bench.GUIDES


def test_the_known_names_are_met() -> None:
    assert {f"ponytail:{name}" for name in KNOWN} >= skills.CAVEATS.keys()
    assert {skill.name for skill in skills.shipped()} > set(SHIPPED[:4])

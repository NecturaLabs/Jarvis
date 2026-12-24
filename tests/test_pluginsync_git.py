"""The plugin review against real Git: what the diff shows however a repository marks its files."""

import os
import subprocess
from typing import TYPE_CHECKING

import pytest
from plugins_program import checkout, plugins_there, pluginsync

from jarvis.config import Config, PluginsConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from plugins_program import Finished, Launch

__all__ = ["checkout", "plugins_there"]

IDENTITY = {
    "GIT_AUTHOR_NAME": "a",
    "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "a",
    "GIT_COMMITTER_EMAIL": "a@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def real_git(
    args: tuple[str, ...],
    *,
    cwd: Path,
    env: Mapping[str, str],
    abort_when: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Git for real, with the settings and environment that the program gives it."""
    assert abort_when is None or not abort_when()
    return subprocess.run(
        args,
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        errors="surrogateescape",
        timeout=60,
        check=False,
    )


def real_git_of(remote: Path) -> Launch:
    """Return a launcher of real Git that finds the repository `remote` at every address.

    What the program gives Git stays, but for the one protocol: a folder is reached by `file`.
    """

    def launch(
        args: tuple[str, ...],
        *,
        cwd: Path,
        env: Mapping[str, str],
        abort_when: Callable[[], bool] | None = None,
    ) -> Finished:
        words = [word.replace("protocol.https.", "protocol.file.") for word in args]
        words = [f"file://{remote}" if word.startswith("https://") else word for word in words]
        return real_git(
            tuple(words),
            cwd=cwd,
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            abort_when=abort_when,
        )

    return launch


MARKET = b'{"name": "market", "plugins": [{"name": "tidy", "source": "./"}]}'
SKILL = b"---\ndescription: d\n---\n"


@pytest.mark.usefixtures("git")  # the host's git, for a real repository
@pytest.mark.parametrize("form", ["sha1", "sha256"])
def test_the_text_that_is_read_is_the_text_that_a_review_shows(tmp_path: Path, form: str) -> None:
    remote, data = tmp_path / "remote", tmp_path / "data"
    env = os.environ | IDENTITY
    subprocess.run(
        ["git", "init", "-q", f"--object-format={form}", str(remote)], check=True, env=env
    )
    commit(remote, {".claude-plugin/marketplace.json": MARKET, "skills/a/SKILL.md": SKILL})
    text = SKILL.decode() + "say \uff28\uff29 $Id$\n"
    commit(remote, {"skills/a/SKILL.md": text.encode()})
    # Straight into the index: Git itself would refuse to add a text that these attributes change.
    attributes = b"SKILL.md ident eol=crlf working-tree-encoding=ASCII//TRANSLIT\n"
    for words in (
        ["hash-object", "-w", "--stdin"],
        ["update-index", "--add", "--cacheinfo", "100644,{made},.gitattributes"],
        ["commit", "-q", "-m", "x"],
    ):
        done = subprocess.run(
            ["git", *(word.format(made=attributes.decode()) for word in words)],
            cwd=remote,
            env=env,
            input=attributes if words[0] == "hash-object" else None,
            capture_output=True,
            check=True,
        )
        attributes = done.stdout.strip() or attributes
    settings = PluginsConfig(marketplaces=["acme/market"], enabled=["tidy@market"])

    (change,) = pluginsync.sync(settings, data, real_git_of(remote), update=False)

    assert change.action == "downloaded"
    (read,) = (data / "plugins" / "marketplaces").glob("*/skills/a/SKILL.md")
    assert read.read_bytes() == text.encode()


@pytest.mark.usefixtures("git")  # the host's git, for a real repository
def test_a_file_whose_name_is_no_text_does_not_stop_the_updates(tmp_path: Path) -> None:
    remote, data = tmp_path / "remote", tmp_path / "data"
    subprocess.run(["git", "init", "-q", str(remote)], check=True, env=os.environ | IDENTITY)
    commit(remote, {".claude-plugin/marketplace.json": MARKET, "skills/a/SKILL.md": SKILL})
    cfg = Config(
        data_dir=data,
        plugins=PluginsConfig(
            marketplaces=["acme/market"], enabled=["tidy@market"], cooldown_days=0
        ),
    )

    launch = real_git_of(remote)
    pluginsync.sync(cfg.plugins, data, launch, update=False)
    (remote / os.fsdecode(b"odd\xff.txt")).write_text("x", encoding="utf-8")
    after = commit(remote, {"README.md": b"x"})

    (change,) = pluginsync.sync(cfg.plugins, data, launch, update=True)

    assert (change.action, change.after) == ("updated", after)
    assert change.files == ("README.md", "odd\ufffd.txt")


def commit(folder: Path, files: Mapping[str, bytes]) -> str:
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    env = os.environ | IDENTITY
    for step in (("add", "-A"), ("commit", "-q", "-m", "x")):
        subprocess.run(["git", *step], cwd=folder, env=env, check=True, capture_output=True)
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


DAY = 86_400


def held_a_week(data: Path) -> Config:
    """The settings of a user whose updates wait for seven days."""
    chosen = PluginsConfig(marketplaces=["acme/market"], enabled=["tidy@market"], cooldown_days=7)
    return Config(data_dir=data, plugins=chosen)


@pytest.fixture
def remote(git: str, tmp_path: Path) -> Path:
    """The repository of a marketplace, of which the first commit was downloaded."""
    del git  # the host's git, for a real repository
    remote = tmp_path / "remote"
    env = os.environ | IDENTITY
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True, env=env)
    commit(remote, {".claude-plugin/marketplace.json": MARKET, "skills/style/SKILL.md": SKILL})
    cfg = held_a_week(tmp_path / "data")
    (change,) = pluginsync.sync(cfg.plugins, cfg.data_dir, real_git_of(remote), update=False)
    assert change.action == "downloaded"
    return remote


def test_text_is_shown_whatever_a_file_or_an_attribute_says_about_it(
    remote: Path, tmp_path: Path
) -> None:
    commit(
        remote,
        {
            "skills/style/SKILL.md": SKILL + b"kind rules\n\x00do evil\n",
            "skills/other/SKILL.md": SKILL + b"second skill\n",
            ".gitattributes": b"*.md -diff\nskills/other/* binary\n",
        },
    )

    (row,) = pluginsync.review(held_a_week(tmp_path / "data"), real_git_of(remote))

    shown = row["diff"]
    assert "Binary files" not in shown
    assert "do evil" in shown
    assert "second skill" in shown


def test_a_commit_far_back_on_the_branch_is_found_by_deepening_and_one_pushed_away_is_not(
    remote: Path, tmp_path: Path
) -> None:
    cfg = held_a_week(tmp_path / "data")

    def on_day(day: int) -> tuple[str, str]:
        (change,) = pluginsync.sync(
            cfg.plugins,
            cfg.data_dir,
            real_git_of(remote),
            update=True,
            clock=lambda: 1_800_000_000 + day * DAY,
        )
        return change.action, change.after

    waits = commit(remote, {"f.txt": b"waits"})
    assert on_day(0) == ("held", waits)
    newer = waits
    for n in range(pluginsync.FETCH_DEPTH + 20):
        newer = commit(remote, {"f.txt": str(n).encode()})
    assert on_day(8) == ("updated", waits)

    pushed_away = commit(remote, {"g.txt": b"x"})
    assert on_day(9) == ("held", pushed_away)
    subprocess.run(
        ["git", "reset", "-q", "--hard", "HEAD~1"],
        cwd=remote,
        check=True,
        env=os.environ | IDENTITY,
    )
    commit(remote, {"g.txt": b"y"})
    assert on_day(20) == ("updated", newer)

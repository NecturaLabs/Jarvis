"""The plugin review against real Git: what the diff shows however a repository marks its files."""

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from jarvis import paths
from jarvis.audit import AuditLog
from jarvis.config import Config, PluginsConfig
from jarvis_host import cli, plugins, pluginsync

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from jarvis_host.update import Finished, Launch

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
    timeout: float,
    env: Mapping[str, str],
    show: bool,
    abort_when: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Git for real, with the settings and environment `pluginsync.Git` gives it."""
    assert not show
    assert abort_when is None or not abort_when()
    return subprocess.run(
        args,
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def real_git_of(remote: Path, run: Launch | None = None) -> Launch:
    """Return a launcher of real Git that finds the repository `remote` at every address.

    What `pluginsync.Git` gives Git stays, but for the one protocol: a folder is reached by `file`.
    """

    def launch(
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
        abort_when: Callable[[], bool] | None = None,
    ) -> Finished:
        words = [word.replace("protocol.https.", "protocol.file.") for word in args]
        words = [f"file://{remote}" if word.startswith("https://") else word for word in words]
        return (run or real_git)(
            tuple(words),
            cwd=cwd,
            timeout=timeout,
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            show=show,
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

    (change,) = pluginsync.sync(
        settings, data, real_git_of(remote), AuditLog(paths.audit_file()), update=False
    )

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
    audit = AuditLog(paths.audit_file())

    launch = real_git_of(remote, cli.launch_for_plugins)  # as `jarvisctl` runs Git
    pluginsync.sync(cfg.plugins, data, launch, audit, update=False)
    (remote / os.fsdecode(b"odd\xff.txt")).write_text("x", encoding="utf-8")
    after = commit(remote, {"README.md": b"x"})

    (change,) = pluginsync.sync(cfg.plugins, data, launch, audit, update=True)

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


@pytest.mark.usefixtures("git")  # the host's git, for a real repository
def test_text_is_shown_whatever_a_file_or_an_attribute_says_about_it(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=os.environ | IDENTITY)
    before = commit(tmp_path, {"skills/style/SKILL.md": b"---\ndescription: d\n---\nkind rules\n"})
    after = commit(
        tmp_path,
        {
            "skills/style/SKILL.md": b"---\ndescription: d\n---\nkind rules\n\x00do evil\n",
            "skills/other/SKILL.md": b"---\ndescription: d\n---\nsecond skill\n",
            ".gitattributes": b"*.md -diff\nskills/other/* binary\n",
        },
    )

    shown = pluginsync.text_diff(
        pluginsync.Git(real_git), tmp_path, before, after, plugins.SKILL_PATHSPEC
    )

    assert "Binary files" not in shown
    assert "do evil" in shown
    assert "second skill" in shown


@pytest.mark.usefixtures("git")  # the host's git, for a real repository
def test_a_commit_far_back_on_the_branch_is_found_by_deepening_and_one_pushed_away_is_not(
    tmp_path: Path,
) -> None:
    remote, clone = tmp_path / "remote", tmp_path / "clone"
    remote.mkdir()
    env = os.environ | IDENTITY
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True, env=env)
    first = tip = commit(remote, {"f.txt": b"0"})
    for n in range(1, 150):
        tip = commit(remote, {"f.txt": str(n).encode()})
    subprocess.run(["git", "checkout", "-q", "-b", "gone", first], cwd=remote, check=True, env=env)
    pushed_away = commit(remote, {"g.txt": b"x"})
    subprocess.run(["git", "checkout", "-q", "main"], cwd=remote, check=True, env=env)
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            "--depth",
            "100",
            "--single-branch",
            "--no-tags",
            "--branch",
            "main",
            f"file://{remote}",
            str(clone),
        ],
        check=True,
        env=env,
    )

    def local(
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
        abort_when: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Real Git as the plugin code runs it, but allowed to fetch from this local remote."""
        words = list(args)
        for at in reversed(range(len(words) - 1)):
            if words[at] == "-c" and words[at + 1].startswith("protocol."):
                del words[at : at + 2]
        return real_git(
            tuple(words),
            cwd=cwd,
            timeout=timeout,
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            show=show,
            abort_when=abort_when,
        )

    git = pluginsync.Git(local)

    pluginsync.ensure_on_branch(git, clone, first, tip, lambda: False)  # 149 commits back: found

    with pytest.raises(pluginsync.OffBranchError):
        pluginsync.ensure_on_branch(git, clone, pushed_away, tip, lambda: False)

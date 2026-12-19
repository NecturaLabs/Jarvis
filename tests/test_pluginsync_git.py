"""The plugin review against real Git: what the diff shows however a repository marks its files."""

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from jarvis_host import plugins, pluginsync

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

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
        args, cwd=cwd, env=dict(env), capture_output=True, text=True, timeout=timeout, check=False
    )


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

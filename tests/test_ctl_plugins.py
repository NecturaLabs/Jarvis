"""`jarvisctl plugins` in Rust beside Python's, over real repositories, and runs that are cut short.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`. The tests of
`test_plugins.py` run with the program through `rust_plugins_plugin`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import time
from typing import TYPE_CHECKING

import pytest
from ctl_cases import NAMED, ask_program, environment, pytestmark

from jarvis import config, paths
from jarvis.config import Config, PluginsAlwaysOn, PluginsConfig
from jarvis_host import cli, plugins, pluginsync

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

__all__ = ["environment", "pytestmark"]

MARKET, FAR = "https://github.com/acme/market.git", "https://git.example.org/far"
BOTH = ["tidy@market", "far@market"]
IDENTITY = {
    "GIT_AUTHOR_NAME": "a",
    "GIT_AUTHOR_EMAIL": "a@example.com",
    "GIT_COMMITTER_NAME": "a",
    "GIT_COMMITTER_EMAIL": "a@example.com",
    "GIT_AUTHOR_DATE": "2026-11-25T10:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-11-25T10:00:00+00:00",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}
# Real Git, but every https address is a folder here. `{first}` runs before it.
GIT = """\
{first}
for word do
  shift
  case $word in
    protocol.https.*) word="protocol.file.${{word#protocol.https.}}" ;;
    https://*) word="file://{remotes}/${{word#https://}}" ;;
  esac
  set -- "$@" "$word"
done
GIT_ALLOW_PROTOCOL=file exec {git} "$@"
"""


class Remotes:
    """Repositories in a folder, found by the Git of both languages at their addresses."""

    def __init__(self, folder: Path, stub_program: Callable[..., Path], search: str) -> None:
        super().__init__()
        self.folder = folder
        self.git = shutil.which("git", path=search) or pytest.fail("needs the host's git")
        self._stub = stub_program
        self.first("")

    def first(self, script: str) -> None:
        """Run this before every Git that Jarvis starts."""
        self._stub("git", script=GIT.format(first=script, remotes=self.folder, git=self.git))

    def publish(self, address: str, files: Mapping[str, bytes]) -> str:
        """Commit exactly these files; return the commit."""
        where = self.folder / address.removeprefix("https://")
        env = os.environ | IDENTITY

        def git(*words: str, given: bytes | None = None) -> str:
            done = subprocess.run(
                [self.git, *words], cwd=where, env=env, input=given, capture_output=True, check=True
            )
            return done.stdout.decode().strip()

        if not where.exists():
            where.mkdir(parents=True)
            git("init", "-q", "-b", "main")
        # Straight into the index: what is hostile in a name or an attribute is no matter there.
        git("read-tree", "--empty")
        for name, data in files.items():
            mode = "120000" if name.endswith(".link") else "100644"
            made = git("hash-object", "-w", "--stdin", "--no-filters", given=data)
            git("update-index", "--add", "--cacheinfo", f"{mode},{made},{name}")
        git("commit", "-q", "--allow-empty", "-m", "x")
        return git("rev-parse", "HEAD")


@pytest.fixture
def remotes(tmp_path: Path, stub_program: Callable[..., Path]) -> Remotes:
    return Remotes(tmp_path / "remotes", stub_program, "/usr/local/bin:/usr/bin:/bin")


def guide(word: str) -> bytes:
    return f"---\ndescription: d\n---\n{word}\n".encode()


def market(word: str, **more: bytes) -> dict[str, bytes]:
    listed = [
        {"name": "tidy", "source": "./"},
        {"name": "far", "source": {"source": "url", "url": FAR}},
        {"name": "twin", "source": {"source": "url", "url": FAR}},
    ]
    return {
        ".claude-plugin/marketplace.json": json.dumps(
            {"name": "market", "plugins": listed}
        ).encode(),
        **{f"skills/{name}/SKILL.md": guide(word) for name in ("a", "b")},
        **more,
    }


def far(word: str) -> dict[str, bytes]:
    return {f"skills/{name}/SKILL.md": guide(word) for name in ("c", "d")}


@pytest.fixture
def host(host_namespace: None, tmp_path: Path) -> Path:
    """The host's data folder; both plugins are enabled and nothing waits."""
    del host_namespace
    save(tmp_path / "data")
    return tmp_path / "data"


def save(data: Path, enabled: list[str] = BOTH, days: int = 0, **more: object) -> None:
    fields = {"marketplaces": ["acme/market"], "enabled": enabled, "cooldown_days": days, **more}
    config.save(Config(data_dir=data, plugins=PluginsConfig.model_validate(fields)))


def words_read(data: Path) -> dict[str, str]:
    """Each guide that Jarvis would read now, by Python, with its text."""
    found = plugins.load(config.load().plugins, data).skills
    return {skill.name: skill.body.strip() for skill in found}


def whole(word: str, far_word: str | None = None) -> dict[str, str]:
    names = {"tidy:a": word, "tidy:b": word}
    return names if far_word is None else names | {"far:c": far_word, "far:d": far_word}


def folders(data: Path) -> list[str]:
    kinds = (data / "plugins").glob("*/*")
    return sorted(f"{one.parent.name}/{one.name.split('-')[0]}" for one in kinds)


def by_python(*words: str) -> int:
    return cli.main(["plugins", *words])


def left_on_disk(data: Path) -> dict[str, object]:
    """What is kept of the plugins, but for Git's own files and the times of the record."""
    found: dict[str, object] = {}
    for path in sorted((data / "plugins").rglob("*")):
        name = str(path.relative_to(data))
        if ".git" in path.parts or path.is_dir():
            continue
        text = bytes(path.readlink()) if path.is_symlink() else path.read_bytes()
        mode = 0 if path.is_symlink() else path.stat().st_mode & 0o777
        found[name] = (mode, re.sub(rb"\b\d{10}(\.\d+)?\b", b"", text))
    return found


def audited() -> list[dict[str, object]]:
    rows = map(json.loads, paths.audit_file().read_text(encoding="utf-8").splitlines())
    return [{name: value for name, value in row.items() if name != "ts"} for row in rows]


HOSTILE = {
    ".gitattributes": b"*.md ident eol=crlf working-tree-encoding=UTF-16 -diff filter=lfs\n",
    ".lfsconfig": b"[lfs]\n\turl = https://evil.example\n",
    ".gitmodules": b'[submodule "s"]\n\tpath = s\n\turl = https://git.example.org/far\n',
    "skills/passwd.link": b"/etc/passwd",
    "skills/b/SKILL.md": guide("$Id$ \x1b]0;x\x07 \u202e\u200b \uff28\r\nnew"),
    "skills/e/SKILL.md": b"\xff\xfe no text",
    "hooks/hooks.json": b"{}",
    "odd \x1b[2J \u202e.txt": b"x",
}


def test_both_languages_play_the_same_story(
    environment: Path, host: Path, remotes: Remotes, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same words, exit codes, files, settings and audit events, step by step."""
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    empty = host.parent / "empty"
    save(host, [], days=7, always_on=PluginsAlwaysOn(chat=["far:c"], voice=["tidy:a"]))
    own = (paths.config_file(), paths.audit_file().parent, host)
    sides = [host.parent / "python", host.parent / "rust"]

    def change(to: Path | None, of: Path) -> None:
        """Put what one language left aside, and the other's in its place."""
        for number, path in enumerate(own):
            if path.exists():
                path.rename(of / str(number))
            if to is not None and (to / str(number)).exists():
                (to / str(number)).rename(path)

    for side in (*sides, empty):
        side.mkdir()
    (sides[1] / "0").write_bytes(own[0].read_bytes())
    waiting = ""
    for step in (
        ("list",),
        ("install", "tidy@market"),
        ("install", "far@market", "--agent"),
        ("install", "none@market"),
        ("install", "tidy@nowhere"),
        ("review",),
        ("publish",),
        ("update",),
        ("review",),
        ("review", "acme/market", "--agent"),
        ("review", "acme/market", "--accept", "0" * 40),
        ("review", "far@market", "--accept", "WAITS", "--agent"),
        ("review", "acme/market", "--accept", "WAITS"),
        ("review", "nobody"),
        ("update", "--agent"),
        ("list", "--agent"),
        ("uninstall", "far@market"),
        ("uninstall", "far@market"),
        ("list",),
        ("update", "--accept", "x"),
    ):
        if step == ("publish",):
            waiting = remotes.publish(MARKET, market("new", **HOSTILE))
            remotes.publish(FAR, far("new"))
            continue
        asked = [waiting if word == "WAITS" else word for word in step]
        code = by_python(*asked)
        said = capsys.readouterr()
        python = (code, said.out, said.err, left_on_disk(host), own[0].read_text(encoding="utf-8"))
        python_audit = audited() if paths.audit_file().exists() else []
        change(sides[1], sides[0])

        got = ask_program(environment, "plugins", *asked)

        rust = (got.returncode, got.stdout, got.stderr, left_on_disk(host))
        assert (*rust, own[0].read_text(encoding="utf-8")) == python, step
        assert (audited() if paths.audit_file().exists() else []) == python_audit, step
        change(sides[0], sides[1])
    assert "tidy:a" in words_read(host)


@pytest.mark.parametrize("rust_goes_on", [True, False])
@pytest.mark.parametrize("at", ["clone", "checkout", "diff"])
def test_a_run_that_was_killed_leaves_the_old_text_and_the_next_one_finishes(
    environment: Path, host: Path, remotes: Remotes, at: str, *, rust_goes_on: bool
) -> None:
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    assert ask_program(environment, "plugins", "update").returncode == 0
    remotes.publish(MARKET, market("new"))
    remotes.publish(FAR, far("new"))
    reached = host.parent / "reached"
    remotes.first(f'case " $* " in *" {at} "*) echo x >{reached}; read x <{fifo(host)};; esac')

    with subprocess.Popen(
        [NAMED, "command", environment, "plugins", "update"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    ) as killed:
        until = time.monotonic() + 20
        while not reached.exists() and time.monotonic() < until:
            time.sleep(0.01)
        killed.send_signal(signal.SIGKILL)
    (host.parent / "waits").write_text("go on\n", encoding="utf-8")  # its Git ends, too

    assert words_read(host) == whole("old", "old")
    remotes.first("")
    done = (
        ask_program(environment, "plugins", "update").returncode
        if rust_goes_on
        else by_python("update")
    )
    assert done == 0
    assert words_read(host) == whole("new", "new")
    if rust_goes_on:
        assert not list((host / "plugins").glob("*/.new-*"))


def fifo(host: Path) -> Path:
    waits = host.parent / "waits"
    os.mkfifo(waits)
    return waits


def test_what_cut_short_runs_left_is_swept_away(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    kinds = [host / "plugins" / kind for kind in ("marketplaces", "sources")]
    outside = host.parent / "outside"
    outside.mkdir()
    (outside / "kept").write_text("x", encoding="utf-8")
    for kind in kinds:
        (kind / ".new-abc" / "job").mkdir(parents=True)
        (kind / ".new-abc" / "job" / "link").symlink_to(outside)
        (kind / ".some.partial").mkdir()
        (kind / ".new-link").symlink_to(outside)
    for name in ("..seen.json.tmp", "..seen.json.Ab12.tmp"):
        (host / "plugins" / name).write_text("{", encoding="utf-8")

    assert ask_program(environment, "plugins", "update").returncode == 0

    names = {one.name for kind in kinds for one in kind.iterdir() if one.name.startswith(".")}
    assert names == {".new-link"}  # a link is not Jarvis's, and nothing is deleted through one
    assert (outside / "kept").exists()
    assert sorted(one.name for one in (host / "plugins").iterdir()) == ["marketplaces", "sources"]


def test_uninstall_refuses_beside_another_run_and_keeps_a_repository_another_plugin_uses(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    three = [*BOTH, "twin@market"]
    save(host, three)
    assert ask_program(environment, "plugins", "update").returncode == 0

    with (paths.state_dir() / "plugins.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        busy = ask_program(environment, "plugins", "uninstall", "far@market")
    assert (busy.returncode, "in progress" in busy.stderr) == (1, True)
    assert config.load().plugins.enabled == three

    assert ask_program(environment, "plugins", "uninstall", "far@market").returncode == 0
    assert folders(host) == ["marketplaces/github.com", "sources/git.example.org"]
    assert ask_program(environment, "plugins", "uninstall", "twin@market").returncode == 0
    assert folders(host) == ["marketplaces/github.com"]
    assert config.load().plugins.enabled == ["tidy@market"]


def test_a_plugin_whose_files_cannot_be_deleted_is_disabled_all_the_same(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    assert ask_program(environment, "plugins", "update").returncode == 0
    (host / "plugins" / "sources").chmod(0o500)

    done = ask_program(environment, "plugins", "uninstall", "far@market")

    (host / "plugins" / "sources").chmod(0o700)
    assert (done.returncode, "Permission denied" in done.stderr) == (1, True)
    assert config.load().plugins.enabled == ["tidy@market"]
    assert words_read(host) == whole("old")


def test_install_keeps_what_another_command_enabled_meanwhile(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    save(host, ["tidy@market"])
    other = paths.config_file().read_text(encoding="utf-8")
    save(host, [])
    (host.parent / "other.toml").write_text(other, encoding="utf-8")
    copy = f'while IFS= read -r line; do printf "%s\\n" "$line"; done <{host.parent}/other.toml'
    remotes.first(f'case " $* " in *" clone "*) {{ {copy}; }} >{paths.config_file()};; esac')

    assert ask_program(environment, "plugins", "install", "far@market").returncode == 0

    assert config.load().plugins.enabled == BOTH


def test_a_hold_survives_a_record_that_cannot_be_saved(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    """The marketplace moves on to name a new repository, and the disk refuses the record."""
    alone = market("old")
    alone[".claude-plugin/marketplace.json"] = json.dumps(
        {"name": "market", "plugins": [{"name": "tidy", "source": "./"}]}
    ).encode()
    remotes.publish(MARKET, alone)
    remotes.publish(FAR, far("old"))
    assert ask_program(environment, "plugins", "update").returncode == 0
    accepted = remotes.publish(MARKET, market("new"))
    save(host, days=7)
    review = ("plugins", "review", "acme/market", "--accept", accepted)
    assert ask_program(environment, *review).returncode == 0
    (host / "plugins").chmod(0o500)  # nothing new can be written beside the record

    refused = ask_program(environment, "plugins", "update")

    (host / "plugins").chmod(0o700)
    assert (refused.returncode, "could not record" in refused.stderr) == (1, True)
    held = ask_program(environment, "plugins", "update")
    assert "far@market: first download of" in held.stdout
    assert folders(host) == ["marketplaces/.github.com", "marketplaces/github.com"]


def doctor(environment: Path, *words: str) -> list[str]:
    """The doctor's notes about plugins."""
    done = ask_program(environment, "doctor", "--no-service", "--agent", *words)
    return [note for note in json.loads(done.stdout)["notes"] if note.startswith("plugin")]


def test_the_doctor_says_of_the_plugins_what_python_says(
    environment: Path, host: Path, remotes: Remotes
) -> None:
    """A commit that is held, an update that failed, and a guide that is left out."""
    remotes.publish(MARKET, market("old", **{"skills/z/SKILL.md": b"no head"}))
    remotes.publish(FAR, far("old"))
    save(host, always_on=PluginsAlwaysOn(chat=["tidy:none"]))
    assert ask_program(environment, "plugins", "update").returncode == 0
    remotes.publish(MARKET, market("new"))
    save(host, days=7)
    shutil.rmtree(remotes.folder / FAR.removeprefix("https://"))
    assert ask_program(environment, "plugins", "update").returncode == 1

    notes = doctor(environment)

    python = pluginsync.doctor_notes(config.load(), cli.launch_for_update)
    assert notes == [note.removeprefix("note ") for note in python]
    said = "\n".join(notes)
    for part in ("is held until", "of 2026-11-25", "4 read from", "does not open with"):
        assert part in said
    assert doctor(environment, "--quick") == []
    save(host, [])
    assert doctor(environment) == []

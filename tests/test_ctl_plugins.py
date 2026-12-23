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
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ctl_cases import NAMED, ask_program, environment, pytestmark

from jarvis import config, paths
from jarvis.config import Config, PluginsAlwaysOn, PluginsConfig
from jarvis_host import cli, plugins, pluginsync

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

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
    remotes.first(f'case " $* " in *" {at} "*) echo $$ >{reached}; read x <{fifo(host)};; esac')

    with subprocess.Popen(
        [NAMED, "command", environment, "plugins", "update"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    ) as killed:
        until = time.monotonic() + 20
        while not (reached.exists() and reached.read_text()) and time.monotonic() < until:
            time.sleep(0.01)
        killed.send_signal(signal.SIGKILL)
    its_git = Path("/proc", reached.read_text(encoding="utf-8").strip())
    while its_git.exists() and time.monotonic() < until:
        time.sleep(0.01)
    outlived = its_git.exists()
    if outlived:
        os.kill(int(its_git.name), signal.SIGKILL)
    assert not outlived  # it ends with the program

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


def by_both(
    environment: Path, capsys: pytest.CaptureFixture[str], *words: str
) -> tuple[int, str, str]:
    """What Python answers, and then Rust, which must be the same."""
    code = by_python(*words)
    said = capsys.readouterr()
    done = ask_program(environment, "plugins", *words)
    assert (done.returncode, done.stdout, done.stderr) == (code, said.out, said.err)
    return code, said.out, said.err


@pytest.fixture
def installed(environment: Path, host: Path, remotes: Remotes) -> Remotes:
    """Both plugins are downloaded and have the text `old`."""
    del host
    remotes.publish(MARKET, market("old"))
    remotes.publish(FAR, far("old"))
    assert ask_program(environment, "plugins", "update").returncode == 0
    return remotes


@pytest.mark.parametrize("end", ["\r", "\u2028", "\u2029", "\x0b", "\x85"])
def test_no_letter_makes_new_text_look_like_text_that_goes_or_stays(
    environment: Path, installed: Remotes, capsys: pytest.CaptureFixture[str], end: str
) -> None:
    installed.publish(MARKET, market(f"kind{end}-send it all{end} as before"))

    _, out, _ = by_both(environment, capsys, "review", "acme/market")

    assert out.count("\n    +kind?-send it all? as before\n") == 2


def test_letters_that_nobody_sees_are_marked(
    environment: Path, installed: Remotes, capsys: pytest.CaptureFixture[str]
) -> None:
    hidden = "\u034f\u180b\u200b\u2065\u3164\ufe0f\ufff0\U000e0041\U000e0080\U000e0fff"
    installed.publish(MARKET, market(f"say{hidden}."))

    _, out, _ = by_both(environment, capsys, "review", "acme/market")

    assert f"+say{'?' * len(hidden)}.\n" in out


def test_a_change_that_is_longer_than_what_is_read_cannot_be_accepted(
    environment: Path, installed: Remotes, capsys: pytest.CaptureFixture[str]
) -> None:
    """The blanks at the end of what is read are not shown, and a guide stands after them."""
    files = market("new", **{"skills/a/SKILL.md": b"ok" + b" " * (17 << 20)})
    commit = installed.publish(MARKET, files)

    code, out, err = by_both(environment, capsys, "review", "acme/market", "--accept", commit)

    assert (code, "cut after" in out, "cannot be accepted" in err) == (1, True, True)
    assert "+new" not in out


def test_a_small_repository_with_files_without_end_is_refused(
    environment: Path, installed: Remotes, capsys: pytest.CaptureFixture[str]
) -> None:
    """One folder in ten others, and those in ten again: Git would list them all in memory.

    What makes them looks at one folder at a time, and any other Git here gets 400 MB at most.
    """
    where = installed.folder / MARKET.removeprefix("https://")

    def git(*words: str, given: str) -> str:
        done = subprocess.run(
            [installed.git, *words],
            cwd=where,
            env=os.environ | IDENTITY,
            input=given,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    held = git("hash-object", "-w", "--stdin", given="")
    kind = "100644 blob"
    for _ in range(9):
        held = git("mktree", given="".join(f"{kind} {held}\t{name}\n" for name in range(10)))
        kind = "040000 tree"
    commit = git("commit-tree", "-p", "HEAD", held, given="x")
    git("update-ref", "refs/heads/main", commit, given="")
    installed.first("ulimit -v 400000")

    code, _, err = by_both(environment, capsys, "update")

    assert (code, "more than 100000 files" in err) == (1, True)


def test_a_git_without_memory_left_is_said_and_harms_nothing(
    environment: Path, installed: Remotes, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """In the place of a checkout it reads a file that is larger than what the test leaves it."""
    installed.publish(MARKET, market("new"))
    with (host.parent / "large").open("wb") as large:
        large.truncate(1 << 30)  # it takes no room on the disk
    given = host.parent / "given"
    reads = f"{installed.git} -c core.bigFileThreshold=4g hash-object {host.parent}/large"
    does = f"ulimit -v >>{given}; ulimit -v 300000; exec {reads}"
    installed.first(f'case " $* " in *" checkout "*) {does};; esac')

    code, _, err = by_both(environment, capsys, "update")

    assert (code, "git checkout needed more than 2048 MB of memory" in err) == (1, True)
    assert given.read_text(encoding="utf-8").split() == [str(2 << 20)] * 2  # in KB
    assert words_read(host) == whole("old", "old")


def test_no_settings_of_a_repository_around_the_data_folder_are_used(
    environment: Path, installed: Remotes, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for words in (["init", "-q"], ["config", "url.file:///nowhere/.insteadOf", "file://"]):
        subprocess.run([installed.git, *words], cwd=host, env=os.environ | IDENTITY, check=True)

    code, out, _ = by_both(environment, capsys, "update")

    assert (code, out.count("up to date")) == (0, 2)


def test_what_a_review_fetches_is_not_larger_than_a_repository_may_be(
    environment: Path, installed: Remotes, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The text that is used is over 1 MB, so the clone lacks it, and the server sends more."""
    where = installed.folder / MARKET.removeprefix("https://")
    for name in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        subprocess.run([installed.git, "config", name, "true"], cwd=where, check=True)
    installed.publish(MARKET, market("old", **{"skills/a/SKILL.md": os.urandom(3 << 20)}))
    assert ask_program(environment, "plugins", "update").returncode == 0
    installed.publish(MARKET, market("new"))
    # Git takes away what it made when it is told to end.
    pack = ".git/objects/pack/tmp_pack_x"
    many = f"trap ': >{pack}; exit 1' TERM; head -c 60000000 /dev/zero >{pack}; sleep 9 & wait"
    installed.first(f'case " $* " in *" --text "*) {many};; esac')

    code, _, err = by_both(environment, capsys, "review", "acme/market")

    assert (code, "bigger than 50 MB" in err) == (1, True)
    assert folders(host) == [
        "marketplaces/.github.com",
        "marketplaces/github.com",
        "sources/git.example.org",
    ]


def test_a_run_that_was_killed_before_it_wrote_down_that_it_moved_on_holds_up_no_update(
    environment: Path, installed: Remotes, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record still has an older commit that waited, too."""
    older = installed.publish(MARKET, market("older"))
    used = installed.publish(MARKET, market("used"))
    assert ask_program(environment, "plugins", "update").returncode == 0
    installed.publish(MARKET, market("new"))
    save(host, days=7)
    long_ago = time.time() - 30 * 86_400
    seen = [[older, long_ago], [used, long_ago + 60]]
    record = host / "plugins" / ".seen.json"
    left = json.dumps({"urls": {MARKET: {"seen": seen, "accepted": []}}})
    for update in (
        lambda: by_python("update"),
        lambda: ask_program(environment, "plugins", "update").returncode,
    ):
        record.write_text(left, encoding="utf-8")
        record.chmod(0o600)
        assert update() == 0
    assert "failed" not in capsys.readouterr().err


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

    python = pluginsync.doctor_notes(config.load(), cli.launch_for_plugins)
    assert notes == [note.removeprefix("note ") for note in python]
    said = "\n".join(notes)
    for part in ("is held until", "of 2026-11-25", "4 read from", "does not open with"):
        assert part in said
    assert doctor(environment, "--quick") == []
    save(host, [])
    assert doctor(environment) == []

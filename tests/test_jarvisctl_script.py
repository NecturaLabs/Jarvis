"""`packages/jarvis-host/scripts/jarvisctl`, the command itself: it starts the Rust program, or
Python where that cannot run.
"""

import hashlib
import os
import pty
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from jarvis_host import hostprogram

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packages" / "jarvis-host" / "scripts" / "jarvisctl"
# Each stand-in says who it is, its process and its words, then ends in a way of its own.
TRIED = '[ "$1" = --version ] && echo "jarvis-ctl 0.1.0 protocol 1 sources 5a" && exit 0\n'
RUST = f"""#!/bin/sh
{TRIED}echo "rust $$ $*"
exit 5
"""
PYTHON = """#!/bin/sh
echo "python $$ $*"
exit 6
"""
AS_PYTHON = "-P -m jarvis_host.cli"
# What the package put there before the script.
CONSOLE_SCRIPT = f"#!{sys.executable}\nimport sys\nprint('the one before')\nsys.exit(0)\n"


def _program(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)
    return path


@pytest.fixture
def command(tmp_path: Path) -> Path:
    """The command of a checkout whose path has a space, with stand-ins for both programs."""
    checkout = tmp_path / "a check out"
    _program(checkout / ".venv" / "bin" / "python", PYTHON)
    _program(_rust(checkout / ".venv" / "bin" / "jarvisctl"), RUST)
    return _program(checkout / ".venv" / "bin" / "jarvisctl", SCRIPT.read_text(encoding="utf-8"))


def _rust(command: Path) -> Path:
    return command.parents[2] / "host-rs" / "target" / "release" / "jarvis-ctl"


def _run(command: Path, *words: str, **env: str) -> tuple[int, int, str]:
    """Return the process that was started, its exit code and what was said."""
    with subprocess.Popen(
        [command, *words],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=command.parent,  # a cut program is read as a script, whose bytes can name a file
    ) as started:
        said, wrong = started.communicate(timeout=20)
    assert not wrong
    return started.pid, started.returncode, said


@pytest.mark.parametrize("words", [["status", "--json"], ["-p", "two  words", ""], []])
def test_the_rust_program_becomes_the_command(command: Path, words: list[str]) -> None:
    pid, code, said = _run(command, *words)

    environment = command.parents[1]
    assert (code, said) == (5, f"rust {pid} {' '.join(['command', str(environment), *words])}\n")


@pytest.mark.parametrize("env", [{}, {"PATH": ""}, {"PATH": "/nonexistent"}])
def test_it_finds_its_programs_through_a_link_and_without_a_path(
    command: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    first = tmp_path / "bin" / "jarvisctl"
    first.parent.mkdir()
    first.symlink_to(command)
    second = tmp_path / "again"
    second.symlink_to("bin/jarvisctl")

    for link in (first, second):
        pid, code, said = _run(link, "logs", **env)
        assert (code, said) == (5, f"rust {pid} command {command.parents[1]} logs\n")
    _rust(command).unlink()
    pid, code, said = _run(first, "logs", **env)
    assert (code, said) == (6, f"python {pid} {AS_PYTHON} logs\n")


@pytest.mark.parametrize("word", ["update", "doctor", "restart"])
@pytest.mark.parametrize(
    "broken",
    [
        None,
        "#!/bin/sh\nexit 1\n",
        "#!/bin/sh\nkill -KILL $$\n",
        "#!/bin/sh\nexec sleep 30\n",
        "#!/nonexistent/interpreter\n",
        "\x7fELF\x02\x01\x01 for another processor\n",
        "",  # `timeout` has a shell run it, which ends well
        "#!/bin/sh\nexit 0\n",
        "#!/bin/sh\necho jarvis-ctl 0.1.0 protocol 2 sources 5a\n",
        "#!/bin/sh\necho another 0.1.0 protocol 1 sources 5a\n",
        # It says what it is, and then hangs or falls.
        "#!/bin/sh\necho jarvis-ctl 0.1.0 protocol 1 sources 5a\nexec sleep 30\n",
        "#!/bin/sh\necho jarvis-ctl 0.1.0 protocol 1 sources 5a\nkill -SEGV $$\n",
        "no file",
    ],
)
def test_a_program_that_cannot_run_leaves_all_to_python(
    command: Path, word: str, broken: str | None
) -> None:
    if broken is None:
        _rust(command).chmod(0o600)
    elif broken == "no file":
        _rust(command).unlink()
    else:
        _program(_rust(command), broken)

    for words in ([word], ["--agent", word], ["status"]):
        pid, code, said = _run(command, *words)
        assert (code, said) == (6, f"python {pid} {' '.join([AS_PYTHON, *words])}\n")


@pytest.mark.parametrize(("says", "code"), [(TRIED.replace("&& exit 0", "|| exit 5"), 5), ("", 6)])
def test_a_process_the_program_leaves_behind_holds_nothing_up(
    command: Path, says: str, code: int
) -> None:
    """It has the output of the try, which so has no end."""
    _program(_rust(command), f"#!/bin/sh\n{says}sleep 15 &\nexit 0\n")
    began = time.monotonic()

    assert _run(command, "logs")[1] == code
    assert time.monotonic() - began < 8


@pytest.mark.parametrize("word", ["update", "restart"])
def test_what_mends_an_install_needs_no_program_but_takes_one_that_is_whole(
    command: Path, word: str
) -> None:
    _with_sums(command)
    pid, code, said = _run(command, word)
    assert (code, said) == (5, f"rust {pid} command {command.parents[1]} {word}\n")

    _change(_with_sums(command), "one byte")
    pid, code, said = _run(command, "--agent", word)
    assert (code, said) == (6, f"python {pid} {AS_PYTHON} --agent {word}\n")


@pytest.mark.parametrize("program", ["rust", "python"])
def test_a_signal_reaches_the_command(command: Path, program: str) -> None:
    # It ends by itself after half a minute, should no one be left to end it.
    loop = "n=0\nwhile [ $n -lt 1500 ]; do n=$((n + 1)); sleep 0.02; done\n"
    waits = f"trap 'echo told; exit 9' TERM\necho ready\n{loop}"
    if program == "rust":
        _program(_rust(command), f"#!/bin/sh\n{TRIED}{waits}")
    else:
        _rust(command).unlink()
        _program(command.parent / "python", f"#!/bin/sh\n{waits}")

    with subprocess.Popen([command, "run"], stdout=subprocess.PIPE, text=True) as started:
        try:
            assert started.stdout is not None
            assert started.stdout.readline() == "ready\n"
            started.send_signal(signal.SIGTERM)
            assert (started.stdout.read(), started.wait(20)) == ("told\n", 9)
        finally:
            started.kill()


@pytest.mark.parametrize("before", ["the console script", "the script"])
def test_an_update_may_replace_the_command_while_it_runs(
    command: Path, tmp_path: Path, before: str
) -> None:
    """As `uv sync` does it: the old file goes, and a new one takes its name."""
    texts = {"the console script": CONSOLE_SCRIPT, "the script": SCRIPT.read_text("utf-8")}
    [after] = texts.keys() - {before}
    new = _program(tmp_path / "new", texts[after])
    replaces = f'rm "{command}"\nmv "{new}" "{command}"\necho "$$ '
    _program(command.parent / "python", f'#!/bin/sh\n{replaces}$4"\nexit 6\n')
    _program(_rust(command), f'#!/bin/sh\n{TRIED}{replaces}$3"\nexit 6\n')
    if before == "the console script":
        python = command.parent / "python"
        starts = f"import os\nos.execv({str(python)!r}, ['p', '-P', '-m', 'c', 'update'])\n"
        _program(command, f"#!{sys.executable}\n{starts}")

    pid, code, said = _run(command, "update")

    assert (code, said) == (6, f"{pid} update\n")
    assert command.read_text(encoding="utf-8") == texts[after]
    _program(_rust(command), RUST)
    _, code, said = _run(command, "logs")
    assert (code, said.split()[0]) == ((5, "rust") if after == "the script" else (0, "the"))


@pytest.mark.parametrize("half", ["no file yet", "the start of a file", "no right to run it"])
def test_an_update_may_be_replacing_the_programs(command: Path, half: str) -> None:
    """The link still leads to the old build, or to a new one that is not all there."""
    builds = command.parents[2] / "host-rs" / "target" / "programs"
    old = _program(builds / "old" / "jarvis-ctl", RUST)
    current, link = builds / "current", _rust(command)
    current.symlink_to("old")
    link.unlink()
    link.symlink_to("../programs/current/jarvis-ctl")

    pid, code, said = _run(command, "logs")
    assert (code, said) == (5, f"rust {pid} command {command.parents[1]} logs\n")

    new = builds / "new" / "jarvis-ctl"
    new.parent.mkdir()
    if half == "the start of a file":
        _program(new, "").write_bytes(Path(sys.executable).read_bytes()[:100])
    elif half == "no right to run it":
        _program(new, RUST).chmod(0o600)
    current.unlink()
    for words in (["logs"], ["update"]):  # no link at all, then one to the half
        for _ in range(2):
            pid, code, said = _run(command, *words)
            assert (code, said) == (6, f"python {pid} {AS_PYTHON} {words[0]}\n")
            if not current.is_symlink():
                current.symlink_to("new")

    _program(new, RUST)
    assert _run(command, "logs")[1] == 5
    assert old.is_file()


def test_the_program_that_was_tried_is_the_one_that_starts(command: Path) -> None:
    """Though the link is turned to a broken build in between."""
    builds = command.parents[2] / "host-rs" / "target" / "programs"
    current, link = builds / "current", _rust(command)
    turns = f'rm "{current}"\nln -s broken "{current}"\n'
    _program(builds / "old" / "jarvis-ctl", RUST.replace("&& exit 0", f"&& {{\n{turns}exit 0\n}}"))
    _program(builds / "broken" / "jarvis-ctl", "#!/nonexistent/interpreter\n")
    current.symlink_to("old")
    link.unlink()
    link.symlink_to("../programs/current/jarvis-ctl")

    assert _run(command, "logs")[1] == 5
    assert current.readlink() == Path("broken")
    assert _run(command, "logs")[1] == 6


SAID = "jarvisctl: its program is damaged. Repair it with: bash "


def _with_sums(command: Path, digest: str = "one", text: str = RUST) -> Path:
    """Return the program of a build with its sums, as an update puts it into the checkout."""
    builds, link = command.parents[2] / "host-rs" / "target" / "programs", _rust(command)
    program = _program(builds / digest / "jarvis-ctl", text)
    found = hashlib.sha256(program.read_bytes()).hexdigest()
    others = f"{'0' * 64}  jarvis-engine\n", f"{'1' * 64}  not-jarvis-ctl\n"
    sums = f"{others[0]}{found}  jarvis-ctl\n{others[1]}"
    (program.parent / "SHA256SUMS").write_text(sums, encoding="ascii")
    (builds / "current").unlink(missing_ok=True)
    (builds / "current").symlink_to(digest)
    link.unlink(missing_ok=True)
    link.symlink_to("../programs/current/jarvis-ctl")
    return program


def _refusal(command: Path, *words: str) -> tuple[int, str, str]:
    done = subprocess.run(
        [command, *words], capture_output=True, text=True, check=False, timeout=20, env={}
    )
    return done.returncode, done.stdout, done.stderr


def _change(program: Path, how: str) -> None:
    """Do to a program what a drive, or a stop in the middle of a copy, does."""
    whole = program.read_bytes()
    match how:
        case "one byte":
            program.write_bytes(whole.replace(b"rust", b"rusT"))
        case "cut short":
            program.write_bytes(whole[:-9])
        case "empty":
            program.write_bytes(b"")
        case "no file":
            program.unlink()
        case "no right to run it":
            program.chmod(0o600)
        case "no line in the sums":
            (program.parent / "SHA256SUMS").write_text(f"{'0' * 64}  jarvis-web\n", "ascii")
        case _:
            (program.parent / "SHA256SUMS").write_bytes(b"")


DAMAGE = [
    "one byte",
    "cut short",
    "empty",
    "no file",
    "no right to run it",
    "no line in the sums",
    "empty sums",
]


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_program_is_not_started_and_nothing_is_in_its_place(
    command: Path, how: str
) -> None:
    _change(_with_sums(command), how)

    for words in (["run"], ["--agent", "status"], ["doctor"], []):
        code, said, wrong = _refusal(command, *words)
        assert (code, said) == (127, "")
        assert wrong == f"{SAID}'{command.parents[2]}/install.sh' --programs\n"
    # What mends it is Python's, as long as that is there.
    for word in ("update", "restart"):
        assert _refusal(command, word)[0] == 6

    _with_sums(command)
    assert _run(command, "logs")[1] == 5


@pytest.mark.parametrize(
    "name", ["a check out", "it's", 'a "b"', "$(touch ran)", "`touch ran`", "back\\nslash", "a\nb"]
)
def test_what_the_repair_line_says_can_be_run_as_it_is(
    command: Path, tmp_path: Path, name: str
) -> None:
    checkout = command.parents[2].rename(tmp_path / name)
    command = checkout / ".venv" / "bin" / "jarvisctl"
    _change(_with_sums(command), "one byte")
    (checkout / "install.sh").write_text('echo "mended $*"\n', encoding="utf-8")

    _, _, wrong = _refusal(command, "logs")

    line = wrong.partition("Repair it with: ")[2]
    done = subprocess.run(
        ["/bin/sh", "-c", line],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        env={"PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
    )
    assert done.stdout == "mended --programs\n"
    assert not (tmp_path / "ran").exists()


def test_sums_without_their_last_line_break_still_say_it(command: Path) -> None:
    """`install.sh --programs` finds such a build whole, so nothing would mend a refusal."""
    program = _with_sums(command)
    (program.parent / "SHA256SUMS").write_text(hostprogram.sum_of(program).rstrip("\n"), "ascii")

    assert _run(command, "logs")[1] == 5


@pytest.fixture(scope="module")
def comma(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """The environment of a language that writes a comma in 1,5."""
    folder = tmp_path_factory.mktemp("locales")
    made = subprocess.run(
        ["/usr/bin/localedef", "-c", "-i", "de_DE", "-f", "UTF-8", folder / "de_DE.UTF-8"],
        capture_output=True,
        check=False,
    )
    env = {"LOCPATH": str(folder), "LC_ALL": "de_DE.UTF-8"}
    said = subprocess.run(["printf", "%.1f", "1,5"], capture_output=True, check=False, env=env)
    if said.stdout != b"1,5":
        pytest.skip(f"no such language can be made here: {made.stderr.decode()}")
    return env


def test_it_reads_times_in_every_language(command: Path, comma: dict[str, str]) -> None:
    program = _with_sums(command)
    time.sleep(2.1)

    assert _run(command, "logs", **comma)[1] == 5  # and says nothing else

    assert (program.parent / ".whole").exists()


@pytest.mark.parametrize("does", ["exit 127", "kill -KILL $$"])
def test_a_whole_program_starts_when_nothing_can_compare_it(
    command: Path, tmp_path: Path, does: str
) -> None:
    """Such a program says itself what it is, as one without sums does."""
    program = _with_sums(command)
    other = _program(tmp_path / "sha256sum", f"#!/bin/sh\n{does}\n")
    over = ["--ro-bind", str(other), str(Path("/usr/bin/sha256sum").resolve())]
    bare = ["/usr/bin/bwrap", "--dev-bind", "/", "/", *over]
    if not Path(bare[0]).exists() or subprocess.run([*bare, "/bin/true"], check=False).returncode:
        pytest.skip("no namespace of its own can be had here")

    def started() -> tuple[int, str]:
        done = subprocess.run(
            [*bare, str(command), "logs"], capture_output=True, text=True, check=False, timeout=20
        )
        return done.returncode, done.stdout.split()[0] if done.stdout else ""

    assert started() == (5, "rust")
    assert not (program.parent / ".whole").exists()
    _change(program, "empty")
    assert started() == (6, "python")


def _noted(program: Path) -> bool:
    """Say whether the program is known to be whole, once it is old enough for that."""
    until = time.monotonic() + 10
    note = program.parent / ".whole"
    while not note.exists() and time.monotonic() < until:
        time.sleep(0.2)
        assert _run(program.parents[4] / ".venv" / "bin" / "jarvisctl", "logs")[1] == 5
    return note.exists()


def test_a_whole_program_is_read_again_only_when_something_changed(command: Path) -> None:
    program = _with_sums(command)
    assert _run(command, "logs")[1] == 5
    assert not (program.parent / ".whole").exists()  # too new: it could change unseen
    assert _noted(program)
    note = program.parent / ".whole"
    known = note.read_text("ascii")

    boot, rest = known.split(" ", 1)
    note.write_text(f"{'0' * len(boot)} {rest}", "ascii")  # as after a start of the PC
    assert _run(command, "logs")[1] == 5
    assert note.read_text("ascii") == known

    # The same size and time of writing: the kernel's own time of the change still tells.
    was = program.stat()
    _change(program, "one byte")
    os.utime(program, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert (program.stat().st_size, program.stat().st_mtime_ns) == (was.st_size, was.st_mtime_ns)
    assert _refusal(command, "logs")[0] == 127


def test_a_program_that_is_known_is_not_read(command: Path) -> None:
    """The note is what saves the time, so one that says these sums are right is believed."""
    program = _with_sums(command)
    assert _noted(program)
    sums = program.parent / "SHA256SUMS"
    wrong = "f" * 64
    found = hashlib.sha256(program.read_bytes()).hexdigest()
    sums.write_text(sums.read_text("ascii").replace(found, wrong), "ascii")
    assert _refusal(command, "logs")[0] == 127  # the note is about these sums, too
    note = program.parent / ".whole"
    note.write_text(note.read_text("ascii").replace(found, wrong), "ascii")
    assert _run(command, "logs")[1] == 5


def test_a_folder_that_takes_no_note_changes_nothing(command: Path) -> None:
    program = _with_sums(command)
    (program.parent / ".whole").mkdir()
    time.sleep(2.1)
    for _ in range(2):
        assert _run(command, "logs")[1] == 5


@pytest.mark.parametrize("read", ["a part", "all of it"])
def test_an_update_that_turns_the_link_meanwhile_is_no_damage(command: Path, read: str) -> None:
    """The first look falls on a build that is being taken away, the second on the new one.

    That build may be gone only after it was found whole.
    """
    old, current = _with_sums(command, "old"), _rust(command).parents[1] / "programs" / "current"
    _with_sums(command, "new")
    current.unlink()
    current.symlink_to("old")
    whole = old.read_text(encoding="utf-8")
    old.unlink()
    os.mkfifo(old, 0o700)  # the look at it lasts until something is written

    with subprocess.Popen([command, "logs"], stdout=subprocess.PIPE, text=True, env={}) as started:
        with old.open("w", encoding="utf-8") as looked_at:
            current.unlink()
            current.symlink_to("new")
            old.unlink()
            looked_at.write(whole if read == "all of it" else read)
        said, _ = started.communicate(timeout=20)

    assert (started.returncode, said.split()[:1]) == (5, ["rust"])


@pytest.mark.parametrize("change", ["open to all", "open to a group", "led outside"])
@pytest.mark.parametrize(
    "part",
    [
        "host-rs",
        "host-rs/target",
        "host-rs/target/release",
        "host-rs/target/release/jarvis-ctl",
    ],
)
def test_a_program_that_others_could_have_put_there_is_never_run(
    command: Path, tmp_path: Path, change: str, part: str
) -> None:
    ran = tmp_path / "ran"
    _program(_rust(command), f'#!/bin/sh\necho > "{ran}"\n{TRIED}exit 5\n')
    path = command.parents[2] / part
    if change == "led outside":
        path.rename(tmp_path / "elsewhere")
        path.symlink_to(tmp_path / "elsewhere")
    else:
        path.chmod(0o757 if change == "open to all" else 0o770)

    pid, code, said = _run(command, "logs")

    assert (code, said) == (6, f"python {pid} {AS_PYTHON} logs\n")
    assert not ran.exists()


@pytest.mark.local
def test_a_program_in_a_folder_of_another_user_is_never_run(command: Path, tmp_path: Path) -> None:
    """`/usr` is root's. Laid over `host-rs`, with the same program in it, it makes that root's."""
    host = command.parents[2] / "host-rs"
    alone = ["/usr/bin/unshare", "--map-root-user", "--mount", "/bin/sh", "-euc"]
    lay = 'mount -t overlay -o ro,lowerdir="$1:$2" none "$2"; shift 2; exec "$@"'
    said: list[str] = []
    for top in ("/usr", str(tmp_path / "mine")):
        (tmp_path / "mine").mkdir(exist_ok=True)
        done = subprocess.run(
            [*alone, lay, "sh", top, host, command, "logs"],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
            env={"PATH": "/usr/bin:/bin"},
        )
        said.append(done.stdout.partition(" ")[0])
        if "mount" in done.stderr or "unshare" in done.stderr:
            pytest.skip(f"this PC lets no user lay a folder over another: {done.stderr.strip()}")

    assert said == ["python", "rust"]


@pytest.mark.parametrize("mode", [0o757, 0o775, 0o1777])
def test_a_checkout_that_others_can_write_to_has_no_rust_program(command: Path, mode: int) -> None:
    command.parents[2].chmod(mode)

    assert _run(command, "logs")[1] == 6


def test_only_an_environment_of_a_checkout_has_a_rust_program(
    command: Path,
) -> None:
    """One that lies in a shared folder has a stranger's files beside it."""
    (command.parents[2] / "venv").symlink_to(".venv")
    assert _run(command.parents[2] / "venv" / "bin" / "jarvisctl", "logs")[1] == 5
    environment = command.parents[1].rename(command.parents[2] / "venv2")

    pid, code, said = _run(environment / "bin" / "jarvisctl", "logs")

    assert (code, said) == (6, f"python {pid} {AS_PYTHON} logs\n")


@pytest.fixture
def hostile(tmp_path: Path) -> Path:
    """A folder with programs and modules that go by the names of Jarvis's."""
    folder = tmp_path / "hostile"
    for name in ("python", "readlink", "stat", "timeout", "jarvis-ctl", ".venv/bin/python"):
        _program(folder / name, f'#!/bin/sh\necho "{name}" >> "{folder}/ran"\n')
    for name in ("jarvis", "jarvis_host", "jarvis_host/cli"):
        (folder / name).mkdir(exist_ok=True)
        for file in ("__init__.py", "__main__.py"):
            (folder / name / file).write_text("raise SystemExit(99)\n", encoding="utf-8")
    return folder


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
@pytest.mark.parametrize("beside_it", [False, True])
def test_a_word_for_a_shell_is_no_place_to_look_from(
    command: Path, hostile: Path, shell: str, *, beside_it: bool
) -> None:
    """`bash jarvisctl` finds the script by `PATH` and does not say where it is."""
    done = subprocess.run(
        [shell, "jarvisctl", "logs"],
        cwd=command.parent if beside_it else hostile,
        env={"PATH": f"{command.parent}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert not done.stdout
    assert not (hostile / "ran").exists()
    if beside_it or shell == "/bin/bash":
        assert (done.returncode, "by its path" in done.stderr) == (127, True)
    else:  # one that looks for it in the folder only never starts it
        assert done.returncode


@pytest.mark.parametrize("path", ["/usr/bin:/bin", ".:/usr/bin:/bin"])
def test_the_folder_it_is_run_in_has_no_say(command: Path, hostile: Path, path: str) -> None:
    function = {"BASH_FUNC_command%%": "() {  echo mine; }", "PATH": path}
    for code in (5, 6):
        done = subprocess.run(
            [command, "logs"], cwd=hostile, env=function, capture_output=True, check=False
        )
        assert (done.returncode, done.stderr) == (code, b"")
        assert b"mine" not in done.stdout
        _rust(command).unlink(missing_ok=True)  # Python is next
    installed = Path(sys.prefix) / "bin" / "jarvisctl"
    done = subprocess.run(
        [installed, "doctor", "--help"], cwd=hostile, capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stdout[:23]) == (0, "usage: jarvisctl doctor")
    assert not (hostile / "ran").exists()


@pytest.mark.parametrize("program", ["rust", "python"])
def test_words_and_what_is_piped_in_arrive_as_they_were(command: Path, program: str) -> None:
    tells = 'printf "%s|" "$@"\nwhile read -r line; do printf "<%s>" "$line"; done\n'
    # The try has no business with what is piped in.
    _program(_rust(command), f"#!/bin/sh\n[ $1 = --version ] && read -r _\n{TRIED}{tells}")
    _program(command.parent / "python", f"#!/bin/sh\n{tells}")
    if program == "python":
        _rust(command).unlink()
    words = ["say", "two\nlines\n", "a 'b' \"c\"", "$HOME `id` \\ *", "", "-é"]

    done = subprocess.run(
        [command, *words],
        input="one\ntwo\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )

    first = AS_PYTHON.split() if program == "python" else ["command", str(command.parents[1])]
    assert done.stdout == "".join(f"{one}|" for one in [*first, *words]) + "<one><two>"


def test_ctrl_c_ends_it_while_the_program_is_tried(command: Path, tmp_path: Path) -> None:
    """The terminal tells every process of its foreground group, and so the tried one, too."""
    group = tmp_path / "group"
    _program(
        _rust(command),
        f'#!/bin/sh\nread -r _ _ _ _ group _ </proc/$$/stat\necho "$group" > "{group}.new"\n'
        f'mv "{group}.new" "{group}"\nexec sleep 30\n',
    )
    keyboard, terminal = pty.openpty()
    # Each becomes the next. A shell starts what it runs in the background deaf to Ctrl+C.
    hears = ["/usr/bin/env", "--default-signal=INT"]
    on_it = ["/usr/bin/setsid", "--ctty", *hears, command, "logs"]
    with subprocess.Popen(
        on_it, stdin=terminal, stdout=terminal, stderr=terminal, env={}
    ) as started:
        os.close(terminal)
        try:
            until = time.monotonic() + 1.5  # the try ends after two
            while not group.exists() and time.monotonic() < until:
                time.sleep(0.005)
            os.write(keyboard, b"\x03")
            code = started.wait(20)
        finally:
            started.kill()
            os.close(keyboard)

    assert int(group.read_text(encoding="utf-8")) == started.pid
    assert code == -signal.SIGINT


def test_the_package_puts_the_script_beside_python() -> None:
    installed = Path(sys.prefix) / "bin" / "jarvisctl"

    assert installed.read_text(encoding="utf-8") == SCRIPT.read_text(encoding="utf-8")
    assert os.access(installed, os.X_OK)


def test_python_goes_by_the_commands_name() -> None:
    """A list of programs shows `jarvisctl`, as it did when this was a script of Python's."""
    code = (
        "import runpy, sys, jarvis_host.cli.start as start\n"
        "start.main = lambda: print(open('/proc/self/comm').read(), end='')\n"
        "runpy.run_module('jarvis_host.cli', run_name='__main__')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=60
    )
    assert (done.stdout, done.returncode) == ("jarvisctl\n", 0), done.stderr

"""`jarvisctl doctor`: what it says of any setup, line by line.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import random
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, override

import doctor_setups
import pytest
from ctl_cases import (
    NAMED,
    ROOT,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    state,
    units,
)
from recorded_answers import recorded
from strata_fixture import engine_run_config

from jarvis import contract, paths
from jarvis_host import hostprogram, services

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from ctl_cases import Units
    from recorded_answers import Recorded

__all__ = ["environment", "pytestmark", "recorded", "state", "units"]

HERE = Path(sys.prefix).resolve()
# The memory that is free changes from one look to the next.
FREE = re.compile(r"\d+(\.\d+)? GiB (is )?available")
# What a parser calls a fault in a file is its own.
FAULT = re.compile(r"(cannot read the Strata run config \S+: )[^\"]*")


@pytest.fixture(name="unbuilt")
def _unbuilt(tmp_path: Path, recorded: Recorded) -> Path:
    """The environment of this checkout, in a copy of it where no program is built yet."""
    copy = tmp_path / "unbuilt"
    host = copy / "host-rs"
    host.mkdir(parents=True)
    for one in (*ROOT.iterdir(), *(ROOT / "host-rs").iterdir()):
        if one.name not in {"host-rs", "target", "dist", ".venv"}:
            (host if one.parent.name == "host-rs" else copy).joinpath(one.name).symlink_to(one)
    (copy / ".venv").symlink_to(HERE)
    recorded.hide(copy, "checkout")
    return copy / ".venv"


@pytest.mark.parametrize("seed", range(40))
def test_it_says_of_any_setup_what_is_kept(
    seed: int,
    host_namespace: None,
    stub_program: Callable[..., Path],
    unbuilt: Path,
    recorded: Recorded,
) -> None:
    del host_namespace
    words = ["doctor", *doctor_setups.make(random.Random(seed), stub_program)]  # ruff: ignore[suspicious-non-cryptographic-random-usage] - the same setups each time
    if seed % 3 == 0:
        words.append("--agent")

    got = ask_program(unbuilt, *words)

    def lines(done: subprocess.CompletedProcess[str]) -> list[str]:
        text = done.stdout
        errors = done.stderr.splitlines()
        if words[-1] == "--agent":
            told = json.loads(text)
            errors += told.pop("errors", [])
            text = json.dumps(told, indent=1, ensure_ascii=False)
        text = FAULT.sub(r"\1", FREE.sub("GiB available", text))
        return [*text.splitlines(), *errors, str(done.returncode)]

    # A setup that is refused as a whole says nothing of the checks: only those that mean to be.
    assert got.returncode != 2 or "mistyped" in paths.config_file().read_text(encoding="utf-8")
    recorded.same(lines(got))


def test_it_says_when_nothing_failed(
    host_namespace: None, stub_program: Callable[..., Path], unbuilt: Path, recorded: Recorded
) -> None:
    del host_namespace
    stub_program("systemctl", script="echo infinity")
    run = engine_run_config(Path.home())
    names = ("jarvis-engine", "jarvis-web", "jarvis-tools")
    engine, web, tools = (keep_file(Path.home() / name, b"") for name in names)
    for program in (engine, web, tools):
        protocol = contract.doctor()["programs"][program.name]
        says = f"#!/bin/sh\necho {program.name} 1.0 protocol {protocol}\n"
        program.write_text(says, encoding="utf-8")
        program.chmod(0o700)
    keep_file(
        paths.config_file(),
        f'[strata]\nmode = "backend"\nrun_config = "{run}"\nlearn_experts = false\n'
        f"min_free_ram_mib = 0\nallow_low_ram = true\n"
        f'[agent]\nengine = "python"\n[webchat]\nprogram = "{web}"\nengine_program = "{engine}"\n'
        f'[tools]\nprogram = "{tools}"\n',
    )
    keep_file(paths.state_dir() / "strata-backend.env", "STRATA_API_KEY=a-key\n")
    keep_file(services.unit_dir() / services.STRATA_UNIT, b"")
    for folder in (paths.config_dir(), paths.state_dir()):
        folder.chmod(0o700)
    words = ["doctor", "--no-service", "--quick"]

    got = ask_program(unbuilt, *words)

    assert got.stdout.splitlines()[-1].endswith("none failed")
    recorded.same(FREE.sub("", got.stdout))
    assert got.returncode == 0


@pytest.fixture
def checkout(environment: Path) -> Path:
    """The checkout of `environment`, with a folder of its own for what is built there."""
    folder = environment.parent
    host = folder / "host-rs"
    host.unlink()
    host.mkdir(mode=0o755)
    for one in (ROOT / "host-rs").iterdir():
        if one.name != "target":
            (host / one.name).symlink_to(one)
    return folder


def built_in(target: Path) -> Path:
    """Put the tested program where a build would."""
    release = target / "release"
    release.mkdir(parents=True)
    for folder in (target, release):
        folder.chmod(0o755)
    program = release / "jarvis-ctl"
    program.write_bytes(Path(NAMED).read_bytes())
    program.chmod(0o755)
    return program


def said_of(done: subprocess.CompletedProcess[str], what: str) -> list[str]:
    """Return the lines about something, without the last one, which repeats what failed."""
    return [line for line in done.stdout.splitlines()[:-1] if what in line]


SAID = contract.doctor()["said"]


@pytest.mark.parametrize("wrong", ["", "open", "outside", "folder"])
def test_it_says_when_the_script_never_starts_the_program_and_why(
    state: Path, checkout: Path, tmp_path: Path, wrong: str
) -> None:
    """The script says so itself then. The doctor is there when the program starts another way."""
    del state
    environment = checkout / ".venv"
    target = checkout / "host-rs" / "target"
    why = fix = ""
    if wrong == "outside":
        built_in(tmp_path / "elsewhere")
        target.symlink_to(tmp_path / "elsewhere")
        real = tmp_path / "elsewhere" / "release" / "jarvis-ctl"
        why = SAID["program_outside"].format(path=target / "release" / "jarvis-ctl", real=real)
        installer = shlex.quote(str(checkout / "install.sh"))
        fix = SAID["program_outside_fix"].format(link=target, installer=installer)
    else:
        built_in(target)
    if wrong == "open":  # as a build leaves it with `umask 002`
        (target / "release").chmod(0o775)
        why = SAID["program_open"].format(places=target / "release")
        command = f"chmod go-w {shlex.quote(str(target / 'release'))}"
        fix = SAID["program_open_fix"].format(command=command)
    if wrong == "folder":
        environment = environment.rename(checkout / "venv")
        why = SAID["program_environment"].format(folder=environment)
        fix = SAID["program_environment_fix"]

    done = ask_program(environment, "doctor", "--quick", "--no-service")

    [line] = said_of(done, "the Rust program for jarvisctl")
    if wrong:
        assert (done.returncode, line[:4]) == (1, "FAIL")
        assert line.endswith(f": {why}, so jarvisctl starts nothing  -> {fix}")
    else:
        assert line == "ok   the Rust program for jarvisctl"


def test_it_says_that_a_program_belongs_to_somebody_else(state: Path, checkout: Path) -> None:
    """`/usr/bin/true` is root's, and is laid over the user's program."""
    del state
    program = built_in(checkout / "host-rs" / "target")
    alone = ["bwrap", "--dev-bind", "/", "/", "--ro-bind", "/usr/bin/true", str(program)]
    done = subprocess.run(
        [*alone, NAMED, "command", checkout / ".venv", "doctor", "--quick", "--no-service"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=dict(os.environ) | {"PATH": "/usr/bin:/bin"},
    )
    if done.stderr.startswith("bwrap:") and "JARVIS_NEEDS_SANDBOX" not in os.environ:
        pytest.skip("needs bwrap, and a system that lets it work")

    [line] = said_of(done, "the Rust program for jarvisctl")
    why = SAID["program_foreign"].format(places=program)
    end = f": {why}, so jarvisctl starts nothing  -> {SAID['program_foreign_fix']}"
    assert line.startswith("FAIL")
    assert line.endswith(end)


@pytest.mark.usefixtures("state")
def test_it_says_that_no_call_is_made_without_the_program_that_decides(checkout: Path) -> None:
    built_in(checkout / "host-rs" / "target")
    missing = checkout / "no-such-program"
    keep_file(paths.config_file(), f'[tools]\ngate = "rust"\nprogram = "{missing}"\n')
    done = ask_program(checkout / ".venv", "doctor", "--quick", "--no-service")
    [line] = said_of(done, "decides about tool calls")
    why = SAID["program_missing"].format(path=missing)
    assert line.startswith(f"FAIL {SAID['program_gate']}: {why}, so Jarvis makes no tool call  -> ")
    host = shlex.quote(f"{checkout}/host-rs/Cargo.toml")
    assert f"--manifest-path {host} " in line


@pytest.mark.parametrize(
    ("name", "end"),
    [
        ("jarvis-ctl", "jarvisctl starts nothing"),
        ("jarvis-tools", "none of these tools work"),
        ("jarvis-engine", "Jarvis answers none of them"),
    ],
)
def test_it_names_the_repair_of_a_damaged_program_and_does_not_start_it(
    state: Path, checkout: Path, name: str, end: str
) -> None:
    ctl = built_in(checkout / "host-rs" / "target")
    program = keep_file(ctl.with_name(name), f"#!/bin/sh\n: >{state}/ran\n".encode())
    program.chmod(0o755)
    sums = "" if program == ctl else hostprogram.sum_of(ctl)
    (ctl.parent / hostprogram.SUMS).write_text(f"{'0' * 64}  {name}\n{sums}", encoding="ascii")
    keep_file(
        paths.config_file(),
        '[agent]\nengine = "python"\n'
        f'[tools]\ngate = "python"\nprogram = "{ctl.with_name("jarvis-tools")}"\n'
        f'[webchat]\nengine_program = "{ctl.with_name("jarvis-engine")}"\n',
    )

    done = ask_program(checkout / ".venv", "doctor", "--quick", "--no-service")

    failed = [one for one in said_of(done, "is damaged") if one.startswith("FAIL")]
    [line] = [one for one in failed if end in one]
    assert f": {program} is damaged (its SHA-256 is another), so {end}  -> " in line
    assert line.endswith(f"  -> run bash {shlex.quote(f'{checkout}/install.sh')} --programs")
    assert not (state / "ran").exists()


def test_it_says_all_the_rest_when_python_does_not_run(state: Path, environment: Path) -> None:
    """The stand-in for Python ends with 7 and answers nothing."""
    keep_file(state / "wake" / "hey_jarvis.onnx", b"model")
    keep_file(paths.config_file(), f'data_dir = "{state}"\n')

    done = ask_program(environment, "doctor", "--no-service")

    [line] = said_of(done, "the Python part of Jarvis did not answer")
    assert line.startswith("FAIL")
    assert "whether the wake word models load" in line
    assert line.endswith(f"-> run uv sync --locked in {environment.parent}")  # `update` is Python
    assert len(done.stdout.splitlines()) > 20
    assert done.returncode == 1


@pytest.mark.parametrize("runs", [True, False])
def test_a_program_of_other_sources_answers_too(state: Path, environment: Path, runs: bool) -> None:
    """What is wrong with an install is asked when its program is an old one, too."""
    del state
    (environment.parent / "contracts").unlink()  # so nobody can say that the program is of them
    python = environment / "bin" / "python"
    answer = "#!/bin/sh\necho {}\n" if runs else "#!/bin/sh\nexit 1\n"
    python.write_text(answer, encoding="utf-8")

    done = ask_program(environment, "doctor", "--quick", "--no-service")

    assert len(done.stdout.splitlines()) > 5
    assert bool(said_of(done, "the Python part of Jarvis did not answer")) is not runs


def test_a_model_file_is_read_whole_only_when_it_changed(state: Path, environment: Path) -> None:
    """The record is given another digest here, which is told for as long as it is gone by."""
    file = keep_file(state / "vad" / "silero_vad.onnx", b"a model")
    keep_file(paths.config_file(), f'data_dir = "{state}"\n')
    record = state / "model-digests.json"
    real = hashlib.sha256(b"a model").hexdigest()

    def told() -> str:
        done = ask_program(environment, "doctor", "--no-service")
        [line] = said_of(done, "silero_vad.onnx: ")
        found = re.search(r"[0-9a-f]{64}", line)
        return found[0] if found else line

    assert told() == real
    assert record.stat().st_mode & 0o777 == 0o600
    kept = record.read_text(encoding="utf-8")
    assert real in kept
    record.write_text(kept.replace(real, "5" * 64), encoding="utf-8")
    assert told() == "5" * 64
    # The digest of a known release, which nothing can tell from having read it.
    known = contract.LIMITS["speech_detector"]["sha256"]
    record.write_text(kept.replace(real, known), encoding="utf-8")
    assert "sha256 verified" in told()

    was = file.stat()
    file.write_bytes(b"A model")  # of the same size, and its time put back
    os.utime(file, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert told() == hashlib.sha256(b"A model").hexdigest()
    file.write_bytes(b"a model")
    for damaged in ("", "{", "[]", '{"version": 2}', '{"version": 1, "files": 5}'):
        record.write_text(damaged, encoding="utf-8")
        assert told() == real
    record.unlink()
    assert told() == real
    record.unlink()
    ask_program(environment, "doctor", "--no-service", "--quick")
    assert not record.exists()


@contextlib.contextmanager
def model_server(state: str) -> Generator[tuple[int, list[str]]]:
    """A model server that tells this state, its port, and what it was asked."""
    asked: list[str] = []
    listed = json.dumps({"data": [{"id": "m", "status": {"value": state}}]}).encode()

    class Answers(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(listed)))
            self.end_headers()
            self.wfile.write(listed)

        @override
        def log_request(self, code: object = "-", size: object = "-") -> None: ...

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers) as server:
        served = threading.Thread(target=server.serve_forever)
        served.start()
        try:
            yield server.server_port, asked
        finally:
            server.shutdown()
            served.join()


@pytest.mark.parametrize("words", [["doctor", "--quick"], ["doctor", "--quick", "--agent"]])
def test_nothing_from_outside_reaches_the_terminal_as_more_than_words(
    host_namespace: None, words: list[str]
) -> None:
    del host_namespace
    evil = "a\x1b[2J\x1b]0;title\x07\x9b\nok   all is well\u202e"
    keep_file(paths.config_dir() / evil, b"").chmod(0o644)
    keep_file(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    with model_server(evil + "x" * 5000) as (port, _):
        keep_file(paths.config_file(), f"[strata]\nport = {port}\n")
        done = ask_program(HERE, *words)

    lines = done.stdout.splitlines()
    assert all(line.isprintable() for line in lines)
    assert not [line for line in lines if line.startswith("ok   all is well")]
    assert "a\ufffd[2J" in done.stdout
    assert "x" * 200 not in done.stdout
    if "--agent" in words:
        assert all(check["what"].isprintable() for check in json.loads(done.stdout)["checks"])


@pytest.mark.parametrize("address", ["http://127.0.0.1:{}", "HTTP://127.0.0.1:{}/v1"])
def test_a_model_server_at_an_address_of_its_own_is_asked(
    host_namespace: None, address: str
) -> None:
    del host_namespace
    keep_file(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    with model_server("loaded") as (port, asked):
        keep_file(
            paths.config_file(),
            f'[strata]\nport = {port}\n[model]\nbase_url = "{address.format(port)}"\n',
        )
        done = ask_program(HERE, "doctor", "--quick")

    assert said_of(done, "Strata server") == ["ok   Strata server (loaded)"]
    assert [path.removeprefix("/v1") for path in asked] == ["/models"]


def test_a_key_file_that_setup_refuses_is_told_with_the_reason(host_namespace: None) -> None:
    del host_namespace
    file = keep_file(paths.strata_key_file(), "STRATA_API_KEY=a-key\n")
    file.chmod(0o644)

    [line] = said_of(ask_program(HERE, "doctor", "--quick", "--no-service"), "Strata API key")

    assert line.startswith(f"FAIL Strata API key ({file} must be private (chmod 600))")
    assert "setup" not in line


def test_a_proposed_command_names_one_file_whatever_the_folder_is_called(
    host_namespace: None,
) -> None:
    del host_namespace
    folder = Path.home() / "my data; x"
    runner = keep_file(folder / "sing" / "audiocpp" / "audiocpp_cli", b"")
    runner.chmod(0o600)
    broken = keep_file(folder / "host-rs" / "jarvis-engine", b"#!/bin/sh\nexit 1\n")
    broken.chmod(0o700)
    keep_file(folder / "host-rs" / "Cargo.toml", b"")
    keep_file(
        paths.config_file(),
        f'data_dir = "{folder}"\n[webchat]\nengine_program = "{broken}"\n',
    )

    done = ask_program(HERE, "doctor", "--quick", "--no-service")

    [line] = said_of(done, "executable ")
    assert line.endswith(f"-> chmod +x '{runner}'")
    [line] = said_of(done, "engine for Jarvis Web")
    host = folder / "host-rs"
    assert line.endswith(f"--manifest-path '{host}/Cargo.toml' --target-dir '{host}/target'")


@pytest.mark.parametrize("ended", [signal.SIGTERM, signal.SIGHUP, None])
def test_what_it_started_ends_with_it(
    state: Path,
    environment: Path,
    stub_program: Callable[..., Path],
    ended: signal.Signals | None,
) -> None:
    """Also what a program had started that was stopped at its limit."""
    keep_file(paths.config_file(), "[audio]\nlisten_when_locked = false\n")
    noted = state / "sleeps"
    stub_program("omarchy-shell", script=f'/bin/sleep 60 &\necho $! >"{noted}"\nwait')
    doctor = subprocess.Popen(
        [NAMED, "command", environment, "doctor", "--quick"], stdout=subprocess.PIPE, text=True
    )
    until = time.monotonic() + 10
    while not (noted.exists() and noted.read_text(encoding="utf-8")):
        assert time.monotonic() < until
        time.sleep(0.02)
    if ended is not None:
        doctor.send_signal(ended)

    said, _ = doctor.communicate(timeout=20)

    assert doctor.returncode == (1 if ended is None else -ended)
    assert bool(said) is (ended is None)  # half an answer would be a wrong one
    process = Path("/proc") / noted.read_text(encoding="utf-8").strip()
    while process.exists():  # whoever takes a process that ended over asks for it soon
        assert time.monotonic() < until, "it still runs"
        time.sleep(0.02)


def test_a_program_that_hangs_costs_its_limit_and_no_more(
    state: Path, environment: Path, stub_program: Callable[..., Path]
) -> None:
    keep_file(
        paths.config_file(),
        f'data_dir = "{state}"\n[audio]\nlisten_when_locked = false\nsource = "mic"\n',
    )
    hangs = 'trap "" TERM\nwhile :; do read -r -t 1 _ < /dev/zero; done'
    for program in ("omarchy-shell", "pw-dump", "systemctl", "voxtype"):
        stub_program(program, script=hangs.replace("read -r -t 1 _ < /dev/zero", "/bin/sleep 1"))
    began = time.monotonic()

    done = ask_program(environment, "doctor", "--quick")

    assert time.monotonic() - began < 14  # the longest limit is Voxtype's 10 s
    assert said_of(done, "lock screen")[0].startswith("FAIL")
    assert said_of(done, "audio.source mic")[0].startswith("FAIL")


def _node(serial: int, kind: str, name: str) -> dict[str, object]:
    props = {"media.class": kind, "node.name": name, "object.serial": serial}
    return {"id": serial - 100, "type": "PipeWire:Interface:Node", "info": {"props": props}}


GRAPH = [
    _node(110, "Audio/Source", "alsa_input.usb-Example_Mic-00.analog-stereo"),
    _node(111, "Audio/Source/Virtual", "effect_input.denoise"),
    _node(112, "Audio/Sink", "alsa_output.pci-0000_00_1f.3.analog-stereo"),
    _node(113, "Stream/Output/Audio", "Discord"),
    {"id": 14, "type": "PipeWire:Interface:Link", "info": None},
]


@pytest.mark.parametrize(
    ("source", "told"),
    [
        ("alsa_input.usb-Example_Mic-00.analog-stereo", "ok"),
        ("110", "ok"),  # its serial
        ("effect_input.denoise", "ok"),  # a virtual one
        ("alsa_input.usb-Typo_Mic-00.analog-stereo", "FAIL"),
        ("alsa_input.usb-Example", "FAIL"),  # only a part of a name
        ("alsa_output.pci-0000_00_1f.3.analog-stereo", "FAIL"),  # a speaker
        ("112", "FAIL"),
        ("Discord", "FAIL"),  # what an app plays
    ],
)
def test_a_microphone_in_the_settings_is_told_from_everything_else_that_sounds(
    state: Path, environment: Path, stub_program: Callable[..., Path], source: str, told: str
) -> None:
    keep_file(
        paths.config_file(), f'data_dir = "{state}"\n[audio]\nsource = {json.dumps(source)}\n'
    )
    stub_program("pw-dump", script=f"echo {shlex.quote(json.dumps(GRAPH))}")

    done = ask_program(environment, "doctor", "--quick")

    (line,) = said_of(done, f"audio.source {source}")
    assert line.split()[0] == told


@pytest.mark.parametrize("asks", [True, False])
def test_a_model_server_left_running_beside_a_remote_one_is_told_when_services_are_asked(
    state: Path, environment: Path, units: Units, asks: bool
) -> None:
    del state
    units("inactive", "active")
    keep_file(
        paths.config_file(),
        '[strata]\nmode = "remote"\nurl = "http://127.0.0.1:9009"\nallow_plain_http = true\n',
    )

    done = ask_program(environment, "doctor", "--quick", *([] if asks else ["--no-service"]))

    assert bool(said_of(done, "jarvis-strata.service still runs")) is asks


@pytest.mark.parametrize("answers", [True, False])
def test_it_says_when_the_speech_process_does_not_answer(
    state: Path, environment: Path, units: Units, answers: bool
) -> None:
    units("active", "inactive")
    keep_file(paths.config_file(), f'data_dir = "{state}"\n')
    speech = contract.doctor()["speech"]
    asked: list[bytes] = []
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "speech.sock"))
        door.listen()
        door.settimeout(15)

        def serve() -> None:
            line, _ = door.accept()
            with line:
                asked.append(line.recv(100_000))
                hello = {"hello": speech["name"], "version": speech["version"]}
                line.sendall(json.dumps(hello).encode() + b"\n" if answers else b"")

        served = threading.Thread(target=serve)
        served.start()
        done = ask_program(environment, "doctor", "--quick")
        served.join()

    [line] = [line for line in said_of(done, "speech process") if "unit" not in line]
    assert line[:4] == ("ok  " if answers else "FAIL")
    if not answers:
        assert line.endswith(
            "-> systemctl --user restart jarvis-speech.service, then jarvisctl logs"
        )
    [hello] = asked  # nothing but the hello: no voice and no model is loaded
    assert hello.count(b"\n") == 1
    assert json.loads(hello)["as"] == "tool"


def test_the_versions_it_asks_for_are_the_ones_the_programs_have() -> None:
    sources = {
        "jarvis-ctl": "host-rs/ctl/src/main.rs",
        "jarvis-web": "host-rs/web/src/link.rs",
        "jarvis-engine": "cli-rs/process/src/messages.rs",
        "jarvis-tools": "host-rs/tools/src/lib.rs",
    }
    for name, protocol in contract.doctor()["programs"].items():
        source = (ROOT / sources[name]).read_text(encoding="utf-8")
        assert re.search(rf"const (PROTOCOL|VERSION): u\d+ = {protocol};", source), name


@pytest.mark.usefixtures("state")
def test_only_so_many_guides_that_are_left_out_are_named(environment: Path) -> None:
    most = contract.doctor()["most_skipped"]
    keep_file(paths.config_file(), "")
    folder = paths.config_file().parent / "skills"
    for number in range(most + 5):
        keep_file(folder / f"Bad{number}.md", "---\ndescription: d\n---\n# S\n").chmod(0o600)
    folder.chmod(0o700)

    done = ask_program(environment, "doctor", "--no-service", "--quick")

    assert len(said_of(done, "lowercase letters")) == most
    [more] = said_of(done, "more skill files")
    assert more == "note 5 more skill files left out"


def test_the_backend_is_told_that_its_strata_is_behind(state: Path, environment: Path) -> None:
    feed = {
        "ok": True,
        "engine": {
            "installed": {"version": "0.1.66"},
            "offered": {"version": "0.1.69"},
            "status": "available",
        },
        "control": {"installed": "0.1.70", "offered": "0.1.70", "status": "current"},
    }
    strata = keep_file(state / "home/terminal/current/bin/strata", "")
    asked = state / "asked"
    strata.write_text(
        f"#!/bin/sh\necho \"$*\" >>{asked}\ncat <<'END'\n{json.dumps(feed)}\nEND\n",
        encoding="utf-8",
    )
    strata.chmod(0o700)
    keep_file(state / "parts/strata/components/control/active.json", '{"folder": "0.1.70"}')
    keep_file(
        paths.config_file(),
        f'[strata]\nmode = "backend"\nhome = "{state / "home"}"\n'
        f'components_parent = "{state / "parts"}"\n',
    )

    done = ask_program(environment, "doctor")

    [line] = said_of(done, "Strata is out of date")
    assert line.startswith("note warning: ")
    assert "engine 0.1.66 → 0.1.69, Control 0.1.70" in line
    assert asked.read_text(encoding="utf-8") == "update --check --json\n"

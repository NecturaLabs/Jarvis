"""The settings commands of `jarvisctl` in Rust: they say, save and ask for what Python does.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import re
import shutil
import socket
import struct
import subprocess
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast

import pytest
from ctl_cases import (
    NAMED,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    same_answer,
    state,
)
from kept_tools import PROGRAM as TOOLS
from recorded_answers import recorded

from jarvis import config, config_migrate, contract, offers, paths
from jarvis_host import toolprogram
from jarvis_host.cli import start

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from recorded_answers import Recorded

__all__ = ["environment", "pytestmark", "recorded", "state"]

OWN = """\
# My own notes, which stay.
schema_version = 4

[model]
model = "jarvis"   # beside a value

[audio]
# The voice of the house.
voice = "kokoro:bf_emma"  # Emma
transcribe_languages = [
  "en",  # first
  "he",
]
speech_speed = 1.5
listen_to_pc = false

[audio.rvc]
directory = "/voices"

[audio.rvc.voices.narrator]
model = "/voices/narrator.pth"
base = "kokoro:bm_george"
about = "deep"

[audio.rvc.voices.emma]
model = "/voices/emma.pth"
base = "/voices/piper.onnx"
gender = "female"

[audio.bluetts.voices.dana]
file = "/voices/dana.json"

[audio.pockettts.voices.ron]
file = "/voices/ron.npz"
gender = "male"
accent = "Scottish"
about = "calm"

[boundaries.classes]
weather = "deny"   # not needed
# The end.
"""
OLD = """\
schema_version = 1
# Kept from before.
[model]
max_tokens = 5
[audio]
heard_cue = false
[boundaries.classes]
sing = "confirm"
"""
CONFIG = "config/config.toml"
# What is done with one command: the words it is asked with.
CHANGES: list[list[str]] = [
    ["speed", "1.2"],
    ["speed", "1"],
    ["speed", "0.75", "--agent"],
    ["voice", "heart"],
    ["voice", "Male"],
    ["voice", "kokoro:bf_emma", "--agent"],
    ["voice", "noa"],
    ["voice", "bluetts:adam"],
    ["voice", "af_bella*2+am_onyx+bf_lily*0.5"],
    ["language", "add", "fr"],
    ["language", "add", "pt-BR", "--agent"],
    ["language", "add", "xx"],
    ["language", "add"],
    ["language", "add", "xx", "--agent"],
    ["language", "remove", "en"],
    ["language", "remove", "he", "--agent"],
    ["language", "remove", "haw"],
    ["tools", "weather", "on"],
    ["tools", "weather", "off"],
    ["tools", "web_search", "off"],
    ["tools", "web_search", "default"],
    ["tools", "web_search"],
    ["tools", "web_search", "--agent"],
    ["tools", "weather", "on", "--agent"],
    ["tools", "weather", "off", "--agent"],
    ["tools", "sing", "off", "--agent"],
    ["tools", "no_such_tool", "off"],
    ["tools", "it's", "on", "--agent"],
    ["tools", "spotify_play", "off"],
    ["tools", "no_action", "off"],
    ["pc-audio", "on"],
    ["pc-audio", "off", "--agent"],
    ["pc-audio", "--apps", "firefox, Discord"],
    ["pc-audio", "on", "--all-output"],
    ["pc-audio", "--authority", "on"],
    ["pc-audio", "on", "--apps=mpv", "--authority=on", "--agent"],
    ["pc-audio", "--authority", "off"],
    ["wake", "azure"],
    ["wake", "azure", "--model", "~/words/../hey.table"],
    ["wake", "livekit", "--words", "hey_jarvis.onnx, yo_jarvis", "--agent"],
    ["wake", "--words", "yo_jarvis"],
]


class Left(NamedTuple):
    """What a command says and leaves, without the times of the call itself."""

    code: int
    out: str
    err: str
    files: dict[str, tuple[object, int]]
    asked: list[str]
    told: list[str]


class Two:
    """Runs a command through each side from the same start, and looks at what each leaves."""

    def __init__(
        self,
        environment: Path,
        tmp_path: Path,
        stub: Callable[..., Path],
        capfd: pytest.CaptureFixture[str],
        recorded: Recorded,
    ) -> None:
        super().__init__()
        self.capfd = capfd
        self.recorded = recorded
        self.environment = environment
        self.kept = tmp_path / "before"
        self.stub = stub
        self.calls = tmp_path / "calls"
        self.home = {"config": paths.config_dir(), "state": paths.state_dir()}
        self.told: list[str] = []
        self.units("inactive", "inactive")

    def units(self, voice: str, model: str, restart: str = "exit 0") -> None:
        """Say how systemd's units are, and what a restart does. Each call is written down."""
        script = (
            f'echo "$*" >> "{self.calls}"\ncase "$*" in\n'
            f"*is-active*jarvis.service) echo {voice};;\n"
            f"*is-active*jarvis-strata.service) echo {model};;\n*restart*) {restart};;\nesac\n"
        )
        # The isolation of the tests lets no Python program start one of that name.
        self.stub("systemctl", script=script)
        self.stand_in = self.stub("stand-in-for-systemctl", script=script)

    def keep(self) -> None:
        """Take what there is now as the start of each run."""
        shutil.rmtree(self.kept, ignore_errors=True)
        for name, folder in self.home.items():
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copytree(folder, self.kept / name, symlinks=True)

    def _again(self) -> None:
        for name, folder in self.home.items():
            shutil.rmtree(folder)
            shutil.copytree(self.kept / name, folder, symlinks=True)
        self.calls.unlink(missing_ok=True)
        self.told.clear()

    def files(self) -> dict[str, tuple[object, int]]:
        found: dict[str, tuple[object, int]] = {}
        for kind, folder in self.home.items():
            for path in sorted(folder.rglob("*")):
                name = f"{kind}/{path.relative_to(folder)}"
                if name.endswith(".lock") or path.is_dir():
                    continue
                text = path.read_text(encoding="utf-8")
                shown: object = text
                if path.name == "audit.jsonl":
                    shown = [json.loads(line) for line in text.splitlines()]
                    for event in shown:
                        assert next(iter(event)) == "ts"
                        del event["ts"]
                elif path.suffix == ".json":
                    shown = json.loads(text)
                found[name] = (shown, path.stat().st_mode & 0o777)
        return found

    def _left(self, code: int, out: str, err: str) -> Left:
        asked = self.calls.read_text().splitlines() if self.calls.exists() else []
        return Left(code, out, err, self.files(), asked, [*self.told])

    def program(self, *words: str, **env: str) -> Left:
        self._again()
        done = ask_program(self.environment, *words, **env)
        return self._left(done.returncode, done.stdout, done.stderr)

    def python(self, *words: str) -> Left:
        self._again()
        self.capfd.readouterr()
        run = cast("Callable[..., object]", subprocess.run)

        def with_stand_in(args: list[str], **how: object) -> object:
            known = args[0] == "systemctl"
            return run([str(self.stand_in), *args[1:]] if known else args, **how)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(subprocess, "run", with_stand_in)
            # As in a process of its own: it said nothing before, and no one but it has the log.
            patch.setattr(config_migrate, "_WARNED", set[str]())
            patch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())
            code = start.main(words)
        said = self.capfd.readouterr()
        return self._left(code, said.out, said.err)


@pytest.fixture
def two(
    environment: Path,
    state: Path,
    stub_program: Callable[..., Path],
    capfd: pytest.CaptureFixture[str],
    recorded: Recorded,
) -> Two:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    wake = config.Config().data_dir / "wake"
    for name in ("hey_jarvis", "other"):
        keep_file(wake / f"{name}.onnx", "")
    assert state
    return Two(environment, environment.parents[1], stub_program, capfd, recorded)


@contextlib.contextmanager
def _service(two: Two, reply: bytes) -> Generator[None]:
    """The voice service, as far as its control socket: it answers every word with `reply`."""
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    asking, _ = door.accept()
                    with asking:
                        two.told.append(json.loads(asking.recv(4096))["command"])
                        asking.sendall(reply)

        served = threading.Thread(target=serve, daemon=True)
        served.start()
        try:
            yield
        finally:
            door.shutdown(socket.SHUT_RDWR)
            served.join(5)


def _read(left: Left) -> Left:
    """The same with what the settings file says in place of how it is written.

    Python also writes the defaults into each voice of the user's own. The program leaves them out.
    """
    files = dict(left.files)
    if CONFIG in files:
        text, mode = files[CONFIG]
        said = config.parse(str(text), paths.config_file())
        files[CONFIG] = (said.model_dump(exclude_defaults=True), mode)
    return left._replace(files=files)


def _same(two: Two, *words: str, settle: Callable[[Left], Left] | None = None) -> Left:
    rust = two.program(*words)
    assert rust.code != 7, words  # the stand-in for Python was not asked
    settle = settle or (lambda left: left)

    def python() -> Left:
        left = two.python(*words)
        return settle(_read(_said_once(left) if words[0] == "tools" else left))

    two.recorded.same(settle(_read(rust)), python)
    return rust


@pytest.mark.parametrize("words", CHANGES, ids=" ".join)
@pytest.mark.parametrize("before", ["", OWN, OLD], ids=["new", "own", "old"])
def test_a_change_says_saves_and_asks_for_what_python_does(
    two: Two, before: str, words: list[str]
) -> None:
    if before:
        keep_file(paths.config_file(), before)
    keep_file(paths.state_dir() / "mutes.json", '{"version": 1, "mic": true, "pc": true}')
    two.keep()
    two.units("active", "inactive")

    left = _same(two, *words)

    if "--agent" in words:
        assert json.loads(left.out)["exit"] == left.code
        assert left.out.count("\n") == 1
    if before == OWN:
        text = str(left.files[CONFIG][0])
        gone = [line for line in OWN.splitlines() if line not in text.splitlines()]
        assert len(gone) <= 4, gone  # the lines of the one key
        assert not [line for line in gone if line.startswith(("#", "["))]
    assert not any("jarvis-strata" in call and "is-active" not in call for call in left.asked)


@pytest.mark.parametrize(
    "words",
    [
        ["voice"],
        ["voice", "--agent"],
        ["language"],
        ["language", "list"],
        ["language", "list", "en", "--agent"],
        ["language", "--agent"],
    ],
    ids=" ".join,
)
@pytest.mark.parametrize(
    ("find", "put"),
    [
        ("", ""),
        ('voice = "kokoro:bf_emma"', 'voice = "rvc:emma"'),
        ('voice = "kokoro:bf_emma"', 'voice = "kokoro:af_sky*0.6+am_puck*0.4"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "parakeet"\ntranscribe_model = "a-v3"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "parakeet"\ntranscribe_model = "a-v2"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "parakeet"\ntranscribe_model = "x"'),
        (
            'voice = "kokoro:bf_emma"',
            'transcribe_engine = "gguf"\ntranscribe_model = "/m/Qwen3-ASR-1.gguf"',
        ),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "gguf"\ntranscribe_model = "own.gguf"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "sensevoice"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "moonshine"\ntranscribe_model = "base"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_engine = "moonshine"\ntranscribe_model = "x"'),
        ('voice = "kokoro:bf_emma"', 'transcribe_model = "/m/ggml-small.en.bin"'),
        ('voice = "kokoro:bf_emma"', 'speech_server = "http://127.0.0.1:9"'),
    ],
)
def test_what_there_is_to_choose_from_is_listed_as_in_python(
    two: Two, find: str, put: str, words: list[str]
) -> None:
    keep_file(paths.config_file(), OWN.replace(find, put) if find else OWN)
    two.keep()

    left = _same(two, *words)

    assert left.asked == left.told == []
    assert left.files == two.files()


@pytest.mark.parametrize("kind", ["gigaam", "sensevoice", "other", ""])
def test_a_model_that_only_its_file_tells_of_is_read(
    environment: Path, two: Two, tmp_path: Path, recorded: Recorded, kind: str
) -> None:
    del two
    model = tmp_path / "own.gguf"
    if kind:
        key = b"general.architecture"
        model.write_bytes(
            b"GGUF"
            + struct.pack("<IQQ", 3, 0, 1)
            + struct.pack("<Q", len(key))
            + key
            + struct.pack("<IQ", 8, len(kind))
            + kind.encode()
        )
    keep_file(
        paths.config_file(),
        f'[audio]\ntranscribe_engine = "gguf"\ntranscribe_model = "{model}"\n',
    )

    for words in (["language"], ["language", "--agent"], ["language", "add", "xx"]):
        same_answer(environment, recorded, *words)


@pytest.mark.parametrize(
    "reply",
    [
        b'{"ok": true}\n',
        b'{"ok": false, "error": "no such voice"}\n',
        b'{"ok": false}\n',
        b'{"ok": 1, "error": ["odd", null]}\n',
        b"[]\n",
        b"nonsense\n",
    ],
)
@pytest.mark.parametrize(
    "words",
    [["speed", "1.2"], ["voice", "heart", "--agent"], ["pc-audio", "on"], ["pc-audio", "off"]],
    ids=" ".join,
)
def test_the_running_service_takes_the_change_or_says_why_not(
    two: Two, words: list[str], reply: bytes
) -> None:
    two.keep()
    with _service(two, reply):
        left = _same(two, *words)

    assert left.told
    assert left.code == int(reply != b'{"ok": true}\n')
    assert not any("restart" in call for call in left.asked)


@pytest.mark.parametrize("words", [["pc-audio", "off"], ["speed", "2", "--agent"]], ids=" ".join)
def test_a_running_service_that_has_no_room_was_not_told(two: Two, words: list[str]) -> None:
    """The user must not read "off" while a service still listens."""
    two.keep()
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    place = str(paths.runtime_dir() / "control.sock")
    with socket.socket(socket.AF_UNIX) as door, contextlib.ExitStack() as waiting:
        door.bind(place)
        door.listen(0)
        for _ in range(3):
            one = waiting.enter_context(socket.socket(socket.AF_UNIX))
            one.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                one.connect(place)
        left = two.program(*words)

    assert left.code == 1
    assert "saved, but the voice service could not apply it" in left.out + left.err


@pytest.mark.parametrize(
    "words",
    [["tools", "sing", "off"], ["language", "add", "fr", "--agent"], ["wake", "azure", "--agent"]],
    ids=" ".join,
)
@pytest.mark.parametrize("model", ["active", "inactive"])
def test_only_a_running_service_is_restarted_and_never_the_model(
    two: Two, words: list[str], model: str
) -> None:
    two.keep()
    for voice in ("inactive", "failed"):
        two.units(voice, model)
        assert _same(two, *words).asked == ["--user is-active jarvis.service"]

    two.units("active", model)
    left = _same(two, *words)
    alone = [] if model == "active" else ["--job-mode=ignore-requirements"]
    assert left.asked[-1] == " ".join(["--user restart jarvis.service", *alone])

    two.units("active", model, restart="echo done; echo it broke >&2; exit 3")
    left = _same(two, *words)
    assert left.code == 1
    assert "it broke" in left.out + left.err


@pytest.mark.parametrize(
    "words",
    [
        ["speed", "9"],
        ["speed", "fast"],
        ["speed", "nan"],
        ["speed", "1", "2"],
        ["tools", "weather", "ask"],
        ["pc-audio", "--apps", "a,,b"],
        ["pc-audio", "--apps", "a", "--all-output"],
        ["pc-audio", "--all-output", "--apps=a"],
        ["wake", "--words", ""],
        ["wake", "--words", "a b"],
        ["wake", "--words", "a,a"],
        ["wake", "whisper"],
        ["language", "add", "\u05e2"],
    ],
    ids=ascii,
)
def test_what_is_wrong_is_refused_with_nothing_done(two: Two, words: list[str]) -> None:
    keep_file(paths.config_file(), OWN)
    two.keep()

    left = two.program(*words)

    assert (left.code, left.asked) == (2, [])
    assert left.files == {CONFIG: (OWN, 0o600)}


def test_a_file_that_is_wrong_is_refused(two: Two) -> None:
    keep_file(paths.config_file(), "[audio]\nspeech_speed = 9\n")
    two.keep()

    for words in CHANGES:
        assert two.program(*words).code == 2, words


@pytest.mark.parametrize(
    "words", [["pc-audio", "on"], ["pc-audio", "--authority", "on"]], ids=" ".join
)
def test_a_private_file_that_is_not_as_written_does_not_stop_a_change(
    two: Two, words: list[str]
) -> None:
    name = "mutes.json" if words[-2] == "pc-audio" else "pc-audio-authority.json"
    keep_file(paths.state_dir() / name, '{"version": 2}')
    two.keep()

    left = two.program(*words)

    assert left.code == 0
    assert CONFIG in left.files or "--authority" in words


def test_a_file_that_somebody_holds_is_not_changed(
    two: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl  # ruff: ignore[import-outside-top-level] - only here

    keep_file(paths.config_file(), OWN)
    two.keep()
    monkeypatch.setattr(two, "_again", lambda: None)  # it would delete the file of the lock
    with config.lock_file().open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rust = two.program("speed", "2")
        two.recorded.same(rust, lambda: two.python("speed", "2"))

    assert "stayed locked" in rust.err
    assert paths.config_file().read_text() == OWN


def test_a_file_that_cannot_be_written_is_said(two: Two) -> None:
    keep_file(paths.config_file(), OWN)
    paths.config_dir().joinpath(".config.toml.lock").mkdir()
    two.keep()

    left = two.program("speed", "2", "--agent")

    assert left.code == 1
    assert "was not saved" in json.loads(left.out)["errors"][0]
    assert paths.config_file().read_text() == OWN


@pytest.mark.parametrize("other", ["the program", "Python"])
def test_commands_at_the_same_moment_lose_nothing(
    environment: Path, two: Two, tmp_path: Path, other: str
) -> None:
    """Python may be at it as well, for as long as the web chat and the voice service are Python."""
    keep_file(paths.config_file(), OWN)
    assert two
    codes = ["fr", "es", "de", "it", "pl", "nl"]
    commands = [
        *(["language", "add", code] for code in codes),
        ["tools", "sing", "off"],
        ["tools", "web_read", "off"],
        ["tools", "weather", "on"],
        ["wake", "--words", "yo_jarvis"],
    ]
    own = [NAMED, "command", str(environment)]
    python = tmp_path / "speed.py"
    python.write_text("from jarvis_host.cli.start import main\nmain(['speed', '2'])\n")

    def run(words: list[str]) -> int:
        return subprocess.run(words, check=False, capture_output=True, timeout=50).returncode

    from sys import executable  # ruff: ignore[import-outside-top-level] - only here

    last = [executable, str(python)] if other == "Python" else [*own, "speed", "2"]
    with ThreadPoolExecutor(8) as at_once:
        done = list(at_once.map(run, [last, *([*own, *words] for words in commands)]))

    assert done == [0] * len(done)
    audio = config.load().audio
    assert audio.transcribe_languages[:2] == ["en", "he"]
    assert sorted(audio.transcribe_languages[2:]) == sorted(codes)
    assert (audio.speech_speed, audio.wake_words) == (2, ["yo_jarvis"])
    assert config.load().boundaries.classes == {"sing": "deny", "web_read": "deny"}
    text = paths.config_file().read_text()
    for note in ("# My own notes, which stay.", "# beside a value", "# The voice of the house."):
        assert note in text


def test_a_sandbox_changes_only_its_own_settings(two: Two) -> None:
    keep_file(paths.config_file(), OWN)
    (paths.state_dir() / "profile").write_text("sandbox")
    two.keep()

    assert two.program("speed", "2").code == 0

    assert paths.config_file().read_text() == OWN
    own = paths.config_dir() / "sandbox" / "config.toml"
    assert tomllib.loads(own.read_text())["audio"] == {"speech_speed": 2.0}


def _own_folder(chance: random.Random) -> Path:
    """Make up what lies where Jarvis's own folder is to be."""
    folder = Path.home() / "Documents" / "Jarvis"
    match chance.choice(["missing", "there", "link", "open to all", "a file"]):
        case "there":
            folder.mkdir(parents=True, mode=0o700)
        case "link":
            folder.parent.mkdir()
            (Path.home() / "elsewhere").mkdir()
            folder.symlink_to(Path.home() / "elsewhere")
        case "open to all":
            folder.mkdir(parents=True)
            folder.chmod(0o777)
        case "a file":
            folder.parent.mkdir()
            folder.write_text("")
        case _:
            pass
    return folder


def _tools_there(chance: random.Random, two: Two) -> str:
    """Make up what there is on a PC for the tools, and return a settings file for it."""
    home = Path.home()
    if chance.random() < 0.5:
        two.stub("agent-browser")
    run = home / "run.json"
    run.write_text(json.dumps({"model_name": chance.choice(["a-coder-7B-Q4_K_M", "x" * 80])}))
    if chance.random() < 0.5:
        skill = paths.config_dir() / "skills" / "bread"
        skill.mkdir(parents=True, mode=0o700)
        keep_file(skill / "SKILL.md", "---\nname: bread\ndescription: How to bake.\n---\nBake.\n")
    folder = _own_folder(chance)
    for name in ("voxtype.toml", "strata-profile.json"):
        if chance.random() < 0.3:
            kept = chance.choice([home / "kept.toml", home / "a.token", paths.state_dir() / name])
            keep_file(kept, "{}")
            (paths.config_dir() / name).symlink_to(kept)
    if chance.random() < 0.2:
        (paths.state_dir() / "profile").write_text("sandbox")

    def some(*lines: str) -> list[str]:
        return [line for line in lines if chance.random() < 0.5]

    limits = [f"browser = {chance.choice(['true', 'false'])}", 'tools = "routed"']
    limits += ["tool_text_chars = 3000", "reply_tokens = 300", 'thinking_max = "none"']
    names = ["weather", "sing", "run_command", "spotify_play", "set_voice", "use_tools", "gone"]
    sections = {
        "audio": some(
            "listen_to_pc = true",
            chance.choice(['pc_audio_apps = ["mpv"]', 'pc_audio_apps = ["mpv", "discord", "a"]']),
            'voice = "kokoro:bf_emma"',
        ),
        "strata": chance.choice(
            [
                [f'coding_run_config = "{run}"'],
                ['mode = "remote"', 'url = "https://192.168.1.9:8080"'],
                [],
            ]
        ),
        "agent": some(*limits),
        "chat": some(*limits),
        "apps": some("installed = false", "programs = {}"),
        "shell": some("enabled = true"),
        "spotify": some(f'client_id = "{"0a" * 16}"', "playlist_changes = false", "queue_max = 7"),
        "coding.shell": some("enabled = false", "timeout_s = 12.5", "max_background = 0"),
        "coding.chat": some("auto = false", "reply_tokens = 900", "tool_text_chars = 900"),
        "coding.voice": some("auto = false"),
        "files": some(
            chance.choice(['deny = ["*.toml"]', 'deny = ["~/kept*", "/[a]b"]', 'deny = ["conf*"]']),
            f'read_roots = ["{folder}"]\nwrite_roots = ["~/Documents/Jarvis"]',
            chance.choice(['workspace = "~/Own"', f'workspace = "{home}/a b/c"']),
        ),
        "privacy": some("transcripts = false"),
        "format": some('thousands_separator = ","'),
        "tools": some('processes = "python"'),
        "boundaries.classes": [
            f'{name} = "{chance.choice(["deny", "safe"])}"' for name in names if some(name)
        ],
    }
    return "\n".join(line for name, lines in sections.items() for line in (f"[{name}]", *lines, ""))


def _said_once(left: Left) -> Left:
    """The same without the log of Python's readers, which say a thing each time they meet it."""

    def once(lines: list[str]) -> list[str]:
        return [line for line in dict.fromkeys(lines) if "left out" not in line]

    out = left.out
    if out.startswith("{"):
        said = json.loads(out)
        if errors := once(said.pop("errors", [])):
            said["errors"] = errors
        out = json.dumps(said, ensure_ascii=False) + "\n"
    return left._replace(out=out, err="".join(f"{line}\n" for line in once(left.err.splitlines())))


OF_OMARCHY = "os_skill"  # reads the guides of Omarchy, so it is listed only where they are


def _anywhere(left: Left) -> Left:
    """The same list of tools as a PC without Omarchy has it."""
    if not left.out.startswith("{"):
        lines = left.out.splitlines(keepends=True)
        return left._replace(out="".join(x for x in lines if x.split()[:1] != [OF_OMARCHY]))
    said = json.loads(left.out)
    said["tools"] = [tool for tool in said["tools"] if tool["name"] != OF_OMARCHY]
    return left._replace(out=json.dumps(said, ensure_ascii=False) + "\n")


def _undescribed(left: Left) -> Left:
    """The same without what each is for."""
    left = _anywhere(left)
    if not left.out.startswith("{"):
        lines = [re.sub(r"^(\S+ +\S+ ) .*", r"\1", line) for line in left.out.splitlines()]
        return left._replace(out="\n".join(lines))
    said = json.loads(left.out)
    for tool in said["tools"]:
        del tool["description"]
    said["tools"] = [" ".join(map(str, tool.values())) for tool in said["tools"]]
    return left._replace(out=json.dumps(said))


@pytest.mark.parametrize("seed", range(20))
def test_every_tool_is_listed_and_switched_as_in_python(
    two: Two, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    if not TOOLS:
        pytest.skip("needs the program that lists the guides for Python (JARVIS_TOOLS_PROGRAM)")
    monkeypatch.setattr(toolprogram, "BUILT", Path(TOOLS))
    chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up setups, the same each time
    text = _tools_there(chance, two)
    keep_file(paths.config_file(), text)
    if (paths.state_dir() / "profile").exists():
        (paths.config_dir() / "sandbox").mkdir(exist_ok=True)
        keep_file(paths.config_dir() / "sandbox" / "config.toml", text)
    two.keep()

    settle = _undescribed if seed else _anywhere  # what each is for is recorded once
    agent = _same(two, "tools", "--agent", settle=settle)
    people = _same(two, "tools", settle=settle)
    listed = [tool["name"] for tool in json.loads(agent.out)["tools"]]
    assert [line.split()[0] for line in people.out.splitlines()[:-1]] == listed
    assert set(listed) <= set(offers.RULES) - offers.ALWAYS
    there = Path(contract.SKILLS["omarchy"]["root"]).is_dir()
    assert OF_OMARCHY not in listed or there
    listed = [name for name in listed if name != OF_OMARCHY]
    name = chance.choice([*listed, "run_command", "web_fetch"])
    left = _same(two, "tools", name, chance.choice(["on", "off", "default"]), "--agent")
    assert left.code == (0 if name in listed else 2), text


def made_up_file(chance: random.Random) -> tuple[str, list[str]]:
    """A file as somebody might have written it, and a change to make in it."""
    audio = [
        'voice = "kokoro:bf_emma"',
        "voice = 'kokoro:af_heart' # the usual one, written out",
        "speech_speed = 1",
        "speech_speed = 2.50 # fast",
        'transcribe_languages = ["en", "he"]',
        "transcribe_languages = [\n  'de', # home\n  \"en\"\n]",
        'wake_words = ["yo_jarvis"]',
        "wake_thresholds = {yo_jarvis = 0.7}",
        "wake_threshold = 0.55",
        "listen_to_pc = true",
        'pc_audio_apps = ["mpv", "discord"]',
        'azure_keyword_model = "/a b/c.table"',
    ]
    picked: dict[str, str] = {}
    for line in chance.sample(audio, chance.randint(0, 6)):
        picked.setdefault(line.split(" =")[0], line)
    form = chance.choice(["section", "dotted", "none"])
    lines = [f"# {chance.random()}"] if chance.random() < 0.5 else []
    if chance.random() < 0.6:
        lines.append(f"schema_version = {config.SCHEMA_VERSION}")
    if form == "dotted":
        lines += [f"audio.{line}" for line in picked.values()]
    rest = ["", "[chat]", "max_steps = 9  # few", ""] if chance.random() < 0.5 else [""]
    if form == "section":
        said = [
            part for line in picked.values() for part in ("", "# why", line)[chance.randint(0, 2) :]
        ]
        rest += ["[ audio ]" if chance.random() < 0.2 else "[audio]", *said]
    if chance.random() < 0.5:
        rest += chance.choice(
            [
                ["[boundaries]", 'classes = {weather = "deny", sing = "safe"}'],
                ["[boundaries.classes]", "# none", 'sing = "deny"  # not here', "", "# end"],
                ["[boundaries]", "[boundaries.classes]"],
            ]
        )
    text = "\n".join([*lines, *rest]) + chance.choice(["\n", "", "\n\n"])
    if chance.random() < 0.15:
        text = text.replace("\n", "\r\n")
    change = chance.choice(
        [
            ["speed", chance.choice(["1", "1.0", "2.5", "0.5", "1.35"])],
            ["voice", chance.choice(["heart", "emma", "noa", "male", "af_sky+am_puck"])],
            ["language", chance.choice(["add", "remove"]), chance.choice(["en", "he", "de", "fr"])],
            ["tools", chance.choice(["weather", "sing"]), chance.choice(["on", "off"])],
            ["pc-audio", chance.choice(["on", "off"])],
            ["pc-audio", chance.choice(["--all-output", "--apps=discord", "--apps=a,b"])],
            ["wake", "--words", chance.choice(["hey_jarvis", "yo_jarvis,hey_jarvis"])],
        ]
    )
    return text, change


@pytest.mark.parametrize("seed", range(40))
def test_a_made_up_file_becomes_what_it_does_in_python(two: Two, seed: int) -> None:
    """The program may leave more of a file as it was; what the file says is the same."""
    text, words = made_up_file(random.Random(seed))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up files, the same each time
    paths.config_file().write_bytes(text.encode())
    paths.config_file().chmod(0o600)
    two.keep()

    rust = two.program(*words)
    after = paths.config_file().read_bytes().decode()

    assert rust.code != 7, (text, words)
    two.recorded.same(_read(rust), lambda: _read(two.python(*words)))
    for line in text.splitlines():
        if line.startswith("#"):
            assert line in after, (text, words)

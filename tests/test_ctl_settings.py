"""The settings commands of `jarvisctl` in Rust: they say, save and ask for what Python does.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import random
import shutil
import socket
import subprocess
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, NamedTuple, cast

import pytest
from ctl_cases import NAMED, ask_program, environment, keep_file, pytestmark, state

from jarvis import config, config_migrate, contract, paths
from jarvis_host import app, osskills
from jarvis_host.cli import start
from jarvis_host.cli.settings import all_tool_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

__all__ = ["environment", "pytestmark", "state"]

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
        self, environment: Path, start_from: Path, stub: Callable[..., Path], calls: Path
    ) -> None:
        super().__init__()
        self.environment = environment
        self.kept = start_from
        self.stub = stub
        self.calls = calls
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
            shutil.copytree(folder, self.kept / name)

    def _again(self) -> None:
        for name, folder in self.home.items():
            shutil.rmtree(folder)
            shutil.copytree(self.kept / name, folder)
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

    def python(self, capfd: pytest.CaptureFixture[str], *words: str) -> Left:
        self._again()
        capfd.readouterr()
        run = cast("Callable[..., object]", subprocess.run)

        def with_stand_in(args: list[str], **how: object) -> object:
            known = args[0] == "systemctl"
            return run([str(self.stand_in), *args[1:]] if known else args, **how)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(subprocess, "run", with_stand_in)
            # As in a process of its own: it said nothing before, and no one but it has the log.
            patch.setattr(config_migrate, "_WARNED", set[str]())
            patch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())
            patch.setattr(osskills, "catalog", lambda *_args, **_how: ())  # this PC's own guides
            code = start.main(words)
        said = capfd.readouterr()
        return self._left(code, said.out, said.err)


@pytest.fixture
def two(environment: Path, state: Path, tmp_path: Path, stub_program: Callable[..., Path]) -> Two:
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    wake = config.Config().data_dir / "wake"
    for name in ("hey_jarvis", "other"):
        keep_file(wake / f"{name}.onnx", "")
    assert state
    return Two(environment, tmp_path / "before", stub_program, tmp_path / "calls")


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
        files[CONFIG] = (config.parse(str(text), paths.config_file()).model_dump(), mode)
    return left._replace(files=files)


def _same(two: Two, capfd: pytest.CaptureFixture[str], *words: str) -> Left:
    rust = two.program(*words)
    assert rust.code != 7, words  # the stand-in for Python was not asked
    assert _read(rust) == _read(two.python(capfd, *words)), words
    return rust


@pytest.mark.parametrize("words", CHANGES, ids=" ".join)
@pytest.mark.parametrize("before", ["", OWN, OLD], ids=["new", "own", "old"])
def test_a_change_says_saves_and_asks_for_what_python_does(
    two: Two, capfd: pytest.CaptureFixture[str], before: str, words: list[str]
) -> None:
    if before:
        keep_file(paths.config_file(), before)
    keep_file(paths.state_dir() / "mutes.json", '{"version": 1, "mic": true, "pc": true}')
    two.keep()
    two.units("active", "inactive")

    left = _same(two, capfd, *words)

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
    two: Two, capfd: pytest.CaptureFixture[str], find: str, put: str, words: list[str]
) -> None:
    keep_file(paths.config_file(), OWN.replace(find, put) if find else OWN)
    two.keep()

    left = _same(two, capfd, *words)

    assert left.asked == left.told == []
    assert left.files == two.files()


def test_a_model_that_only_its_file_tells_of_is_left_to_python(two: Two) -> None:
    audio = '[audio]\ntranscribe_engine = "gguf"\ntranscribe_model = "/m/own.gguf"\n'
    keep_file(paths.config_file(), audio)
    two.keep()

    for words in (["language"], ["language", "add", "fr"]):
        assert two.program(*words).code == 7
    assert paths.config_file().read_text() == audio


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
    two: Two, capfd: pytest.CaptureFixture[str], words: list[str], reply: bytes
) -> None:
    two.keep()
    with _service(two, reply):
        left = _same(two, capfd, *words)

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
    two: Two, capfd: pytest.CaptureFixture[str], words: list[str], model: str
) -> None:
    two.keep()
    for voice in ("inactive", "failed"):
        two.units(voice, model)
        assert _same(two, capfd, *words).asked == ["--user is-active jarvis.service"]

    two.units("active", model)
    left = _same(two, capfd, *words)
    alone = [] if model == "active" else ["--job-mode=ignore-requirements"]
    assert left.asked[-1] == " ".join(["--user restart jarvis.service", *alone])

    two.units("active", model, restart="echo done; echo it broke >&2; exit 3")
    left = _same(two, capfd, *words)
    assert left.code == 1
    assert "it broke" in left.out + left.err


@pytest.mark.parametrize(
    "words",
    [
        ["speed", "9"],
        ["speed", "fast"],
        ["speed", "nan"],
        ["speed", "1_0"],
        ["speed", "1", "2"],
        ["tools", "no_such_tool", "off"],
        ["tools", "spotify_play", "off"],
        ["tools", "weather", "ask"],
        ["tools", "weather", "off", "--agent"],
        ["tools"],
        ["pc-audio", "--apps", "a,,b"],
        ["pc-audio", "--apps", "a", "--all-output"],
        ["pc-audio", "--all-output", "--apps=a"],
        ["pc-audio", "--apps", "\u05e9", "--authority", "on"],
        ["wake", "--words", ""],
        ["wake", "--words", "a b"],
        ["wake", "--words", "a,a"],
        ["wake", "azure", "--model", ""],
        ["wake", "whisper"],
        ["language", "add", "\u05e2"],
    ],
    ids=ascii,
)
def test_what_is_wrong_or_not_certain_is_left_to_python_with_nothing_done(
    two: Two, words: list[str]
) -> None:
    keep_file(paths.config_file(), OWN)
    two.keep()

    left = two.program(*words)

    assert (left.code, left.asked) == (7, [])
    assert left.files == {CONFIG: (OWN, 0o600)}


def test_a_file_that_is_wrong_is_left_to_python(two: Two) -> None:
    keep_file(paths.config_file(), "[audio]\nspeech_speed = 9\n")
    two.keep()

    for words in CHANGES:
        assert two.program(*words).code == 7, words


@pytest.mark.parametrize(
    "words", [["pc-audio", "on"], ["pc-audio", "--authority", "on"]], ids=" ".join
)
def test_a_private_file_that_is_not_as_written_is_left_to_python(
    two: Two, words: list[str]
) -> None:
    name = "mutes.json" if words[-2] == "pc-audio" else "pc-audio-authority.json"
    keep_file(paths.state_dir() / name, '{"version": 2}')
    two.keep()

    left = two.program(*words)

    assert left.code == 7
    assert left.files == {f"state/{name}": ({"version": 2}, 0o600)}


def test_a_file_that_somebody_holds_is_not_changed(
    two: Two, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl  # ruff: ignore[import-outside-top-level] - only here

    keep_file(paths.config_file(), OWN)
    two.keep()
    monkeypatch.setattr(two, "_again", lambda: None)  # it would delete the file of the lock
    with config.lock_file().open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rust = two.program("speed", "2")
        python = two.python(capfd, "speed", "2")

    assert rust == python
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


def test_the_tools_that_can_be_switched_by_name_are_there_whatever_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = contract.jarvisctl()["shown"]["tools"]
    whole = config.Config()

    def off(values: dict[str, object]) -> dict[str, object]:
        """The same settings with every switch off."""
        return {
            key: False
            if isinstance(value, bool)
            else off(value)
            if isinstance(value, dict) and key not in {"programs", "voices", "classes"}
            else value
            for key, value in values.items()
        }

    assert set(listed) <= {tool.name for tool in all_tool_settings(whole)}
    monkeypatch.setattr(shutil, "which", lambda *_args, **_how: None)
    monkeypatch.setattr(osskills, "catalog", lambda *_args, **_how: ())
    bare = config.Config.model_validate(off(whole.model_dump()))
    assert listed == [tool.name for tool in all_tool_settings(bare)]
    assert not set(listed) & app.ALWAYS_OFFERED
    everywhere = set(listed) | app.INSTALLED_ONLY | app.SETTING_ONLY | app.CODING_ONLY
    assert {tool.name for tool in all_tool_settings(whole)} <= everywhere | {"search_transcripts"}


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


@pytest.mark.parametrize("seed", range(int(os.environ.get("JARVIS_CTL_SEEDS", "40"))))
def test_a_made_up_file_becomes_what_it_does_in_python(
    two: Two, capfd: pytest.CaptureFixture[str], seed: int
) -> None:
    """The program may leave more of a file as it was; what the file says is the same."""
    text, words = made_up_file(random.Random(seed))  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up files, the same each time
    paths.config_file().write_bytes(text.encode())
    paths.config_file().chmod(0o600)
    two.keep()

    rust = two.program(*words)
    after = paths.config_file().read_bytes().decode()

    assert rust.code != 7, (text, words)
    assert _read(rust) == _read(two.python(capfd, *words)), (text, words)
    for line in text.splitlines():
        if line.startswith("#"):
            assert line in after, (text, words)

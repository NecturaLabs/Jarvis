"""Made-up homes for `about_jarvis` and `read_jarvis_file`: settings, run configs and units.

Many are broken, old, partly missing, or hold what must not be shown: each secret is `PRIVATE`.
"""

import json
import os
import random
import string
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import tomlkit

from jarvis import paths
from jarvis.agent import Limits
from jarvis.config import Config

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PRIVATE = "hunter2"  # what must not be shown
VOICES = (
    *("kokoro:af_heart", "af_heart", "piper:en_GB-alan-medium", "kokoro:af_heart*0.7+af_bella*0.3"),
    *("bluetts:noa", "female", "kokoro:bm_george", "nobody's {voice}"),
)
SPACES = (" ", "\t", "\u00a0", "\x1c", "\u2003", "")
NAMES = (
    *("api_key", "apiKey", "--api-key", "refresh-token", "client.secret", "PASSWORD", "sshkey"),
    *("\u212aEY", "author", "max_tokens", "name", "--host", "tokenizer", "mein_schlüssel"),
    *("schlüssel.token", "x.--auth", "a--key", "--", "---token", "db_pass", "password2", "key1"),
)


@dataclass
class Home:
    """One home, with how Jarvis is set up in it."""

    config: Config
    channel: str
    limits: Limits
    session: Path | None
    model: str | None
    broken_run_config: bool = False
    unknown: list[str] = field(default_factory=list[str])  # keys in the file that no setting has


class Homes:
    """Makes homes from one seed."""

    def __init__(self, seed: int) -> None:
        """Use `seed` for everything."""
        super().__init__()
        self.rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - the same homes again

    def maybe(self, chance: float = 0.5) -> bool:
        """Return true this often."""
        return self.rng.random() < chance

    def words(self) -> str:
        """Return a few words, some with what a sentence must not trip over."""
        some = ("calm", "it's", "{name}", "“so”", "é", "a\\b", "100 %", "{", "}")
        return " ".join(self.rng.choices(some, k=self.rng.randint(1, 4)))

    def settings(self, home: Path) -> dict[str, Any]:
        """Return settings Jarvis takes, by section."""
        rng = self.rng
        some: dict[str, Any] = {
            "persona": {
                "name": rng.choice(("Jarvis", "Ada {x}", "Éva")),
                "personality": rng.choice(("", self.words())),
                "traits": [self.words() for _ in range(rng.randint(0, 3))],
                "address": rng.choice(("", "sir", self.words())),
                "tone": rng.choice(("", "dry.", " dry.. ", ".")),
            },
            "audio": {
                "voice": rng.choice(VOICES[:-1]),
                "speech_speed": rng.choice((1, 1.0, 0.9, 1.25, 1.123456789)),
                "transcribe_model": rng.choice(("large-v3", "m {x}")),
                "transcribe_engine": rng.choice(("", "whisper")),
                "wake_words": rng.choice((["hey_jarvis"], ["hey_jarvis", "yo_jarvis"])),
                "follow_up_s": rng.choice((0, 1, 1.0, 6, 7.5)),
                "barge_in": self.maybe(),
                "listen_when_locked": self.maybe(),
            },
            "boundaries": {
                "max_actions": rng.choice((1, 20, 1000)),
                "actions_window_s": rng.choice((1.0, 60, 90.5, 91.5, 600)),
                "classes": dict.fromkeys(rng.sample(("write_file", "pc_shell", "sing"), 2), "deny")
                if self.maybe()
                else {},
            },
            "strata": {
                "port": rng.choice((1234, 18080)),
                "context": rng.choice((8192, 131072)),
                "idle_unload_s": rng.choice((30, 900, 86_400)),
                "pictures": self.maybe(),
                "run_config": "" if self.maybe(0.1) else str(home / "strata-run.json"),
            },
            "files": {
                "read_roots": rng.choice(([], ["~/Documents"], ["~/Documents", "~/x y"])),
                "write_roots": rng.choice(([], ["~/Documents"])),
                "workspace": rng.choice(("~/Documents/Jarvis", "~/linked", "~/plain", "~/open")),
                "deny": rng.choice(([], ["voxtype*"], ["*.service"], ["config.toml"], ["~/shut"])),
            },
            "shell": {"enabled": self.maybe()},
            "acp": {"push_to_t3": self.maybe(), "t3_command": rng.choice(("t3", "none", "bin/t3"))},
            "privacy": {"transcripts": self.maybe(0.8), "keep_days": rng.choice((0, 1, 30))},
        }
        if self.maybe(0.15):
            some["strata"] |= {
                "mode": "remote",
                "url": "http://127.0.0.1:9999",
                "allow_plain_http": True,
                "remote_pictures": self.maybe(),
            }
            some["model"] = {"model": self.words()}
        if self.maybe(0.2):
            some["audio"] |= {"speech_server": "http://127.0.0.1:8178"}
        for section in rng.sample(sorted(some), rng.randint(0, len(some))):
            del some[section]  # an older or shorter file
        return some

    def assignment(self) -> str:
        """Return a line of a settings file or unit that may hold a secret."""
        rng = self.rng
        name = rng.choice(NAMES)
        value = rng.choice(
            (
                *(
                    f'"{PRIVATE} x"',
                    f"'{PRIVATE}'",
                    PRIVATE,
                    f"[1, '{PRIVATE}',",
                    f'"""{PRIVATE}',
                    "",
                ),
                *(
                    f"one {PRIVATE}",
                    f'\\"one {PRIVATE}\\"',
                    f"[ # ]\n '{PRIVATE}']",
                    f'"a" "{PRIVATE}"',
                ),
                f'\n  "{PRIVATE}"',
            )
        )
        sign = rng.choice((" = ", "=", ": ", " ", ", ", "= ", f"{rng.choice(SPACES)}=\\"))
        quote = rng.choice(("", '"', "'"))
        before = rng.choice(
            ("", "  ", "Environment=", "{ a = 1, ", "x.", "é", "# ", 'Environment="A=1 ', "it's ")
        )
        after = rng.choice(("", " # why", " }", "]", '"""', " \\", ", --token", ' "b"'))
        return f"{before}{quote}{name}{quote}{sign}{value}{after}"

    def lines(self) -> str:
        """Return a text of such lines, with headings and long values among them."""
        rng = self.rng
        kinds: tuple[Callable[[], str], ...] = (
            self.assignment,
            self.assignment,
            lambda: rng.choice(
                (
                    "[Service]",
                    " [unit] ",
                    "[a.b]",
                    "[[x]]",
                    "[Unit] # c",
                    "[]",
                    "[auth]",
                    "[[x.keys]] # y",
                    '["api key"]',
                    "['x']",
                )
            ),
            lambda: rng.choice(("", " ", "\t", "\x1c", "\r", "]", '"""', "}", "\\")),
            lambda: "".join(rng.choices(string.punctuation + " abkey-é\u2003", k=12)),
        )
        return rng.choice(("\n", "\r\n")).join(
            rng.choice(kinds)() for _ in range(rng.randint(0, 25))
        )

    def run_config(self, home: Path) -> str:
        """Return what `strata launch` writes, or something like it."""
        rng = self.rng
        native = rng.choice((str(home / "weights.gguf"), "relative.gguf", "", "/m/é.gguf"))
        args = ["--native", native, "--max-context", "32768", "--api-key", PRIVATE]
        if self.maybe(0.1):
            args += ["--port", "1"]
        if self.maybe():
            args += ["--vision", "/m/reader.gguf"]
        said: dict[str, Any] = {
            "exe": rng.choice(("component:strata-engine", "component:strata-", "/bin/x", 5)),
            "args": args if self.maybe(0.95) else "none",
            "model_name": rng.choice(("some-model-q4", "", "two\nlines", None, "{model}")),
            "api_key": PRIVATE,
            "user_args": ["--token", PRIVATE],
        }
        if self.maybe(0.3):
            said["vision"] = rng.choice(({"mmproj": "/m/r.gguf"}, {}, None))
        for key in rng.sample(sorted(said), rng.choice((0, 0, 0, 1))):
            del said[key]
        return json.dumps(said, indent=rng.choice((None, 2)), ensure_ascii=self.maybe())

    def home(self, home: Path) -> Home:
        """Fill `home`, the home folder of this process, and return how Jarvis is set up."""
        rng = self.rng
        settings = self.settings(home)
        config = Config.model_validate(settings)
        for folder in (paths.config_dir(), paths.xdg_config_home() / "systemd/user", home / "bin"):
            folder.mkdir(parents=True, exist_ok=True)
        (home / "shut").mkdir()
        (home / "Documents").mkdir()
        (home / "elsewhere").mkdir()
        (home / "linked").symlink_to(home / "elsewhere")
        (home / "plain").write_text("")
        (home / "open").mkdir()
        (home / "open").chmod(0o777)
        if self.maybe():
            program = home / "bin/t3"
            program.write_text("")
            program.chmod(rng.choice((0o755, 0o644)))
        if self.maybe():
            (home / ".t3").mkdir()
        made = Home(
            config,
            rng.choice(("voice", "chat")),
            Limits(
                tool_text_chars=rng.choice((50, 400, 3000, 100_000)),
                memory_tokens=rng.choice((None, 4000)),
                memory_detail=rng.choice(("condensed", "full")),
            ),
            rng.choice((None, paths.transcripts_dir() / "one.jsonl")),
            rng.choice((None, None, None, "a {model}")),
        )
        self._run_config_file(home, made)
        self._settings_file(settings, made)
        units = paths.xdg_config_home() / "systemd/user"
        self._put(home, paths.config_dir() / "voxtype.toml", self.lines())
        self._put(home, paths.config_dir() / "strata-profile.json", self.run_config(home))
        self._put(home, units / "jarvis.service", self.lines())
        self._put(home, units / "jarvis-strata.service", self.lines())
        return made

    def _run_config_file(self, home: Path, made: Home) -> None:
        text = self.run_config(home)
        if self.maybe(0.1):
            text = text[: self.rng.randint(0, len(text) - 1)]
            made.broken_run_config = True
        self._put(home, home / "strata-run.json", text)

    def _settings_file(self, settings: dict[str, Any], made: Home) -> None:
        rng = self.rng
        text = tomlkit.dumps(settings)
        if self.maybe(0.3):
            key = rng.choice(("api_kye", "voize", "heard_cue", '"odd key"'))
            made.unknown.append(key)
            text += f'\n[audio.{rng.choice(("more", "x-y"))}]\n{key} = "{PRIVATE}"\n'
        if self.maybe(0.2):
            made.unknown.append("broken")
            lines = text.split("\n") + self.lines().split("\n")
            rng.shuffle(lines)
            text = "\n".join(lines)
        if self.maybe(0.2):
            text = text.replace("\n", "\r\n")
        path = paths.config_file()
        path.write_bytes(text.encode() + (b"# \xff\xc3\n" if self.maybe(0.1) else b""))

    def _put(self, home: Path, path: Path, text: str) -> None:
        kinds = {
            "missing": 10,
            "pipe": 5,
            "folder": 5,
            "link": 10,
            "dead link": 5,
            "shut": 3,
            "file": 62,
        }
        (kind,) = self.rng.choices(list(kinds), list(kinds.values()))
        if kind == "pipe" and path.name != "strata-run.json":  # its reader would wait for it
            os.mkfifo(path)
        elif kind == "folder":
            path.mkdir()
        elif kind == "link":
            place = home / self.rng.choice(("shut", "elsewhere", "Documents")) / path.name
            place.write_text(text, encoding="utf-8", newline="")
            path.symlink_to(place)
        elif kind == "dead link":
            path.symlink_to(home / "nowhere")
        elif kind != "missing":
            path.write_text(text, encoding="utf-8", newline="")
            if kind == "shut":
                path.chmod(0)

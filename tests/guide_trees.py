"""Random folders of guides, for Python and the Rust program to read the same way.

Most of what is made is almost right, so that each rule is met from both sides: a name one
letter too long, a file one byte too large, a head that ends a line too early, a link where a file
should be.
"""

import json
import os
import random
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.config import PluginsConfig
from jarvis_host import plugins

if TYPE_CHECKING:
    from collections.abc import Sequence

WORDS = (
    "Use it. for a (task) REQUIRED when Reading! what? “said” é ß < > <<<>>> … - , ; : # ##".split()  # ruff: ignore[split-static-string] - the words a guide has
    + "``` ~~~ {read_folders} {hot_c} {x {} --- description: requires: pc_stats 'one' |".split()  # ruff: ignore[split-static-string] - the marks a guide has
    + ['"two"', "REQU\u0131RED for"]
)
SPACES = (" ", " ", " ", "  ", "\t", "\n", "\n", "\n\n", "\n\n\n", "\x1f", "\xa0", "\u2028", "\r\n")
ODD = ("\x00", "\x07", "\x0b", "\x7f", "\u200b", "\ufeff", "\U0001f600", "\u0378", "\r", "\x85")
NAMES = ("tidy", "a", "0", "watch-sales", "a" * 40, "a" * 41, "-a", "a-", "Bad", "é", "a b", "a_b")
SHIPPED = ("pc", "files", "security-guidance", "frontend-design", "omarchy", "diagnose-crash")
TOOLS = ("pc_stats", "web_read", "read_file", "run_command", "a" * 40, "a" * 41, "Pc", "1a", "é")
KNOWN = ("ponytail-audit", "ponytail-review", "ponytail-debt", "style")
MARKS = ("- [[pc_stats]] ", "- [[pc_stats,web_read]] ", "- [[]] ", "- [[Bad]] ", "  ", "- ")


@dataclass(frozen=True)
class Tree:
    """One PC's guides, and how much of it there is."""

    own: Path
    data: Path
    omarchy: Path
    settings: PluginsConfig


class Trees:
    """Makes trees out of one seed."""

    def __init__(self, seed: int) -> None:
        """Begin with `seed`, so that a tree can be made again."""
        self.rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - trees for a test
        self.made = 0  # folders, files and links
        self.plain = False  # many short and sound guides, for the rules on how many there may be

    def odds(self, share: float) -> bool:
        """Return true in `share` of all cases."""
        return self.rng.random() < share

    def text(self, words: int) -> str:
        """Return up to `words` words with odd things between them."""
        rng = self.rng
        parts: list[str] = []
        for _ in range(rng.randint(0, words)):
            parts += (
                rng.choice(WORDS) if self.odds(0.9) else rng.choice(ODD),
                rng.choice(SPACES) if self.odds(0.5) else " ",
            )
            if self.odds(0.04):
                parts.append("\n" + rng.choice(MARKS))
        return "".join(parts)

    def value(self) -> str:
        """Return what may stand after `description:`."""
        rng = self.rng
        plain = " ".join(self.text(8).split("\n"))
        return rng.choice(
            (
                f" {plain}",
                f" {plain}",
                f" {plain}",
                plain,
                "",
                "   ",
                " \t\n",
                "\n\n  later",
                f' "{plain}"',
                f" '{plain}'",
                ' "',
                f" {rng.choice(('>', '>-', '|', '|+', '>x'))}\n  {plain}\n\n\t{plain}\nnext: x",
                " " + "d" * rng.choice((119, 120, 121, 199, 200, 201, 299, 301, 799, 801, 2001)),
                " " + "Some words. " * rng.choice((9, 10, 16, 17, 25, 70)),
            )
        )

    def guide(self, limit: int) -> bytes:
        """Return a guide's file, now and then none, or of about `limit` bytes."""
        rng = self.rng
        if self.plain:
            size = rng.choice((9, 9, 60, 110))
            return f"---\ndescription: {'d' * size}\n---\n{'b' * rng.choice((9, 7000))}\n".encode()
        needs = rng.choice(("", "", "", "", "\nrequires: " + ", ".join(rng.sample(TOOLS, 2))))
        more = rng.choice(("", "", "name: x\n", "\n", "description\n", " description: in\n"))
        body = rng.choice(("# Title\n\n", "", "\n", " \t")) + self.text(rng.choice((0, 9, 60, 60)))
        head = f"{more}description:{self.value()}{needs}"
        whole = f"---\n{head}\n---\n{body}"
        match rng.randrange(24):
            case 0:
                whole = whole.replace("---\n", rng.choice(("--- \n", "---\r\n", "----\n", "")), 1)
            case 1:
                whole = whole.replace("\n---\n", rng.choice(("\n--- \t\n", "\n----\n", "\n---")), 1)
            case 2:
                whole = whole.replace("\n", "\r\n")
            case 3:
                whole = "\ufeff" + whole
            case 4:
                whole = whole[: rng.randint(0, len(whole))]
            case _:
                pass
        data = whole.encode()
        if self.odds(0.05):
            data = data[:limit].ljust(
                limit + rng.choice((-1, 0, 1, 700)), rng.choice((b"x", b"<", b"\n"))
            )
        if self.odds(0.03):
            at = rng.randint(0, len(data))
            data = data[:at] + rng.choice((b"\xff", b"\xe2\x82", b"\xed\xa0\x80")) + data[at:]
        return data

    def name(self, also: Sequence[str] = ()) -> bytes:
        """Return a name of a guide, sometimes one that is no text."""
        rng = self.rng
        if self.plain or self.odds(0.7):
            return f"g{rng.randrange(40)}".encode()
        if self.odds(0.15):
            return rng.choice(
                (b"b\xff", b"\x1b[2J", b"it's", b"\xe2\x80\x8b", b"\xee\x80\x80", b"a\nb")
            )
        return rng.choice((*NAMES, *also)).encode()

    def put(self, folder: Path, name: bytes, data: bytes) -> None:
        """Put a file there, or something that only looks like it."""
        rng = self.rng
        path = os.fsencode(folder) + b"/" + name
        if os.path.lexists(path):
            return
        self.made += 1
        kind = 40 if self.plain else rng.randrange(40)
        file = Path(os.fsdecode(path))
        if kind == 0:
            file.mkdir()
        elif kind == 1:
            os.mkfifo(path)
        elif kind == 2:  # ruff: ignore[magic-value-comparison] - one in so many
            real = folder.parent / f"real-{rng.randrange(10**9)}"
            real.write_bytes(data)
            file.symlink_to(real)
        else:
            file.write_bytes(data)
            file.chmod(rng.choice((0o600, 0o644, 0o644, 0o640) * 4 + (0o664, 0o646, 0o000)))

    def folder(self, path: Path, *, sound: float = 0.95) -> Path:
        """Make a folder, now and then one that others may write to, or a link to one."""
        rng = self.rng
        self.made += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.odds((1 - sound) / 3):
            real = path.parent / f"real-{rng.randrange(10**9)}"
            real.mkdir(0o700)
            path.symlink_to(real)
            return real
        path.mkdir()
        path.chmod(rng.choice((0o775, 0o757) if self.odds(1 - sound) else (0o755, 0o700)))
        return path

    def own(self, path: Path) -> None:
        """Make the user's own folder."""
        if self.odds(0.02):
            return
        folder = self.folder(path)
        for _ in range(99 if self.plain else self.rng.choice((0, 3, 8, 30))):
            end = self.rng.choice((b".md",) * 12 + (b".txt", b"", b".MD"))
            self.put(folder, self.name(SHIPPED) + end, self.guide(16_000))

    def source(self, addresses: list[str]) -> Any:  # ruff: ignore[any-type] - JSON
        """Return where an entry says its plugin is."""
        rng = self.rng
        return rng.choice(
            (
                "./",
                ".",
                f"./{rng.choice(('sub', 'sub/', '/sub', 'sub/in', '../x', '.git', 'a b', 'é'))}",
                {
                    "source": "github",
                    "repo": rng.choice(("acme/hub", "acme/hub.git", "acme", "-/x")),
                },
                {"source": "url", "url": rng.choice(addresses)},
                {"source": "url", "url": rng.choice(addresses), "ref": "main"},
                {"source": rng.choice(("npm", "url", "github", None))},
                None,
                [],
                "outside",
            )
        )

    def market(self, addresses: list[str]) -> str:
        """Return a marketplace file."""
        rng = self.rng
        entries: list[Any] = [
            {
                "name": rng.choice(("tidy", "ponytail", "more", "-bad", "Bad", 3)),
                "source": self.source(addresses),
                "description": self.text(3),
            }
            for _ in range(rng.choice((1, 3, 5, 5, 101)))
        ]
        entries += rng.choice(([], [], [7], [{}], [None]))
        rng.shuffle(entries)
        entries.insert(0, {"name": "tidy", "source": rng.choice(("./", "./sub"))})
        top: Any = {
            "name": rng.choice(("one",) * 8 + ("two",) * 4 + ("Bad", 1)),
            "plugins": entries,
        }
        text = json.dumps(top, ensure_ascii=self.odds(0.5))
        match rng.randrange(20):
            case 0:
                return rng.choice(
                    ("[]", "{}", "", "nope", '{"name": "one"}', '{"name":"one","plugins":{}}')
                )
            case 1:
                return text.replace(":", rng.choice((" : ", ":\n", ":\xa0")))
            case 2:
                put = (
                    "NaN",
                    "-Infinity",
                    "01",
                    "1.",
                    "1e999",
                    "9" * 4300,
                    "9" * 4301,
                    '"\\ud800"',
                    '"\t"',
                )
                return text[:-1] + f', "more": {rng.choice(put)}' + "}"
            case 3:
                return text[:-1] + rng.choice((',"name": "two"}', ",}", "} x", "}}", "", "}\n "))
            case _:
                return text

    def plugin(self, folder: Path) -> None:
        """Put guides below a plugin's folder."""
        rng = self.rng
        if self.odds(0.05) or os.path.lexists(folder / "skills"):
            return
        within = self.folder(folder / "skills", sound=0.98)
        for _ in range(rng.choice((40, 150)) if self.plain else rng.choice((1, 4, 8, 36))):
            path = Path(os.fsdecode(os.fsencode(within) + b"/" + self.name(KNOWN)))
            if os.path.lexists(path):
                continue
            if self.odds(0.04):
                self.put(within, os.fsencode(path.name), b"# README\n")
                continue
            file = b"SKILL.md" if self.odds(0.97) else b"skill.md"
            self.put(self.folder(path, sound=0.97), file, self.guide(16_000))

    def some(self, of: list[str], most: int) -> list[str]:
        """Return up to `most` of them."""
        return self.rng.sample(of, self.rng.randint(0, most))

    def data(self, path: Path) -> PluginsConfig:
        """Make the folder of the downloads and return the settings that go with it."""
        rng = self.rng
        specs = [
            "acme/market",
            "acme/market.git",
            "https://git.example.org/a/b/",
            "a.b/c_d",
            "none/here",
        ]
        addresses = [
            "acme/hub",
            "https://git.example.org/acme/web.git",
            "https://GIT.example.org/acme/web.git/",
            "https://git.example.org/a--b/~c/",
            "https://git.example.org:443/a",
            "https://127.0.0.1/a",
            "https://git.lan/a",
            "https://user@git.example.org/a",
            "http://git.example.org/a",
            "https://git.example.org/a?b",
            "https://git.example.org/a/../b",
            "https://git/a",
            "https://[::1]/a",
            "https://git.example.org/",
            " https://git.example.org/a",
            "https://git.example.org/é",
            "https://git.example.org/a\nb",
        ]
        root = path / "plugins"
        self.folder(root, sound=0.99)
        chosen = rng.sample(specs, rng.randint(1, 5))
        for spec in specs[:4]:
            if self.odds(0.2):
                continue
            place = root.joinpath(*plugins.marketplace_parts(spec))
            if os.path.lexists(place) or place.parent.is_symlink():
                continue
            if not place.parent.exists():
                self.folder(place.parent, sound=0.99)
            base = self.folder(place, sound=0.98)
            if self.odds(0.97):
                inner = self.folder(base / ".claude-plugin", sound=0.98)
                self.put(inner, b"marketplace.json", self.market(addresses).encode())
            self.plugin(base)
            if not (base / "sub").exists():
                self.plugin(self.folder(base / "sub", sound=0.98))
        for address in addresses[:4]:
            place = root / "sources" / plugins.dir_name(plugins.address(address))
            if self.odds(0.5) and not os.path.lexists(place):
                self.plugin(self.folder(place, sound=0.98))
        refs = [
            f"{name}@{market}" for name in ("tidy", "ponytail", "more") for market in ("one", "two")
        ]
        named = [
            f"{p}:{n}"
            for p in ("tidy", "ponytail")
            for n in (*KNOWN, *(f"g{i}" for i in range(12)))
        ]
        return PluginsConfig.model_validate(
            {
                "marketplaces": chosen,
                "enabled": rng.choices(refs, (9, 3, 4, 1, 2, 1), k=rng.choice((0, 1, 2, 4, 6))),
                "always_on": {
                    "chat": self.some(named, 5),
                    "voice": self.some(named, 3),
                    "coding": self.some(named, 5),
                },
                "always_on_args": dict.fromkeys(self.some(named, 4), "full"),
                "hide": self.some(named, 6),
            }
        )

    def omarchy(self, path: Path) -> None:
        """Make the folder of Omarchy's guides."""
        rng = self.rng
        if self.odds(0.02):
            return
        top = self.folder(path, sound=0.98)
        known = ("omarchy", "diagnose-crash", "omarchy-app")
        for _ in range(rng.choice((1, 4, 10))):
            name = rng.choice(known).encode() if self.odds(0.4) else self.name()
            if not os.path.lexists(os.fsencode(top) + b"/" + name):
                folder = self.folder(Path(os.fsdecode(os.fsencode(top) + b"/" + name)), sound=0.97)
                self.put(folder, b"SKILL.md", self.guide(rng.choice((16_000,) * 9 + (256_000,))))
                for _ in range(rng.choice((0, 1, 3, 12))):
                    end = rng.choice((b".md",) * 9 + (b".txt", b""))
                    self.put(folder, self.name() + end, self.text(90).encode())

    def tree(self, folder: Path) -> Tree:
        """Make one PC's guides in `folder`."""
        folder.mkdir()
        self.plain = self.odds(0.15)
        self.own(folder / "own")
        settings = self.data(folder / "data")
        self.omarchy(folder / "omarchy")
        return Tree(folder / "own", folder / "data", folder / "omarchy", settings)

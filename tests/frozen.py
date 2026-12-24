"""What Jarvis Web's server in Python answered until it went, which the program is held to since.

Each file in `tests/fixtures/web/` was written while both servers were asked and compared. To change
an answer on purpose, run its test with `JARVIS_RECORD=1`, which writes what is said now, and read
the difference before it is committed.
"""

import atexit
import json
import os
import re
from pathlib import Path
from typing import Final

from jarvis import contract

FOLDER = Path(__file__).parent / "fixtures" / "web"
CHECKOUT = Path(__file__).resolve().parent.parent
PAGE: Final = CHECKOUT / "packages/jarvis-host/src/jarvis_host/webchat/ui"
RECORDS = bool(os.environ.get("JARVIS_RECORD"))


def _of_the_page() -> dict[str, str]:
    """What the contracts or the page say, which an answer has word for word, with its name."""
    page = json.loads((contract.FOLDER / "page.json").read_text("utf-8"))
    sign_in = json.loads((contract.FOLDER / "sign_in.json").read_text("utf-8"))
    pictures = " ".join(sign_in[name]["pictures"] for name in ("discord", "google"))
    return {
        page["policy"].replace("{pictures}", pictures): "OF THE PAGE",
        page["permissions"]: "OF THE PAGE",
    }


_NAMED = _of_the_page()
_FILES = {
    file.read_bytes().decode("latin-1"): file.name for file in PAGE.iterdir() if file.is_file()
}


def plain(reply: str) -> str:
    """Name what an answer has of the contracts and of the page's files, which change by themselves.

    The answer is read as Latin-1, so that a letter is a byte.
    """
    for words, name in _NAMED.items():
        reply = reply.replace(words, name)
    head, ends, body = reply.partition("\r\n\r\n")
    if body and (file := _FILES.get(body)):
        return re.sub(r"(Content-Length: )\d+", r"\1LONG", head) + ends + f"FILE {file}"
    return reply


def nameless(value: object, *names: tuple[str, str]) -> object:
    """Say what is of this run or this computer by its name, the longest first."""
    words = json.dumps(value, ensure_ascii=False)
    homes = [(os.environ.get(f"XDG_{kind}_HOME", ""), kind) for kind in ("CONFIG", "DATA", "STATE")]
    known = [*names, *homes, (str(CHECKOUT), "CHECKOUT"), (str(Path.home()), "HOME")]
    for found, name in sorted(known, key=lambda pair: -len(pair[0])):
        if found:
            said = re.escape(json.dumps(found, ensure_ascii=False)[1:-1])
            words = re.sub(rf"(?<!\d){said}(?!\d)", name, words)
    return json.loads(words)


class Frozen:
    """The answers kept in one file, by name."""

    def __init__(self, name: str) -> None:
        """Read what is kept, and keep more at the end of a run that records."""
        self._file = FOLDER / f"{name}.json"
        self._kept: dict[str, object] = (
            json.loads(self._file.read_text("utf-8")) if self._file.exists() else {}
        )
        if RECORDS:
            atexit.register(self._write)

    def holds(self, name: str, said: object) -> None:
        """Fail unless this is what was said before under the name."""
        said = json.loads(json.dumps(said))  # as the file has it
        if RECORDS:
            self._kept[name] = said
            return
        assert name in self._kept, f"nobody kept {name!r}: run with JARVIS_RECORD=1"
        assert said == self._kept[name], name

    def _write(self) -> None:
        self._file.parent.mkdir(exist_ok=True)
        words = json.dumps(dict(sorted(self._kept.items())), ensure_ascii=False, indent=1)
        self._file.write_text(f"{words}\n", "utf-8")

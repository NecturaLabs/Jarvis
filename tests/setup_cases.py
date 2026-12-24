"""How a case of `contracts/cases/setup.json` is put to `jarvisctl setup`.

`asked` holds the options of the command, `stdin` what is typed, and `names` what host names resolve
to. `own_words` marks a run config of which each reader of JSON says in its own words why it cannot
be read; those are left out. The answer has each file and folder the command leaves behind, with its
rights and with what is in it (one of `texts`). `host-rs/services/tests/setup.rs` puts the same
cases to the library.
"""

import json
import re
import stat
from typing import TYPE_CHECKING, cast

import services_cases

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest
    from services_cases import Case

LAID_OUT = (
    "install",
    "bin",
    "units",
    "jarvis",
    "calls",
    "here",
    "strata-home",
    "components",
    "packs",
    "models",
)
_KEY = re.compile(r"(?<=STRATA_API_KEY=)[\w-]{43}\n")


def left(home: Path, texts: list[str]) -> dict[str, list[object]]:
    """Return what is in `home` now: rights and content of a file, or where a link leads."""
    found: dict[str, list[object]] = {}
    for path in sorted(home.rglob("*")):
        name = str(path.relative_to(home))
        if name.partition("/")[0] in LAID_OUT:
            continue
        if path.is_symlink():
            found[name] = ["link", str(path.readlink())]
            continue
        rights = "private" if not stat.S_IMODE(path.stat().st_mode) & 0o077 else "open"
        if path.is_dir():
            found[f"{name}/"] = [rights]
            continue
        text = path.read_text(encoding="utf-8").replace(str(home), services_cases.HOME)
        text = _KEY.sub("{a new key}\n", text)
        if text not in texts:
            texts.append(text)
        found[name] = [rights, texts.index(text)]
    return found


def answer(
    home: Path,
    patch: pytest.MonkeyPatch,
    case: Case,
    given: Case,
    command: Callable[[], tuple[int, str, str]],
) -> Case:
    """Return what `command` does, says and leaves in the home of `case`.

    New texts join `given`'s.
    """
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    (home / "here").mkdir()
    patch.chdir(home / "here")
    services_cases.lay_out(home, case, given["runs"])
    services_cases.write(home, "config/jarvis-host/config.toml", case.get("settings", ""))
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
    services_cases.write(home, "units/", "")
    services_cases.write(home, "bin/", "")
    for name, rights in case.get("rights", {}).items():
        (home / name).chmod(int(rights, 8))
    code, out, err = command()
    calls = home / "calls"
    found = {
        "code": code,
        "out": out,
        "err": err,
        "calls": calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [],
        "left": left(home, given["texts"]),
    }
    if case.get("own_words"):
        found["err"] = err.partition("run.json: ")[0]
    # A file that cannot be put in its place is named by its name before that, too, by chance.
    answer = re.sub(r"'[^']*\.tmp' -> ", "", json.dumps(found))
    return cast("Case", json.loads(answer.replace(str(home), services_cases.HOME)))

"""How a case of `contracts/cases/uninstall.json` is put to `jarvisctl uninstall`.

A case is laid out as in `setup_cases.py`. `flags` holds the options that are given and `typed` what
the user types at a terminal; without it there is none. `meanwhile` has files that come while it
asks. The answer has what the command says, and the name of each file, folder and link that is left.
`host-rs/services/tests/uninstall.rs` puts the same cases to the library.
"""

import json
from typing import TYPE_CHECKING, cast

import services_cases

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest
    from services_cases import Case

OUR_OWN = ("bin", "units", "calls")


def _left(home: Path) -> list[str]:
    """Return what is in `home`: a folder's name ends in a slash, a link's in an at sign."""
    found: list[str] = []
    for path in home.rglob("*"):
        name = str(path.relative_to(home))
        if name.partition("/")[0] in OUR_OWN:
            continue
        found.append(name + ("@" if path.is_symlink() else "/" if path.is_dir() else ""))
    return sorted(found)


def answer(
    home: Path,
    patch: pytest.MonkeyPatch,
    case: Case,
    runs: dict[str, Case],
    command: Callable[[], tuple[int, str, str]],
) -> Case:
    """Return what `command` does, says and leaves in the home of `case`."""
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    patch.delenv("JARVIS_AGENT_FORMAT", raising=False)
    services_cases.lay_out(home, case, runs)
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
    services_cases.write(home, "units/", "")
    services_cases.write(home, "bin/", "")
    for name, rights in case.get("rights", {}).items():
        (home / name).chmod(int(rights, 8))
    try:
        code, out, err = command()
    finally:
        for name in case.get("rights", {}):
            if (home / name).is_dir():
                (home / name).chmod(0o755)
    calls = home / "calls"
    found = {
        "code": code,
        "out": out,
        "err": err,
        "calls": calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [],
        "left": _left(home),
    }
    return cast("Case", json.loads(json.dumps(found).replace(str(home), services_cases.HOME)))

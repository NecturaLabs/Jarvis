"""How a case of `contracts/cases/setup.json` is put to `cli/setup.py`.

A case is laid out as in `lifecycle_cases.py`. `asked` holds the options of the command, `stdin`
what is typed, and `names` what host names resolve to. `own_words` marks a run config of which each
language says in its own words why it cannot be read; those are left out. The answer has each file
and folder the command leaves behind, with its rights and with what is in it (one of `texts`).
`host-rs/services/tests/setup.rs` puts the same cases to the Rust version.
"""

import argparse
import io
import json
import re
import stat
import sys
from typing import TYPE_CHECKING, Any, cast

import lifecycle_cases
import services_cases

from jarvis import addresses
from jarvis_host.cli import parser, setup

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from services_cases import Case

OPTIONS = {
    "remote": None,
    "backend": False,
    "local": False,
    "listen": None,
    "ssh_target": None,
    "tls_ca": None,
    "allow_plain_http": False,
    "spotify_client_id": None,
    "data_dir": None,
    "strata_home": None,
    "strata_components_parent": None,
    "run_config": None,
    "coding_run_config": None,
    "name": None,
    "personality": None,
    "traits": None,
    "address": None,
    "mic": None,
    "enable": False,
    "has_run_config": False,
    "from_installer": False,
    "update_branch": None,
    "strata_vram_reserve_mib": None,
}
PATHS = (
    "tls_ca",
    "data_dir",
    "strata_home",
    "strata_components_parent",
    "run_config",
    "coding_run_config",
)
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


def _args(home: Path, case: Case) -> argparse.Namespace:
    asked = json.loads(json.dumps(case["asked"]).replace(services_cases.HOME, str(home)))
    given = {
        key: parser.TYPES["path"](value) if key in PATHS else value for key, value in asked.items()
    }
    return argparse.Namespace(**OPTIONS | given)


def _left(home: Path, texts: list[str]) -> dict[str, list[object]]:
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
    output: pytest.CaptureFixture[str],
    case: Case,
    given: Case,
) -> Case:
    """Return what the setup of `case` does, says and leaves behind; new texts join `given`'s."""
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    (home / "here").mkdir()
    patch.chdir(home / "here")
    patch.setattr(sys, "prefix", str(home / "jarvis/.venv"))
    services_cases.lay_out(home, case, given["runs"])
    services_cases.write(home, "config/jarvis-host/config.toml", case.get("settings", ""))
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
    services_cases.write(home, "units/", "")
    services_cases.write(home, "bin/", "")
    for name, rights in case.get("rights", {}).items():
        (home / name).chmod(int(rights, 8))
    lifecycle_cases.fake_systemctl(home, patch)
    names: dict[str, list[str]] = case.get("names", {})
    patch.setattr(addresses, "resolve_addresses", lambda host: names.get(host, []))
    patch.setattr(sys, "stdin", io.StringIO(case.get("stdin", "")))
    output.readouterr()
    try:
        with services_cases.others_hold(home, patch, case):
            code: Any = setup.cmd_setup(_args(home, case))
    except SystemExit as exc:
        code = exc.code
    said = output.readouterr()
    calls = home / "calls"
    found = {
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [],
        "left": _left(home, given["texts"]),
    }
    if case.get("own_words"):
        found["err"] = found["err"].partition("run.json: ")[0]
    # A file that cannot be put in its place is named by its name before that, too, by chance.
    answer = re.sub(r"'[^']*\.tmp' -> ", "", json.dumps(found))
    return cast("Case", json.loads(answer.replace(str(home), services_cases.HOME)))

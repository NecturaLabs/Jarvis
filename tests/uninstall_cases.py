"""How a case of `contracts/cases/uninstall.json` is put to `cli/uninstall.py`.

A case is laid out as in `setup_cases.py`. `flags` holds the options that are given and `typed` what
the user types at a terminal; without it there is none. `meanwhile` has files that come while it
asks. The answer has what the command says, the fields `--agent` prints, and the name of each file,
folder and link that is left.
`host-rs/services/tests/uninstall.rs` puts the same cases to the Rust version.
"""

import argparse
import builtins
import json
import sys
from typing import TYPE_CHECKING, cast

import lifecycle_cases
import services_cases

from jarvis_host.cli import uninstall

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from services_cases import Case

FLAGS = ("yes", "agent", "remove_config", "remove_data", "remove_models")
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
    output: pytest.CaptureFixture[str],
    case: Case,
    runs: dict[str, Case],
) -> Case:
    """Return what the uninstall of `case` does, says and leaves behind."""
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    patch.delenv("JARVIS_AGENT_FORMAT", raising=False)
    patch.setattr(
        sys, "prefix", str(home / case.get("runs_from", "state/jarvis-host/checkout/.venv"))
    )
    services_cases.lay_out(home, case, runs)
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
    services_cases.write(home, "units/", "")
    services_cases.write(home, "bin/", "")
    lifecycle_cases.fake_systemctl(home, patch)
    typed: str | None = case.get("typed")

    def ask(question: str) -> str:
        print(question, end="")
        for file, holds in case.get("meanwhile", {}).items():
            (home / file).unlink(missing_ok=True)
            services_cases.write(home, file, holds)
        if not typed:
            raise EOFError
        return typed

    patch.setattr(builtins, "input", ask)
    patch.setattr(sys, "stdin", argparse.Namespace(isatty=lambda: typed is not None))
    for name, rights in case.get("rights", {}).items():
        (home / name).chmod(int(rights, 8))
    args = argparse.Namespace(**{flag: flag in case.get("flags", []) for flag in FLAGS})
    output.readouterr()
    try:
        code = uninstall.cmd_uninstall(args)
    finally:
        for name in case.get("rights", {}):
            if (home / name).is_dir():
                (home / name).chmod(0o755)
    said = output.readouterr()
    calls = home / "calls"
    found = {
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [],
        "answer": getattr(args, "uninstall_answer", None),
        "left": _left(home),
    }
    return cast("Case", json.loads(json.dumps(found).replace(str(home), services_cases.HOME)))

"""Check document copies across installed clients with the project's Python PDF reader."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from pypdf import PdfReader

from .decisions import Script
from .replay import _env, _MismatchError, _pairs, _prepare, _require, _unique

if TYPE_CHECKING:
    from .replay import Frame

_EMAIL = "sample@example.org"


def _call(
    exe: Path, home: Path, gateway: Script, call: tuple[str, Frame], *, success: bool = True
) -> None:
    op, _ = call
    gateway.calls.append(call)
    result = subprocess.run(
        [exe, "--agent", "--yolo", "-p", "Prepare the requested appointment form"],
        cwd=home / "project",
        env=_env(home),
        input=b"",
        capture_output=True,
        timeout=15,
        check=False,
    )
    _require(result.returncode == 0 and not result.stderr and not gateway.calls, op)
    answer = json.loads(result.stdout, object_pairs_hook=_unique)
    (receipt,) = answer["tool_outcomes"]
    _require(receipt["op"] == op and (receipt["outcome"] == "ok") == success, op)
    _require(_EMAIL not in json.dumps(receipt), "private field in receipt")
    if success:
        _require(receipt["phase"] == "run" and receipt["started"] is True, "dispatch")


def _values(path: Path, code: str, *, masked: bool = False) -> None:
    if path.suffix == ".pdf":
        fields = PdfReader(path).get_fields()
        _require(fields and fields["Code"].get("/V", "") == code, "editable PDF field")
        _require(fields and fields["Contact"]["/V"] == _EMAIL, "unchanged PDF field")
        return
    with zipfile.ZipFile(path) as archive:
        _require(archive.testzip() is None, "damaged document")
        body = b"".join(archive.read(name) for name in archive.namelist())
    _require(b"Appointment" in body and b"Code" in body and b"Contact" in body, "field labels")
    _require((_EMAIL.encode() in body) != masked, "contact value")
    _require(
        code.encode() in body and (code == "Original" or b"Original" not in body), "field value"
    )


def _exercise(home: Path, gateway: Script, writer: Path, reader: Path, kind: str) -> None:
    project = home / "project"
    original = project / f"form.{kind}"
    copy = project / f"copy.{kind}"
    create = {
        "output": original.name,
        "title": "Appointment",
        "fields": [{"name": "Code", "value": "Original"}, {"name": "Contact", "value": _EMAIL}],
    }
    _call(writer, home, gateway, ("create_document", create))
    _values(original, "Original")
    before = original.read_bytes()
    _call(reader, home, gateway, ("create_document", create), success=False)
    _require(original.read_bytes() == before, "overwrite")
    target = "Sheet1!B2" if kind == "xlsx" else "Code"
    change = {"action": "set", "target": target, "value": "Revised"}
    edit = {"path": original.name, "output": copy.name, "changes": [change]}
    _call(reader, home, gateway, ("edit_document", edit))
    _values(copy, "Revised")
    snapshot = copy.read_bytes()
    bad = {
        **edit,
        "output": f"invalid.{kind}",
        "changes": [change, {"action": "clear", "target": "Absent"}],
    }
    _call(reader, home, gateway, ("edit_document", bad), success=False)
    _require(not (project / bad["output"]).exists(), "failed batch")
    if kind != "pdf":
        masked = project / f"masked.{kind}"
        redact = {"path": copy.name, "output": masked.name, "fields": ["email"]}
        _call(writer, home, gateway, (f"redact_{kind}", redact))
        _values(masked, "Revised", masked=True)
    _require(original.read_bytes() == before and copy.read_bytes() == snapshot, "source changed")


def _run(writer: Path, reader: Path, kind: str) -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-forms-") as tmp, Script() as gateway:
        home = Path(tmp).resolve()
        _prepare(home, gateway)
        thread = threading.Thread(target=gateway.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            _exercise(home, gateway, writer, reader, kind)
        finally:
            gateway.shutdown()
            thread.join()


def main() -> int:
    """Run every format and report each incompatible writer and reader pair."""
    failures = 0
    for label, writer, reader in _pairs():
        for kind in ("docx", "xlsx", "pdf"):
            try:
                _run(writer, reader, kind)
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                reason = str(exc) if isinstance(exc, _MismatchError) else type(exc).__name__
                print(label, kind, reason, file=sys.stderr, flush=True)
                failures += 1
            else:
                print(label, kind, "ok", flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())

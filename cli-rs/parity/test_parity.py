"""Exercise the comparator with deliberately incompatible, offline executables."""

import subprocess
import zipfile
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from .cases import Step, Workflow
from .compare import Snapshot, compare, invoke, observe, snapshot
from .inventory import HERE, rows, validate

if TYPE_CHECKING:
    from pathlib import Path


def _program(path: Path, source: str) -> Path:
    path.write_text("#!/usr/bin/python3\n" + source, encoding="utf-8")
    path.chmod(0o700)
    return path


def test_clean_environment_and_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = tmp_path / "unmounted"
    hidden.touch()
    monkeypatch.setenv("UNRELATED", "not inherited")
    exe = _program(
        tmp_path / "test program",
        f"""
import os, sys
assert sys.argv[1:] == ['argument with space', '$HOME']
assert sys.stdin.buffer.read() == b'payload'
assert not os.path.exists({str(hidden)!r})
assert not os.path.exists('/dev/snd')
blocked = {{'UNRELATED', 'DISPLAY', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS'}}
assert set(os.environ).isdisjoint(blocked)
assert os.environ['PULSE_SERVER'] == 'unix:/nonexistent'
assert os.environ['PIPEWIRE_REMOTE'] == '/nonexistent'
assert os.getcwd() == '/fixture/work'
assert os.listdir(os.environ['HOME']) == []
assert set(os.listdir('/proc/net')) and 'eth0' not in open('/proc/net/dev').read()
print('ok')
""",
    )
    step = Step(("argument with space", "$HOME"), stdin=b"payload")
    root = tmp_path / "fixture"
    root.mkdir()
    Workflow((step,)).prepare(root)
    result = invoke(exe, root, step)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"ok\n", b"")


def test_state_is_shared_only_within_workflow(tmp_path: Path) -> None:
    source = """
import pathlib, sys
p = pathlib.Path('item')
if sys.argv[1] == 'write':
    assert not p.exists()
    p.write_text('first')
    print('written')
else:
    print(p.read_text())
    p.unlink()
"""
    exe = _program(tmp_path / "reference", source)
    other = _program(tmp_path / "candidate", source.replace("'first'", "'second'"))
    case = Workflow((Step(("write",)), Step(("read",))))
    assert not compare(exe, exe, case)
    errors = compare(exe, other, case)
    assert any("state" in error and "work/item" in error for error in errors)
    assert any("stdout" in error for error in errors)


@pytest.mark.parametrize(
    ("source", "channel"),
    [
        ("print('different')", "stdout"),
        ("import sys\nprint('ok')\nprint('extra', file=sys.stderr)", "stderr"),
        ("print('ok')\nraise SystemExit(2)", "exit"),
        ("print('ok')\nopen('extra','w').close()", "state"),
    ],
)
def test_detect_difference(tmp_path: Path, source: str, channel: str) -> None:
    good = _program(tmp_path / "good", "print('ok')")
    bad = _program(tmp_path / "bad", source)
    assert any(channel in error for error in compare(good, bad, Workflow((Step(("status",)),))))


def test_both_wrong_still_fail(tmp_path: Path) -> None:
    wrong = _program(tmp_path / "wrong", "raise SystemExit(1)")
    assert compare(wrong, wrong, Workflow((Step(("version",)),)))


def test_envelopes() -> None:
    step = Step(("status", "--agent"))
    good = b'{"command":"status","ok":true,"exit":0,"value":0}\n'

    def parse(raw: bytes) -> bytes:
        return observe(subprocess.CompletedProcess([], 0, raw, b""), step)

    assert parse(good) == parse(b'{"value":0, "exit":0,"ok":true,"command":"status"}\n')
    assert parse(good) != parse(good.replace(b'"value":0', b'"value":false'))
    for bad in (
        good + good,
        good + b"\n",
        b"[]\n",
        b"{}\n",
        b"not json\n",
        good.replace(b"true", b"1"),
        good.replace(b'"exit":0', b'"exit":false'),
        good.replace(b'"value":0', b'"value":NaN'),
        good.replace(b'"value":0', b'"exit":0'),
    ):
        with pytest.raises(ValueError, match=r"JSON|envelope|framing|Expecting value"):
            parse(bad)


def test_snapshot_tracks_content_and_permissions(tmp_path: Path) -> None:
    path = tmp_path / "archive.zip"

    def archive(year: int, content: bytes) -> Snapshot:
        with zipfile.ZipFile(path, "w") as output:
            output.writestr(zipfile.ZipInfo("audit.jsonl", (year, 1, 1, 0, 0, 0)), content)
        return snapshot(tmp_path)

    path.touch(mode=0o600)
    first = archive(2000, b"original")
    assert first == archive(2001, b"original")
    assert first != archive(2000, b"changed")
    path.chmod(0o400)
    assert snapshot(tmp_path)["archive.zip"][0] != first["archive.zip"][0]


def test_inventory_drift() -> None:
    matrix = rows((HERE / "MATRIX.md").read_text(encoding="utf-8"))
    assert not validate(matrix)
    case = next(row for row in matrix if row.case == "trust")
    changed = replace(
        case, source="client/trust#unknown", tests="tester_cli#unknown", fixture="empty"
    )
    matrix.remove(case)
    matrix.remove(next(row for row in matrix if row.case == "gap.slash.exit"))
    errors = validate([*matrix, changed, changed])
    assert "trust: unresolved client/trust#unknown" in errors
    assert "trust: unresolved tester_cli#unknown" in errors
    assert "trust: incorrect fixture" in errors
    assert "duplicate case trust" in errors
    assert any("/quit" in error and "/exit" in error for error in errors)

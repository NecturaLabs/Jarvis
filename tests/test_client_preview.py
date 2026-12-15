"""The local preview protocol, from a static copy to the observations the CLI returns."""

import base64
import io
import json
import os
import sys
from collections import deque
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from jarvis.client import gate, preview, preview_worker
from jarvis.client.recovery import Journal

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path
    from typing import BinaryIO


@pytest.fixture
def build(tmp_path: Path) -> Path:
    output = tmp_path / "dist"
    output.mkdir()
    (output / "index.html").write_text("<h1>Demo</h1>")
    (output / "assets").mkdir()
    (output / "assets" / "page.css").write_text("h1{color:navy}")
    return output


def test_static_build_and_browser_observations(
    build: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = build.parent / "snapshot"
    digest = preview.snapshot(build, root)
    server = ThreadingHTTPServer(("127.0.0.1", 0), preview_worker.PreviewHandler)
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(preview_worker, "ThreadingHTTPServer", lambda *_: server)
    monkeypatch.setattr(preview_worker, "Path", lambda _: root)
    monkeypatch.setattr(preview_worker.resource, "setrlimit", lambda *_: None)
    monkeypatch.setattr(preview_worker, "files", {})
    monkeypatch.setattr(preview_worker, "served", set())
    monkeypatch.setattr(preview_worker, "missing", set())
    monkeypatch.setattr(preview_worker, "blocked", deque())
    monkeypatch.setenv("AGENT_BROWSER_PROXY", "")
    monkeypatch.setattr(sys, "argv", ["worker", digest])
    monkeypatch.setattr(sys, "stdin", io.StringIO('["open"]\n[]\n'))
    actions = []

    def browser(commands: list[list[str]]) -> list[dict[str, Any]]:
        actions.append(commands[0])
        if len(actions) == 1:
            with httpx.Client(proxy=origin, trust_env=False) as http:
                assert http.get(origin + "/").text == "<h1>Demo</h1>"
                assert http.get(origin + "/assets/page.css").text == "h1{color:navy}"
                assert http.get(origin + "/missing.js").status_code == 404
                for _ in range(2):
                    assert http.post(origin + "/_preview/blocked").status_code == 204
        return [
            {"url": origin + "/"},
            {"result": {"width": 320, "clipped": ["long"]}},
            {"snapshot": "Demo"},
            {"errors": ["missing file"]},
            {"messages": ["loaded"]},
        ]

    try:
        preview_worker.serve(browser)
    finally:
        if actions:
            server.shutdown()
        server.server_close()
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first == second
    assert actions == [["open", origin + "/"], ["get", "url"]]
    assert first["origin"] == origin
    assert first["controls"] == "Demo"
    assert first["assets"] == 2
    assert first["measurements"] == {
        "width": 320,
        "clipped": ["long"],
        "clippedCount": 1,
        "networkErrors": 3,
    }
    assert "missing file" in first["errors"]
    assert "loaded" in first["console"]


def test_worker_refuses_an_outdated_build(build: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preview_worker, "Path", lambda _: build)
    monkeypatch.setattr(preview_worker, "files", {})
    monkeypatch.setattr(preview_worker.resource, "setrlimit", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["worker", "old"])
    with pytest.raises(SystemExit) as exited:
        preview_worker.serve(Mock())
    assert exited.value.code == 1


@pytest.fixture
def pipe(monkeypatch: pytest.MonkeyPatch) -> Generator[Mock]:
    read, write = os.pipe()
    proc = Mock(poll=Mock(return_value=None))
    proc.stdout = os.fdopen(read, "rb")
    proc.stdin = io.BytesIO()
    proc.writer = os.fdopen(write, "wb", buffering=0)
    monkeypatch.setattr(gate, "preview_browser", lambda _root: "/usr/bin/agent-browser")
    monkeypatch.setattr(gate.subprocess, "Popen", Mock(return_value=proc))
    try:
        yield proc
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.writer.close()


def test_preview_actions_rotate_handles_and_close_the_worker(build: Path, pipe: Mock) -> None:
    folder = build.parent
    access = gate.CommandGate()
    access.journal = Journal(folder, folder / "state")
    previews = preview.Previews(folder, access)
    ops = {op.name: op for op in previews.operations()}
    handle = ""
    sent = []
    for args in [
        {"path": "dist"},
        {"action": "viewport", "width": 360},
        {"action": "viewport", "width": 390, "height": 844},
        {"action": "click", "ref": "@e1"},
        {"action": "focus", "ref": "@e2"},
        {"action": "type", "ref": "@e2", "text": "note"},
        {"action": "key", "key": "Shift+Tab"},
        {"action": "wheel", "dx": 150, "dy": 640},
        {"action": "reload"},
    ]:
        if handle:
            args["handle"] = handle
        pipe.writer.write(b'{"controls":"result"}\n')
        op = ops["preview_interact" if handle else "preview_open"]
        result = op.run(args)
        assert "result" in result.text
        assert "Build unverified" in result.note
        previous = handle
        handle = result.note.split()[2].rstrip(".")
        assert handle != previous
        if previous:
            assert not ops["preview_close"].run({"handle": previous}).ok
        sent.append(json.loads(pipe.stdin.getvalue().splitlines()[-1]))
    assert sent == [
        ["open"],
        ["set", "viewport", "360", "800"],
        ["set", "viewport", "390", "844"],
        ["click", "@e1"],
        ["focus", "@e2"],
        ["fill", "@e2", "note"],
        ["press", "Shift+Tab"],
        ["mouse", "wheel", "640", "150"],
        ["reload"],
    ]
    assert ops["preview_close"].run({"handle": handle}).ok
    pipe.kill.assert_called_once()
    assert pipe.stdout.closed
    assert not previews.views


def test_unfinished_preview_reply_is_not_an_observation(build: Path, pipe: Mock) -> None:
    access = gate.CommandGate()
    access.journal = Journal(build.parent, build.parent / "state")
    previews = preview.Previews(build.parent, access)
    pipe.writer.write(b'{"controls":')
    pipe.writer.close()
    assert not previews.operations()[0].run({"path": "dist"}).ok
    assert not previews.views
    pipe.kill.assert_called_once()


@pytest.mark.parametrize("success", [True, False])
def test_browser_batch_expects_one_result_per_action(
    monkeypatch: pytest.MonkeyPatch, *, success: bool
) -> None:
    actions = [["open", "http://127.0.0.1/"], ["snapshot", "-i"]]

    def launch(argv: list[str], *, stdout: BinaryIO, **options: object) -> None:
        assert argv[-2:] == ["batch", "--bail"]
        raw = options["input"]
        assert isinstance(raw, bytes)
        assert json.loads(raw) == actions
        stdout.write(
            json.dumps(
                [
                    {"success": True, "result": {}},
                    {"success": success, "result": {"snapshot": "Demo"}},
                ]
            ).encode()
        )

    monkeypatch.setattr(gate.subprocess, "run", launch)
    if success:
        assert gate.browser_batch(actions) == [{}, {"snapshot": "Demo"}]
    else:
        with pytest.raises(ValueError, match="action failed"):
            gate.browser_batch(actions)


def test_reopen_reclaims_only_obsolete_copy_of_same_output(
    build: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = gate.CommandGate()
    access.journal = Journal(build.parent, build.parent / "state")
    views = preview.Previews(build.parent, access)

    def launch(*_: object) -> Mock:
        read, write = os.pipe()
        with os.fdopen(write, "wb") as writer:
            writer.write(b"{}\n")
        return Mock(poll=lambda: None, stdout=os.fdopen(read, "rb"), stdin=io.BytesIO())

    monkeypatch.setattr(preview, "launch_preview", launch)
    opened = views.operations()[0]
    try:
        assert opened.run({"path": "dist"}).ok
        assert opened.run({"path": "dist"}).ok
        assert not opened.run({"path": "dist"}).ok
        older = next(iter(views.views))
        (build / "index.html").write_text("updated")
        assert opened.run({"path": "dist"}).ok
        assert older not in views.views
        assert len(views.views) == 2
    finally:
        views.close()


def test_missing_preview_input_does_not_report_a_stale_handle(build: Path, pipe: Mock) -> None:
    access = gate.CommandGate()
    access.journal = Journal(build.parent, build.parent / "state")
    views = preview.Previews(build.parent, access)
    ops = {op.name: op for op in views.operations()}
    pipe.writer.write(b"{}\n")
    try:
        handle = ops["preview_open"].run({"path": "dist"}).note.split()[2].rstrip(".")
        for action, field in [("viewport", "width"), ("type", "ref"), ("wheel", "dy")]:
            result = ops["preview_interact"].run({"handle": handle, "action": action})
            assert not result.ok
            assert field in result.text
            assert "newest" not in result.text
        assert ops["preview_close"].run({"handle": handle}).ok
    finally:
        views.close()


def test_site_runtime_requires_bun_outside_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    for command in (None, "bun", str(project / "bin/bun")):
        monkeypatch.setattr(gate.shutil, "which", Mock(return_value=command))
        assert gate.site_runtime(project) is None
    binary = str(tmp_path / "tools/bun")
    monkeypatch.setattr(gate.shutil, "which", Mock(return_value=binary))
    assert gate.site_runtime(project) == binary


def test_site_reaps_failed_startup_and_does_not_inherit_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = Mock()
    failed.poll.return_value = 1
    launch = Mock(return_value=failed)
    monkeypatch.setenv("UNRELATED_ENVIRONMENT", "value")
    monkeypatch.setattr(gate.subprocess, "Popen", launch)
    with pytest.raises(ValueError, match="Bun did not confirm"):
        gate.start_site("/tools/bun", tmp_path, 5050)
    assert "UNRELATED_ENVIRONMENT" not in launch.call_args.kwargs["env"]
    assert launch.call_args.kwargs["env"]["PORT"] == "5050"
    failed.wait.assert_called_once()
    failed.stdin.close.assert_called_once()


def test_interactive_preview_separates_pixels_from_tool_text(build: Path, pipe: Mock) -> None:
    access = gate.CommandGate()
    access.journal = Journal(build.parent, build.parent / "state")
    views = preview.Previews(build.parent, access, visual=True)
    ops = {op.name: op for op in views.operations()}
    try:
        image = io.BytesIO()
        Image.new("RGB", (120, 80), "green").save(image, "PNG")
        frame = base64.b64encode(image.getvalue())
        pipe.writer.write(frame + b'\t{"measurements":{"width":120}}\n')
        opened = ops["preview_open"].run({"path": "dist"})
        assert opened.ok
        assert opened.look
        assert (opened.look.width, opened.look.height) == (120, 80)
        assert frame.decode() not in opened.text + opened.note
        assert json.loads(opened.text)["measurements"]["width"] == 120
        assert json.loads(pipe.stdin.getvalue().splitlines()[0]) == ["capture", "open"]
        handle = opened.note.split()[2].rstrip(".")
        pipe.writer.write(b'bad\t{"measurements":{"width":390}}\n')
        moved = ops["preview_interact"].run({"handle": handle, "action": "viewport", "width": 390})
        assert moved.ok
        assert moved.look is None
        assert "unavailable" in moved.note
        assert "bad" not in moved.text
    finally:
        views.close()


def test_inline_icons_are_allowed_without_external_image_hosts() -> None:
    directives = [part.strip() for part in preview_worker.CSP.split(";")]
    assert "img-src 'self' data:" in directives
    assert "default-src 'self'" in directives
    assert "object-src 'none'" in directives


def test_placeholder_links_trigger_actionable_preview_feedback(build: Path, pipe: Mock) -> None:
    access = gate.CommandGate()
    access.journal = Journal(build.parent, build.parent / "state")
    views = preview.Previews(build.parent, access)
    pipe.writer.write(b'{"measurements":{"exampleLinkCount":1,"downloadMismatchCount":1}}\n')
    try:
        result = views.operations()[0].run({"path": "dist"})
        assert result.ok
        assert "plain text" in result.note
        assert "download" in result.note
    finally:
        views.close()

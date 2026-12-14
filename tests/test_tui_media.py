"""Real prompt editing and the tester model request for pasted media."""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from PIL import Image
from prompt_toolkit.application import create_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from test_tester_cli import FakeGateway

from jarvis import pictures
from jarvis.client import creds, gate
from jarvis.client.runtime import RuntimeOptions, build_tester_runtime
from jarvis.pictures import prepare
from jarvis.tui import activity
from jarvis.tui.composer import Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.followups import FollowUps
from jarvis.tui.footer import StatusInfo
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode

if TYPE_CHECKING:
    from pathlib import Path

    from prompt_toolkit.application import Application


def png() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (48, 24), "green").save(stream, "PNG", icc_profile=b"private profile")
    return stream.getvalue()


def test_paste_into_prompt_and_send_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private path.png"
    path.write_bytes(png())
    history = tmp_path / "history"
    monkeypatch.setattr(gate, "clipboard", Mock(return_value=("image/png", png())))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(
            tmp_path,
            StatusInfo("demo"),
            on_cycle_mode=lambda: PermissionMode.ASK,
            history_file=history,
        )
        pipe.send_text(f"compare \x16 and \x1b[200~{path.as_uri()}\x1b[201~\r")
        assert editor.prompt() == "compare [Image #1] and [Image #2]"
        photos = editor.take_pictures()
        assert len(photos) == 2
        assert not editor.take_pictures()
        assert all(
            pic.width == 48 and "icc_profile" not in Image.open(io.BytesIO(pic.data)).info
            for pic in photos
        )
        pipe.send_text("\x16\x7fordinary\r")
        assert editor.prompt() == "ordinary"
        assert not editor.take_pictures()
    assert "Image #" not in history.read_text()
    assert "private path" not in history.read_text()


def test_video_paste_samples_frames_and_command_text_stays_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frames = Mock(return_value=[png()] * 4)
    monkeypatch.setattr(gate, "video_frames", frames)
    monkeypatch.setattr(gate, "clipboard", Mock(return_value=("video/mp4", b"clip")))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("demo"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("\x16 what changed?\r")
        assert editor.prompt() == "[Video #1 · 4 frames] what changed?"
        assert len(editor.take_pictures()) == 4
        frames.assert_called_once_with(b"clip")
        pipe.send_text("\x1b[200~https://example.org/movie.mp4\x1b[201~\r")
        assert editor.prompt() == "https://example.org/movie.mp4"
        assert not editor.take_pictures()


def test_interactive_request_includes_pixels_only_in_current_call(tmp_path: Path) -> None:

    creds.save(creds.Credentials("https://example.com", "acc-2", "ref-2", 9e9), state_dir=tmp_path)
    gateway = FakeGateway()
    agent = build_tester_runtime(
        tmp_path,
        options=RuntimeOptions(
            state_dir=tmp_path, transport=gateway.transport(), channel="interactive"
        ),
    ).agent
    photo = prepare(png(), "image", drop_metadata=True)
    runner = TurnRunner(TuiConsole(file=io.StringIO()), tmp_path)
    turn = runner.run(agent, "What color?", pictures=(photo,))
    assert not turn.error
    data = json.loads(gateway.requests[-1].content)
    parts = data["messages"][-1]["content"]
    assert any(part.get("image_url", {}).get("url") == photo.data_url() for part in parts)
    agent.memory.save(tmp_path / "memory")
    assert photo.data_url() not in (tmp_path / "memory").read_text()
    runner.run(agent, "next")
    assert photo.data_url() not in gateway.requests[-1].content.decode()


def test_busy_backspace_removes_the_whole_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "clipboard", Mock(return_value=("image/png", png())))
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("demo")
    buf = Buffer()
    keys = []
    followups = FollowUps(status)
    display = activity.Activity(
        lambda: ("", "Thinking", "", ""),
        keys.append,
        status=status,
        buffer=buf,
        followups=followups,
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("before\x16\x7f after\r\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert followups.take() == ["before after"]


def test_retyping_deleted_marker_never_recovers_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "clipboard", Mock(return_value=("image/png", png())))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("demo"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("\x16\x7fNow explain [Image #1]\r")
        assert editor.prompt() == "Now explain [Image #1]"
        assert not editor.take_pictures()


@pytest.mark.parametrize("prefix", ["!echo ", "/rename "])
def test_expanded_command_cannot_consume_attachments(
    prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "clipboard", Mock(return_value=("image/png", png())))
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        status = StatusInfo("demo")
        editor = Composer(tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK)

        def check(app: Application[str]) -> None:
            if status.notice and not app.is_done:
                pipe.send_text("\x03done\r")

        editor.viewport.session.app.after_render += check
        pipe.send_text("\x1b[200~" + prefix + "a" * 520 + "\x1b[201~\x16\r")
        assert editor.prompt() == "done"
        assert not editor.take_pictures()


def test_native_oversized_image_never_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    huge = Mock(width=10000, height=10000)
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("PIL.ImageGrab.grabclipboard", Mock(return_value=huge))
    with pytest.raises(ValueError, match="large"):
        gate.clipboard()
    huge.save.assert_not_called()
    monkeypatch.setattr(
        "PIL.ImageGrab.grabclipboard", Mock(side_effect=Image.DecompressionBombError())
    )
    with pytest.raises(ValueError, match="large"):
        gate.clipboard()


def test_attachment_labels_are_never_owner_words(tmp_path: Path) -> None:
    agent = Mock()
    agent.handle.return_value = "ok"
    runner = TurnRunner(TuiConsole(file=io.StringIO()), tmp_path)
    for marked, words in [
        ("[Video #1 · 4 frames] Describe it", "Describe it"),
        ("explain 4 [Image #1]", "explain 4"),
        ("[Image #1]", ""),
    ]:
        photo = prepare(png(), "Video #1 frame #1" if marked.startswith("[Video") else "Image #1")
        runner.run(agent, marked, pictures=(photo,))
        assert agent.handle.call_args.args[0] == words
        assert agent.handle.call_args.kwargs["pictures"] == (photo,)


def test_linked_media_paths_do_not_attach_content(tmp_path: Path) -> None:
    folder = tmp_path / "local"
    folder.mkdir()
    image = folder / "tiny.png"
    image.write_bytes(png())
    linked = tmp_path / "other"
    linked.symlink_to(folder, target_is_directory=True)
    status = StatusInfo("project")
    buf = Buffer()
    status.media.paste(buf, status, str(linked / image.name))
    assert not buf.text
    assert status.notice
    assert not status.media.items


def test_video_reader_only_uses_local_input_and_omits_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(side_effect=[Mock(stdout=b"20"), *(Mock(stdout=b"frame") for _ in range(4))])
    monkeypatch.setattr("subprocess.run", run)
    assert gate.video_frames(b"clip") == [b"frame"] * 4
    assert len(run.call_args_list) == 5
    for index, call in enumerate(run.call_args_list):
        command = call.args[0]
        assert command[command.index("-i") + 1] == "fd:"
        assert command[command.index("-protocol_whitelist") + 1] == "fd"
        assert command[command.index("-format_whitelist") + 1] == "mov,matroska,webm"
        assert 0 < call.kwargs["timeout"] <= 5
        if index:
            assert "-an" in command
            assert "-nostdin" in command
            assert command[command.index("-ss") + 1] == f"{5 * (index - 1)}.0"
            assert command[command.index("-frames:v") + 1] == "1"


def test_image_reference_in_typed_text_is_preserved(tmp_path: Path) -> None:
    runner = TurnRunner(TuiConsole(file=io.StringIO()), tmp_path)
    agent = Mock()
    agent.handle.return_value = "ok"
    runner.run(agent, "[Image #7] Compare to [Image #4]", pictures=(prepare(png(), "Image #7"),))
    assert agent.handle.call_args.args[0] == "Compare to [Image #4]"


def test_media_open_refuses_a_replaced_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    image = chosen / "one.png"
    image.write_bytes(png())
    (other / image.name).write_bytes(png())
    lookup = pictures.pasted_path

    def swap(text: str, home: Path, *, suffixes: frozenset[str]) -> Path | None:
        found = lookup(text, home, suffixes=suffixes)
        assert found == image
        chosen.rename(tmp_path / "original")
        chosen.symlink_to(other, target_is_directory=True)
        return found

    status = StatusInfo("project")
    monkeypatch.setattr(pictures, "pasted_path", swap)
    status.media.paste(Buffer(), status, str(image))
    assert status.notice
    assert not status.media.items

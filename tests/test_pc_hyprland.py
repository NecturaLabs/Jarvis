"""Hyprland's own socket: what it lists is read whole, in time, or said to be unknown."""

import contextlib
import json
import os
import socket
import threading
from pathlib import Path

import pytest

from jarvis_host.pc import hyprland


def _serve(
    path: Path, answer: bytes, *, delay: threading.Event | None = None
) -> tuple[threading.Thread, list[bytes]]:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    asked: list[bytes] = []

    def answer_once() -> None:
        with server:
            conn, _ = server.accept()
            with conn:
                asked.append(conn.recv(64))
                if delay is not None:
                    delay.wait(5)
                with contextlib.suppress(BrokenPipeError):  # a client that gave up
                    conn.sendall(answer)

    thread = threading.Thread(target=answer_once, daemon=True)
    thread.start()
    return thread, asked


def _hypr_dir(monkeypatch: pytest.MonkeyPatch) -> Path:
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    folder = runtime / "hypr" / "sig"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    return folder / ".socket.sock"


def _windows(timeout_s: float = hyprland.HYPR_TIMEOUT_S) -> list[dict[str, object]] | None:
    return hyprland.listing(b"j/clients", timeout_s)


def test_windows_are_read_from_hyprlands_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _hypr_dir(monkeypatch)
    clients = [
        {"pid": 4242, "title": "The Orbit", "class": "steam_app_1"},
        {"pid": "x", "title": 3},
        {"title": "no pid"},
    ]
    thread, asked = _serve(path, json.dumps(clients).encode())

    windows = _windows()

    thread.join(5)
    assert windows == clients
    assert asked == [b"j/clients"]


def test_a_hyprland_socket_nobody_answers_is_an_unreadable_window_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _hypr_dir(monkeypatch)

    assert _windows() is None


@pytest.mark.parametrize("signature", ["", "../../etc", "a/b"])
def test_an_unusable_instance_signature_means_no_windows(
    monkeypatch: pytest.MonkeyPatch, signature: str
) -> None:
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", signature)

    assert hyprland.socket_path() is None
    assert _windows() is None


def test_a_signature_that_leaves_hyprlands_folder_is_not_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    (runtime / "hypr").mkdir()
    (runtime / "elsewhere").mkdir()
    thread, asked = _serve(runtime / "elsewhere" / ".socket.sock", b"[]")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "../elsewhere")

    assert _windows(0.1) is None
    assert asked == []
    with socket.socket(socket.AF_UNIX) as poke:  # let the waiting server end
        poke.connect(str(runtime / "elsewhere" / ".socket.sock"))
    thread.join(5)


def test_a_slow_hyprland_socket_gives_up_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _hypr_dir(monkeypatch)
    release = threading.Event()
    thread, _ = _serve(path, b"[]", delay=release)

    assert _windows(0.1) is None

    release.set()
    thread.join(5)


def test_an_answer_that_is_not_json_is_an_unreadable_window_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _hypr_dir(monkeypatch)
    thread, _ = _serve(path, b"not json")

    assert _windows() is None
    thread.join(5)


def test_an_oversized_hyprland_answer_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _hypr_dir(monkeypatch)
    monkeypatch.setattr(hyprland, "MAX_HYPR_BYTES", 100)
    clients = [{"pid": 4000 + n, "title": f"window {n}", "class": "c"} for n in range(20)]
    answer = json.dumps(clients).encode()
    assert len(answer) > 100
    thread, _ = _serve(path, answer)

    assert _windows() is None

    thread.join(5)

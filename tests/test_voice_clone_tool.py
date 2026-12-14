"""`tools/voice_clone.py` and `tools/get_speech_tools.py`: what they refuse, fetch and leave."""

import hashlib
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import get_speech_tools
import httpx
import pytest
import voice_clone
from get_singer import Download, DownloadError

from jarvis import config
from jarvis_host.audio.clean import CLEANER_MODEL
from jarvis_host.cloning.judges import FILES, JUDGES

if TYPE_CHECKING:
    from collections.abc import Callable

BODY = b"the pinned release"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setattr(config, "load", lambda: config.Config(data_dir=folder))
    return folder


@pytest.mark.parametrize("name", ["../me", "Me", "", "a/b", "-x", "x" * 41])
def test_a_voice_name_is_never_a_path(
    data_dir: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert voice_clone.main(["build", "--mic", "--", name]) == 1
    assert "is no name for a voice" in capsys.readouterr().err
    assert not list(data_dir.iterdir())


def test_missing_models_are_named_with_what_fetches_them(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert voice_clone.main(["build", "me", "--mic"]) == 1

    said = capsys.readouterr().err
    assert CLEANER_MODEL in said
    assert "tools/get_speech_tools.py" in said
    assert not list(data_dir.iterdir())


def test_pockettts_build_reports_missing_models(
    data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert voice_clone.main(["build", "me", "--engine", "pockettts", "--mic"]) == 1

    said = capsys.readouterr().err
    assert "mimi_encoder.onnx" in said
    assert "tools/get_speech_tools.py" in said
    assert not list(data_dir.iterdir())


def test_a_voice_never_made_cannot_speak(
    data_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for file in FILES:
        (data_dir / JUDGES).mkdir(parents=True, exist_ok=True)
        (data_dir / JUDGES / file).touch()

    assert voice_clone.main(["say", "me", "Hello.", "--out", str(tmp_path / "x.wav")]) == 1
    assert "no voice is called me" in capsys.readouterr().err
    assert not (tmp_path / "x.wav").exists()


def _part(name: str) -> Download:
    digest = hashlib.sha256(BODY).hexdigest()
    return Download(f"https://example.invalid/{name}", len(BODY), digest, name)


@pytest.fixture
def client() -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=BODY))
    )


def _exporter(code: int, *, writes: bool) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        folder, made = Path(command[-2]), Path(command[-1])
        assert (folder / "weights.pt").read_bytes() == BODY
        if writes:
            made.write_bytes(b"onnx")
        return subprocess.CompletedProcess(command, code)

    return run


def test_a_checkpoint_becomes_one_model_file_and_leaves_nothing_else(
    tmp_path: Path, client: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_speech_tools.subprocess, "run", _exporter(0, writes=True))
    target = tmp_path / "clean" / "model.onnx"

    get_speech_tools.export("cleaner", (_part("weights.pt"), _part("net.py")), target, client)
    assert target.read_bytes() == b"onnx"
    assert list(target.parent.iterdir()) == [target]

    target.write_bytes(b"already there")
    get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)
    assert target.read_bytes() == b"already there"


@pytest.mark.parametrize(("code", "writes"), [(1, True), (0, False)])
def test_a_failed_export_puts_nothing_in_place(
    tmp_path: Path,
    client: httpx.Client,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    writes: bool,
) -> None:
    monkeypatch.setattr(get_speech_tools.subprocess, "run", _exporter(code, writes=writes))
    target = tmp_path / "clean" / "model.onnx"

    with pytest.raises(DownloadError, match="could not turn cleaner"):
        get_speech_tools.export("cleaner", (_part("weights.pt"),), target, client)

    assert not list(target.parent.iterdir())


def test_every_download_names_a_pinned_revision() -> None:
    items = [*get_speech_tools.CLEANER_PARTS, *get_speech_tools.NATURAL_PARTS]
    items += [item for group in get_speech_tools.READY.values() for item in group]

    for item in items:
        assert item.url.startswith("https://")
        assert len(item.sha256) == 64
        assert not any(part in item.url for part in ("/main/", "/master/", "/latest/"))

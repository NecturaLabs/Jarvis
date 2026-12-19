"""Which Whisper runs use the graphics card: those whose model fits in its free memory."""

import subprocess
from typing import TYPE_CHECKING

import numpy as np
import pytest

from jarvis_host.audio import stt as audio_stt
from jarvis_host.audio import transcribe
from jarvis_host.audio.cardroom import NO_CARD, gpu_build, on_card
from jarvis_host.sysinfo import Gpu

if TYPE_CHECKING:
    from pathlib import Path

GIB = 1 << 30
SILENCE = np.zeros(1600, np.int16)


def _card(free: int | None, total: int | None = 20 * GIB) -> Gpu:
    used = None if free is None or total is None else total - free
    return Gpu(0, used, total, None)


def _on(engine: str, model: Path | None, card: Gpu | None, *, built: bool = True) -> bool:
    return on_card(engine, model, card=lambda: card, built_for_it=lambda: built)


@pytest.fixture
def model(tmp_path: Path) -> Path:
    """Return a model file of 1.5 GiB that takes no room on the disk."""
    path = tmp_path / "ggml-test.bin"
    with path.open("wb") as file:
        file.truncate(3 * GIB // 2)
    return path


@pytest.mark.parametrize("engine", ["", "whisper"])
def test_a_run_uses_a_card_with_room_for_its_model_and_no_other(engine: str, model: Path) -> None:
    # 2.0 GiB was measured for this size of model. 2026-12-09: two requests took 9.6 and 7.4 s, the
    # local model moved off a full card for Whisper.
    assert _on(engine, model, _card(5 * GIB // 2))
    assert not _on(engine, model, _card(2 * GIB))


@pytest.mark.parametrize("card", [None, _card(None), _card(None, None)])
def test_a_card_that_cannot_be_read_counts_as_having_room(card: Gpu | None, model: Path) -> None:
    assert _on("whisper", model, card)


def test_a_model_whose_size_is_not_known_counts_as_fitting(model: Path) -> None:
    assert _on("whisper", None, _card(0))
    assert _on("whisper", model.with_name("never-downloaded"), _card(0))


def test_another_engine_and_a_build_without_the_card_never_use_it(model: Path) -> None:
    assert not _on("gguf", model, _card(20 * GIB))
    assert not _on("whisper", model, _card(20 * GIB), built=False)


@pytest.mark.parametrize(("build", "uses"), [("voxtype-vulkan", True), ("voxtype-avx512", False)])
def test_the_build_is_told_by_what_the_program_links_to(
    build: str, uses: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / build).write_text("")
    (tmp_path / build).chmod(0o755)
    (tmp_path / "program").symlink_to(tmp_path / build)
    monkeypatch.setattr(
        "jarvis_host.audio.cardroom.shutil.which", lambda _name: str(tmp_path / "program")
    )

    assert gpu_build() is uses


def test_a_pc_without_voxtype_has_no_build_for_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvis_host.audio.cardroom.shutil.which", lambda _name: None)

    assert not gpu_build()


@pytest.mark.parametrize("hide", [True, False])
def test_a_run_kept_off_the_card_finds_no_driver(
    hide: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEPT", "yes")
    seen: list[dict[str, str]] = []

    def run(
        cmd: list[str], *, env: dict[str, str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        seen.append(env)
        return subprocess.CompletedProcess(cmd, 0, b"Pause.\n", b"")

    assert transcribe(SILENCE, "whisper", "m", hide_card=hide, run=run) == "Pause."
    assert (seen[0].items() >= NO_CARD.items()) is hide
    assert seen[0]["KEPT"] == "yes"


def test_a_transcription_is_started_with_the_environment_it_is_given() -> None:
    done = audio_stt.run_stoppable(
        ["sh", "-c", 'echo "$VK_LOADER_DRIVERS_DISABLE"'], timeout=10, env=dict(NO_CARD)
    )

    assert done.stdout == b"*\n"

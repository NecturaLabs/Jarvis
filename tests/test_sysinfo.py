"""The memory of the graphics card, read from a fake /sys tree."""

from typing import TYPE_CHECKING

from jarvis_host.sysinfo import Gpu, Sampler

if TYPE_CHECKING:
    from pathlib import Path


def _card(sys: Path, name: str, **figures: str) -> None:
    folder = sys / "class/drm" / name / "device"
    folder.mkdir(parents=True)
    for figure, text in figures.items():
        (folder / f"mem_info_vram_{figure}").write_text(text, encoding="utf-8")


def test_the_card_with_the_most_memory_counts(tmp_path: Path) -> None:
    _card(tmp_path, "card0", total="500\n", used="400\n")
    _card(tmp_path, "card1", total="2000\n", used="30\n")
    _card(tmp_path, "card2")
    assert Sampler(tmp_path).gpu() == Gpu(30, 2000)


def test_a_figure_that_cannot_be_read_is_left_out(tmp_path: Path) -> None:
    assert Sampler(tmp_path).gpu() is None
    _card(tmp_path, "card0", total="no number")
    assert Sampler(tmp_path).gpu() is None
    _card(tmp_path, "card1", total="500", used="")
    assert Sampler(tmp_path).gpu() == Gpu(None, 500)

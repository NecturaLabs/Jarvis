"""The chat window's parts alone: command suggestions, kept input, PC load and the toolbar."""

import asyncio
import io
from datetime import UTC, datetime
from typing import TYPE_CHECKING, override

import pytest
from rich.console import Console
from textual.app import App, ComposeResult
from textual.widgets import Markdown

from jarvis.activity import Shown
from jarvis.agent import ContextUse
from jarvis.chat import commands
from jarvis.chat.history import InputHistory
from jarvis.chat.widgets import (
    ReplyMarkdown,
    duration,
    entry_renderable,
    footer_line,
    link_opens,
    meter,
    tokens_short,
    toolbar,
    worked_line,
)
from jarvis.sysinfo import Gpu, Sampler, Stats, amdgpu_product, short_cpu_name

if TYPE_CHECKING:
    from pathlib import Path

GIB = 1024**3


def _plain(renderable: object) -> str:
    console = Console(width=300, record=True, color_system=None, file=io.StringIO())
    console.print(renderable)
    return console.export_text().strip()


# Commands


def test_the_model_command_lists_each_model_by_name_with_its_use() -> None:
    def models() -> dict[str, tuple[str, str]]:
        return {"normal": ("Flash", "Everyday use"), "coding": ("Flash Coder", "Programming")}

    found = commands.suggest("/model ", models)

    assert [(s.value, s.label, s.about) for s in found] == [
        ("/model normal", "Flash", "normal \N{MIDDLE DOT} Everyday use"),
        ("/model coding", "Flash Coder", "coding \N{MIDDLE DOT} Programming"),
    ]
    assert [s.value for s in commands.suggest("/model co", models)] == ["/model coding"]


def test_the_model_command_offers_the_modes_alone_when_the_models_are_unknown() -> None:
    found = commands.suggest("/model ", dict)

    assert [(s.label, s.about) for s in found] == [("normal", ""), ("coding", "")]


def test_a_prefix_comes_before_letters_in_order() -> None:
    found = [s.value.strip() for s in commands.suggest("/c")]

    assert found[:4] == ["/clear", "/compact", "/context", "/config"]
    assert "/copy" in found


def test_letters_in_order_find_a_command() -> None:
    assert [s.value for s in commands.suggest("/cmpt")] == ["/compact"]


def test_a_command_with_arguments_offers_them_after_a_space() -> None:
    assert [s.value for s in commands.suggest("/verbosity ")] == [
        "/verbosity replies",
        "/verbosity steps",
        "/verbosity everything",
    ]
    assert [s.value for s in commands.suggest("/verbosity ev")] == ["/verbosity everything"]


@pytest.mark.parametrize("value", ["hello", "", "/clear now", "/nope ", "/help\nmore"])
def test_nothing_is_suggested_outside_a_command(value: str) -> None:
    assert commands.suggest(value) == []


def test_aliases_find_their_command() -> None:
    quit_command = commands.find("/quit")  # the owner asked for /exit; /quit still works
    clear_command = commands.find("/new")

    assert quit_command is not None
    assert quit_command.name == "/exit"
    assert clear_command is not None
    assert clear_command.name == "/clear"
    assert commands.find("/nonsense") is None


# Kept input


def test_the_history_keeps_its_size_and_skips_a_repeat(tmp_path: Path) -> None:
    kept = tmp_path / "history"
    history = InputHistory(kept, 3)
    for line in ("a", "b", "b", "c", "d"):
        history.add(line)

    assert history.entries == ["b", "c", "d"]
    assert InputHistory(kept, 3).entries == ["b", "c", "d"]


def test_a_damaged_history_line_is_skipped(tmp_path: Path) -> None:
    kept = tmp_path / "history"
    kept.write_text('"one"\nnot json\n42\n"two"\n', encoding="utf-8")

    assert InputHistory(kept, 10).entries == ["one", "two"]


def test_a_size_of_0_keeps_nothing(tmp_path: Path) -> None:
    kept = tmp_path / "history"
    history = InputHistory(kept, 0)
    history.add("secret")

    assert not kept.exists()


# PC load


def _tree(root: Path) -> tuple[Path, Path]:
    proc, sys = root / "proc", root / "sys"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n", encoding="utf-8")
    (proc / "cpuinfo").write_text("model name\t: Test CPU 9000\n", encoding="utf-8")
    cpu = sys / "class/hwmon/hwmon7"
    cpu.mkdir(parents=True)
    (cpu / "name").write_text("k10temp\n", encoding="utf-8")
    (cpu / "temp1_label").write_text("Tctl\n", encoding="utf-8")
    (cpu / "temp1_input").write_text("51500\n", encoding="utf-8")
    for name, vram in (("card0", 2 * GIB), ("card1", 20 * GIB)):
        card = sys / f"class/drm/{name}/device"
        card.mkdir(parents=True)
        (card / "mem_info_vram_total").write_text(f"{vram}\n", encoding="utf-8")
        (card / "mem_info_vram_used").write_text(f"{vram // 2}\n", encoding="utf-8")
        (card / "gpu_busy_percent").write_text("41\n" if name == "card1" else "3\n")
        hwmon = card / "hwmon/hwmon3"
        hwmon.mkdir(parents=True)
        (hwmon / "temp2_label").write_text("junction\n", encoding="utf-8")
        (hwmon / "temp2_input").write_text("67000\n", encoding="utf-8")
    return proc, sys


def _stat(proc: Path, busy: int, idle: int) -> None:
    (proc / "stat").write_text(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\n", encoding="utf-8")


def test_the_sampler_reads_load_memory_and_the_biggest_card(tmp_path: Path) -> None:
    proc, sys = _tree(tmp_path)
    sampler = Sampler(proc, sys)
    _stat(proc, 100, 900)
    first = sampler.sample()
    _stat(proc, 130, 970)

    stats = sampler.sample()

    assert first.cpu_percent is None
    assert stats.cpu_percent == pytest.approx(30.0)
    assert stats.cpu_temperature_c == pytest.approx(51.5)
    assert (stats.ram_used, stats.ram_total) == (750 * 1024, 1000 * 1024)
    assert stats.gpu == Gpu(41, 10 * GIB, 20 * GIB, 67.0)
    assert sampler.specs().cpu_model == "Test CPU 9000"


def test_the_processor_is_named_without_boilerplate_and_counts_its_cores(tmp_path: Path) -> None:
    proc, sys = _tree(tmp_path)
    (proc / "cpuinfo").write_text(
        "model name\t: AMD Ryzen 7 9800X3D 8-Core Processor\ncpu cores\t: 8\n", encoding="utf-8"
    )

    specs = Sampler(proc, sys).specs()

    assert short_cpu_name(specs.cpu_model) == "AMD Ryzen 7 9800X3D"
    assert specs.cpu_cores == 8
    assert short_cpu_name("Intel(R) Core(TM) i7-8700K CPU @ 3.70GHz") == "Intel Core i7-8700K"
    assert short_cpu_name("AMD Ryzen 5 5600G with Radeon Graphics") == "AMD Ryzen 5 5600G"


def test_an_amd_card_is_named_by_its_revision_not_its_chip(tmp_path: Path) -> None:
    table = tmp_path / "amdgpu.ids"
    table.write_text(
        "# List of AMDGPU IDs\n"
        "744C,\tC8,\tAMD Radeon RX 7900 XTX\n"
        "744C,\tCC,\tAMD Radeon RX 7900 XT\n",
        encoding="utf-8",
    )

    assert amdgpu_product("0x744c", "0xcc", table) == "AMD Radeon RX 7900 XT"
    assert amdgpu_product("0x744c", "0xc8", table) == "AMD Radeon RX 7900 XTX"
    assert not amdgpu_product("0x744c", "0xff", table)


def test_missing_files_leave_their_figures_out(tmp_path: Path) -> None:
    stats = Sampler(tmp_path / "proc", tmp_path / "sys").sample()

    assert stats == Stats(None, None, None, None, None)


# The toolbar


def test_the_toolbar_shows_each_figure_it_has() -> None:
    stats = Stats(7.5, 53.0, 33 * GIB, 60 * GIB, Gpu(41, 10 * GIB, 20 * GIB, 67.0))
    use = ContextUse(9100, 24576, 5100, 2400, 12000, 1, summarized=False)

    line = _plain(toolbar("", stats, use))

    # Figures have a fixed width (a percentage is three cells, a temperature three and its sign).
    for part in (
        "CPU  8% 53°",
        "GPU 41% 67°",
        "VRAM 10.0/20.0G",
        "RAM 33.0/60.0G",
        "9.1k/24.6k",
    ):
        assert part in line
    assert "compacts soon" not in line
    assert line.count(" · ") == 3  # one quiet separator between the load's figures


def test_the_toolbar_gives_temperatures_in_the_owners_unit() -> None:
    stats = Stats(7.5, 53.0, 33 * GIB, 60 * GIB, Gpu(41, 10 * GIB, 20 * GIB, 93.0))

    line = _plain(toolbar("", stats, None, unit="fahrenheit"))

    assert "CPU  8% 127°" in line  # 53 °C
    assert "GPU 41% 199°" in line  # 93 °C, three cells
    assert "53°" not in line


def test_the_toolbar_keeps_its_width_as_the_figures_change() -> None:
    use = ContextUse(900, 24576, 5100, 2400, 12000, 1, summarized=False)
    busy = ContextUse(24000, 24576, 5100, 2400, 12000, 1, summarized=False)
    low = Stats(0.0, 9.0, 3 * GIB, 60 * GIB, Gpu(0, 1 * GIB, 20 * GIB, 40.0))
    high = Stats(100.0, 100.0, 59 * GIB, 60 * GIB, Gpu(100, 19 * GIB, 20 * GIB, 100.0))

    quiet, loaded = toolbar("", low, use, 100), toolbar("", high, busy, 100)

    assert quiet.cell_len == loaded.cell_len == 100
    assert _plain(quiet).index("context") == _plain(loaded).index("context")  # nothing moves


def test_the_toolbar_fits_a_narrow_window_on_one_line() -> None:
    stats = Stats(7.5, 53.0, 33 * GIB, 60 * GIB, Gpu(41, 10 * GIB, 20 * GIB, 67.0))
    use = ContextUse(9100, 24576, 5100, 2400, 12000, 1, summarized=False)

    wide = toolbar("", stats, use, width=200)
    narrow = toolbar("", stats, use, width=90)
    narrower = toolbar("", stats, use, width=76)
    narrowest = toolbar("", stats, use, width=66)

    assert "°" in _plain(wide)
    assert wide.cell_len == 200
    assert _plain(wide).endswith("9.1k/24.6k")  # the context ends on the window's last cell
    assert narrow.cell_len == 90
    assert "°" not in _plain(narrow)  # the temperatures go first
    for part in ("CPU  8%", "GPU 41%", "VRAM 10.0/20.0G", "RAM 33.0/60.0G", "9.1k/24.6k"):
        assert part in _plain(narrow)
    assert narrower.cell_len == 76  # then half the meter and the tenths of a gigabyte
    for part in ("CPU  8%", "GPU 41%", "VRAM 10/20G", "RAM 33/60G", "9.1k/24.6k"):
        assert part in _plain(narrower)
    assert narrowest.cell_len == 66  # whole items go after that, the processor first
    assert "CPU" not in _plain(narrowest)
    for part in ("GPU", "VRAM 10/20G", "RAM 33/60G", "context", "9.1k/24.6k"):
        assert part in _plain(narrowest)


def test_the_toolbar_never_cuts_a_word_however_narrow_the_window() -> None:
    stats = Stats(7.5, 53.0, 33 * GIB, 60 * GIB, Gpu(41, 10 * GIB, 20 * GIB, 67.0))
    use = ContextUse(9100, 24576, 5100, 2400, 12000, 1, summarized=False)

    for width in (44, 36, 28, 18, 12):
        line = toolbar("", stats, use, width)
        assert line.cell_len <= width, width
        assert _plain(line).rstrip().endswith("9.1k/24.6k"), width  # the context is what stays
    assert "RAM" in _plain(toolbar("", stats, use, 36))
    assert _plain(toolbar("", stats, use, 12)).strip() == "9.1k/24.6k"


def test_the_compacts_soon_warning_gives_way_before_the_context_is_cut() -> None:
    stats = Stats(7.5, 53.0, 33 * GIB, 60 * GIB, Gpu(41, 10 * GIB, 20 * GIB, 67.0))
    use = ContextUse(20000, 24576, 5100, 11000, 12000, 9, summarized=False)

    for width in (60, 44, 36, 26, 20, 12):
        line = toolbar("", stats, use, width)
        assert line.cell_len <= width, width
        assert "24.6k" in _plain(line), width  # the context itself stays
    assert "compacts soon" in _plain(toolbar("", stats, use, 120))
    assert (
        _plain(toolbar("", stats, use, 20)).rstrip().endswith("!")
    )  # a mark where the words do not fit
    assert "compacts soon" not in _plain(toolbar("", stats, use, 20))


def test_the_footer_drops_the_least_useful_part_first_and_never_cuts_a_word() -> None:
    hints = (
        "? for shortcuts · every step and its result (ctrl+o)",
        "? for shortcuts · ctrl+o: steps",
        "? for shortcuts",
    )
    status = "voice inactive · model server not running"

    assert footer_line(hints, status, 120) == (hints[0], status)
    assert footer_line(hints, status, 90) == (hints[0], "voice inactive")  # the status's end goes
    assert footer_line(hints, status, 60) == (hints[1], "voice inactive")  # then the longer hint
    assert footer_line(hints, status, 40) == (hints[1], "")  # then the rest of the status
    assert footer_line(hints, status, 10) == (hints[2], "")
    assert footer_line(hints, "", 60) == (hints[0], "")


def test_the_toolbar_warns_before_the_conversation_is_compacted() -> None:
    use = ContextUse(20000, 24576, 5100, 11000, 12000, 9, summarized=False)

    assert "compacts soon" in _plain(toolbar("", None, use))


def test_the_toolbar_leaves_out_what_it_does_not_know() -> None:
    assert not _plain(toolbar("", Stats(None, None, None, None, None), None))


@pytest.mark.parametrize(("count", "shown"), [(950, "950"), (7600, "7.6k"), (24576, "24.6k")])
def test_token_counts_read_short(count: int, shown: str) -> None:
    assert tokens_short(count) == shown


def test_a_meter_fills_to_its_share_and_never_past_it() -> None:
    assert _plain(meter(0.5, 10)) == "\N{BOX DRAWINGS HEAVY HORIZONTAL}" * 5 + (
        "\N{BOX DRAWINGS LIGHT HORIZONTAL}" * 5
    )  # the share reads without colour
    assert len(meter(1.7, 10)) == 10
    assert meter(0.3, 10).spans[0].style == "green"
    assert meter(0.75, 10).spans[0].style == "yellow"
    assert meter(0.95, 10).spans[0].style == "red"


@pytest.mark.parametrize(("busy", "colour"), [(12.0, ""), (75.0, "yellow"), (95.0, "red")])
def test_a_load_figure_is_coloured_only_when_it_is_high(busy: float, colour: str) -> None:
    line = toolbar("", Stats(busy, 53.0, None, None, None), None)
    at = line.plain.index(f"{busy:.0f}%")
    found = [str(s.style) for s in line.spans if s.start <= at < s.end and str(s.style)]

    assert found == ([colour] if colour else [])


# Entries


def test_a_steps_details_are_quiet_beside_its_bold_name() -> None:
    console = Console(width=120, file=io.StringIO(), color_system="standard")
    shown = Shown("", "step", "Web search", note='"red pandas"')

    segments = list(console.render(entry_renderable(shown)))

    name = next(s for s in segments if "Web search" in s.text)
    detail = next(s for s in segments if "red pandas" in s.text)
    assert name.style is not None
    assert name.style.bold
    assert detail.style is None or not detail.style.bold


@pytest.mark.parametrize(
    ("seconds", "said"),
    [(0.4, "1s"), (33.6, "34s"), (60, "1m 0s"), (281.2, "4m 41s"), (3725, "1h 2m")],
)
def test_how_long_a_reply_took_is_said_as_claude_code_says_it(seconds: float, said: str) -> None:
    assert duration(seconds) == said


def test_the_line_under_a_reply_says_how_long_when_and_how_fast() -> None:
    done = datetime(2026, 11, 21, 19, 37, tzinfo=UTC)

    assert (
        worked_line(281.2, done, 50.4, twelve_hour=True)
        == "Worked for 4m 41s · done 7:37 PM · 50 TPS"
    )
    assert worked_line(33.6, done, None, twelve_hour=False) == "Worked for 34s · done 19:37"
    assert worked_line(5, done, 41.0, twelve_hour=True, stopped=True).startswith("Stopped after 5s")


@pytest.mark.parametrize(
    ("href", "opens"),
    [
        ("https://example.com/kettles", True),
        ("http://example.com", True),
        ("file:///home/me/.ssh/id_ed25519", False),
        ("javascript:alert(1)", False),
        ("spotify:track:1", False),
        ("https:///no-host", False),
        ("/relative/path", False),
    ],
)
def test_only_web_links_in_a_reply_open(href: str, *, opens: bool) -> None:
    assert link_opens(href) is opens


class _LinkApp(App[None]):
    """A window with one reply that records what it was asked to open."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: list[str] = []

    @override
    def compose(self) -> ComposeResult:
        yield ReplyMarkdown("[a link](https://example.com)")

    @override
    def open_url(self, url: str, *, new_tab: bool = True) -> None:
        self.opened.append(url)


def test_a_clicked_link_in_a_reply_opens_once_and_only_on_the_web() -> None:
    async def click() -> list[str]:
        app = _LinkApp()
        async with app.run_test() as pilot:
            reply = app.query_one(ReplyMarkdown)
            for href in ("file:///etc/passwd", "javascript:alert(1)", " https://example.com\n"):
                reply.post_message(Markdown.LinkClicked(reply, href))
                await pilot.pause()
        return app.opened

    assert asyncio.run(click()) == ["https://example.com"]


def test_the_history_keeps_what_was_pasted_with_each_entry(tmp_path: Path) -> None:
    kept = tmp_path / "history"
    history = InputHistory(kept, 10)
    history.add("typed")
    history.add("look: pasted words", pasted=["pasted words"])
    history.add("look: pasted words", pasted=[])  # the same line again, typed this time

    again = InputHistory(kept, 10)

    assert again.entries == ["typed", "look: pasted words"]
    assert again.pasted(0) == ()
    assert again.pasted(1) == ("pasted words",)
    assert kept.read_text(encoding="utf-8").splitlines()[0] == '"typed"'


def test_a_history_entry_with_damaged_paste_marks_is_skipped(tmp_path: Path) -> None:
    kept = tmp_path / "history"
    kept.write_text(
        '"one"\n{"text": "two", "pasted": "two"}\n{"text": 3}\n'
        '{"text": "four", "pasted": ["four"]}\n{"text": "five", "pasted": [5]}\n',
        encoding="utf-8",
    )

    history = InputHistory(kept, 10)

    assert history.entries == ["one", "four"]
    assert history.pasted(1) == ("four",)

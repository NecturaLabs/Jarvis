"""tools/prompt_size.py: the estimate of the fixed prompt and the ceiling that holds it (A-10)."""

import json
import os
import tempfile
from pathlib import Path

import pytest
from prompt_size import CHANNELS, Sizes, main, registry_for, sizes_for, skill_lists, table
from router_bench import Variant, isolated, offering_everything, settings_for
from turn_line import BUILT
from webchat_engine import PROGRAM, require_sandbox

from jarvis.config import Config
from jarvis.memory import tokens
from jarvis_host import app

# What the voice's first call may carry: the system prompt and every tool's schema, in estimated
# tokens (`jarvis.memory.tokens`) with every optional tool on, as `tools/prompt_size.py` prints it.
# Measured 16,275 on 2026-12-01 and rounded up to the next 50; raised the same day to 16,321 rounded
# up, when the practices-audit work landed together: the singing tool's note schema and the file and
# web tools' argument descriptions grew it by 129 while the core prompt shrank by 87. Raised again
# to 16,500 for `search_transcripts` (ADR 0036), a core tool the owner asked for: 106 tokens; and
# to 16,700 for `set_owner_details` (ADR 0039), another core tool the owner asked for: 160 tokens,
# measured 16,657 on 2026-12-02; to 16,850 for `open_url` (#90), the tool that opens a page in
# the owner's own browser: 166 tokens, measured 16,823 on 2026-12-02; and to 17,450 the same day
# for long-term memory (ADR 0040), which the owner asked for: `memory_save`, `memory_search`
# and `memory_forget` are core tools, 585 tokens together after their descriptions were cut,
# measured 17,408, and 17,413 with the singing change that landed beside it (its tool
# description grew by 5), still under the same rounding; and to 17,500 for `sing`'s `lyrics`
# and `song` arguments, which hold a song to its own words and to a look-up (measured 17,485
# on 2026-12-02; the owner asked for real lyrics and melodies). Every
# request reads this whole text again whenever the model server's cache misses (5 to 8 s,
# `docs/models.md`), so a change that pushes past it needs a reason. To raise it on purpose, run
# `uv run python tools/prompt_size.py --channel voice`, put the new "First call" figure (rounded
# up) here, and say in the commit why the prompt must grow.
# Raised to 17,550 for the rule to say only what was seen (owner, 2026-12-02; measured 17,531), and
# to 17,800 for the model's own lines about its research and a thorough look when asked (#120, the
# owner's ask): `progress` on the four web and Reddit look-ups, `depth` on the two searches and the
# voice prompt's rule for both, measured 17,794 on 2026-12-03 (dev 17,544 before: 250 more), and
# to 18,000 with the `switch_profile` tool beside it (#116, 173 tokens, all in the tool schema):
# measured 17,967 on 2026-12-03, the sum of both; and to 18,150 for `media_download` (the owner's
# request, 2026-12-04; 181 tokens, in the tool schema), measured 18,148 on 2026-12-04; and to
# 18,160 for naming the version and model only when asked (the owner's report, 2026-12-05; 3
# tokens in core.md's first line), measured 18,151 on 2026-12-05; and to 18,650 for the 15
# BlueTTS v3 Hebrew/English voices added to `set_voice` (the owner's request, 2026-12-06; 475
# tokens in the `sound` tool group), measured 18,626 on 2026-12-06; and to 18,700 for keeping a
# fact the owner tells in passing (the owner's request, 2026-12-07; 46 tokens in `memory_save`'s
# description, ADR 0040), measured 18,693 on 2026-12-07; and to 18,760 for a search that reads its
# first results (#163, the owner's request, 2026-12-08: 62 tokens in `web_search`'s `read`),
# measured 18,755 on 2026-12-08; and to 19,120 for watching videos and seeing web pictures
# (`watch_video`, `see_pictures`, the owner's request, 2026-12-09, #112: 364 tokens in their
# schemas and the web group's lines), measured 19,119 on 2026-12-09; and to 19,340 for the fixes
# from the owner's live session of 2026-12-09 (221 tokens: acting instead of asking, misheard words,
# times in another zone, a refusal's own reason, workspace 1 by default, and `program` on the two
# window tools so a window command needs no listing first), measured 19,331 on 2026-12-09.
VOICE_FIRST_CALL_CEILING = 19_340


@pytest.fixture(scope="module")
def found() -> dict[str, Sizes]:
    return {s.channel: s for s in sizes_for(Config())}


def test_the_voice_prompt_with_its_tools_stays_within_the_recorded_ceiling(
    found: dict[str, Sizes],
) -> None:
    assert found["voice"].first_call <= VOICE_FIRST_CALL_CEILING


def test_the_parts_of_the_first_call_add_up_and_each_has_a_size(found: dict[str, Sizes]) -> None:
    for sizes in found.values():
        assert sizes.core > 0
        assert sizes.channel_prompt > 0
        assert sizes.skill_lists > 0
        assert sizes.other > 0
        assert sizes.first_call == sizes.system_prompt + sizes.tools


def test_the_groups_account_for_every_tool_schema(found: dict[str, Sizes]) -> None:
    for sizes in found.values():
        assert sum(g.tools for g in sizes.groups) == sizes.tool_count
        # Each group is estimated alone, so its message overhead is counted once more.
        assert sum(g.tokens for g in sizes.groups) == pytest.approx(
            sizes.tools, abs=tokens("") * len(sizes.groups)
        )
        assert {g.name for g in sizes.groups} >= {"core", "music", "files"}


def test_the_chat_offers_tools_the_voice_cannot_use_and_the_reverse(
    found: dict[str, Sizes],
) -> None:
    voice = {g.name for g in found["voice"].groups}
    chat = {g.name for g in found["chat"].groups}

    assert "browser" in chat - voice
    assert "screen" in voice - chat  # Jarvis Web has no screen to look at


@pytest.mark.usefixtures("with_tools")
@pytest.mark.parametrize("channel", CHANNELS)
def test_the_skill_lists_it_counts_are_in_the_prompt(channel: app.Channel, tmp_path: Path) -> None:
    cfg = Config()
    registry = registry_for(cfg, channel, tmp_path, everything=False)

    section = skill_lists(cfg, channel, registry)

    assert ("read_skill" in section) == (channel == "voice")  # Jarvis Web reads its engine's guides
    assert section in app.system_prompt(cfg, channel, registry=registry)


def test_the_table_names_every_group_of_every_channel(found: dict[str, Sizes]) -> None:
    text = table(list(found.values()))

    assert "| voice |" in text
    assert "| chat |" in text
    assert "Tool groups, voice:" in text
    assert "| music |" in text


def test_the_command_prints_json_with_the_derived_sizes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--channel", "chat", "--json"]) == 0

    (chat,) = json.loads(capsys.readouterr().out)
    assert chat["channel"] == "chat"
    assert chat["first_call"] == chat["system_prompt"] + chat["tools"]
    assert chat["other"] > 0
    assert next(g["name"] for g in chat["groups"]) == "core"


def test_an_unreadable_config_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[agent\n", encoding="utf-8")

    assert main(["--config", str(bad)]) == 2
    assert "prompt_size:" in capsys.readouterr().err


def test_only_amounts_are_clamped_in_the_tools_jarvis_offers() -> None:
    # An amount out of range runs at the nearest end (owner, 2026-12-02); an id, a PID or a
    # listed number must still be refused, so a new clamped argument is added here on purpose.
    clamped: set[tuple[str, str]] = set()
    with tempfile.TemporaryDirectory(prefix="jarvis-clamped-") as folder:
        for channel in CHANNELS:
            cfg = settings_for(Config(), Variant(channel, "all"))
            root = Path(folder) / channel
            with isolated(root), offering_everything():
                registry = registry_for(cfg, channel, root, everything=True)
                for name in registry.names():
                    op = registry.get(name)
                    assert op is not None
                    clamped |= {(name, arg) for arg in op.clamped}

    assert clamped == {
        ("find_processes", "count"),
        ("image_search", "count"),
        ("pc_volume", "delta"),
        ("pc_volume", "percent"),
        ("pc_watch", "every_s"),
        ("pc_watch", "for_min"),
        ("watch_video", "frames"),
        ("reddit_search", "count"),
        ("schedule_add", "every_minutes"),
        ("schedule_add", "in_minutes"),
        ("schedule_add", "in_seconds"),
        ("search_files", "context"),
        ("search_files", "limit"),
        ("set_voice", "speed"),
        ("sing", "tempo_bpm"),
        ("sing", "times"),
        ("spotify_change_volume", "delta"),
        ("spotify_next", "count"),
        ("spotify_previous", "count"),
        ("spotify_queue", "count"),
        ("spotify_seek", "by_s"),
        ("spotify_seek", "to_s"),
        ("spotify_set_volume", "percent"),
        ("web_search", "count"),
        ("web_search", "read"),
    }


def test_the_web_is_measured_by_a_request_of_its_engine(
    capsys: pytest.CaptureFixture[str],
) -> None:
    require_sandbox()
    if not (BUILT.is_file() and BUILT.parents[1].joinpath("jarvis-web").is_file()):
        why = "build the server first: cargo build --release -p jarvis-web --bins --example turn"
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(why)
    assert main(["--channel", "web", "--engine", str(PROGRAM), "--json"]) == 0
    (web,) = json.loads(capsys.readouterr().out)
    assert web["channel"] == "web"
    assert web["tool_count"] > 0
    assert 0 < web["tools"] <= 8600
    assert web["system_prompt"] > 0
    # 750 more since 2026-12-23 (ADR 0085): the model gives the parts of a report or plan, where it
    # read and wrote a page of about 10,000 tokens each.
    # Every tool and every guide's line. Keep details on demand.
    assert web["first_call"] <= 11350


def test_client_size_measures_what_the_native_client_embeds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--client", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["system"] > 500
    assert data["tools"] > len(data["groups"])
    assert {"core", "guides"} <= data["groups"].keys()
    assert all(size > 0 for size in data["groups"].values())

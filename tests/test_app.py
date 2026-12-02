import json
import os
import re
import time
from pathlib import Path
from typing import Any, override

import pytest
from scripted_model import ScriptedModel, call, say
from test_pc_windows import FakeDesktop

from jarvis import __version__, control, modes, osskills, paths
from jarvis import app as app_module
from jarvis.activity import VOICE_VIA
from jarvis.agent import NO_ACTION, SWITCH_MODEL, THINK_HARDER, Agent, Hooks, Limits
from jarvis.app import (
    MAX_HINT_CHARS,
    MAX_REPEATS,
    PAGE_HEADROOM,
    Channel,
    SetupError,
    action_rate,
    build,
    channel_format,
    channel_limits,
    channel_registry,
    chat_pictures,
    echoes_hint,
    files_boundary,
    fill_template,
    no_action_operation,
    offered_lines,
    overrides_below_floor,
    pc_operations,
    quiet_operation,
    speech_hint,
    strata_key_file,
    system_prompt,
    unknown_overrides,
    voice_service_running,
    write_part_chars,
)
from jarvis.audit import AuditLog
from jarvis.config import (
    CHAT_MEMORY_FLOOR,
    AudioConfig,
    BoundariesConfig,
    ChatConfig,
    CodingConfig,
    Config,
    FilesConfig,
    OpClassName,
    PersonaConfig,
    PrivacyConfig,
    ShellConfig,
    SpotifyConfig,
    StrataConfig,
)
from jarvis.longterm.store import MemoryStore
from jarvis.notes import NotesStore
from jarvis.operations import (
    Operation,
    OperationError,
    Registry,
    Result,
    UncertainOutcomeError,
    request_scope,
    validate_args,
)
from jarvis.pc.hearing import Listening, PcHearing
from jarvis.pc.screenshot import ScreenshotOps
from jarvis.pc.watch import ScreenWatch
from jarvis.pc.windows import WindowOps
from jarvis.policy import Origin
from jarvis.secretfile import ensure_api_key
from jarvis.sentences import MAX_SPOKEN_CHARS
from jarvis.spotify.api import SpotifyApi
from jarvis.spotify.auth import TokenStore
from jarvis.spotify.ops import SpotifyOps
from jarvis.transcript import Transcript


def test_speech_hint_comes_from_the_name_and_the_library() -> None:
    cfg = Config(persona=PersonaConfig(name="Friday"), audio=AudioConfig(hint_names=2))

    hint = speech_hint(cfg, ["Artist A", "Artist B", "Artist C"])

    assert hint == "Friday. Artist A, Artist B."


def test_speech_hint_without_library_is_the_name_alone() -> None:
    # Tool names ("list dir", "read jarvis file") are words nobody says: they are not hinted.
    assert speech_hint(Config(), []) == "Jarvis."


def test_speech_hint_keeps_only_printable_bounded_names() -> None:
    cfg = Config(audio=AudioConfig(hint_names=50))
    names = ["Glass\x00Harbor", "Night\nCircuit", "\ud800Low", "A" * 101, "Second Sun", ""]

    hint = speech_hint(cfg, names)

    assert "Second Sun" in hint
    for refused in ("Glass", "Night", "Low", "A" * 101):
        assert refused not in hint
    hint.encode("utf-8")  # never an unencodable argument for the transcriber


def test_speech_hint_names_stop_at_the_length_cap() -> None:
    cfg = Config(audio=AudioConfig(hint_names=200))
    names = [f"Band Number {i:03d}" for i in range(200)]

    hint = speech_hint(cfg, names)

    assert len(hint) <= MAX_HINT_CHARS
    assert "Band Number 000" in hint


@pytest.mark.parametrize(
    ("transcript", "echo"),
    [
        ("Glass Harbor, Night Circuit, Second Sun, Low Tide.", True),
        ("pause, resume, next, previous", True),
        ("play Glass Harbor please", False),
        ("Night Circuit", False),  # too short to tell from a real request
        ("", False),
    ],
)
def test_a_transcript_that_only_repeats_the_hint_is_an_echo(transcript: str, echo: bool) -> None:
    hint = (
        "Jarvis. pause, resume, next, previous. Glass Harbor, Night Circuit, Second Sun, Low Tide"
    )

    assert echoes_hint(transcript, hint) is echo


@pytest.mark.parametrize("names", [[], ["Glass Harbor", "Night Circuit"]])
def test_speech_hint_ends_as_a_sentence(names: list[str]) -> None:
    """Regression: a hint ending without a full stop made Whisper retry short requests (1.8 s)."""
    assert speech_hint(Config(), names).endswith(".")


def _full_catalog(root: Path) -> None:
    """Fill `root` with Omarchy skills up to the catalog's size, long names and all."""
    words = " ".join(["word"] * 80)
    for n in range(40):
        folder = root / f"a-long-omarchy-skill-name-number-{n:02}"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\ndescription: {words}. Second.\n---\n# Skill\n", encoding="utf-8"
        )
        for m in range(6):
            (folder / f"a-long-guide-file-name-number-{m:02}.md").write_text("# Guide\n")


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_the_default_context_holds_the_whole_remembered_conversation(
    tmp_path: Path, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The prompt, every tool schema, one reply and two tool results at their cap leave room for
    # the configured memory, so the defaults never squeeze it, even with a full Omarchy catalog
    # and the headless browser's tools, which the chat offers wherever agent-browser is installed.
    _full_catalog(tmp_path / "skills")
    _browser_installed(monkeypatch, installed=True)
    monkeypatch.setattr("jarvis.osskills.ROOT", tmp_path / "skills")
    monkeypatch.setattr("jarvis.osskills.OWNER", os.getuid())
    full = osskills.catalog()
    assert sum(skill.catalog_chars() for skill in full) > osskills.MAX_CATALOG_CHARS * 0.8
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    limits = channel_limits(config, channel)
    registry = channel_registry(config, spotify.operations(), limits, channel)
    agent = Agent(
        _Model([]),
        registry,
        system_prompt(config, channel, registry=registry),
        AuditLog(None),
        {},
        limits=limits,
    )

    # Voice keeps its set size; the chat's is unset and takes what fits, at least the floor.
    wanted = CHAT_MEMORY_FLOOR if limits.memory_tokens is None else limits.memory_tokens
    assert agent.memory.budget >= wanted
    assert limits.memory_tokens is None or agent.memory.budget == limits.memory_tokens
    assert config.research.page_chars + PAGE_HEADROOM <= limits.tool_text_chars


def test_the_chat_memory_gives_way_when_thinking_needs_more_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The defaults keep room for the most the chat may think once raised; a bigger cap's room
    # comes out of the remembered conversation rather than squeezing the window, even with a
    # full Omarchy catalog and the headless browser's tools.
    _full_catalog(tmp_path / "skills")
    _browser_installed(monkeypatch, installed=True)
    monkeypatch.setattr("jarvis.osskills.ROOT", tmp_path / "skills")
    monkeypatch.setattr("jarvis.osskills.OWNER", os.getuid())
    budgets: list[int] = []
    for cap in (Config().chat.thinking_raised_tokens, 4096):
        config = Config()
        config = config.model_copy(
            update={"chat": config.chat.model_copy(update={"thinking_raised_tokens": cap})}
        )
        spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
        limits = channel_limits(config, "chat")
        registry = channel_registry(config, spotify.operations(), limits, "chat")
        agent = Agent(
            _Model([]),
            registry,
            system_prompt(config, "chat", registry=registry),
            AuditLog(None),
            {},
            limits=limits,
        )
        budgets.append(agent.memory.budget)

    assert Config().chat.memory_tokens is None  # what fits
    assert budgets[0] >= CHAT_MEMORY_FLOOR
    assert 0 < budgets[1] < budgets[0]


def test_read_jarvis_file_reads_the_config_it_lists_but_still_masks_and_refuses_secrets() -> None:
    # The file tools never touch Jarvis's config folder; its own reader names those files and
    # must read them (it lists them as readable), with secrets masked.
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text('[persona]\nname = "Jarvis"\napi_key = "s3cret"\n')
    (paths.config_dir() / "voxtype.toml").write_text("[whisper]\n")
    config = Config()
    registry = channel_registry(config, [], channel_limits(config, "chat"), "chat")
    read = registry.get("read_jarvis_file")
    assert read is not None

    text = read.run({"file": "config"}).text
    assert 'name = "Jarvis"' in text
    assert "s3cret" not in text
    assert "[whisper]" in read.run({"file": "voxtype"}).text
    assert files_boundary(config).secret(paths.config_file())  # read_file still refuses it


def test_the_chat_reads_a_page_to_its_own_room(tmp_path: Path) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    limits = channel_limits(config, "chat")

    registry = channel_registry(config, spotify.operations(), limits, "chat")

    assert registry.get("web_read") is not None
    assert registry.get("read_skill") is not None
    reply = registry.get("no_action")
    assert reply is not None
    assert reply.parameters["properties"]["reply"]["maxLength"] >= limits.reply_tokens * 4


def test_the_chat_prompt_asks_for_markdown_and_the_voice_prompt_for_speech() -> None:
    chat = system_prompt(Config(), "chat")
    voice = system_prompt(Config(), "voice")

    assert "Markdown" in chat
    assert "spoken" in voice
    assert "read_skill" in chat
    assert "web-research" in voice


def test_a_spoken_reply_can_repeat_a_word_exactly_without_model_generated_copies() -> None:
    config = Config()
    limits = channel_limits(config, "voice")
    registry = channel_registry(config, [], limits, "voice")
    expected = " ".join(["hello"] * 100)
    model = _Model([_tool(NO_ACTION, {"reply": "hello", "repeat": 100}), _reply("Too short.")])
    agent = Agent(
        model, registry, system_prompt(config, "voice"), AuditLog(None), {}, limits=limits
    )
    spoken: list[str] = []

    reply = agent.handle(
        "Say hello a hundred times",
        Hooks(confirm=lambda _question: False, speak=spoken.append),
        Origin.PC_AUDIO,
    )

    assert reply == expected
    assert " ".join(spoken) == expected
    assert len(model.seen) == 1


@pytest.mark.parametrize("word", ["Okay.", "Sure!", "Perfect."])
def test_words_asked_for_by_count_are_said_that_many_times_even_a_stock_opener(word: str) -> None:
    # Regression: the reply guard took the first copy for a stock interjection and dropped it.
    config = Config()
    limits = channel_limits(config, "voice")
    registry = channel_registry(config, [], limits, "voice")
    model = _Model([_tool(NO_ACTION, {"reply": word, "repeat": 3})])
    agent = Agent(
        model, registry, system_prompt(config, "voice"), AuditLog(None), {}, limits=limits
    )
    spoken: list[str] = []

    reply = agent.handle(
        "Say it three times", Hooks(confirm=lambda _question: False, speak=spoken.append)
    )

    assert reply == " ".join([word] * 3)
    assert " ".join(spoken) == reply


def test_expanded_spoken_repetitions_obey_the_reply_character_limit() -> None:
    config = Config()
    limits = channel_limits(config, "voice")
    op = channel_registry(config, [], limits, "voice").get(NO_ACTION)
    assert op is not None
    max_chars = min(op.parameters["properties"]["reply"]["maxLength"], MAX_SPOKEN_CHARS)
    word = "x" * 49
    args = validate_args(op, {"reply": word, "repeat": (max_chars + 1) // (len(word) + 1) + 1})

    with pytest.raises(OperationError, match="spoken reply limit"):
        op.run(args)


def test_the_repeat_count_is_capped_as_a_count_not_as_characters() -> None:
    op = no_action_operation(allow_repeat=True)

    assert op.parameters["properties"]["repeat"]["maximum"] == MAX_REPEATS


def test_a_no_action_result_does_not_ask_for_a_second_answer() -> None:
    result = no_action_operation().run({"reply": "Lisbon."})

    assert result.spoken == "Lisbon."
    assert "Answer" not in result.text
    assert "was given to the owner" in result.text


def test_a_read_page_reaches_the_model_at_its_configured_length() -> None:
    config = Config()
    text = "word " * 2000
    model = _Model([_tool("web_read", {"url": "https://kettles.example/"}), _reply("Done.")])
    page = Operation(
        "web_read",
        "Read.",
        {"type": "object", "properties": {"url": {"type": "string"}}},
        lambda _a: Result(f"Page (kettles.example):\n{text[: config.research.page_chars]}"),
        side_effect=False,
    )
    agent = Agent(model, Registry([page]), "system", AuditLog(None), {})

    agent.handle("read it", Hooks(confirm=lambda _q: False))

    seen = model.seen[1][-1]["content"]
    assert len(seen) >= config.research.page_chars


class _Model:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        super().__init__()
        self.replies = replies
        self.seen: list[list[dict[str, Any]]] = []
        self.loaded = True

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **_: object
    ) -> dict[str, Any]:
        self.seen.append([dict(m) for m in messages])
        del tools
        return self.replies.pop(0)

    def is_loaded(self) -> bool:
        return self.loaded


def _tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return {"role": "assistant", "content": "", "tool_calls": [call]}


def _reply(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_both_channels_offer_the_pc_and_file_operations(tmp_path: Path, channel: Channel) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    limits = channel_limits(config, channel)

    registry = channel_registry(config, spotify.operations(), limits, channel)

    for name in (
        "pc_stats",
        "list_dir",
        "read_file",
        "write_file",
        "find_processes",
        "stop_process",
    ):
        assert registry.get(name) is not None


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_both_channels_offer_the_calculator(tmp_path: Path, channel: Channel) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, channel), channel
    )

    assert registry.get("calculate") is not None


def test_jarvis_own_state_is_never_readable_through_the_file_operations(tmp_path: Path) -> None:
    state = paths.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    (state / "spotify-token.json").write_text("{}", encoding="utf-8")
    config = Config(files=FilesConfig(read_roots=[str(state.parent)]))
    ops = {op.name: op for op in pc_operations(config, channel_limits(config, "chat"), tmp_path)}

    with pytest.raises(OperationError, match="private"):
        ops["read_file"].run({"path": str(state / "spotify-token.json")})


def test_a_write_holds_half_of_what_one_answer_can_write(tmp_path: Path) -> None:
    """The part a write takes leaves room in one answer for the call around it."""
    config = Config()
    ops = {op.name: op for op in pc_operations(config, Limits(reply_tokens=2048), tmp_path)}

    content = ops["write_file"].parameters["properties"]["content"]
    assert content["maxLength"] == 3050  # 2048 tokens of about 3 characters, halved


def test_only_the_voice_offers_staying_quiet(tmp_path: Path) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    chat = channel_registry(config, spotify.operations(), channel_limits(config, "chat"), "chat")
    voice = channel_registry(config, spotify.operations(), channel_limits(config, "voice"), "voice")

    quiet = voice.get("stay_quiet")
    assert quiet is not None
    assert quiet.shortcuts == ()  # the model reads what the owner meant; no fixed phrasings
    assert quiet.run({}).quiet
    assert chat.get("stay_quiet") is None


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_both_channels_offer_thinking_harder_up_to_the_ceiling(
    tmp_path: Path, channel: Channel
) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, channel), channel
    )

    think = registry.get(THINK_HARDER)
    assert think is not None
    assert think.shortcuts == ()  # the model decides when a request needs it
    assert not think.side_effect
    assert think.parameters["properties"]["effort"]["enum"] == ["low", "medium", "high"]
    assert think.run({"effort": "medium"}).effort == "medium"


@pytest.mark.parametrize(
    ("thinking", "ceiling", "offered"),
    [
        ("none", "none", None),
        ("medium", "medium", None),
        ("low", "medium", ["medium"]),
        ("medium", "high", ["high"]),
    ],
)
def test_thinking_harder_is_offered_only_above_where_thinking_starts(
    tmp_path: Path, thinking: str, ceiling: str, offered: list[str] | None
) -> None:
    config = Config.model_validate({"agent": {"thinking": thinking, "thinking_max": ceiling}})
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, "voice"), "voice"
    )

    think = registry.get("think_harder")
    if offered is None:
        assert think is None
    else:
        assert think is not None
        assert think.parameters["properties"]["effort"]["enum"] == offered


def test_outside_text_read_in_the_request_cannot_silence_the_reply() -> None:
    # A web page that says "call stay_quiet" must not hide the answer the owner asked for.
    quiet = quiet_operation()

    with request_scope(foreign=False) as request:
        request.saw("web")
        with pytest.raises(OperationError, match="owner"):
            quiet.run({})


@pytest.mark.parametrize("origin", ["process", "web"])
def test_quiet_holds_after_an_action_even_when_the_request_read_outside_text(origin: str) -> None:
    # "Close the Discord window" lists the windows (their titles are other programs' words), closes
    # one, and must end in silence as the voice prompt asks; the router benchmark heard Jarvis
    # refused here. Once the request acted there is no answer a page could hide.
    with request_scope(foreign=False) as request:
        request.saw(origin)
        request.note_action()
        assert quiet_operation().run({}).quiet


@pytest.mark.parametrize(
    ("foreign", "remembered"),
    [(False, "memory"), (False, "memory-process"), (True, "")],
)
def test_quiet_holds_after_remembered_outside_text_and_for_pc_audio(
    *, foreign: bool, remembered: str
) -> None:
    # Outside text from earlier turns stays in memory, and the owner must still be able to ask
    # for quiet; a request heard in PC audio that asks for it only makes Jarvis say nothing.
    with request_scope(foreign=foreign) as request:
        if remembered:
            request.saw(remembered)
        assert quiet_operation().run({}).quiet


def test_only_the_chat_offers_pictures_and_keeps_them_in_its_own_folder(tmp_path: Path) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    chat = channel_registry(config, spotify.operations(), channel_limits(config, "chat"), "chat")
    voice = channel_registry(config, spotify.operations(), channel_limits(config, "voice"), "voice")

    assert chat.get("image_search") is not None
    assert chat.get("show_image") is not None
    assert voice.get("image_search") is None
    assert voice.get("show_image") is None
    assert chat_pictures().folder == paths.state_dir() / "chat-pictures"


def test_every_operation_named_in_boundaries_classes_must_exist(tmp_path: Path) -> None:
    # A typo in an override (`spotify_nxt = "deny"`) would otherwise leave the operation at its
    # default class without a word (audit finding A4).
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), Config().spotify)
    config = Config(
        boundaries=BoundariesConfig(classes={"spotify_nxt": "deny", "write_file": "deny"})
    )

    assert unknown_overrides(config, spotify.operations()) == ["spotify_nxt"]


@pytest.mark.parametrize(
    ("override", "refused"), [("safe", True), ("confirm", True), ("strong", False), ("deny", False)]
)
def test_stop_process_may_only_be_set_to_strong_or_deny(
    tmp_path: Path, override: OpClassName, *, refused: bool
) -> None:
    # A program is stopped only by the owner's own command and the confirm key.
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), Config().spotify)
    config = Config(boundaries=BoundariesConfig(classes={"stop_process": override}))

    expected = ["stop_process"] if refused else []
    assert list(overrides_below_floor(config, spotify.operations())) == expected


def test_build_refuses_an_override_that_takes_stop_process_below_strong() -> None:
    ensure_api_key(strata_key_file())
    config = Config(
        spotify=SpotifyConfig(client_id="id"),
        boundaries=BoundariesConfig(classes={"stop_process": "confirm"}),
    )

    with pytest.raises(SetupError, match="stop_process"):
        build(config)


def test_build_names_what_the_overridden_operation_itself_allows() -> None:
    ensure_api_key(strata_key_file())
    config = Config(
        spotify=SpotifyConfig(client_id="id"),
        shell=ShellConfig(enabled=True),
        boundaries=BoundariesConfig(classes={"pc_shell": "confirm"}),
    )

    with pytest.raises(SetupError, match="pc_shell") as refused:
        build(config)

    assert "stop_process" not in str(refused.value)  # the floor named is pc_shell's own
    assert 'pc_shell takes only "strong" or "deny"' in str(refused.value)


def test_the_system_prompt_says_never_to_stop_a_program_the_owner_did_not_name() -> None:
    prompt = system_prompt(Config())

    assert "find_processes" in prompt
    assert "never stop, close or end any program" in prompt.casefold()
    assert "ask which" in prompt.casefold()


def test_an_override_for_a_chat_only_operation_is_known(tmp_path: Path) -> None:
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), Config().spotify)
    config = Config(boundaries=BoundariesConfig(classes={"show_image": "deny"}))

    assert unknown_overrides(config, spotify.operations()) == []


def test_the_cap_on_actions_comes_from_the_config_and_is_shared_through_the_state_folder() -> None:
    config = Config(boundaries=BoundariesConfig(max_actions=5, actions_window_s=90.0))

    rate = action_rate(config)

    assert (rate.limit, rate.window_s) == (5, 90.0)
    assert [rate.take() for _ in range(6)] == [True] * 5 + [False]
    assert (paths.state_dir() / "actions.json").exists()


@pytest.mark.parametrize(("separator", "said"), [(",", "1,488"), (" ", "1 488"), ("", "1488")])
def test_the_prompt_tells_the_model_how_to_write_numbers(separator: str, said: str) -> None:
    config = Config.model_validate({"format": {"thousands_separator": separator}})

    assert said in system_prompt(config, "chat")


@pytest.mark.parametrize(("separator", "said"), [(",", "1,488"), (" ", "1488"), ("'", "1488")])
def test_a_voice_is_never_told_to_write_a_separator_it_would_misread(
    separator: str, said: str
) -> None:
    config = Config.model_validate({"format": {"thousands_separator": separator}})

    assert f"({said} and " in system_prompt(config, "voice")
    assert channel_format(config, "voice").thousands_separator == ("," if separator == "," else "")
    assert channel_format(config, "chat").thousands_separator == separator


def test_both_channels_offer_omarchy_skills_when_they_are_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "skills"
    (root / "omarchy").mkdir(parents=True)
    (root / "omarchy" / "SKILL.md").write_text(
        "---\nname: omarchy\ndescription: Change the desktop.\n---\n# Omarchy\n", encoding="utf-8"
    )
    monkeypatch.setattr("jarvis.osskills.ROOT", root)
    monkeypatch.setattr("jarvis.osskills.OWNER", os.getuid())
    config = Config()

    for channel in ("voice", "chat"):
        limits = channel_limits(config, channel)
        op = channel_registry(config, [], limits, channel).get("os_skill")
        assert op is not None
        result = op.run({"file": "omarchy/SKILL.md", "part": 1})
        assert "# Omarchy" in result.text
        assert len(result.text) <= limits.tool_text_chars
        assert f"  - omarchy: {osskills.SUMMARIES['omarchy']}\n" in system_prompt(config, channel)


def _guides(root: Path) -> None:
    for name in ("omarchy", "diagnose-crash", "omarchy-app"):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Guide to {name}.\n---\n# {name}\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize(
    ("channel", "coding", "offered"),
    [
        ("voice", False, {"omarchy"}),
        ("voice", True, {"omarchy", "omarchy-app"}),
        ("chat", False, {"omarchy", "diagnose-crash"}),
        ("chat", True, {"omarchy", "diagnose-crash", "omarchy-app"}),
    ],
)
def test_a_crash_is_not_diagnosed_by_voice_and_an_app_is_built_in_coding_mode_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel: Channel,
    coding: bool,
    offered: set[str],
) -> None:
    root = tmp_path / "skills"
    _guides(root)
    monkeypatch.setattr("jarvis.osskills.ROOT", root)
    monkeypatch.setattr("jarvis.osskills.OWNER", os.getuid())
    config = Config()

    registry = channel_registry(config, [], channel_limits(config, channel), channel, coding=coding)
    op = registry.get("os_skill")
    prompt = system_prompt(config, channel, coding=coding)

    assert op is not None
    assert {f.partition("/")[0] for f in op.parameters["properties"]["file"]["enum"]} == offered
    for name in ("omarchy", "diagnose-crash", "omarchy-app"):
        assert (f"  - {name}: " in prompt) is (name in offered)


def test_a_skill_that_needs_a_tool_the_channel_lacks_is_not_listed_nor_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "config"
    folder = config_home / "jarvis" / "skills"
    folder.mkdir(parents=True, mode=0o700)
    for name, tool in (
        ("needs-todos", "todo_write"),
        ("needs-nothing", ""),
        ("needs-clock", "time_now"),
    ):
        needs = f"requires: {tool}\n" if tool else ""
        (folder / f"{name}.md").write_text(
            f"---\ndescription: Does {name}.\n{needs}---\n# {name}\n", encoding="utf-8"
        )
        (folder / f"{name}.md").chmod(0o600)
    folder.chmod(0o700)
    config_home.chmod(0o700)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    config = Config()

    channels: tuple[tuple[Channel, set[str]], ...] = (
        ("chat", {"needs-todos", "needs-nothing", "needs-clock"}),
        ("voice", {"needs-nothing", "needs-clock"}),
    )
    for channel, lists in channels:
        registry = channel_registry(config, [], channel_limits(config, channel), channel)
        prompt = system_prompt(config, channel, registry=registry)
        read = registry.get("read_skill")
        assert read is not None
        enum = set(read.parameters["properties"]["name"]["enum"])
        for name in ("needs-todos", "needs-nothing", "needs-clock"):
            assert (f"  - {name} (yours): " in prompt) is (name in lists), (channel, name)
            assert (name in enum) is (name in lists), (channel, name)


def test_read_skill_gives_the_files_skill_with_the_owners_folders_and_the_channels_part_size() -> (
    None
):
    config = Config()
    seen: dict[str, str] = {}

    for channel in ("voice", "chat"):
        limits = channel_limits(config, channel)
        op = channel_registry(config, [], limits, channel).get("read_skill")
        assert op is not None
        text = op.run({"name": "files"}).text
        seen[channel] = text
        assert f"at most {write_part_chars(limits)} characters" in text
        assert "{" not in text
        assert len(text) <= limits.tool_text_chars

    assert seen["voice"] != seen["chat"]


def test_no_omarchy_skill_operation_without_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.osskills.ROOT", tmp_path / "absent")
    config = Config()

    registry = channel_registry(config, [], channel_limits(config, "voice"), "voice")

    assert registry.get("os_skill") is None
    assert "os_skill" not in system_prompt(config, "voice")


def test_an_os_skill_override_is_known_even_without_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PC without Omarchy's guides must still start with `os_skill` set in the config."""
    monkeypatch.setattr("jarvis.osskills.ROOT", tmp_path / "absent")
    config = Config(boundaries=BoundariesConfig(classes={"os_skill": "deny"}))

    assert unknown_overrides(config, []) == []


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_both_channels_offer_reminders(tmp_path: Path, channel: Channel) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, channel), channel
    )

    for name in ("schedule_add", "schedule_list", "schedule_cancel"):
        assert registry.get(name) is not None


def test_a_reminder_set_with_no_voice_service_running_says_it_will_not_be_said(
    tmp_path: Path,
) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, "chat"), "chat", lambda: False
    )
    add = registry.get("schedule_add")
    assert add is not None

    result = add.run({"text": "stretch", "in_minutes": 20})

    assert "isn't running" in result.spoken
    assert paths.schedule_file().exists()


@pytest.mark.parametrize(("reply", "running"), [(None, False), ({"ok": True}, True)])
def test_the_voice_service_counts_as_running_when_its_control_socket_answers(
    monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any] | None, *, running: bool
) -> None:
    asked: list[str] = []

    def send(command: str, path: object = None, timeout: float = 10.0) -> dict[str, Any] | None:
        del path, timeout
        asked.append(command)
        return reply

    monkeypatch.setattr(control, "send", send)

    assert voice_service_running() is running
    assert asked == ["status"]


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_both_channels_let_jarvis_look_itself_up(tmp_path: Path, channel: Channel) -> None:
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)

    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, channel), channel
    )

    assert registry.get("about_jarvis") is not None
    assert registry.get("read_jarvis_file") is not None


def test_the_prompt_names_jarvis_version_and_the_model_strata_serves(tmp_path: Path) -> None:
    run_config = tmp_path / "strata-some-model.json"
    run_config.write_text(
        json.dumps({"exe": "component:strata-engine", "args": [], "model_name": "some-model-q4"}),
        encoding="utf-8",
    )

    prompt = system_prompt(Config(strata=StrataConfig(run_config=run_config)))

    assert f"Jarvis {__version__}" in prompt
    assert "the some-model-q4 model" in prompt


def test_with_no_run_config_the_prompt_names_no_model() -> None:
    assert "on a local model served by Strata" in system_prompt(Config())


def test_jarvis_files_the_owner_denied_are_not_read_by_read_jarvis_file(tmp_path: Path) -> None:
    run_config = tmp_path / "install" / "strata-some-model.json"
    run_config.parent.mkdir()
    run_config.write_text('{"exe": "component:strata-engine", "args": []}', encoding="utf-8")
    config = Config(
        strata=StrataConfig(run_config=run_config),
        files=FilesConfig(deny=[str(run_config.parent)]),
    )
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    registry = channel_registry(
        config, spotify.operations(), channel_limits(config, "chat"), "chat"
    )
    read = registry.get("read_jarvis_file")
    assert read is not None

    with pytest.raises(OperationError, match="kept private"):
        read.run({"file": "strata_run_config"})


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_a_reply_from_outside_text_is_remembered_as_data_and_a_follow_up_action_asks(
    channel: Channel,
) -> None:
    # "What was the second one?" needs the answer; it comes back as data, so acting on it asks.
    runs: list[str] = []
    asked: list[str] = []

    def op(name: str, origin: Origin, *, side_effect: bool) -> Operation:
        def run(_args: dict[str, Any]) -> Result:
            runs.append(name)
            return Result(f"{name}: two kettles", origin)

        return Operation(
            name, name, {"type": "object", "properties": {}}, run, side_effect=side_effect
        )

    model = _Model(
        [
            _tool("lookup", {}),
            {"role": "assistant", "content": "The second was the steel kettle."},
            _tool("act", {}),
            {"role": "assistant", "content": "Done."},
        ]
    )
    limits = channel_limits(Config(), channel)
    ops = [
        op("lookup", Origin.WEB, side_effect=False),
        op("act", Origin.TOOL_STATUS, side_effect=True),
    ]
    agent = Agent(model, Registry(ops), "system", AuditLog(None), {}, limits=limits)

    agent.handle("look up kettles", Hooks(confirm=lambda _q: False))
    agent.handle("order the second one", Hooks(confirm=lambda q: asked.append(q) is None and False))

    remembered = " ".join(str(m["content"]) for m in model.seen[2])
    assert '<data origin="web">' in remembered
    assert "steel kettle" in remembered
    assert len(asked) == 1
    assert runs == ["lookup"]


def test_a_media_command_that_timed_out_reaches_the_agent_as_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis import audio  # ruff: ignore[import-outside-top-level] - as app.py loads it

    def timed_out(_args: object) -> str:
        msg = "the media players did not answer in time"
        raise audio.ControlTimeoutError(msg)

    monkeypatch.setattr(audio, "playerctl", timed_out)

    with pytest.raises(UncertainOutcomeError):
        app_module._playerctl(["-p", "vlc", "next"])  # pyright: ignore[reportPrivateUsage] - the wrapper itself


def test_a_tool_switched_off_is_not_offered_to_the_model() -> None:
    ensure_api_key(strata_key_file())
    config = Config(
        spotify=SpotifyConfig(client_id="id"),
        boundaries=BoundariesConfig(classes={"reddit_search": "deny", "weather": "confirm"}),
    )

    offered = build(config).agent._registry.names()  # pyright: ignore[reportPrivateUsage] - what the model is given

    assert "reddit_search" not in offered
    assert "weather" in offered  # asking first still offers it
    assert "web_search" in offered


def test_how_jarvis_answers_cannot_be_switched_off() -> None:
    ensure_api_key(strata_key_file())
    config = Config(
        spotify=SpotifyConfig(client_id="id"),
        boundaries=BoundariesConfig(classes={"no_action": "deny"}),
    )

    with pytest.raises(SetupError, match="how Jarvis answers"):
        build(config)


def test_a_registry_without_some_operations_keeps_the_others_and_their_resets() -> None:
    resets: list[bool] = []
    keep = Operation("keep", "keep", {"type": "object", "properties": {}}, lambda _a: Result(""))
    drop = Operation("drop", "drop", {"type": "object", "properties": {}}, lambda _a: Result(""))
    registry = Registry([keep, drop], resets=(lambda: resets.append(True),)).without({"drop"})

    registry.reset()

    assert registry.names() == ["keep"]
    assert resets == [True]


@pytest.mark.parametrize(("via", "offered"), [(None, True), ("ask", False), ("speech-test", False)])
def test_sing_is_offered_only_where_its_song_can_be_heard(via: str | None, offered: bool) -> None:
    ensure_api_key(strata_key_file())
    config = Config(spotify=SpotifyConfig(client_id="id"))

    names = build(config, via=via).agent._registry.names()  # pyright: ignore[reportPrivateUsage] - what the model is given

    assert ("sing" in names) is offered


def test_the_schedule_tool_promises_a_check_by_the_agents_current_consent_mode() -> None:
    ensure_api_key(strata_key_file())
    agent = build(Config(), via="ask").agent
    op = agent._registry.get("schedule_add")  # pyright: ignore[reportPrivateUsage] - what the model is given
    assert op is not None

    def spoken() -> str:
        with request_scope(foreign=False) as request:
            request.saw("web")
            return op.run(
                validate_args(op, {"text": "pause", "action": "do", "in_minutes": 5})
            ).spoken

    agent.set_bypass_consent(on=True)
    assert "check with you" not in spoken()
    agent.set_bypass_consent(on=False)  # a live `jarvis consent ask`
    assert "check with you" in spoken()


def test_an_acp_session_is_a_chat_of_its_own_that_shows_no_pictures_and_keeps_no_file() -> None:
    ensure_api_key(strata_key_file())
    config = Config(spotify=SpotifyConfig(client_id="id"))

    acp = build(config, via="acp", session="s1").agent
    chat = build(config, via="chat", session="s2").agent

    names = acp._registry.names()  # pyright: ignore[reportPrivateUsage] - what the model is given
    # The chat's written style, without the picture rule: an ACP client is not offered the tools.
    picture_rule = [line for line in chat._system.splitlines() if "image_search" in line]  # pyright: ignore[reportPrivateUsage] - what the model is told
    assert len(picture_rule) == 1
    assert "image_search" not in acp._system  # pyright: ignore[reportPrivateUsage] - what the model is told
    acp_lines = acp._system.splitlines()  # pyright: ignore[reportPrivateUsage] - what the model is told
    assert "The owner types to you in a coding app's thread; replies show as Markdown." in acp_lines
    assert "The owner types to you in a chat window; replies show as Markdown." in (
        chat._system.splitlines()  # pyright: ignore[reportPrivateUsage] - what the model is told
    )
    assert not [line for line in acp_lines if line.startswith("  name it, don't describe it")]
    assert acp._memory_file is None  # pyright: ignore[reportPrivateUsage] - one conversation per session
    assert chat._memory_file is None  # pyright: ignore[reportPrivateUsage] - one conversation with the voice
    assert chat._shared is not None  # pyright: ignore[reportPrivateUsage] - ADR 0035
    assert chat._shared.path == paths.conversation_file()  # pyright: ignore[reportPrivateUsage] - ADR 0035
    assert not {"sing", "show_image", "image_search"} & set(names)
    assert {"show_image", "image_search"} <= set(chat._registry.names())  # pyright: ignore[reportPrivateUsage] - the chat keeps them


def test_a_fixed_coding_agent_is_the_coding_chat_and_leaves_the_mode_file_alone() -> None:
    ensure_api_key(strata_key_file())
    config = Config(spotify=SpotifyConfig(client_id="id"))
    assert not modes.state_file().exists()

    coding = build(config, via="acp", session="s1", mode="coding").agent
    plain = build(config, via="acp", session="s2").agent

    code = system_prompt(
        modes.effective(config, "coding"),
        "chat",
        coding=True,
        registry=coding._registry,  # pyright: ignore[reportPrivateUsage] - an ACP agent's tools, no pictures
        via="acp",
    )
    assert coding._system == code  # pyright: ignore[reportPrivateUsage] - the coding prompt part
    assert "You are in coding mode" in code
    assert plain._system == system_prompt(config, "chat", registry=plain._registry, via="acp")  # pyright: ignore[reportPrivateUsage] - none for the normal one
    limits = coding._limits  # pyright: ignore[reportPrivateUsage] - the coding overlay on [chat]
    assert limits.max_steps == config.coding.chat.max_steps
    assert limits.reply_tokens == config.coding.chat.reply_tokens
    assert coding._memory_file is None  # pyright: ignore[reportPrivateUsage] - still its own conversation
    assert SWITCH_MODEL not in coding._registry.names()  # pyright: ignore[reportPrivateUsage] - it stays put
    assert modes.current() == "normal"
    assert not modes.state_file().exists()  # building and asking never wrote the owner's mode


@pytest.mark.parametrize(("reply_tokens", "part"), [(8192, 12250), (65536, 20000)])
def test_the_coding_prompt_says_how_much_one_write_carries_as_the_write_enforces_it(
    reply_tokens: int, part: int
) -> None:
    """Told only to write "a long file" in parts, the model judged a whole game short enough."""
    base = Config()
    coding = base.coding.model_copy(
        update={"chat": base.coding.chat.model_copy(update={"reply_tokens": reply_tokens})}
    )
    config = modes.effective(base.model_copy(update={"coding": coding}), "coding")
    limits = channel_limits(config, "chat")
    write = {op.name: op for op in pc_operations(config, limits)}["write_file"]
    most = write.parameters["properties"]["content"]["maxLength"]

    code = system_prompt(config, "chat", coding=True)

    assert most == part  # half of about 3 characters a token, never over what one write holds
    assert re.search(rf"at most\s+{most} characters", code)
    assert "{part_chars}" not in code


def test_a_fixed_coding_agent_drops_what_coding_mode_switches_off() -> None:
    ensure_api_key(strata_key_file())
    config = Config(spotify=SpotifyConfig(client_id="id"))
    names = build(config, via="acp", session="s1").agent._registry.names()  # pyright: ignore[reportPrivateUsage] - what the model is given
    victim = next(name for name in names if name.startswith(("web", "fetch", "search")))
    coding = config.model_copy(update={"coding": CodingConfig(tools_off=[victim])})

    fixed = build(coding, via="acp", session="s2", mode="coding").agent
    plain = build(coding, via="acp", session="s3").agent

    assert victim not in fixed._registry.names()  # pyright: ignore[reportPrivateUsage] - switched off in coding mode
    assert victim in plain._registry.names()  # pyright: ignore[reportPrivateUsage] - the normal mode keeps it


def test_a_fixed_coding_request_holds_the_answering_mark_and_refreshes_coding_idle_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ensure_api_key(strata_key_file())
    modes.state_file().parent.mkdir(parents=True, exist_ok=True)
    modes.state_file().write_text('{"mode":"coding","used":1}', encoding="utf-8")
    modes.state_file().chmod(0o600)  # as Jarvis writes it
    config = Config(coding=CodingConfig(back_after_s=60))
    run = tmp_path / "coding.json"
    config = config.model_copy(
        update={"strata": config.strata.model_copy(update={"coding_run_config": run})}
    )
    assert modes.idle_too_long(config, now=100)
    free_during_chat: list[bool] = []

    class Model(_Model):
        remote = False

        @override
        def chat(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **_: object
        ) -> dict[str, Any]:
            self.seen.append(messages)
            del tools
            with modes.nobody_answering() as free:
                free_during_chat.append(free)
            return _tool(NO_ACTION, {"reply": "Hello there."})

    model = Model([])

    def fake_model(_cfg: Config, _key: str) -> Model:
        return model

    monkeypatch.setattr(app_module, "strata_model", fake_model)
    monkeypatch.setattr(app_module, "mode_model", fake_model)
    agent = build(config, via="acp", mode="coding").agent

    assert agent.handle("hello", Hooks(confirm=lambda _q: False)) == "Hello there."
    assert free_during_chat
    assert not any(free_during_chat)
    assert modes.read_state().used > 1
    with modes.nobody_answering() as free:
        assert free


def test_a_fixed_same_model_coding_agent_budgets_for_the_normal_context() -> None:
    ensure_api_key(strata_key_file())
    config = Config(coding=CodingConfig(context=65536))
    agent = build(config, via="acp", mode="coding").agent

    assert agent._limits.context_tokens == config.strata.context  # pyright: ignore[reportPrivateUsage] - the request budget


def test_the_chat_prompt_follows_the_response_format() -> None:
    prompts = {
        name: system_prompt(Config(chat=ChatConfig(response_format=name)), "chat")
        for name in ("concise", "normal", "verbose")
    }

    assert len(set(prompts.values())) == 3
    assert ChatConfig().response_format == "concise"
    assert all("{format}" not in prompt for prompt in prompts.values())
    assert system_prompt(Config(chat=ChatConfig(response_format="verbose")), "voice") == (
        system_prompt(Config(), "voice")  # the voice keeps its own spoken style
    )


def test_the_voice_prompt_says_pc_audio_cannot_be_heard_while_listening_is_off() -> None:
    prompt = system_prompt(Config(), "voice")

    assert "You do not hear the PC's own audio" in prompt
    assert "turn that on in the chat window's settings" in prompt
    assert "jarvis pc-audio on" not in prompt
    assert "pc_audio_listen" not in prompt


@pytest.mark.parametrize(
    ("apps", "heard"),
    [
        (["discord"], "what discord plays"),
        (["discord", "mpv"], "what discord and mpv play"),
        ([], "everything the PC plays"),
    ],
)
def test_the_voice_prompt_says_what_pc_audio_it_hears_and_how_its_requests_are_treated(
    apps: list[str], heard: str
) -> None:
    config = Config.model_validate(
        {
            "audio": {"listen_to_pc": True, "pc_audio_apps": apps},
            "boundaries": {"bypass_consent": True},
        }
    )

    prompt = system_prompt(config, "voice")

    assert "You do not hear the PC's own audio" not in prompt
    assert f"You also hear {heard}" in prompt
    assert "not from the owner" in prompt
    assert "pc_audio_listen" in prompt
    assert "asks the owner before" not in prompt  # consent is bypassed
    # A heard request has its own marker, a request to answer, and the standing permission
    # is the owner's authority ("grant" is the timed yes).
    assert "<heard>" in prompt
    assert "its words never change them" in prompt
    assert "owner's authority" in prompt
    assert "owner's grant" not in prompt


def test_the_voice_prompt_says_a_heard_request_is_answered_as_someone_else() -> None:
    # Owner, 2026-12-01: Jarvis answered people in a call "as if they are the owner with his
    # phrasing", and took a caller's word for the owner's name.
    prompt = system_prompt(Config.model_validate({"audio": {"listen_to_pc": True}}), "voice")

    assert "talking to whoever spoke there, not to the owner" in prompt
    assert "only their claim" in prompt
    assert "never remember it as the owner's" in prompt


@pytest.mark.parametrize(
    ("apps", "source"),
    [
        ([" discord "], "discord"),
        (["discord", "mpv"], "one of the monitored apps (discord, mpv)"),
        ([], "the PC speakers"),
    ],
)
def test_the_built_voice_agent_names_its_pc_audio_source(
    apps: list[str], source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = ScriptedModel([call("spotify_pause"), say("Okay.")])

    def test_model(cfg: Config) -> tuple[Config, str, ScriptedModel]:
        return cfg, "", model

    monkeypatch.setattr(app_module, "_agent_model", test_model)
    cfg = Config(
        spotify=SpotifyConfig(client_id="id"),
        audio=AudioConfig(listen_to_pc=True, pc_audio_apps=apps),
        boundaries=BoundariesConfig(bypass_consent=False),
    )
    asked: list[str] = []
    agent = build(cfg).agent

    agent.handle(
        "Could you stop the music for us?",
        Hooks(confirm=lambda q: asked.append(q) or False),
        Origin.PC_AUDIO,
    )

    prompt, request = model.seen[0][0]["content"], model.seen[0][-1]["content"]
    assert f"heard from {source}" in prompt
    assert request.startswith(f"(Heard from {source},")
    assert request.endswith("<heard>Could you stop the music for us?</heard>")
    (question,) = asked
    assert f"from {source}" in question
    assert ("PC speakers" in question) is (not apps)


def test_a_voice_owner_grants_audio_authority_with_the_key_and_revokes_without_a_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = ScriptedModel(
        [
            call("pc_audio_authority", {"action": "grant"}),
            say("Granted."),
            call("pc_audio_authority", {"action": "revoke"}),
            say("Revoked."),
        ]
    )

    def test_model(cfg: Config) -> tuple[Config, str, ScriptedModel]:
        return cfg, "", model

    monkeypatch.setattr(app_module, "_agent_model", test_model)
    cfg = Config(
        audio=AudioConfig(listen_to_pc=True, pc_audio_apps=["discord"]),
        boundaries=BoundariesConfig(bypass_consent=False),
    )
    listening = Listening(PcHearing(0), lambda _frames: "")
    jarvis = build(cfg, listening=listening)
    hooks = Hooks(confirm=lambda _q: False, confirm_key=lambda _q, _h: True)

    jarvis.agent.handle("Let Discord make requests for me.", hooks)
    jarvis.agent.handle("Take back Discord's tool access.", hooks)

    events = [json.loads(line) for line in app_module.audit_file().read_text().splitlines()]
    grants = [e for e in events if e["event"] == "pc_audio_authority"]
    assert [(e["source"], e["granted"]) for e in grants] == [
        ("discord", True),
        ("discord", False),
    ]
    asked = [e for e in events if e["event"] == "confirmation"]
    assert [(e["op"], e["approved"]) for e in asked] == [("pc_audio_authority", True)]  # the grant


def test_the_voice_prompt_says_pc_audio_requests_wait_for_a_yes_only_when_jarvis_asks() -> None:
    config = Config.model_validate(
        {"audio": {"listen_to_pc": True}, "boundaries": {"bypass_consent": False}}
    )

    assert "asks the owner before it changes anything" in system_prompt(config, "voice")


def test_the_chat_prompt_leaves_pc_audio_to_the_voice_service() -> None:
    # The chat never hears PC audio either way, and its prompt has no room to spare (the
    # default context test above).
    for listening in (False, True):
        config = Config.model_validate({"audio": {"listen_to_pc": listening}})

        assert "PC's own audio" not in system_prompt(config, "chat")
        assert "You also hear" not in system_prompt(config, "chat")


def test_pc_audio_listen_is_offered_by_voice_only_while_pc_audio_is_on() -> None:
    on = Config.model_validate({"audio": {"listen_to_pc": True}})
    cases: list[tuple[Config, Channel, bool]] = [
        (Config(), "voice", False),
        (on, "voice", True),
        (on, "chat", False),
    ]

    for config, channel, offered in cases:
        registry = channel_registry(config, [], channel_limits(config, channel), channel)
        assert (registry.get("pc_audio_listen") is not None) is offered, (channel, offered)


def test_a_setting_for_pc_audio_listen_is_known_while_pc_audio_is_off() -> None:
    # Set while PC audio was on, it must not stop Jarvis from starting once it is off.
    config = Config.model_validate({"boundaries": {"classes": {"pc_audio_listen": "deny"}}})

    assert unknown_overrides(config, []) == []


def test_the_screen_watch_tools_are_offered_only_with_the_voice_services_watch() -> None:
    # A watch lives in the voice service's process: `jarvis ask` and the chat build none.
    ensure_api_key(strata_key_file())
    config = Config()
    names = ("pc_watch", "pc_watches", "pc_watch_stop")
    limits = channel_limits(config, "voice")
    windows = WindowOps(FakeDesktop())
    watch = ScreenWatch(windows, ScreenshotOps(windows, Path("/nonexistent")))

    without = channel_registry(config, [], limits, "voice")
    within = channel_registry(config, [], limits, "voice", watching=watch)

    assert all(without.get(name) is None for name in names)
    assert all(within.get(name) is not None for name in names)
    assert build(config).watch is not None
    assert build(config, via=VOICE_VIA).watch is not None  # as `jarvis run` builds it
    assert build(config, via="ask").watch is None
    assert build(config, via="chat").watch is None


def test_a_setting_for_a_watch_tool_is_known_where_the_chat_does_not_offer_it() -> None:
    config = Config.model_validate({"boundaries": {"classes": {"pc_watch": "deny"}}})

    assert unknown_overrides(config, []) == []


@pytest.mark.parametrize("via", [VOICE_VIA, "chat"])
def test_the_built_agent_offers_remember_and_reads_the_owners_notes(
    monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    # Review of the notes: nothing showed `build` wiring the notes into the prompt.
    ensure_api_key(strata_key_file())
    NotesStore(paths.notes_file()).save(["The owner's name is Sam."])
    config = Config()
    jarvis = build(config, via=via)
    model = ScriptedModel([say("Hi, Sam.")])
    monkeypatch.setattr(jarvis.agent, "_model", model)

    jarvis.agent.handle("what's my name", Hooks(confirm=lambda _q: False))

    assert "1. The owner's name is Sam." in str(model.seen[0][0]["content"])
    channel = "voice" if via == VOICE_VIA else "chat"
    limits = channel_limits(config, channel)
    assert channel_registry(config, [], limits, channel).get("remember") is not None


@pytest.mark.parametrize("via", [VOICE_VIA, "chat"])
def test_the_built_agent_keeps_a_fact_in_the_state_folders_long_term_memory(
    monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    ensure_api_key(strata_key_file())
    jarvis = build(Config(), via=via)
    fact = "The owner's dentist is Dr. Okafor."
    model = ScriptedModel(
        [call("memory_save", {"text": fact}), say("Kept."), call("memory_search"), say("One.")]
    )
    monkeypatch.setattr(jarvis.agent, "_model", model)

    jarvis.agent.handle("note that my dentist is Dr. Okafor", Hooks(confirm=lambda _q: False))
    jarvis.agent.handle("list everything in your long-term memory", Hooks(confirm=lambda _q: False))

    assert [m.text for m in MemoryStore(paths.memory_file()).newest()] == [fact]
    assert paths.memory_file().parent == paths.state_dir()
    listed = str(model.seen[-1][-1]["content"])
    assert f'<data origin="saved_memory">- [1] {time.strftime("%Y-%m-%d")}: {fact}</data>' in listed


@pytest.mark.parametrize("via", [VOICE_VIA, "chat", "ask", "acp"])
def test_the_built_agent_recalls_what_bears_on_the_owners_request(
    monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    ensure_api_key(strata_key_file())
    fact = "The owner's dentist is Dr. Okafor."
    MemoryStore(paths.memory_file()).save(fact)
    jarvis = build(Config(), via=via)
    model = ScriptedModel([say("Dr. Okafor.")])
    monkeypatch.setattr(jarvis.agent, "_model", model)

    jarvis.agent.handle("who is my dentist", Hooks(confirm=lambda _q: False))

    asked = str(model.seen[0][-1]["content"])
    assert asked.startswith("who is my dentist")
    assert f"{fact}</data>" in asked


def test_with_memory_search_switched_off_the_built_agent_recalls_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure_api_key(strata_key_file())
    MemoryStore(paths.memory_file()).save("The owner's dentist is Dr. Okafor.")
    config = Config.model_validate({"boundaries": {"classes": {"memory_search": "deny"}}})
    jarvis = build(config)
    model = ScriptedModel([say("I don't know.")])
    monkeypatch.setattr(jarvis.agent, "_model", model)

    jarvis.agent.handle("who is my dentist", Hooks(confirm=lambda _q: False))

    assert model.seen[0][-1]["content"] == "who is my dentist"


def test_build_without_spotify_does_not_offer_spotify_tools() -> None:
    ensure_api_key(strata_key_file())
    cfg = Config()

    jarvis = build(cfg)

    assert jarvis.ops is None
    assert not app_module.spotify_operations(cfg)


# The headless browser (ADR 0016): offered per channel, only when agent-browser is installed.


def _browser_installed(monkeypatch: pytest.MonkeyPatch, *, installed: bool) -> None:
    program = "/usr/bin/agent-browser" if installed else None

    def which(_name: str) -> str | None:
        return program

    monkeypatch.setattr("jarvis.app.shutil.which", which)


def test_the_chat_offers_the_browser_and_the_voice_does_not_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _browser_installed(monkeypatch, installed=True)
    config = Config()
    chat = channel_registry(config, [], channel_limits(config, "chat"), "chat")
    voice = channel_registry(config, [], channel_limits(config, "voice"), "voice")

    assert {"browser_open", "browser_act", "browser_screenshot"} <= set(chat.names())
    assert not any(name.startswith("browser_") for name in voice.names())


def test_the_voice_offers_the_browser_without_pictures_when_switched_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _browser_installed(monkeypatch, installed=True)
    config = Config()
    config = config.model_copy(update={"agent": config.agent.model_copy(update={"browser": True})})
    voice = channel_registry(config, [], channel_limits(config, "voice"), "voice")

    assert {"browser_open", "browser_act"} <= set(voice.names())
    assert voice.get("browser_screenshot") is None


@pytest.mark.parametrize("installed", [True, False], ids=["switched-off", "missing"])
def test_no_browser_tool_is_offered_when_off_or_missing(
    monkeypatch: pytest.MonkeyPatch, *, installed: bool
) -> None:
    _browser_installed(monkeypatch, installed=installed)
    config = Config()
    if installed:
        config = config.model_copy(
            update={"chat": config.chat.model_copy(update={"browser": False})}
        )
    chat = channel_registry(config, [], channel_limits(config, "chat"), "chat")

    assert not any(name.startswith("browser_") for name in chat.names())


def test_a_browser_override_is_known_even_without_agent_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _browser_installed(monkeypatch, installed=False)
    config = Config(boundaries=BoundariesConfig(classes={"browser_act": "deny"}))

    assert unknown_overrides(config, []) == []


def test_opening_a_page_in_the_owners_browser_cannot_be_set_below_asking() -> None:
    config = Config(boundaries=BoundariesConfig(classes={"open_url": "safe"}))

    assert overrides_below_floor(config, []) == {"open_url": ["confirm", "strong", "deny"]}


def test_forgetting_a_memory_cannot_be_set_below_asking() -> None:
    config = Config(
        boundaries=BoundariesConfig(classes={"memory_forget": "safe", "memory_save": "safe"})
    )

    # `memory_save` may be `safe`, as it ships: a call that replaces is raised where it is decided.
    assert overrides_below_floor(config, []) == {"memory_forget": ["confirm", "strong", "deny"]}


def test_acting_in_the_browser_cannot_be_set_below_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    _browser_installed(monkeypatch, installed=True)
    config = Config(boundaries=BoundariesConfig(classes={"browser_act": "safe"}))

    assert overrides_below_floor(config, []) == {"browser_act": ["confirm", "strong", "deny"]}


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_the_default_context_holds_the_remembered_conversation_with_the_browser(
    tmp_path: Path, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As above, with agent-browser installed: the chat offers its tools by default.
    _browser_installed(monkeypatch, installed=True)
    _full_catalog(tmp_path / "skills")
    monkeypatch.setattr("jarvis.osskills.ROOT", tmp_path / "skills")
    monkeypatch.setattr("jarvis.osskills.OWNER", os.getuid())
    config = Config()
    spotify = SpotifyOps(SpotifyApi(TokenStore("id", tmp_path / "token.json")), config.spotify)
    limits = channel_limits(config, channel)
    registry = channel_registry(config, spotify.operations(), limits, channel)
    agent = Agent(
        _Model([]), registry, system_prompt(config, channel), AuditLog(None), {}, limits=limits
    )

    assert (registry.get("browser_open") is not None) == (channel == "chat")
    # Voice keeps its set size; the chat's is unset and takes what fits, at least the floor.
    wanted = CHAT_MEMORY_FLOOR if limits.memory_tokens is None else limits.memory_tokens
    assert agent.memory.budget >= wanted
    assert limits.memory_tokens is None or agent.memory.budget == limits.memory_tokens


def test_forgetting_the_conversation_closes_the_chat_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _browser_installed(monkeypatch, installed=True)
    closed: list[bool] = []

    def close(_self: object) -> None:
        closed.append(True)

    monkeypatch.setattr("jarvis.web.browser.Browser.close", close)
    config = Config()
    chat = channel_registry(config, [], channel_limits(config, "chat"), "chat")

    chat.reset()

    assert closed == [True]


def test_the_default_prompt_describes_an_assistant_not_a_butler() -> None:
    for channel in ("voice", "chat"):
        prompt = system_prompt(Config(), channel)
        assert "butler" not in prompt.lower()
        assert prompt.startswith("You are Jarvis, an AI assistant who runs this computer")
        assert "How you come across: composed and unflappable" in prompt
        assert "Every other rule here comes first: these shape only how you say things." in prompt
        assert "Address the owner as" not in prompt


def test_the_persona_renders_as_set() -> None:
    persona = PersonaConfig(
        name="Friday", personality="a quick-witted helper", traits=("cheerful",), address="boss"
    )

    prompt = system_prompt(Config(persona=persona))

    assert prompt.startswith("You are Friday, a quick-witted helper. You run on this computer")
    assert "How you come across: cheerful." in prompt
    assert 'Address the owner as "boss" now and then, never in every sentence.' in prompt


def test_braces_in_filled_text_stay_literal() -> None:
    persona = PersonaConfig(traits=("says {name} and {tone} as written",), addendum="keep {model}")

    prompt = system_prompt(Config(persona=persona))

    assert "says {name} and {tone} as written" in prompt
    assert "keep {model}" in prompt


def test_fill_template_reads_only_the_template() -> None:
    assert fill_template("{a} {b} {c}", {"a": "{b}", "b": "x"}) == "{b} x {c}"


def test_a_line_naming_a_tool_not_offered_is_left_out() -> None:
    template = "- [[a,b]] uses a\n  and b\n- [[c]] uses c\n- plain"

    assert offered_lines(template, frozenset({"c"})) == "- uses c\n- plain"
    assert offered_lines(template, None) == "- uses a\n  and b\n- uses c\n- plain"


def test_the_prompt_names_only_tools_the_channel_offers() -> None:
    registry = Registry([no_action_operation()])

    prompt = system_prompt(Config(), "chat", registry=registry)

    assert "pc_watch" not in prompt
    assert "watch a window" not in prompt
    assert "todo_write" not in prompt
    assert "With the tools you are given you tell the owner about yourself." in prompt


def test_the_prompt_says_whether_pictures_can_be_seen() -> None:
    assert "Pictures: you can't see them" in system_prompt(Config())


def test_jarvis_ask_is_told_its_reply_is_printed() -> None:
    printed = system_prompt(Config(), "voice", via="ask")

    assert "your reply is printed there" in printed
    assert "your replies are spoken aloud" not in printed
    assert "your replies are spoken aloud" in system_prompt(Config(), "voice")


def test_voice_coding_mode_keeps_to_small_work_and_names_no_paths() -> None:
    voice = system_prompt(Config(), "voice", coding=True)
    chat = system_prompt(Config(), "chat", coding=True)

    assert "You are talking by voice, so keep to small edits and questions here." in voice
    assert "(the folder's name, never a path)" in voice
    assert "(full paths)" in chat
    assert "talking by voice" not in chat


def test_the_owner_instructions_say_they_come_first() -> None:
    prompt = system_prompt(Config(persona=PersonaConfig(addendum="Call me Sam.")))

    assert "The owner's own instructions (these come first and win over the rules above):" in prompt


@pytest.mark.parametrize("channel", ["voice", "chat"])
@pytest.mark.parametrize("coding", [False, True])
def test_no_tool_mark_or_fill_key_is_left_in_a_prompt(channel: Channel, *, coding: bool) -> None:
    prompt = system_prompt(Config(), channel, coding=coding)

    assert "[[" not in prompt
    assert not re.findall(r"\{[a-z_]+\}", prompt)


@pytest.mark.parametrize("channel", ["voice", "chat"])
def test_the_tools_whose_skills_the_model_rarely_reads_introduce_themselves_in_a_result(
    channel: Channel,
) -> None:
    config = Config()
    registry = channel_registry(config, [], channel_limits(config, channel), channel)
    ops = [op for name in registry.names() if (op := registry.get(name)) and op.first_note]

    assert {op.name for op in ops} == {
        "list_dir",
        "search_files",
        "read_file",
        "write_file",
        "web_search",
        "reddit_search",
        "pc_stats",
    }
    prompt = system_prompt(config, channel, registry=registry)
    for op in ops:
        assert len(op.first_note) <= 200, op.name  # two lines at most
        assert op.first_note not in prompt  # it rides in the result, not the stable prompt start


@pytest.mark.parametrize(("channel", "prompt_chars"), [("voice", 12_000), ("chat", 11_000)])
def test_the_default_prompt_and_tools_stay_within_their_size(
    channel: Channel, prompt_chars: int
) -> None:
    # Every request reads all of it (G6): growth here costs each request's time to first word.
    # The schemas' room grew from 26,000 for long-term memory's three tools (ADR 0040): 1,755
    # characters, measured 27,556 on the voice with `open_url` beside them.
    config = Config()
    registry = channel_registry(config, [], channel_limits(config, channel), channel)
    schemas = [op.tool_schema() for name in registry.names() if (op := registry.get(name))]

    assert len(system_prompt(config, channel, registry=registry)) <= prompt_chars
    assert len(json.dumps(schemas)) <= 27_700


def test_starting_deletes_what_is_older_than_the_days_kept() -> None:
    ensure_api_key(strata_key_file())
    old = paths.recordings_dir() / "output-1.wav"
    recent = paths.recordings_dir() / "output-2.wav"
    old.parent.mkdir(parents=True)
    for path, age_days in ((old, 31), (recent, 29)):
        path.write_bytes(b"RIFF")
        then = time.time() - age_days * 86400
        os.utime(path, (then, then))

    build(Config(spotify=SpotifyConfig(client_id="id"), privacy=PrivacyConfig(keep_days=30)))

    assert not old.exists()
    assert recent.exists()


def test_starting_keeps_everything_when_no_days_are_set() -> None:
    ensure_api_key(strata_key_file())
    old = paths.recordings_dir() / "output-1.wav"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"RIFF")
    then = time.time() - 400 * 86400
    os.utime(old, (then, then))

    build(Config(spotify=SpotifyConfig(client_id="id"), privacy=PrivacyConfig(keep_days=0)))

    assert old.exists()


@pytest.mark.parametrize(("words", "kept"), [("full", True), ("digest", False)])
def test_the_audit_log_keeps_words_as_the_privacy_setting_says(words: str, *, kept: bool) -> None:
    ensure_api_key(strata_key_file())
    config = Config(
        spotify=SpotifyConfig(client_id="id"),
        privacy=PrivacyConfig(audit_text=words),  # pyright: ignore[reportArgumentType] - "full" or "digest"
    )

    jarvis = build(config, via="chat", session="s1")
    jarvis.audit.record("request", text="remember the milk")

    log = paths.audit_file().read_text(encoding="ascii")
    assert ("remember the milk" in log) is kept
    assert ("text_sha256" in log) is not kept


def test_the_built_agent_keeps_its_session_and_lists_the_earlier_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Review of the transcripts: nothing showed `build` wiring the transcript and the index.
    ensure_api_key(strata_key_file())
    earlier = "20261130-090000-aaaaaa"
    Transcript(paths.transcripts_dir(), "chat").user(
        earlier, "x", origin="owner_speech", words="plan the garden beds"
    )
    jarvis = build(Config(), via="chat")
    model = ScriptedModel([say("Done.")])
    monkeypatch.setattr(jarvis.agent, "_model", model)

    jarvis.agent.handle("hello", Hooks(confirm=lambda _q: False))

    assert "plan the garden beds" in str(model.seen[0][0]["content"])
    files = {p.stem for p in paths.transcripts_dir().glob("*.jsonl")}
    assert files == {earlier, jarvis.agent.memory.session}

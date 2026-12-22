import fcntl
import os
import stat
import threading
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from jarvis import config

if TYPE_CHECKING:
    from collections.abc import Callable


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    assert config.load(tmp_path / "none.toml") == config.Config()


def test_save_then_load_round_trips(tmp_path: Path) -> None:
    original = config.Config(
        spotify=config.SpotifyConfig(client_id="abc"),
        persona=config.PersonaConfig(addendum='Say "sir".\nKeep it short.'),
        boundaries=config.BoundariesConfig(classes={"spotify_play": "deny"}),
        audio=config.AudioConfig(listen_to_pc=True, pc_audio_apps=["discord", "teamspeak"]),
    )
    path = tmp_path / "config.toml"

    config.save(original, path)

    assert config.load(path) == original


def test_unknown_schema_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 99\n", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_invalid_toml_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[audio\n", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_control_characters_in_strings_survive_save_and_load(tmp_path: Path) -> None:
    nasty = 'tab\t cr\r bell\x07 del\x7f quote" backslash\\ newline\n bs\b ff\f nul\x00 esc\x1b'
    original = config.Config(
        spotify=config.SpotifyConfig(client_id=nasty),
        persona=config.PersonaConfig(addendum=nasty),
        boundaries=config.BoundariesConfig(classes={nasty: "deny"}),
    )
    text = config.dumps(original)

    assert tomllib.loads(text)["persona"]["addendum"] == nasty
    path = tmp_path / "config.toml"
    config.save(original, path)
    assert config.load(path) == original


def test_persona_text_that_is_not_one_printable_line_is_refused() -> None:
    with pytest.raises(ValueError, match="printable"):
        config.PersonaConfig(name="bell\x07")
    with pytest.raises(ValueError, match="printable"):
        config.PersonaConfig(personality="bell\x07")
    with pytest.raises(ValueError, match="printable"):
        config.PersonaConfig(address="bell\x07")
    with pytest.raises(ValueError, match="printable"):
        config.PersonaConfig(tone="bell\x07")
    with pytest.raises(ValueError, match="printable"):
        config.PersonaConfig(traits=("esc\x1b",))


def test_persona_limits_refuse_oversize_values() -> None:
    with pytest.raises(ValueError, match="at most 40"):
        config.PersonaConfig(name="n" * 41)
    with pytest.raises(ValueError, match="at most 4000"):
        config.PersonaConfig(personality="p" * 4001)
    with pytest.raises(ValueError, match="at most 8 traits"):
        config.PersonaConfig(traits=tuple("t" for _ in range(9)))
    with pytest.raises(ValueError, match="at most 100"):
        config.PersonaConfig(traits=("t" * 101,))
    with pytest.raises(ValueError, match="at most 30"):
        config.PersonaConfig(address="a" * 31)


def test_an_old_tone_still_loads_as_the_last_trait(tmp_path: Path) -> None:
    loaded = _load_text(tmp_path, '[persona]\ntone = "Calm and to the point."\n')

    assert loaded.persona.all_traits()[-1] == "Calm and to the point"


def test_dumped_text_holds_no_raw_control_character() -> None:
    text = config.dumps(config.Config(persona=config.PersonaConfig(addendum="a\r\x07\x7fb")))

    assert not {"\r", "\x07", "\x7f"} & set(text)


def _load_text(tmp_path: Path, text: str) -> config.Config:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return config.load(path)


def test_shipped_defaults_are_the_safe_ones() -> None:
    cfg = config.Config()

    assert cfg.audio.listen_to_pc is False
    assert cfg.audio.vocabulary_hint is True
    assert cfg.audio.pc_audio_cooldown_s == pytest.approx(5.0)
    assert not cfg.model.base_url
    assert cfg.agent.reply_tokens == 1024
    assert cfg.chat.reply_tokens == 2048
    assert cfg.chat.resume is True


def test_a_saved_reply_cap_from_an_older_version_still_loads(tmp_path: Path) -> None:
    cfg = _load_text(tmp_path, "[model]\nmax_tokens = 200\n")

    assert cfg.agent.reply_tokens == 1024


@pytest.mark.parametrize("section", ["agent", "chat"])
def test_the_reply_and_memory_limits_must_fit_their_ranges(tmp_path: Path, section: str) -> None:
    for text in ("reply_tokens = 10", "max_steps = 0", "memory_tokens = -1"):
        with pytest.raises(config.ConfigError):
            _load_text(tmp_path, f"[{section}]\n{text}\n")


def test_an_unknown_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError, match="surprise"):
        _load_text(tmp_path, "[audio]\nsurprise = 1\n")


@pytest.mark.parametrize(
    "text",
    [
        "[agent]\nreply_tokens = 0\n",
        "[chat]\nreply_tokens = 9000\n",
        "[model]\ntemperature = 3.0\n",
        "[model]\nthinking_temperature = 3.0\n",
        '[model]\nthinking_temperature = "card"\n',
        "[strata]\nport = 80\n",
        "[audio]\nwake_threshold = 1.0\n",
        "[audio]\npc_audio_cooldown_s = -1\n",
        "[audio]\npc_audio_cooldown_s = 601\n",
        "[spotify]\nclose_match = 1.5\n",
    ],
)
def test_out_of_range_values_are_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(config.ConfigError):
        _load_text(tmp_path, text)


def test_the_model_url_is_derived_from_the_strata_port_unless_set() -> None:
    assert config.Config().model_base_url() == "http://127.0.0.1:8080/v1"
    derived = config.Config(strata=config.StrataConfig(port=9100))
    assert derived.model_base_url() == "http://127.0.0.1:9100/v1"
    explicit = config.Config(model=config.ModelConfig(base_url="http://127.0.0.1:9000/v1"))
    assert explicit.model_base_url() == "http://127.0.0.1:9000/v1"


def test_a_saved_url_that_only_repeats_the_strata_port_follows_it_later(tmp_path: Path) -> None:
    """Older versions saved the derived URL; it must not pin the model to the old port."""
    cfg = _load_text(
        tmp_path, '[model]\nbase_url = "http://127.0.0.1:8080/v1"\n[strata]\nport = 8080\n'
    )
    moved = cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"port": 9100})})

    assert not cfg.model.base_url
    assert moved.model_base_url() == "http://127.0.0.1:9100/v1"


def test_a_saved_url_for_another_port_is_kept(tmp_path: Path) -> None:
    cfg = _load_text(tmp_path, '[model]\nbase_url = "http://127.0.0.1:9000/v1"\n')

    assert cfg.model.base_url == "http://127.0.0.1:9000/v1"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9000/v1",
        "http://localhost:9000/v1",
        "http://[::1]:9000/v1",
        "https://127.0.0.1:9443/v1",
        "https://localhost/v1",
    ],
)
def test_only_urls_on_this_machine_are_accepted(url: str) -> None:
    assert config.ModelConfig(base_url=url).base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "https://llm.example.org/v1",
        "https://192.168.1.5:8443/v1",
        "https://127.0.0.1.example.org/v1",
        "http://llm.example.org/v1",
        "http://192.168.1.5:8080/v1",
        "ftp://127.0.0.1/v1",
        "file:///etc/passwd",
        "llm.example.org/v1",
        "https:///v1",
        "https://user:pass@llm.example.org/v1",
        "https://llm.example.org/v1\nHost: other",
    ],
)
def test_other_urls_are_refused_naming_the_key(url: str) -> None:
    with pytest.raises(ValueError, match="base_url"):
        config.ModelConfig(base_url=url)


@pytest.mark.parametrize("value", ["40G", "512M", "8", "2T", "100K"])
def test_memory_max_accepts_sizes(value: str) -> None:
    assert config.StrataConfig(memory_max=value).memory_max == value


@pytest.mark.parametrize("value", ["", "40GB", "G", "4 0G", "40G\n", "-1G", "40g", "infinity"])
def test_memory_max_refuses_everything_else(value: str) -> None:
    with pytest.raises(ValueError, match="memory_max"):
        config.StrataConfig(memory_max=value)


@pytest.mark.parametrize(
    "key", ["model_file", "tokenizer_dir", "model_id", "prefill", "vision_file"]
)
def test_a_key_the_run_config_replaced_says_what_to_do_instead(tmp_path: Path, key: str) -> None:
    with pytest.raises(config.ConfigError, match=rf"strata\.{key}.*strata launch.*run_config"):
        _load_text(tmp_path, f'[strata]\n{key} = "x"\n')


def test_the_model_server_is_kept_in_ram_by_default() -> None:
    """Swapping the model out pauses the GPU for almost no room: its weights barely compress."""
    assert config.StrataConfig().keep_in_ram


def test_the_vram_reserve_defaults_to_4096_and_zero_is_unset() -> None:
    assert config.StrataConfig().vram_reserve_mib == 4096
    assert config.StrataConfig(vram_reserve_mib=0).vram_reserve_mib == 0


@pytest.mark.parametrize("value", [0, 100, 700, 65536])
def test_vram_reserve_accepts_zero_for_unset_or_a_value_in_its_range(value: int) -> None:
    assert config.StrataConfig(vram_reserve_mib=value).vram_reserve_mib == value


@pytest.mark.parametrize("value", [-1, 1, 99, 65537])
def test_vram_reserve_refuses_a_value_outside_its_range(value: int) -> None:
    with pytest.raises(ValueError, match="vram_reserve_mib"):
        config.StrataConfig(vram_reserve_mib=value)


def test_the_new_strata_keys_round_trip(tmp_path: Path) -> None:
    original = config.Config(
        strata=config.StrataConfig(
            run_config=Path("/strata/install/strata-q4.json"), pictures=False, vram_reserve_mib=1536
        )
    )
    path = tmp_path / "config.toml"

    config.save(original, path)

    assert config.load(path) == original
    assert 'run_config = "/strata/install/strata-q4.json"' in path.read_text(encoding="utf-8")


_PATH_FIELDS: list[tuple[str, Callable[[str], Any]]] = [
    ("data_dir", lambda v: config.Config(data_dir=Path(v))),
    ("home", lambda v: config.StrataConfig(home=Path(v))),
    ("components_parent", lambda v: config.StrataConfig(components_parent=Path(v))),
    ("run_config", lambda v: config.StrataConfig(run_config=Path(v))),
]


@pytest.mark.parametrize("bad", ["/a\nb", "/a\rb", "/a\x00b", "/a\x07b", "/a\x7fb", "/a\tb"])
@pytest.mark.parametrize(("name", "make"), _PATH_FIELDS)
def test_paths_and_unit_strings_refuse_control_characters(
    name: str, make: Callable[[str], Any], bad: str
) -> None:
    with pytest.raises(ValueError, match=name):
        make(bad)


def test_a_path_with_a_space_is_fine() -> None:
    cfg = config.StrataConfig(run_config=Path("/data/my models/strata-q4.json"))

    assert cfg.run_config.name == "strata-q4.json"


def test_control_characters_in_a_loaded_path_are_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError, match="run_config"):
        _load_text(tmp_path, '[strata]\nrun_config = "/a\\nb"\n')


def test_loose_match_may_not_exceed_close_match() -> None:
    with pytest.raises(ValueError, match="loose_match"):
        config.SpotifyConfig(close_match=0.5, loose_match=0.7)
    assert config.SpotifyConfig(close_match=0.6, loose_match=0.6).loose_match == pytest.approx(0.6)


def test_a_non_default_config_round_trips_with_the_new_keys(tmp_path: Path) -> None:
    original = config.Config(
        data_dir=Path("/data/with space/jarvis"),
        model=config.ModelConfig(
            base_url="http://localhost:9000/v1",
        ),
        agent=config.AgentConfig(reply_tokens=123, memory_idle_s=0),
        chat=config.ChatConfig(max_steps=50, resume=False),
        strata=config.StrataConfig(memory_max="12G", port=9000),
        audio=config.AudioConfig(barge_in=False, pc_audio_cooldown_s=12.5),
    )
    path = tmp_path / "config.toml"

    config.save(original, path)

    assert config.load(path) == original
    assert "barge_in = false" in path.read_text(encoding="utf-8")


def test_save_does_not_write_through_a_link_left_at_a_temp_name(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    target = tmp_path / "config.toml"
    target.with_suffix(".toml.tmp").symlink_to(victim)

    config.save(config.Config(), target)

    assert victim.read_text(encoding="utf-8") == "untouched"
    assert config.load(target) == config.Config()


def test_transcription_runs_fast_by_default() -> None:
    audio = config.AudioConfig()
    assert audio.transcribe_threads == 8
    assert audio.transcribe_short_window is True


def test_speech_to_text_runs_where_voxtype_chooses_unless_told(tmp_path: Path) -> None:
    assert not config.AudioConfig().transcribe_backend
    assert (
        _load_text(tmp_path, '[audio]\ntranscribe_backend = "cpu"\n').audio.transcribe_backend
        == "cpu"
    )
    with pytest.raises(config.ConfigError):
        _load_text(tmp_path, '[audio]\ntranscribe_backend = "gpu"\n')


def test_weather_and_research_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    original = config.Config(
        clock=config.ClockConfig(twelve_hour=True),
        weather=config.WeatherConfig(
            place="Lisbon", coordinates=[38.72, -9.14], temperature_unit="fahrenheit"
        ),
        research=config.ResearchConfig(searxng_url="http://127.0.0.1:9999", results=3),
    )

    config.save(original, path)

    assert config.load(path) == original


@pytest.mark.parametrize("point", [[1.0], [1.0, 2.0, 3.0], [91.0, 0.0], [0.0, -181.0]])
def test_coordinates_are_a_real_point_or_nothing(point: list[float]) -> None:
    with pytest.raises(ValueError, match="coordinates"):
        config.WeatherConfig(coordinates=point)


def test_search_runs_only_on_this_machine() -> None:
    with pytest.raises(ValueError, match="on this machine"):
        config.ResearchConfig(searxng_url="https://searx.example.org")
    assert config.ResearchConfig().searxng_url == "http://127.0.0.1:8888"


def test_speech_ends_below_the_threshold_that_started_it() -> None:
    assert config.AudioConfig().vad_exit_threshold == pytest.approx(0.35)
    assert config.AudioConfig(vad_threshold=0.8).vad_exit_threshold == pytest.approx(0.65)
    assert config.AudioConfig(vad_threshold=0.1).vad_exit_threshold == pytest.approx(0.01)
    assert config.AudioConfig(vad_neg_threshold=0.2).vad_exit_threshold == pytest.approx(0.2)


def test_the_exit_threshold_may_not_be_above_the_entry_threshold() -> None:
    with pytest.raises(ValueError, match="vad_neg_threshold"):
        config.AudioConfig(vad_threshold=0.4, vad_neg_threshold=0.5)
    equal = config.AudioConfig(vad_threshold=0.4, vad_neg_threshold=0.4)
    assert equal.vad_exit_threshold == pytest.approx(0.4)


def test_the_kokoro_phoneme_map_is_off_by_default() -> None:
    assert config.AudioConfig().kokoro_phoneme_map is False
    assert config.AudioConfig(kokoro_phoneme_map=True).kokoro_phoneme_map is True


EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"


def test_the_example_config_holds_exactly_the_shipped_defaults() -> None:
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))

    assert config.Config.model_validate(raw) == config.Config()


def test_the_example_config_names_no_machine_or_person() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")

    assert str(Path.home()) not in text
    assert "/home/" not in text
    raw = tomllib.loads(text)
    assert not raw["spotify"]["client_id"]
    assert not raw["weather"]["place"]
    assert raw["weather"]["coordinates"] == []


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("", ""),
        ("https://Example.COM/base/", "https://example.com/base"),
        ("http://127.0.0.1:8765/", "http://127.0.0.1:8765"),
    ],
)
def test_an_old_clients_server_address_still_loads(given: str, kept: str) -> None:
    assert config.ClientConfig(server_url=given).server_url == kept


@pytest.mark.parametrize(
    "address",
    [
        "example.com",
        "http://example.com",
        "https://user:pw@example.com",
        "https://example.com/?a=1",
        "https://example.com/\x1b[2J",
    ],
)
def test_a_server_address_that_is_not_a_plain_https_one_is_refused(address: str) -> None:
    with pytest.raises(ValueError, match=r"address|control"):
        config.ClientConfig(server_url=address)


def test_updates_follow_dev_where_releases_come_from() -> None:
    assert config.Config().update.branch == "dev"


def test_a_config_that_names_its_release_branch_keeps_it(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[update]\nbranch = "main"\n', encoding="utf-8")

    config.save(config.load(path), path)

    assert config.load(path).update.branch == "main"


def test_at_most_30_actions_run_in_a_minute_unless_the_owner_says_otherwise() -> None:
    boundaries = config.Config().boundaries
    assert (boundaries.max_actions, boundaries.actions_window_s) == (30, 60.0)
    with pytest.raises(ValueError, match="max_actions"):
        config.BoundariesConfig(max_actions=0)


@pytest.mark.parametrize("entry", ["", " ", "~", "~other/notes", "./", "Documents/../.ssh", ".."])
def test_a_files_deny_entry_that_can_never_match_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="deny"):
        config.FilesConfig(deny=[entry])


@pytest.mark.parametrize("entry", ["diary*", "~/Documents/private", "/data/finance", "a/b/"])
def test_a_files_deny_entry_in_any_usual_form_is_kept_as_written(entry: str) -> None:
    assert config.FilesConfig(deny=[entry]).deny == [entry]


def test_saving_the_defaults_pins_none_of_them(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"

    config.save(config.Config(), path)

    assert tomllib.loads(path.read_text(encoding="utf-8")) == {
        "schema_version": config.SCHEMA_VERSION
    }


def test_saving_writes_only_what_differs_from_the_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    changed = config.Config(audio=config.AudioConfig(follow_up_s=2.0, wake_thresholds={"a": 0.7}))

    config.save(changed, path)

    saved = tomllib.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        "schema_version": config.SCHEMA_VERSION,
        "audio": {"follow_up_s": 2.0, "wake_thresholds": {"a": 0.7}},
    }
    assert config.load(path) == changed


def test_saving_one_change_keeps_the_owners_file_as_written(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f"# my settings\nschema_version = {config.SCHEMA_VERSION}\n\n[audio]\n"
        "follow_up_s = 6.0  # the default, kept on purpose\nbarge_in = false\n\n"
        '[boundaries.classes]\nspotify_play = "deny"\nspotify_queue = "deny"\n',
        encoding="utf-8",
    )
    before = config.load(path)
    classes = {"spotify_play": "deny"}  # spotify_queue taken out
    after = before.model_copy(
        update={
            "audio": before.audio.model_copy(update={"barge_in": True}),
            "boundaries": before.boundaries.model_copy(update={"classes": classes}),
        }
    )

    config.save(after, path)

    text = path.read_text(encoding="utf-8")
    assert "# my settings" in text
    assert "follow_up_s = 6.0  # the default, kept on purpose" in text
    assert "barge_in" not in text  # back to its default, so it is no longer pinned
    assert "spotify_queue" not in text
    assert config.load(path) == after


def test_a_mapping_is_saved_whole_so_its_default_entries_survive(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    programs = {
        **config.AppsConfig().programs,
        "notes": config.AppConfig(command=["notes"], window="notes"),
    }
    changed = config.Config(apps=config.AppsConfig(programs=programs))

    config.save(changed, path)

    assert config.load(path) == changed


def test_jarvis_acp_does_not_push_to_t3_code_until_turned_on_and_uses_its_own_program() -> None:
    acp = config.Config().acp

    assert (acp.push_to_t3, acp.t3_command, acp.t3_provider) == (False, "t3", "")


@pytest.mark.parametrize("value", ["-x", " -x", "a\nb", "a\x00b"])
def test_the_t3_program_and_provider_are_one_plain_word_not_an_option(value: str) -> None:
    with pytest.raises(ValueError, match="plain word"):
        config.AcpConfig(t3_command=value)
    with pytest.raises(ValueError, match="plain word"):
        config.AcpConfig(t3_provider=value)


def _with(cfg: config.Config, section: str, **changes: object) -> config.Config:
    part = getattr(cfg, section).model_copy(update=changes)
    return cfg.model_copy(update={section: part})


def test_a_save_with_a_base_writes_only_what_it_changed(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config.save(config.Config(), path)
    start = config.load(path)
    config.save(_with(start, "boundaries"), path)  # another command's save

    config.save(_with(start, "audio", speech_speed=1.25), path, base=start)

    saved = config.load(path)
    assert saved.audio.speech_speed == pytest.approx(1.25)
    assert saved.boundaries == start.boundaries


def test_two_saves_that_change_different_entries_of_one_table_keep_both(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config.save(_with(config.Config(), "boundaries", classes={"web_fetch": "deny"}), path)
    start = config.load(path)
    config.save(
        _with(start, "boundaries", classes={"web_fetch": "deny", "reddit_search": "deny"}),
        path,
        base=start,
    )

    config.save(
        _with(start, "boundaries", classes={}), path, base=start
    )  # web_fetch back as shipped

    assert config.load(path).boundaries.classes == {"reddit_search": "deny"}


def test_a_save_without_a_base_still_writes_the_whole_config(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config.save(_with(config.Config(), "boundaries"), path)

    config.save(config.Config(), path)

    assert config.load(path).boundaries == config.Config().boundaries


def test_a_save_that_changes_nothing_leaves_the_file_as_it_is(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f"schema_version = {config.SCHEMA_VERSION}\n# mine\n[audio]\nspeech_speed = 1.1\n",
        encoding="utf-8",
    )
    start = config.load(path)
    before = path.read_text(encoding="utf-8")

    config.save(start, path, base=start)

    assert path.read_text(encoding="utf-8") == before


def test_saves_from_many_threads_each_keep_their_own_change(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config.save(config.Config(), path)
    start = config.load(path)
    changes = [
        ("audio", {"speech_speed": 1.3}),
        ("boundaries", {"max_actions": 20}),
        ("audio", {"listen_to_pc": True}),
        ("audio", {"pc_audio_apps": ["discord"]}),
    ]
    barrier = threading.Barrier(len(changes))

    def one(section: str, update: dict[str, Any]) -> None:
        barrier.wait()
        config.save(_with(start, section, **update), path, base=start)

    threads = [threading.Thread(target=one, args=change) for change in changes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    saved = config.load(path)
    assert saved.audio.speech_speed == pytest.approx(1.3)
    assert saved.boundaries.max_actions == 20
    assert saved.audio.listen_to_pc is True
    assert saved.audio.pc_audio_apps == ["discord"]


def test_a_save_holds_the_lock_from_the_read_to_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.toml"
    config.save(config.Config(), path)
    start = config.load(path)
    held: list[bool] = []
    real = config.write_atomic

    def probe(target: Path, text: str, mode: int = 0o644) -> None:
        other = os.open(config.lock_file(path), os.O_RDWR)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(True)
        else:
            held.append(False)
        finally:
            os.close(other)
        real(target, text, mode)

    monkeypatch.setattr(config, "write_atomic", probe)

    config.save(_with(start, "audio", speech_speed=1.2), path, base=start)

    assert held == [True]


def test_a_save_gives_up_when_the_lock_stays_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review: a holder stuck on a hung mount hung every save, the chat's settings screen too.
    monkeypatch.setattr(config, "SAVE_LOCK_WAIT_S", 0.05)
    target = tmp_path / "config.toml"
    config.save(config.Config(), target)
    before = target.read_text(encoding="utf-8")
    fd = os.open(config.lock_file(target), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        changed = config.Config.model_validate({"audio": {"follow_up_s": 3.0}})
        with pytest.raises(TimeoutError):
            config.save(changed, target)
    finally:
        os.close(fd)
    assert target.read_text(encoding="utf-8") == before


def test_a_saved_config_is_private_in_a_private_folder(tmp_path: Path) -> None:
    path = tmp_path / "jarvis" / "config.toml"

    config.save(config.Config(), path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_save_makes_a_config_and_folder_left_open_by_an_older_version_private(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "jarvis"
    folder.mkdir()
    folder.chmod(0o755)
    path = folder / "config.toml"
    path.write_text("schema_version = 1\n", encoding="utf-8")
    path.chmod(0o644)

    config.save(config.load(path), path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(config.lock_file(path).stat().st_mode) == 0o600


def test_privacy_keeps_a_month_of_what_is_recorded_in_full_by_default() -> None:
    privacy = config.Config().privacy

    assert privacy.keep_days == 30
    assert privacy.audit_text == "full"


@pytest.mark.parametrize(
    ("key", "value"), [("keep_days", -1), ("keep_days", 3651), ("audit_text", "none")]
)
def test_a_privacy_setting_out_of_range_is_refused(key: str, value: object) -> None:
    with pytest.raises(ValueError, match=key):
        config.Config.model_validate({"privacy": {key: value}})


def test_privacy_settings_survive_a_save_and_a_load(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    chosen = config.Config(privacy=config.PrivacyConfig(keep_days=0, audit_text="digest"))

    config.save(chosen, path)

    assert config.load(path).privacy == chosen.privacy
    assert tomllib.loads(path.read_text(encoding="utf-8"))["privacy"] == {
        "keep_days": 0,
        "audit_text": "digest",
    }


def test_client_temp_dir_validation(tmp_path: Path) -> None:
    empty = config.Config.model_validate({"client": {"temp_dir": "   "}})
    assert not empty.client.temp_dir
    valid = config.Config.model_validate({"client": {"temp_dir": str(tmp_path)}})
    assert valid.client.temp_dir == str(tmp_path)
    for bad in ("relative/scratch", f"{tmp_path}\0bad"):
        with pytest.raises(ValueError, match="temp_dir"):
            config.Config.model_validate({"client": {"temp_dir": bad}})


def test_background_checks_are_an_independent_boolean_client_setting() -> None:
    assert config.ClientConfig().background_checks
    assert not config.Config.model_validate(
        {"client": {"background_checks": False}}
    ).client.background_checks
    with pytest.raises(ValueError, match="background_checks"):
        config.Config.model_validate({"client": {"background_checks": "false"}})

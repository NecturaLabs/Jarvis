"""Coding mode: what it lays over the config, the state every process shares, and the switch."""

import contextlib
import itertools
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import pytest
from strata_fixture import engine_run_config, install_engine, touch

from jarvis import paths, posixutil
from jarvis.config import CodingConfig, Config, StrataConfig
from jarvis.secretfile import write_private_json
from jarvis_host import modes, services

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


pytestmark = pytest.mark.usefixtures("home")


def _coding_run_config(tmp_path: Path) -> Path:
    """Write a second run config, for a model of coding mode's own."""
    data = json.loads(engine_run_config(tmp_path).read_text(encoding="utf-8"))
    model = touch(tmp_path / "models" / "coder.gguf")
    data["args"] = [str(model) if a.endswith("q4.gguf") else a for a in data["args"]]
    data["model_name"] = "flash-coder"
    path = tmp_path / "install" / "strata-coder.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _config(tmp_path: Path, *, own_model: bool = True, **coding: object) -> Config:
    # Coding mode's own sizes unless a test names them: these tests are about what it overrides
    # and what it leaves to [strata] (CodingConfig's shipped values have a test of their own).
    coding = {"context": 65536, "vram_reserve_mib": 0, "memory_max": "", **coding}
    install_engine(tmp_path / "components")
    strata: dict[str, object] = {
        "home": tmp_path / "strata-home",
        "components_parent": tmp_path / "components",
        "run_config": engine_run_config(tmp_path),
        "vram_reserve_mib": 12000,
    }
    if own_model:
        strata["coding_run_config"] = _coding_run_config(tmp_path)
    return Config(
        strata=StrataConfig.model_validate(strata), coding=CodingConfig.model_validate(coding)
    )


@dataclass
class _Units:
    running: bool = True
    takes: bool = True
    restarts: int = 0
    off: bool = False  # somebody turned it off
    says_nothing: bool = False
    stops: int = 0  # how often it is still stopping when somebody looks

    def active(self) -> bool:
        return self.running

    def turned_off(self) -> bool:
        return self.off

    def stopping(self) -> bool:
        self.stops = max(self.stops - 1, 0)
        return self.stops > 0

    def silent(self) -> bool:
        return self.says_nothing

    def restart(self) -> bool:
        self.restarts += 1
        return self.takes


@dataclass
class _Server:
    """A model server in `state` (None: it does not answer), counting the loads asked of it."""

    state: str | None = "loaded"
    loads: int = 0
    on_load: Callable[[], None] = lambda: None

    def status(self) -> str | None:
        return self.state

    def load(self) -> bool:
        self.loads += 1
        self.on_load()
        self.state = "loaded"
        return True


@dataclass
class _Audit:
    events: list[tuple[str, dict[str, object]]] = field(
        default_factory=list[tuple[str, dict[str, object]]]
    )

    def record(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


@dataclass
class _Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _installed(cfg: Config) -> None:
    """Write the profile and the unit as `jarvisctl setup` leaves them, in the normal mode."""
    services.write_strata_profile(cfg)
    services.write_strata_unit(cfg, paths.strata_key_file())


def _switcher(
    cfg: Config,
    units: _Units,
    server: _Server,
    audit: _Audit,
    *,
    clock: _Clock | None = None,
    busy: Callable[[], bool] = lambda: False,
) -> modes.Switcher:
    clock = clock or _Clock()
    return modes.Switcher(
        cfg, units, lambda _cfg: server, audit, busy=busy, clock=clock, sleep=clock.sleep, now=clock
    )


def _served_model() -> str:
    profile = json.loads(services.strata_profile_file().read_text(encoding="utf-8"))
    args = profile["args"]
    return Path(args[args.index("--native") + 1]).name


def test_the_normal_mode_runs_the_config_as_it_is(tmp_path: Path) -> None:
    cfg = _config(tmp_path)

    assert modes.effective(cfg, "normal") is cfg
    assert modes.current() == "normal"


def test_coding_mode_lays_its_limits_over_the_chat_and_keeps_the_rest(tmp_path: Path) -> None:
    cfg = _config(tmp_path)

    coding = modes.effective(cfg, "coding")

    assert coding.chat.reply_tokens == 8192
    assert coding.chat.max_steps == 20000  # time is the ceiling of a long run
    assert coding.chat.thinking == "medium"
    assert coding.chat.thinking_max == cfg.chat.thinking_max  # unset there: the chat's own
    assert coding.chat.response_format == cfg.chat.response_format
    assert coding.strata.run_config == cfg.strata.coding_run_config
    assert coding.strata.context == 65536
    assert coding.strata.vram_reserve_mib == 12000  # unset in [coding]: [strata]'s
    assert coding.chat.thinking_tokens == 2048
    assert coding.model.temperature is None  # the model's own sampling, from its card
    assert coding.model.thinking_temperature == "model"
    assert coding.model.request_timeout_s == pytest.approx(600.0)
    assert cfg.model.request_timeout_s == pytest.approx(120.0)


def test_a_spoken_request_in_coding_mode_stays_a_quick_command_with_room_to_write(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)

    voice = modes.effective(cfg, "coding").agent

    assert voice.memory_tokens == cfg.agent.memory_tokens
    assert voice.memory_idle_s == cfg.agent.memory_idle_s
    assert voice.tool_text_chars == cfg.agent.tool_text_chars
    assert voice.reply_tokens == 4096
    assert voice.max_seconds == pytest.approx(300.0)


def test_only_the_chat_lets_the_model_switch_modes_itself_by_default() -> None:
    coding = Config().coding

    assert coding.chat.auto is True
    assert coding.voice.auto is False


def test_what_the_owner_sets_for_coding_mode_wins(tmp_path: Path) -> None:
    cfg = _config(
        tmp_path,
        chat={"reply_tokens": 16000, "thinking": "high", "max_steps": None},
        temperature=0.6,
        vram_reserve_mib=4000,
        memory_max="30G",
        write_roots=["~/code"],
    )

    coding = modes.effective(cfg, "coding")

    assert coding.chat.reply_tokens == 16000
    assert coding.chat.max_steps == cfg.chat.max_steps
    assert coding.chat.thinking_max == "high"
    assert coding.model.temperature == pytest.approx(0.6)
    assert coding.model.thinking_temperature == pytest.approx(0.6)  # #159: thinking calls too
    assert coding.strata.vram_reserve_mib == 4000
    assert coding.strata.memory_max == "30G"
    assert coding.files.write_roots == [*cfg.files.write_roots, "~/code"]


def test_coding_mode_ships_its_own_context_reserve_memory_and_chat_memory() -> None:
    coding = CodingConfig()

    assert coding.context == 49152
    assert (coding.vram_reserve_mib, coding.memory_max) == (4096, "44G")
    assert coding.chat.memory_tokens == 40000


def test_coding_mode_keeps_the_chat_memory_unless_it_sets_its_own(tmp_path: Path) -> None:
    cfg = _config(tmp_path, chat={"memory_tokens": None}).model_copy(
        update={"chat": Config().chat.model_copy(update={"memory_tokens": 24000})}
    )

    assert modes.effective(cfg, "coding").chat.memory_tokens == 24000

    own = _config(tmp_path, chat={"memory_tokens": 16000})
    assert modes.effective(own, "coding").chat.memory_tokens == 16000


def test_coding_mode_can_set_the_model_servers_memory_and_picture_keys(tmp_path: Path) -> None:
    cfg = _config(
        tmp_path, kv_resident=32768, keep_in_ram=False, pictures=False, effort_position="end"
    )

    coding = modes.effective(cfg, "coding").strata

    assert coding.kv_resident == 32768
    assert coding.keep_in_ram is False
    assert coding.pictures is False
    assert coding.effort_position == "end"
    profile = services.strata_profile(modes.effective(cfg, "coding"))
    raw = profile["args"]
    assert isinstance(raw, list)
    args = [str(arg) for arg in cast("list[object]", raw)]
    assert args[args.index("--kv-resident") + 1] == "32768"
    assert profile["effort_position"] == "end"


def test_a_switch_that_changes_only_the_unit_restarts_the_server(tmp_path: Path) -> None:
    cfg = _config(
        tmp_path, own_model=False, context=24576, reasoning_budget_tokens=512, keep_in_ram=False
    )
    _installed(cfg)
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert (done.changed, done.restarted) == (True, True)
    assert units.restarts == 1
    unit = (services.unit_dir() / services.STRATA_UNIT).read_text(encoding="utf-8")
    assert "MemorySwapMax" not in unit


def test_remote_strata_gets_none_of_coding_modes_server_keys(tmp_path: Path) -> None:
    remote = Config(
        strata=StrataConfig(mode="remote", url="https://models.example.org"),
        coding=CodingConfig(kv_resident=32768, keep_in_ram=False, effort_position="end"),
    )
    del tmp_path

    assert modes.effective(remote, "coding").strata == remote.strata


def test_coding_mode_validates_its_server_keys_like_strata() -> None:
    with pytest.raises(ValueError, match="20480"):
        CodingConfig(kv_resident=1000)


def test_coding_mode_keeps_the_strata_keys_it_leaves_unset(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    strata = cfg.strata.model_copy(
        update={
            "keep_in_ram": False,
            "pictures": False,
            "kv_resident": 24576,
            "effort_position": "start",
        }
    )
    cfg = cfg.model_copy(update={"strata": strata})

    coding = modes.effective(cfg, "coding").strata

    assert coding.kv_resident == cfg.strata.kv_resident
    assert coding.keep_in_ram == cfg.strata.keep_in_ram
    assert coding.pictures == cfg.strata.pictures
    assert coding.effort_position == cfg.strata.effort_position


def test_a_thinking_ceiling_never_ends_below_where_coding_starts(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    low = cfg.model_copy(update={"chat": cfg.chat.model_copy(update={"thinking_max": "low"})})

    assert modes.effective(low, "coding").chat.thinking_max == "medium"


def test_without_a_coding_run_config_coding_mode_keeps_the_model(tmp_path: Path) -> None:
    cfg = _config(tmp_path, own_model=False)

    assert not modes.own_model(cfg)
    assert modes.effective(cfg, "coding").strata.run_config == cfg.strata.run_config


def test_a_symlink_to_the_normal_run_config_is_the_same_model(tmp_path: Path) -> None:
    cfg = _config(tmp_path, own_model=False)
    alias = tmp_path / "same-config.json"
    alias.symlink_to(cfg.strata.run_config)
    cfg = cfg.model_copy(
        update={"strata": cfg.strata.model_copy(update={"coding_run_config": alias})}
    )

    assert not modes.own_model(cfg)
    assert modes.model_name(cfg, "coding") == "flash-q4"


def test_an_unreadable_state_file_is_the_normal_mode() -> None:
    modes.state_file().parent.mkdir(parents=True)
    modes.state_file().write_text("{not json", encoding="utf-8")
    modes.state_file().chmod(0o600)  # as Jarvis writes it

    assert modes.read_state() == modes.State()

    modes.state_file().write_text('{"mode": "turbo", "by": 7, "used": "x"}', encoding="utf-8")
    modes.state_file().chmod(0o600)

    assert modes.read_state() == modes.State()


def test_a_mode_file_of_the_format_before_versions_still_loads() -> None:
    modes.state_file().parent.mkdir(parents=True)
    modes.state_file().write_text(  # as releases before the state-file helper wrote it
        '{"mode": "coding", "by": "model", "used": 5.0, "load_s": {"coding": 12.0}}\n',
        encoding="utf-8",
    )
    modes.state_file().chmod(0o600)

    assert modes.read_state() == modes.State("coding", "model", 5.0, {"coding": 12.0})


def test_a_switch_serves_the_coding_model_restarts_the_server_and_is_audited(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units, server, audit = _Units(), _Server(), _Audit()
    said: list[str] = []

    done = _switcher(cfg, units, server, audit).switch("coding", "owner", said.append)

    assert (done.mode, done.changed, done.restarted, done.error) == ("coding", True, True, "")
    assert _served_model() == "coder.gguf"
    assert units.restarts == 1
    assert server.loads == 1
    assert modes.current() == "coding"
    assert said == ["Switching to the coding model, Flash Coder. It can take a minute or two."]
    event, fields = audit.events[-1]
    assert event == "mode_switched"
    assert (fields["to"], fields["was"], fields["by"]) == ("coding", "normal", "owner")
    assert (fields["model"], fields["restarted"]) == ("flash-coder", True)


def test_the_file_the_unit_waits_for_follows_the_mode(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    _switcher(cfg, _Units(), _Server(), _Audit()).switch("coding", "owner")

    unit = (services.unit_dir() / services.STRATA_UNIT).read_text(encoding="utf-8")
    assert f"ConditionPathExists={tmp_path}/models/coder.gguf" in unit


def test_the_next_switch_says_how_long_the_model_took_to_load(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()
    server = _Server(on_load=lambda: clock.sleep(22.0))
    switcher = _switcher(cfg, _Units(), server, _Audit(), clock=clock)
    assert switcher.switch("coding", "owner").seconds == pytest.approx(22.0)
    switcher.switch("normal", "owner")
    said: list[str] = []

    switcher.switch("coding", "owner", said.append)

    assert said == ["Switching to the coding model, Flash Coder. It takes about 20 seconds."]


def test_a_switch_that_loads_no_model_keeps_the_measured_load_time(tmp_path: Path) -> None:
    # A switch from an unloaded model only restarts the server, in seconds; taking that as the
    # load time made the next switch promise "about 5 seconds" for a load of nearly a minute.
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()
    server = _Server(on_load=lambda: clock.sleep(22.0))
    switcher = _switcher(cfg, _Units(), server, _Audit(), clock=clock)
    switcher.switch("coding", "owner")
    switcher.switch("normal", "owner")  # the model was loaded: loaded again, 22 s
    switcher.switch("coding", "owner")
    server.state = "unloaded"
    switcher.switch("normal", "owner")  # nothing loaded: only the restart
    switcher.switch("coding", "owner")
    said: list[str] = []

    switcher.switch("normal", "owner", said.append)

    assert said == [
        "Switching to the usual model, Flash. It takes about 20 seconds.",
    ]


def test_a_load_the_server_has_not_finished_records_no_load_time(tmp_path: Path) -> None:
    # `StrataModel.load` also answers True when the request timed out and the load goes on in the
    # server: nothing was measured, and "loaded in N s" would be untrue.
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()

    @dataclass
    class _Slow(_Server):
        @override
        def load(self) -> bool:
            self.loads += 1
            clock.sleep(3000.0)
            self.state = "loading"  # still under way when the request gave up
            return True

    done = _switcher(cfg, _Units(), _Slow(), _Audit(), clock=clock).switch("coding", "owner")

    assert (done.restarted, done.loaded, done.loading, done.error) == (True, False, True, "")
    assert modes.read_state().load_s == {}


def test_a_load_the_server_finished_records_its_time(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()
    server = _Server(on_load=lambda: clock.sleep(22.0))

    done = _switcher(cfg, _Units(), server, _Audit(), clock=clock).switch("coding", "owner")

    assert (done.loaded, done.loading) == (True, False)
    assert modes.read_state().load_s == {"coding": pytest.approx(22.0)}


def test_a_switch_to_the_mode_jarvis_is_in_changes_nothing(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units, audit = _Units(), _Audit()

    done = _switcher(cfg, units, _Server(), audit).switch("normal", "owner")

    assert (done.mode, done.changed, done.error) == ("normal", False, "")
    assert units.restarts == 0
    assert audit.events == []


def test_no_switch_while_another_process_answers_a_request(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit())

    with modes.Answering():  # as a chat window or `jarvisctl -p` holds it through a request
        cut = switcher.switch("coding", "owner")

    assert cut.error == modes.BUSY
    assert (modes.current(), units.restarts, _served_model()) == ("normal", 0, "q4.gguf")
    assert switcher.switch("coding", "owner").changed  # the request is over


def test_a_request_switches_the_mode_itself_by_letting_its_mark_go(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    switcher = _switcher(cfg, _Units(), _Server(), _Audit())

    with modes.Answering() as mine:
        assert mine.release()
        done = switcher.switch("coding", "model", rehold=mine.hold)
        held_again = switcher.switch("normal", "owner")

    assert done.changed
    assert held_again.error == modes.BUSY


def test_a_request_inside_a_request_keeps_the_mark_until_the_outer_one_ends(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    switcher = _switcher(cfg, _Units(), _Server(), _Audit())
    mine = modes.Answering()

    with mine:
        with mine:
            pass
        still_held = switcher.switch("coding", "owner")

    assert still_held.error == modes.BUSY


def test_no_switch_while_a_request_is_in_flight(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit(), busy=lambda: True).switch("coding", "owner")

    assert done.error == modes.BUSY
    assert modes.current() == "normal"
    assert units.restarts == 0
    assert _served_model() == "q4.gguf"


def test_a_coding_run_config_that_cannot_be_served_leaves_everything_as_it_was(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    (tmp_path / "models" / "coder.gguf").unlink()
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert "coder.gguf" in done.error
    assert done.mode == "normal"
    assert modes.current() == "normal"
    assert units.restarts == 0
    assert _served_model() == "q4.gguf"


def test_a_server_that_does_not_come_back_puts_the_mode_before_back(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units, audit = _Units(), _Audit()
    server = _Server(state=None)  # never answers

    done = _switcher(cfg, units, server, audit).switch("coding", "owner")

    assert "did not come back" in done.error
    assert modes.current() == "normal"
    assert _served_model() == "q4.gguf"
    assert units.restarts == 2  # the switch, and the way back
    assert audit.events[-1][0] == "mode_switch_failed"


def test_a_model_that_was_not_in_memory_is_not_loaded_on_the_way_back(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    server = _Server(state="unloaded")
    switcher = _switcher(cfg, _Units(), server, _Audit())
    switcher.switch("coding", "owner")  # coding work follows at once: loaded
    assert server.loads == 1
    server.state = "unloaded"  # the owner freed it

    switcher.switch("normal", "owner")

    assert server.loads == 1


def test_coding_mode_on_the_same_model_and_context_needs_no_restart(tmp_path: Path) -> None:
    cfg = _config(tmp_path, own_model=False, context=49152, reasoning_budget_tokens=4096)
    _installed(cfg)
    units = _Units()
    said: list[str] = []

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner", said.append)

    assert (done.changed, done.restarted) == (True, False)
    assert units.restarts == 0
    assert said == ["Switching to coding mode."]
    assert modes.current() == "coding"


def test_differing_reasoning_budget_alone_needs_no_strata_restart(tmp_path: Path) -> None:
    cfg = _config(tmp_path, own_model=False, context=49152, reasoning_budget_tokens=12288)
    _installed(cfg)
    units = _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit())

    assert not switcher.needs_restart("coding")
    done = switcher.switch("coding", "owner")

    assert (done.changed, done.restarted) == (True, False)
    assert units.restarts == 0
    assert modes.current() == "coding"


def test_a_stopped_server_gets_its_new_profile_and_no_restart(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units(running=False)

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert (done.changed, done.restarted) == (True, False)
    assert units.restarts == 0
    assert _served_model() == "coder.gguf"


@pytest.mark.parametrize("after_load", [False, True])
def test_a_server_turned_off_during_a_switch_stays_off(tmp_path: Path, *, after_load: bool) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units()

    class _Stopped(_Server):
        """It answers until the restart, or until its load, and is turned off then."""

        @override
        def status(self) -> str | None:
            if units.restarts and (self.loads or not after_load):
                units.off = True
                return None
            return self.state

    done = _switcher(cfg, units, _Stopped(), _Audit()).switch("coding", "owner")

    assert (done.mode, done.error, done.restarted, done.off) == ("coding", "", False, True)
    assert units.restarts == 1  # and not once more, for the old files
    assert (modes.read_state().pending, modes.current()) == (None, "coding")
    assert _served_model() == "coder.gguf"


def test_the_mode_is_saved_before_the_long_load(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    class Killed(BaseException):
        pass

    def die() -> None:
        raise Killed

    with pytest.raises(Killed):
        _switcher(cfg, _Units(), _Server(on_load=die), _Audit()).switch("coding", "owner")

    assert (modes.current(), modes.read_state().pending) == ("coding", None)
    assert _served_model() == "coder.gguf"


def test_a_killed_switch_is_mended_in_the_mode_in_force(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units, audit = _Units(), _Audit()
    switcher = _switcher(cfg, units, _Server(), audit)
    assert switcher.mend() is None

    services.write_strata_profile(modes.effective(cfg, "coding"))  # as far as it came
    write_private_json(modes.state_file(), {"mode": "normal", "pending": "coding", "version": 1})
    done = switcher.mend()

    assert done is not None
    assert (done.mode, done.error, units.restarts) == ("normal", "", 1)
    assert (_served_model(), modes.read_state().pending) == ("q4.gguf", None)
    assert switcher.mend() is None


def test_a_mend_that_fails_is_tried_again_ever_later(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    clock, units, server = _Clock(), _Units(), _Server(state=None)  # it never answers
    switcher = _switcher(cfg, units, server, _Audit(), clock=clock)
    note: dict[str, object] = {"mode": "normal", "pending": "coding", "version": 1}
    write_private_json(modes.state_file(), note)
    tried: list[float] = []

    end = clock() + 6 * 3600
    while clock() < end:  # as the voice service looks
        before, began = units.restarts, clock()
        switcher.mend_when_due()
        tried += [began] * (units.restarts > before)
        clock.sleep(60.0)

    waits = [later - one for one, later in itertools.pairwise(tried)]
    assert waits == sorted(waits)
    assert max(waits) >= modes.MEND_MOST_S
    assert len(tried) < 30
    assert modes.read_state().pending is not None

    server.state = "unloaded"  # it is well again
    clock.sleep(modes.MEND_MOST_S)
    switcher.mend_when_due()
    assert modes.read_state().pending is None


def test_a_killed_switch_is_mended_without_a_start_of_a_server_that_is_off(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    services.write_strata_profile(modes.effective(cfg, "coding"))
    write_private_json(modes.state_file(), {"mode": "normal", "pending": "coding", "version": 1})
    units = _Units(running=False)

    assert _switcher(cfg, units, _Server(), _Audit()).mend() is not None

    assert (units.restarts, _served_model()) == (0, "q4.gguf")


def test_coding_mode_is_not_left_while_a_request_is_answered_in_it(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock, units = _Clock(), _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit(), clock=clock)
    switcher.switch("coding", "owner")
    clock.sleep(700.0)

    with modes.Answering():  # a long request in a chat window, begun before the time ran out
        cut = switcher.back_if_idle()

    assert cut is not None
    assert cut.error == modes.BUSY
    assert (modes.current(), units.restarts) == ("coding", 1)


def test_the_idle_return_tells_the_owner_before_the_model_loads(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock, order = _Clock(), list[str]()
    server = _Server(on_load=lambda: order.append("load"))
    units = _Units()
    switcher = _switcher(cfg, units, server, _Audit(), clock=clock)
    switcher.switch("coding", "owner")
    order.clear()
    clock.sleep(700.0)
    before = units.restarts

    switcher.back_if_idle(lambda _line: order.append(f"said, restarts {units.restarts - before}"))

    assert order == ["said, restarts 0", "load"]  # told before the server restarts and loads


def test_coding_mode_used_meanwhile_is_not_left_by_a_look_that_came_too_late(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock, units = _Clock(), _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit(), clock=clock)
    switcher.switch("coding", "owner")
    clock.sleep(700.0)

    def busy() -> bool:  # asked under the switch's locks: a request ended just before them
        modes._write_state(modes.State("coding", "owner", clock.now, {}))
        return False

    idle = modes.Switcher(
        cfg, units, lambda _cfg: _Server(), _Audit(), busy=busy, clock=clock, now=clock
    )
    assert idle.back_if_idle() is not None

    assert (modes.current(), units.restarts) == ("coding", 1)


def test_a_switch_killed_before_its_restart_is_made_whole_when_asked_again(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    class Killed(BaseException):
        pass

    @dataclass
    class _Dying(_Units):
        @override
        def restart(self) -> bool:
            raise Killed  # the process is killed after the files were written

    with pytest.raises(Killed):
        _switcher(cfg, _Dying(), _Server(), _Audit()).switch("coding", "owner")
    assert (modes.current(), _served_model()) == ("normal", "coder.gguf")
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert (done.changed, done.restarted, units.restarts) == (True, True, 1)
    assert modes.current() == "coding"


def test_the_request_that_switched_holds_its_mark_again_before_another_switch_can_begin(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    seen: list[bool] = []

    def rehold() -> None:
        with modes._locked(wait=False) as free:
            seen.append(free)  # False: the switch still holds the mode's lock

    _switcher(cfg, _Units(), _Server(), _Audit()).switch("coding", "model", rehold=rehold)

    assert seen == [False]


def test_a_mark_that_cannot_be_taken_leaves_no_file_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    closed: list[int] = []
    opened: list[int] = []
    real_close = os.close
    real_open = modes._open_lock

    def open_lock(path: Path) -> int:
        opened.append(real_open(path))
        return opened[-1]

    def close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def refuse(_fd: int, _how: int) -> None:
        msg = "no lock to be had"
        raise OSError(msg)

    monkeypatch.setattr(os, "close", close)
    monkeypatch.setattr(modes, "_open_lock", open_lock)
    assert posixutil.fcntl is not None
    monkeypatch.setattr(posixutil.fcntl, "flock", refuse)
    mark = modes.Answering()

    with pytest.raises(OSError, match="no lock to be had"), mark:
        pass

    assert len(opened) == 1
    assert opened[0] in closed
    assert not mark.release()  # nothing is held, so there is nothing to let go


def test_requests_are_held_off_before_the_voice_service_is_asked(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    held: list[bool] = []

    def busy() -> bool:
        with modes._nobody_answering() as free:
            held.append(not free)  # the switch holds it: no request can begin after this look
        return False

    _switcher(cfg, _Units(), _Server(), _Audit(), busy=busy).switch("coding", "owner")

    assert held == [True]


def test_asking_for_the_mode_in_force_repairs_files_a_killed_switch_left(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit())
    # A switch to coding was killed after it wrote the files and before it noted the mode.
    services.write_strata_profile(modes.effective(cfg, "coding"))
    assert (modes.current(), _served_model()) == ("normal", "coder.gguf")

    done = switcher.switch("normal", "owner")

    assert (done.error, _served_model(), units.restarts) == ("", "q4.gguf", 1)
    assert switcher.switch("normal", "owner") == modes.Switched("normal")  # nothing left to do


def test_a_state_file_with_numbers_that_are_not_finite_reads_as_none(tmp_path: Path) -> None:
    del tmp_path
    modes.state_file().parent.mkdir(parents=True, exist_ok=True)
    modes.state_file().write_text(
        '{"mode": "coding", "used": Infinity, "load_s": {"normal": NaN, "coding": 1e999}}',
        encoding="utf-8",
    )
    modes.state_file().chmod(0o600)  # as Jarvis writes it

    state = modes.read_state()

    assert (state.mode, state.used, state.load_s) == ("coding", 0.0, {})


def test_coding_mode_left_unused_goes_back_to_normal(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock, audit = _Clock(), _Audit()
    switcher = _switcher(cfg, _Units(), _Server(), audit, clock=clock)
    switcher.switch("coding", "model")

    clock.sleep(599.0)
    assert switcher.back_if_idle() is None
    assert modes.current() == "coding"

    clock.sleep(2.0)
    back = switcher.back_if_idle()

    assert back is not None
    assert back.mode == "normal"
    assert modes.current() == "normal"
    assert audit.events[-1][1]["by"] == "idle"
    assert _served_model() == "q4.gguf"


def test_coding_mode_stays_when_going_back_is_switched_off(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=0.0)
    _installed(cfg)
    clock = _Clock()
    switcher = _switcher(cfg, _Units(), _Server(), _Audit(), clock=clock)
    switcher.switch("coding", "owner")

    clock.sleep(10**6)

    assert switcher.back_if_idle() is None
    assert modes.current() == "coding"


def test_using_coding_mode_starts_its_idle_time_again(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock = _Clock()
    switcher = _switcher(cfg, _Units(), _Server(), _Audit(), clock=clock)
    switcher.switch("coding", "owner")
    clock.sleep(500.0)

    modes.mark_used(clock.now)
    clock.sleep(500.0)

    assert switcher.back_if_idle() is None
    assert modes.current() == "coding"


def test_marking_use_in_the_normal_mode_writes_nothing() -> None:
    modes.mark_used()

    assert not modes.state_file().exists()


def test_a_switch_that_ends_leaves_no_note_of_itself(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    _switcher(cfg, _Units(), _Server(), _Audit()).switch("coding", "owner")

    assert modes.read_state().pending is None
    assert "pending" not in json.loads(modes.state_file().read_text(encoding="utf-8"))


def test_a_switch_that_failed_and_was_put_back_leaves_no_note(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1  # the new mode's restart fails, the one back is taken

    done = _switcher(cfg, _Once(), _Server(), _Audit()).switch("coding", "owner")

    assert done.error
    assert (modes.current(), modes.read_state().pending) == ("normal", None)
    assert _served_model() == "q4.gguf"


def test_a_failed_switch_loads_the_old_model_again_when_it_was_loaded(tmp_path: Path) -> None:
    # The restart that puts the old mode back leaves the model server cold: the model that was in
    # memory before the switch is loaded again, as a successful switch does.
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    server = _Server(state="loaded")

    done = _switcher(cfg, _Once(), server, _Audit()).switch("coding", "owner")

    assert done.error
    assert server.loads == 1
    assert (modes.current(), modes.read_state().pending) == ("normal", None)


def test_a_failed_switch_does_not_load_a_model_that_was_not_loaded(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    server = _Server(state="unloaded")

    assert _switcher(cfg, _Once(), server, _Audit()).switch("coding", "owner").error
    assert server.loads == 0
    assert modes.read_state().pending is None


def test_a_failed_switch_keeps_its_note_while_the_old_server_does_not_answer(
    tmp_path: Path,
) -> None:
    # systemd took the restart, but the unit's start condition can skip the start: the old mode is
    # not confirmed back, so the note stays and the next request for a mode makes it whole.
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    @dataclass
    class _Down(_Server):
        @override
        def status(self) -> str | None:
            if self.loads or self.state is None:
                return None
            self.state = None  # the first look sees the loaded model; the server then stays down
            return "loaded"

    done = _switcher(cfg, _Once(), _Down(), _Audit(), clock=clock).switch("coding", "owner")

    assert done.error
    assert modes.read_state().pending == "coding"


@dataclass
class _Dies(_Server):
    """A model server that answers until its model is loaded, then goes away."""

    @override
    def load(self) -> bool:
        super().load()
        self.state = None
        return True


def test_a_server_that_died_right_after_the_load_is_not_reported_loading(tmp_path: Path) -> None:
    # `load` answered, but the server no longer does: the new mode is not being served, so the
    # switch has failed (and the old mode is put back), never "still loading".
    cfg = _config(tmp_path)
    _installed(cfg)
    clock = _Clock()

    done = _switcher(cfg, _Units(), _Dies(), _Audit(), clock=clock).switch("coding", "owner")

    assert done.error
    assert (done.changed, done.loaded, done.loading) == (False, False, False)
    assert modes.current() == "normal"
    assert modes.read_state().pending == "coding"  # nothing confirmed the old server is back


def test_a_load_that_goes_on_in_the_server_is_reported_loading(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Unloaded(_Server):
        @override
        def load(self) -> bool:
            self.state = "unloaded"  # the server answers and the load carries on
            return True

    done = _switcher(cfg, _Units(), _Unloaded(), _Audit()).switch("coding", "owner")

    assert (done.error, done.loaded, done.loading) == ("", False, True)


def test_a_failed_switch_whose_old_model_cannot_be_loaded_again_keeps_its_note(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    @dataclass
    class _Refuses(_Server):
        @override
        def load(self) -> bool:
            self.loads += 1
            return False

    server = _Refuses(state="loaded")

    done = _switcher(cfg, _Once(), server, _Audit()).switch("coding", "owner")

    assert done.error
    assert "not confirmed back" in done.error
    assert modes.read_state().pending == "coding"


def test_a_failed_switch_whose_old_server_dies_after_its_load_keeps_its_note(
    tmp_path: Path,
) -> None:
    # `load` also says yes when it joined another load or timed out: only the server answering
    # afterwards confirms the old mode is back.
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    done = _switcher(cfg, _Once(), _Dies(state="loaded"), _Audit()).switch("coding", "owner")

    assert "not confirmed back" in done.error
    assert modes.read_state().pending == "coding"


def test_a_failed_switch_whose_old_model_is_still_loading_clears_its_note(tmp_path: Path) -> None:
    # The old files are back and the server answers; its load carries on, so a later request for a
    # mode must not restart it (and cut that load) for a note that is no longer true.
    cfg = _config(tmp_path)
    _installed(cfg)

    @dataclass
    class _Once(_Units):
        @override
        def restart(self) -> bool:
            self.restarts += 1
            return self.restarts > 1

    @dataclass
    class _Slow(_Server):
        @override
        def load(self) -> bool:
            self.loads += 1
            self.state = "loading"
            return True

    done = _switcher(cfg, _Once(), _Slow(state="loaded"), _Audit()).switch("coding", "owner")

    assert done.error
    assert "not confirmed back" not in done.error
    assert modes.read_state().pending is None


def test_a_failed_switch_whose_old_files_cannot_be_written_back_keeps_its_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units(takes=False)  # the restart on the new files fails, so the old mode is put back
    real = services.write_strata_profile
    writes: list[Config] = []

    def refuse_old(config: Config) -> None:
        writes.append(config)
        if len(writes) > 1:  # the first write is the switch's own
            msg = "disk full"
            raise OSError(msg)
        real(config)

    monkeypatch.setattr(services, "write_strata_profile", refuse_old)

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert "not confirmed back" in done.error
    assert modes.read_state().pending == "coding"
    assert units.restarts == 1  # the server was not restarted on files that were not written


def test_a_switch_stopped_by_only_if_says_it_was_stopped_not_that_nothing_changed(
    tmp_path: Path,
) -> None:
    # A killed switch left a note for the mode Jarvis is in: asking for that mode again would
    # make the files whole, but only_if says no, so it is stopped (not "already in that mode").
    cfg = _config(tmp_path)
    _installed(cfg)
    modes._write_state(modes.State("normal", pending="coding"))
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit()).switch(
        "normal", "owner", only_if=lambda: False
    )

    assert (done.stopped, done.changed, done.restarted, done.error) == (True, False, False, "")
    assert (units.restarts, modes.read_state().pending) == (0, "coding")


def test_a_switch_that_is_made_or_refused_is_not_stopped(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)

    made = _switcher(cfg, _Units(), _Server(), _Audit()).switch("coding", "owner")
    busy = _switcher(cfg, _Units(), _Server(), _Audit(), busy=lambda: True).switch(
        "normal", "owner"
    )

    assert (made.stopped, busy.stopped) == (False, False)


def test_a_switch_that_could_not_be_put_back_is_made_whole_when_a_mode_is_asked_for(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    down = _Units(takes=False)

    assert _switcher(cfg, down, _Server(), _Audit()).switch("coding", "owner").error
    assert modes.read_state().pending == "coding"  # the server may run either mode's files
    units = _Units()

    done = _switcher(cfg, units, _Server(), _Audit()).switch("normal", "owner")

    assert (done.changed, done.restarted, units.restarts) == (True, True, 1)
    assert (modes.current(), modes.read_state().pending) == ("normal", None)


def test_use_of_coding_mode_is_noted_once_a_switch_lets_the_lock_go(tmp_path: Path) -> None:
    cfg = _config(tmp_path, back_after_s=600.0)
    _installed(cfg)
    clock = _Clock()
    _switcher(cfg, _Units(), _Server(), _Audit(), clock=clock).switch("coding", "owner")
    noted = threading.Event()

    def use() -> None:
        modes.mark_used(5000.0)
        noted.set()

    with modes.locked():  # another process holds the lock, as a switch does
        thread = threading.Thread(target=use)
        thread.start()
        assert not noted.wait(0.2)  # it waits; the time is not dropped
    thread.join(5.0)

    assert modes.read_state().used == pytest.approx(5000.0)


def test_a_mark_two_calls_hold_is_not_let_go_for_the_switch_of_one(tmp_path: Path) -> None:
    # A summary or a prompt read ahead runs beside a request, in the same process on the same
    # mark: the request's own switch must not restart the model server under that call.
    cfg = _config(tmp_path)
    _installed(cfg)
    units = _Units()
    switcher = _switcher(cfg, units, _Server(), _Audit())
    mark = modes.Answering()

    with mark, mark:  # the request, and a model call beside it
        let_go = mark.release()
        done = switcher.switch("coding", "model", rehold=mark.hold)

    assert not let_go
    assert done.error == modes.BUSY
    assert (modes.current(), units.restarts) == ("normal", 0)


def test_a_mark_that_is_not_held_is_not_let_go() -> None:
    mark = modes.Answering()
    assert not mark.release()  # no request is being answered
    with mark:
        assert mark.release()
        assert not mark.release()  # already let go: a second call has nothing to give up


def test_a_call_that_begins_while_the_mark_is_let_go_takes_the_mark_itself() -> None:
    # The prompt read ahead runs beside the request that let its mark go for its own switch: it
    # counts as holding the mark, so it must hold it, or the switch restarts the server under it.
    mark = modes.Answering()
    with mark:
        assert mark.release()
        with mark, modes.nobody_answering() as free:
            assert not free  # the second call's mark keeps a switch out


def test_a_call_that_begins_during_a_switch_waits_for_it_to_end() -> None:
    mark = modes.Answering()
    began = threading.Event()
    held = threading.Event()

    def beside() -> None:
        began.set()
        with mark:
            held.set()

    with mark:
        assert mark.release()
        with modes.nobody_answering() as free:  # the switch of the request that let its mark go
            assert free
            thread = threading.Thread(target=beside)
            thread.start()
            assert began.wait(5.0)
            assert not held.wait(0.3)  # it waits for the server to be back
        assert held.wait(5.0)
        thread.join(5.0)
        mark.hold()
        with modes.nobody_answering() as free:
            assert not free


def test_the_progress_line_is_held_while_the_restarted_server_loads(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    events: list[str] = []
    server = _Server(on_load=lambda: events.append("load"))

    @contextlib.contextmanager
    def waiting(to: modes.Mode) -> Generator[None]:
        events.append(f"show {to}")
        try:
            yield
        finally:
            events.append("hide")

    _switcher(cfg, _Units(), server, _Audit()).switch("coding", "owner", waiting=waiting)

    assert events == ["show coding", "load", "hide"]


def test_the_mode_lock_is_taken_only_when_free(tmp_path: Path) -> None:
    del tmp_path
    with modes.locked_if_free() as first:
        assert first
        with modes.locked_if_free() as second:  # another open file: held, so not free
            assert not second
    with modes.locked_if_free() as again:
        assert again


def test_a_server_that_systemd_does_not_tell_of_keeps_its_model(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _installed(cfg)
    before = _served_model()
    units = _Units(running=False, says_nothing=True)

    done = _switcher(cfg, units, _Server(), _Audit()).switch("coding", "owner")

    assert done.error == services.said("switch_unknown", mode="normal")
    assert (modes.current(), _served_model(), units.restarts) == ("normal", before, 0)
    assert modes.read_state().pending is None

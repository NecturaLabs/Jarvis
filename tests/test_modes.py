"""Coding mode: what it lays over the config, and the state every process shares."""

import json
import os
import threading
from typing import TYPE_CHECKING, cast

import pytest
from strata_fixture import engine_run_config, install_engine, touch

from jarvis import posixutil
from jarvis.config import CodingConfig, Config, StrataConfig
from jarvis.secretfile import write_private_json
from jarvis_host import modes, services

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from pathlib import Path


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


def _noting(note: Callable[[int], None]) -> Callable[[Path], int]:
    """Return what opens a lock's file as `modes` does, and notes each one."""
    opens = modes._open_lock

    def open_lock(path: Path) -> int:
        fd = opens(path)
        note(fd)
        return fd

    return open_lock


def test_a_mark_that_cannot_be_taken_leaves_no_file_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    closed: list[int] = []
    opened: list[int] = []
    real_close = os.close

    def close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def refuse(_fd: int, _how: int) -> None:
        msg = "no lock to be had"
        raise OSError(msg)

    monkeypatch.setattr(os, "close", close)
    monkeypatch.setattr(modes, "_open_lock", _noting(opened.append))
    assert posixutil.fcntl is not None
    monkeypatch.setattr(posixutil.fcntl, "flock", refuse)
    mark = modes.Answering()

    with pytest.raises(OSError, match="no lock to be had"), mark:
        pass

    assert len(opened) == 1
    assert opened[0] in closed
    assert not mark.release()  # nothing is held, so there is nothing to let go


@pytest.mark.parametrize("holds", [modes.Answering, modes.nobody_answering, modes.voice_idle])
def test_a_lock_is_let_go_at_once_while_a_program_is_being_started(
    monkeypatch: pytest.MonkeyPatch, holds: Callable[[], AbstractContextManager[object]]
) -> None:
    # Until it runs, a program that another thread starts has every open file of this process.
    copies: list[int] = []
    with monkeypatch.context() as patch:
        patch.setattr(modes, "_open_lock", _noting(lambda fd: copies.append(os.dup(fd))))
        with holds():
            pass
    try:
        again = modes.voice_idle if holds is modes.voice_idle else modes.nobody_answering
        with again() as free:
            assert free
    finally:
        for fd in copies:
            os.close(fd)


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


def test_marking_use_in_the_normal_mode_writes_nothing() -> None:
    modes.mark_used()

    assert not modes.state_file().exists()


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


def test_the_mode_lock_is_taken_only_when_free(tmp_path: Path) -> None:
    del tmp_path
    with modes.locked_if_free() as first:
        assert first
        with modes.locked_if_free() as second:  # another open file: held, so not free
            assert not second
    with modes.locked_if_free() as again:
        assert again


def test_use_of_coding_mode_is_noted_once_a_switch_lets_the_lock_go() -> None:
    note: dict[str, object] = {"mode": "coding", "used": 1.0, "version": 1}
    write_private_json(modes.state_file(), note)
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


def test_coding_mode_is_idle_only_once_its_time_is_up_since_it_was_used(tmp_path: Path) -> None:
    note: dict[str, object] = {"mode": "coding", "used": 1000.0, "version": 1}
    write_private_json(modes.state_file(), note)
    cfg = _config(tmp_path, back_after_s=600.0)
    assert not modes.idle_too_long(cfg, 1599.0)
    assert modes.idle_too_long(cfg, 1601.0)
    modes.mark_used(1500.0)
    assert not modes.idle_too_long(cfg, 2000.0)
    assert not modes.idle_too_long(_config(tmp_path, back_after_s=0.0), 10.0**9)

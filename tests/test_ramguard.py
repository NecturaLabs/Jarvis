"""The guard that keeps the model's load from taking the memory a running program needs.

Regression: with a game running and 13 to 20 GB of RAM available, the model server was started and
loaded its experts (about 39 GB) into RAM; the kernel failed page allocations and the game died.
Every test fakes `/proc/meminfo` and the model file's size: nothing here reads the PC's memory.
"""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from strata_fixture import engine_run_config, install_engine

from jarvis import agent, config, contract, paths
from jarvis.config import Config, StrataConfig
from jarvis.model import ModelError, ModelMemoryError, StrataModel
from jarvis_host import ramguard, services
from jarvis_host.services import STRATA_UNIT

GIB = 1024**3
ONLY_IF_SHORT = contract.SERVICES["memory_check"]["only_if_short"]  # the wrapper the unit runs
MODEL = 39_225_954_304  # a 39 GB model's main file, Strata says "about 39 GB" (whole KiB)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test needs its own folders and a fake meminfo
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every XDG folder at `tmp_path` and stand in for systemd."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(ramguard, "CGROUP_ROOT", tmp_path / "cgroup")
    meminfo(tmp_path, monkeypatch, available=64 * GIB)
    return tmp_path


def meminfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, available: float) -> None:
    """Make `/proc/meminfo` say that `available` bytes are available."""
    path = tmp_path / "meminfo"
    path.write_text(
        f"MemTotal:       65536000 kB\nMemFree:         1000000 kB\n"
        f"MemAvailable:   {int(available) // 1024} kB\nBuffers:          100 kB\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ramguard, "MEMINFO", path)


def big_model(tmp_path: Path, size: int = MODEL) -> Path:
    """Return a run config whose model file is `size` bytes long (sparse: it takes no disk)."""
    run = engine_run_config(tmp_path)
    data = json.loads(run.read_text(encoding="utf-8"))
    model = Path(data["args"][data["args"].index("--native") + 1])
    with model.open("wb") as file:
        file.truncate(size)
    return run


def local(tmp_path: Path, **strata: object) -> Config:
    """Save and return a config that serves the big model."""
    install_engine(tmp_path / "components")
    cfg = Config(
        strata=StrataConfig.model_validate(
            {
                "home": tmp_path / "strata-home",
                "components_parent": tmp_path / "components",
                "run_config": big_model(tmp_path),
                "vram_reserve_mib": 12000,
                **strata,
            }
        )
    )
    config.save(cfg)
    return cfg


def _file(cfg: Config) -> Path:
    """Return the model file that the run config of `cfg` names."""
    return services.read_run_config(cfg).model


def _profile(cfg: Config) -> None:
    """Write what the model server starts with: the run config, with what is Jarvis's own."""
    profile = json.loads(cfg.strata.run_config.read_text(encoding="utf-8"))
    profile["args"] += ["--resident-experts"] if cfg.strata.resident_experts else []
    services.strata_profile_file().write_text(json.dumps(profile), encoding="utf-8")


def test_the_default_margin_is_four_gib_and_the_override_is_off() -> None:
    strata = StrataConfig()

    assert strata.min_free_ram_mib == 4096
    assert strata.allow_low_ram is False


def test_available_memory_is_what_the_kernel_counts_in_meminfo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meminfo(tmp_path, monkeypatch, available=17 * GIB)

    assert ramguard.available_bytes() == 17 * GIB


def test_a_meminfo_that_cannot_be_read_gives_no_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ramguard, "MEMINFO", tmp_path / "nothing-here")

    assert ramguard.available_bytes() is None


def test_a_load_that_leaves_less_than_the_margin_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The defect: 17 GiB available, a 36.5 GiB model.
    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=17 * GIB)

    verdict = ramguard.check(_file(cfg), cfg.strata)

    assert verdict.short
    assert "36.5 GiB" in verdict.text
    assert "17.0 GiB" in verdict.text
    assert "strata.min_free_ram_mib" in verdict.text
    assert "strata.allow_low_ram" in verdict.text


def test_a_load_that_fits_with_the_margin_to_spare_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=MODEL + 4 * GIB)

    assert not ramguard.check(_file(cfg), cfg.strata).short


@pytest.mark.parametrize(
    ("margin_mib", "available", "short"),
    [(1024, MODEL + 1024**3 - 1, True), (1024, MODEL + GIB, False), (0, MODEL + 1, False)],
    ids=["one-byte-inside-is-refused", "exactly-the-margin-is-allowed", "the-owner-sets-it"],
)
def test_a_load_must_leave_the_owners_margin_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, margin_mib: int, available: int, *, short: bool
) -> None:
    cfg = local(tmp_path, min_free_ram_mib=margin_mib)
    meminfo(tmp_path, monkeypatch, available=available)

    assert ramguard.check(_file(cfg), cfg.strata).short is short


def test_the_override_loads_anyway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = local(tmp_path, allow_low_ram=True)
    meminfo(tmp_path, monkeypatch, available=2 * GIB)

    assert not ramguard.check(_file(cfg), cfg.strata).short


def test_a_model_or_memory_that_is_not_known_blocks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=1 * GIB)

    assert not ramguard.check(None, cfg.strata).short
    assert not ramguard.check(tmp_path / "gone.gguf", cfg.strata).short
    monkeypatch.setattr(ramguard, "MEMINFO", tmp_path / "nothing-here")
    assert not ramguard.check(_file(cfg), cfg.strata).short


def _server_memory(tmp_path: Path, anon: int) -> None:
    """Make the model server's cgroup say that it holds `anon` bytes of anonymous memory."""
    uid = ramguard.os.getuid()
    folder = (
        tmp_path / "cgroup" / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
        / "background.slice" / STRATA_UNIT
    )  # fmt: skip
    folder.mkdir(parents=True)
    (folder / "memory.stat").write_text(f"anon {anon}\nfile 123\nshmem 0\n", encoding="utf-8")


def test_the_memory_a_running_server_gives_back_counts_as_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A restart frees the loaded model first: its own memory is not what is in the way.
    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=20 * GIB)
    _server_memory(tmp_path, anon=MODEL)

    held = ramguard.held_by_unit(STRATA_UNIT)
    verdict = ramguard.check(_file(cfg), cfg.strata, credit=held)

    assert held == MODEL
    assert not verdict.short


def test_no_server_cgroup_gives_back_nothing() -> None:
    assert ramguard.held_by_unit(STRATA_UNIT) == 0


def _run_guard(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = ramguard.main(
        ["--config", str(paths.config_file()), "--profile", str(services.strata_profile_file())]
    )
    return code, capsys.readouterr().err


def test_the_units_check_refuses_with_a_reason_and_a_code_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = local(tmp_path)
    _profile(cfg)
    meminfo(tmp_path, monkeypatch, available=15 * GIB)

    code, said = _run_guard(capsys)

    assert code == ramguard.EXIT_SHORT
    assert "36.5 GiB" in said
    assert "15.0 GiB" in said


def test_the_units_check_lets_a_load_that_fits_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _profile(local(tmp_path))

    assert _run_guard(capsys) == (0, "")


def test_the_units_check_reads_the_override_from_the_config_when_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = local(tmp_path)
    _profile(cfg)
    meminfo(tmp_path, monkeypatch, available=15 * GIB)
    assert _run_guard(capsys)[0] == ramguard.EXIT_SHORT

    config.save(
        cfg.model_copy(update={"strata": cfg.strata.model_copy(update={"allow_low_ram": True})})
    )

    assert _run_guard(capsys) == (0, "")


def test_the_units_check_serves_the_model_in_the_profile_not_the_one_of_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The profile is rewritten before a mode's server starts: it is what will load.
    cfg = local(tmp_path)
    _profile(cfg)
    profile = json.loads(services.strata_profile_file().read_text(encoding="utf-8"))
    small = tmp_path / "models" / "small.gguf"
    small.write_bytes(b"x")
    profile["args"][profile["args"].index("--native") + 1] = str(small)
    services.strata_profile_file().write_text(json.dumps(profile), encoding="utf-8")
    meminfo(tmp_path, monkeypatch, available=15 * GIB)

    assert _run_guard(capsys) == (0, "")


@pytest.mark.parametrize("what", ["a folder", "bytes", "args", "no arguments"])
def test_the_units_check_fails_open_whatever_goes_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    # An exit of 1 to 254 would skip the start: only a refusal for memory may exit with a code.
    _profile(local(tmp_path))
    meminfo(tmp_path, monkeypatch, available=15 * GIB)
    config_file, profile = paths.config_file(), services.strata_profile_file()
    argv = ["--config", str(config_file), "--profile", str(profile)]
    match what:
        case "a folder":
            config_file.unlink()
            config_file.mkdir()
        case "bytes":
            config_file.write_bytes(b"\xff\xfe\x00")
        case "args":
            profile.write_text('{"args": 5}', encoding="utf-8")
        case _:
            argv = []

    assert ramguard.main(argv) == 0

    assert "memory check could not run" in capsys.readouterr().err


def test_the_units_check_blocks_nothing_when_it_cannot_tell(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run_guard(capsys)[0] == 0  # no profile written yet


def _short() -> ramguard.Verdict:
    return ramguard.Verdict(MODEL, 17 * GIB, 4 * GIB, model=Path("/models/model.gguf"))


def _client(
    verdict: ramguard.Verdict,
    requests: list[str],
    *,
    state: str | None = "unloaded",
    model_file: Path = Path("/models/model.gguf"),
) -> StrataModel:
    """A client whose server lists the model as `state` (None: no server) and answers any load."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    def clock() -> float:
        now[0] += 0.01
        return now[0]

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if state is None:
            message = "connection refused"
            raise httpx.ConnectError(message)
        if request.url.path.endswith("/models"):
            listed = [] if state == "unloaded" else [{"id": "m", "status": {"value": state}}]
            return httpx.Response(200, json={"data": listed})
        return httpx.Response(200, json={})

    return StrataModel(
        config.ModelConfig(base_url="http://127.0.0.1:8080/v1"),
        "key",
        transport=httpx.MockTransport(answer),
        model_file=model_file,
        ram_guard=lambda _file: verdict,
        sleep=sleep,
        clock=clock,
    )


def big_model_file(tmp_path: Path) -> Path:
    """A model file that is there, for a client whose server is down."""
    path = tmp_path / "models" / "there.gguf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def _asked(requests: list[str]) -> list[str]:
    """The requests that load or use the model, leaving out the listing that says what it is."""
    return [path for path in requests if not path.endswith("/models")]


def test_loading_the_model_is_refused_before_the_server_is_asked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[str] = []

    assert _client(_short(), requests).load() is False

    assert _asked(requests) == []
    assert "not enough free memory" in caplog.text


def test_warming_the_model_at_start_gives_up_at_once_when_it_would_not_fit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[str] = []
    waits: list[float] = []
    model = replace(_client(_short(), requests), sleep=waits.append)

    assert model.warm() is False

    assert _asked(requests) == []
    assert waits == []
    assert "not enough free memory" in caplog.text


def test_warming_checks_the_memory_again_before_each_load_it_retries() -> None:
    """Regression (LC-14): memory taken while a busy server was waited for was never looked at."""
    requests: list[str] = []
    fits = ramguard.Verdict(MODEL, 64 * GIB, 4 * GIB)
    verdicts = iter([fits, fits, _short()])  # free for the start and the first load, then taken

    def busy(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(409)

    model = StrataModel(
        config.ModelConfig(base_url="http://127.0.0.1:8080/v1"),
        "key",
        transport=httpx.MockTransport(busy),
        model_file=Path("/models/model.gguf"),
        ram_guard=lambda _file: next(verdicts, _short()),
        sleep=lambda _seconds: None,
    )

    assert model.warm(attempts=5) is False

    assert requests.count("/v1/load") == 1


def test_a_cold_request_does_not_make_the_server_load_into_too_little_memory() -> None:
    requests: list[str] = []

    with pytest.raises(ModelMemoryError, match="not enough free memory"):
        _client(_short(), requests).chat([], [], load_s=60.0)

    assert _asked(requests) == []


def test_a_request_to_a_loaded_model_is_not_guarded() -> None:
    requests: list[str] = []
    model = _client(_short(), requests)

    with pytest.raises(ModelError, match="without a message") as raised:
        model.chat([], [], load_s=0.0)

    assert not isinstance(raised.value, ModelMemoryError)
    assert _asked(requests) == ["/v1/chat/completions"]


def test_warming_beside_a_server_that_holds_the_model_is_not_refused() -> None:
    # The model is in memory, so MemAvailable already leaves it out: nothing is being loaded.
    requests: list[str] = []

    assert _client(_short(), requests, state="loaded").warm() is True

    assert "/v1/load" in _asked(requests)


@pytest.mark.parametrize("state", ["loaded", "loading"])
def test_a_cold_request_at_a_server_that_holds_or_is_loading_the_model_is_not_refused(
    state: str,
) -> None:
    requests: list[str] = []

    with pytest.raises(ModelError, match="without a message") as raised:
        _client(_short(), requests, state=state).chat([], [], load_s=60.0)

    assert not isinstance(raised.value, ModelMemoryError)


def test_a_request_during_a_load_that_is_under_way_is_not_refused() -> None:
    requests: list[str] = []
    model = _client(_short(), requests)

    with (
        model._loads.asking(),
        pytest.raises(ModelError, match="without a message") as raised,
    ):  # a load of this client that waits for its answer
        model.chat([], [], load_s=60.0)

    assert not isinstance(raised.value, ModelMemoryError)


def test_a_load_that_joins_one_under_way_is_not_refused() -> None:
    requests: list[str] = []
    model = _client(_short(), requests)

    with model._loads.asking():  # a load of this client that waits for its answer
        assert model.load() is True

    assert _asked(requests) == []


def test_a_server_that_is_down_beside_too_little_memory_says_why(tmp_path: Path) -> None:
    # The unit's own check refused the start: the owner needs the reason and `jarvisctl start`.
    model = replace(_client(_short(), [], state=None), model_file=big_model_file(tmp_path))

    with pytest.raises(ModelMemoryError, match="not enough free memory"):
        model.chat([], [], load_s=0.0)


def test_a_server_that_is_down_with_memory_to_spare_is_just_down(tmp_path: Path) -> None:
    fits = ramguard.Verdict(MODEL, 60 * GIB, 4 * GIB)
    model = replace(_client(fits, [], state=None), model_file=big_model_file(tmp_path))

    with pytest.raises(ModelError, match="unreachable") as raised:
        model.chat([], [], load_s=0.0)

    assert not isinstance(raised.value, ModelMemoryError)


def test_the_owner_hears_why_the_model_did_not_load() -> None:
    said = agent.model_failure(ModelMemoryError("not enough free memory"))

    assert "memory" in said
    assert "jarvisctl start" in said
    assert said != agent.model_failure(Exception())


def test_the_model_client_of_the_app_carries_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis_host import app  # ruff: ignore[import-outside-top-level] - loads the voice stack, which this test file otherwise skips

    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=17 * GIB)

    model = app.strata_model(cfg, "key")

    assert model.ram_guard is not None
    assert model.ram_guard(model.served_file()).short
    assert app.mode_model(cfg, "key").ram_guard is not None


def test_the_model_client_of_the_app_counts_the_memory_the_server_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A load under way, in this process or another, has already taken its memory from MemAvailable.
    from jarvis_host import app  # ruff: ignore[import-outside-top-level] - loads the voice stack, which this test file otherwise skips

    cfg = local(tmp_path)
    meminfo(tmp_path, monkeypatch, available=8 * GIB)
    _server_memory(tmp_path, anon=MODEL)

    model = app.strata_model(cfg, "key")

    assert model.ram_guard is not None
    assert not model.ram_guard(model.served_file()).short


def _audited() -> list[dict[str, object]]:
    path = paths.audit_file()
    if not path.is_file():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row["event"] == "ram_refused"]


def test_the_units_refusal_is_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _profile(local(tmp_path))
    meminfo(tmp_path, monkeypatch, available=15 * GIB)

    assert _run_guard(capsys)[0] == ramguard.EXIT_SHORT

    (row,) = _audited()
    assert row["where"] == "unit"


def test_a_refused_client_load_is_audited_once_for_each_refusal() -> None:
    _client(_short(), []).load()

    (row,) = _audited()
    assert row["where"] == "model load"
    assert row["need"] == MODEL


def test_a_load_that_is_not_refused_is_not_audited() -> None:
    _client(_short(), [], state="loaded").warm()

    assert _audited() == []


def test_the_unit_check_runs_isolated_and_a_refused_start_is_skipped_not_failed() -> None:
    # An ExecCondition= that exits 1 to 254 skips the start without failing the unit, so systemd
    # does not retry it into the start limit (probed with transient units: no restarts).
    unit = [line for line in contract.SERVICES["units"][services.STRATA_UNIT] if "ramguard" in line]

    (line,) = unit  # an ExecStartPre= would fail the unit with its refusal
    assert line.startswith("ExecCondition=/bin/sh -c {only_if_short} sh {python} -I -m ")
    assert f" -m {ramguard.__name__} --config {{config}} --profile {{profile}}" in line
    assert 1 <= ramguard.EXIT_SHORT <= 254


@pytest.mark.parametrize(
    ("exit_code", "skips"),
    [(75, True), (0, False), (1, False), (2, False), (203, False), (255, False)],
)
def test_the_wrapper_lets_only_the_checks_own_refusal_skip_the_start(
    tmp_path: Path, exit_code: int, *, skips: bool
) -> None:
    check = tmp_path / "check.sh"
    check.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    check.chmod(0o755)

    done = subprocess.run(
        [
            "/bin/sh",
            "-c",
            ONLY_IF_SHORT,
            "sh",
            str(check),
            "-I",
            "-m",
            "jarvis_host.ramguard",
        ],  # the wrapper the unit runs
        check=False,
        timeout=10,
    )

    assert done.returncode == (ramguard.EXIT_SHORT if skips else 0)


def test_the_wrapper_lets_the_server_start_when_the_check_is_not_there(tmp_path: Path) -> None:
    done = subprocess.run(
        [
            "/bin/sh",
            "-c",
            ONLY_IF_SHORT,
            "sh",
            str(tmp_path / "gone"),
        ],  # the wrapper the unit runs
        check=False,
        capture_output=True,
        timeout=10,
    )

    assert done.returncode == 0


def test_the_wrapper_passes_a_path_with_spaces_whole(tmp_path: Path) -> None:
    folder = tmp_path / "a folder"
    folder.mkdir()
    check = folder / "check.sh"
    check.write_text("#!/bin/sh\nexit 75\n", encoding="utf-8")
    check.chmod(0o755)

    done = subprocess.run(
        ["/bin/sh", "-c", ONLY_IF_SHORT, "sh", str(check)],  # the wrapper the unit runs
        check=False,
        timeout=10,
    )

    assert done.returncode == ramguard.EXIT_SHORT


def test_in_resident_mode_strata_fits_the_experts_to_the_free_memory_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The heaviest load measured beside Jarvis left 17 GiB for a 36.5 GiB model: refused in full.
    cfg = local(tmp_path, resident_experts=True)
    meminfo(tmp_path, monkeypatch, available=17 * GIB)

    verdict = ramguard.check(_file(cfg), cfg.strata)

    assert not verdict.short
    assert "only what fits" in verdict.summary
    assert "17.0 GiB available" in verdict.summary


def test_in_resident_mode_too_little_for_the_margin_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = local(tmp_path, resident_experts=True)
    meminfo(tmp_path, monkeypatch, available=3 * GIB)

    verdict = ramguard.check(_file(cfg), cfg.strata)

    assert verdict.short
    assert "strata.min_free_ram_mib" in verdict.text


def test_the_units_check_lets_a_resident_profile_start_beside_a_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _profile(local(tmp_path, resident_experts=True))
    meminfo(tmp_path, monkeypatch, available=15 * GIB)

    assert _run_guard(capsys) == (0, "")


pytestmark = pytest.mark.usefixtures("host_namespace")

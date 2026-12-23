"""`jarvisctl doctor`'s checks, and what `jarvisctl update` starts and ends with."""

import contextlib
import errno
import os
import selectors
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from jarvis import (
    cliout,
    config,
    contract,
    efforts,
    paths,
)
from jarvis.addresses import loopback
from jarvis.audit import AuditLog
from jarvis.paths import spotify_token_file, strata_key_file
from jarvis.secretfile import read_api_key
from jarvis_host import (
    control,
    hostprogram,
    installed,
    models,
    modes,
    plugingit,
    pluginsync,
    privacy,
    ramguard,
    services,
    skills,
    t3push,
    toolprogram,
    update,
)
from jarvis_host import paths as host_paths
from jarvis_host.cli.common import (
    VAD_MODEL,
    WAKE_DIR,
    azure_files,
    load_config,
    pinned_bytes,
    probe_strata,
    speech_model_file,
    strata_client,
    wake_files,
)
from jarvis_host.cli.setup import PLAIN_BACKEND, speech_unit, write_mode_profiles
from jarvis_host.cli.units import unit_state
from jarvis_host.pc.workspace import workspace_path, workspace_problem
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT, WEBCHAT_UNIT
from jarvis_host.spotify.auth import TokenStore, scopes
from jarvis_host.web import browser

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping, Sequence


AZURE_CHECK_S = 30.0
STATE_CHARS = 100  # shown of the state a server tells; a real one is a word
CTL = "jarvis-ctl"  # the Rust program behind `jarvisctl`
_KNOWS: dict[str, Any] = contract.doctor()


def _say(name: str, /, **about: object) -> str:
    said: dict[str, str] = _KNOWS["said"]
    return said[name].format(**about)


def _printable(text: str) -> str:
    """Return `text` without what a terminal would act on, or what begins a line of its own.

    The state a server tells, the name of a file or what a program says may hold such characters.
    """
    return "".join(letter if letter.isprintable() else "\ufffd" for letter in text)


def _workspace_check(cfg: config.Config) -> tuple[bool, str, str]:
    """The doctor's check of Jarvis's workspace: a folder of the owner's alone, or not made yet."""
    folder = workspace_path(cfg.files, Path.home())
    problem = workspace_problem(folder, create=False)
    if problem:
        return (
            False,
            _say("workspace_wrong", folder=folder, why=problem),
            _say("workspace_fix"),
        )
    if not folder.is_dir():
        return True, _say("workspace_unmade", folder=folder), ""
    return True, _say("workspace", folder=folder), ""


def _model_files(cfg: config.Config) -> list[tuple[str, Path]]:
    """Return the (role, file) pairs the doctor can check against a known release."""
    from jarvis_host.sing.engines import singer_files  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as above

    found = [*(("wake", path) for path in wake_files(cfg)), ("vad", cfg.data_dir / VAD_MODEL)]
    engine, named, _ = cfg.audio.synth_voice.partition(":")
    if named:  # the pinned files of its engine
        found += [
            (known["role"], cfg.data_dir / known["file"])
            for known in contract.models()["known"]
            if known["role"].startswith(f"{engine}-")
        ]
    found += singer_files(cfg)
    if cfg.strata.mode == "local":
        with contextlib.suppress(services.StrataSetupError):  # `_model_checks` reports it
            reader = services.read_run_config(cfg).picture_reader
            if cfg.strata.pictures and reader is not None:
                found.append(("vision", reader))
    return found


def _release_lines(cfg: config.Config) -> tuple[list[str], list[tuple[bool, str, str]]]:
    """Hash the model files that exist; return the report lines and any unreadable-file failures."""
    lines: list[str] = []
    failures: list[tuple[bool, str, str]] = []
    for role, path in _model_files(cfg):
        if not path.is_file():
            continue
        try:
            verdict = models.verify(role, path)
        except OSError as exc:
            failures.append(
                (
                    False,
                    _say("unread", path=path, why=exc.strerror or exc),
                    _say("unread_fix"),
                )
            )
            continue
        known = verdict.known
        if known is None:
            lines.append(_say("unknown_release", name=path.name, digest=verdict.digest))
        else:
            release = _say(
                "release",
                name=path.name,
                project=known.project,
                version=known.version,
                licence=known.licence,
            )
            lines.append(f"{'ok':4} {release}")
    return lines, failures


def _model_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the checks that the files Strata loads are there (and its run config usable)."""
    try:
        run = services.read_run_config(cfg)
    except services.StrataSetupError as exc:
        return [(False, _say("run_config", path=cfg.strata.run_config), str(exc))]
    others = [f for f in services.missing_files(run) if Path(f) != run.model]
    checks = [
        (run.model.is_file(), _say("model", path=run.model), _say("model_fix")),
        (
            not others,
            _say("named_files_missing", files=", ".join(others)) if others else _say("named_files"),
            _say("named_files_fix"),
        ),
    ]
    if services.learns_experts(cfg, run):
        learned = services.expert_profile_file(cfg)
        usable = learned.is_file() and learned.stat().st_size > 0
        checks.append((usable, _say("expert_profile", path=learned), _say("setup")))
    if (
        cfg.strata.mode == "local"
        and services.fills_the_card(run)
        and not cfg.strata.vram_reserve_mib
    ):
        checks.append((False, _say("vram"), _say("vram_fix")))
    return checks


def _coding_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the model checks for coding mode's own run config, when one is set."""
    if cfg.strata.coding_run_config == Path():
        return []
    try:
        services.strata_profile(modes.effective(cfg, "coding"))
    except config.ConfigError as exc:
        usable = [(False, _say("coding_profile"), str(exc))]
    else:
        usable = []
    checks = _model_checks(modes.effective(cfg, "coding"))
    fixed = _say("coding_setup")
    return [
        *(
            (ok, _say("coding", what=what), fix.replace("jarvisctl setup", fixed))
            for ok, what, fix in checks
        ),
        *usable,
    ]


def speech_server_check(cfg: config.Config, *, essential: bool = False) -> _Checks:
    """Return the check that the owner's speech server answers, when one is set.

    With `essential`, one on another computer that is off is a note: nothing here mends it, and
    `install.sh` need not end there.
    """
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - loads numpy, which most commands never need

    server = speech_server(cfg.audio.speech_server)
    if server is None:
        return [], []
    address = cfg.audio.speech_server
    answers = server.answers()
    if essential and not answers and not loopback(urlsplit(address).hostname or ""):
        return [], [_say("speech_server_off", address=address)]
    return [(answers, _say("speech_server", address=address), _say("speech_server_fix"))], []


def _whisper_model(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the check that the speech model Jarvis asks Voxtype for is there.

    There is none with a speech server set. Otherwise that is a downloaded Whisper model, or the
    file a Parakeet, Cohere or GGUF engine is given; other engines keep their models in their own
    forms, so Voxtype itself reports on those.
    """
    from jarvis_host import audio as audio_module  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    audio = cfg.audio
    if audio.speech_server:
        return []
    name = audio.transcribe_model
    if audio_module.model_in_settings(audio.transcribe_engine, name):
        fix = _say("speech_model_fix")
        return [(Path(name).is_file(), _say("speech_model", name=name), fix)]
    if audio.transcribe_engine not in {"", "whisper"} or not name:
        return []
    fix = _say("speech_model_voxtype")
    known = None if name.startswith("/") else audio_module.installed_models("whisper")
    if known is not None:
        found = name in known
        said = "speech_model_installed" if found else "speech_model_missing"
        return [(found, _say(said, name=name), fix)]
    model = speech_model_file(audio)
    return [(model is not None and model.is_file(), _say("speech_model", name=model), fix)]


def _model_url(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the check that a saved model URL still points at Strata's port.

    A URL saved by an older version keeps the port it was saved with; after `strata.port` is
    changed by hand, Jarvis would talk to the old port.
    """
    url = cfg.model.base_url
    if not url or urlsplit(url).port == cfg.strata.port:
        return []
    return [
        (
            False,
            _say("model_address", address=url, port=cfg.strata.port),
            _say("model_address_fix"),
        )
    ]


_OVERVIEW: dict[str, Any] = contract.jarvisctl()["overview"]
RENEW_WARNING_DAYS: int = _OVERVIEW["renew_days"]


def spotify_login(cfg: config.Config) -> tuple[bool, str, str]:
    """Return the doctor check for the Spotify login, saying how long Spotify still honours it.

    Spotify ends a login six months after it was granted; refreshing does not extend it.
    """
    said: dict[str, str] = _OVERVIEW["said"]
    fix = said["login_fix"]
    tokens = TokenStore(cfg.spotify.client_id, spotify_token_file())
    if not tokens.has_login():
        return False, said["login_missing"], fix
    days = tokens.days_left()
    if days is None:
        return True, said["login_undated"], fix
    if days <= 0:
        return False, said["login_expired"], fix
    soon = said["login_soon"].format(fix=fix) if days <= RENEW_WARNING_DAYS else ""
    return True, said["login"].format(days=days, soon=soon), fix


def _spotify_scope_notes(cfg: config.Config) -> list[str]:
    """Note a stored Spotify login that lacks permissions Jarvis now asks for (all else works)."""
    granted = TokenStore(cfg.spotify.client_id, spotify_token_file()).granted()
    if granted is None:
        return []
    missing = sorted(set(scopes(playlist_changes=cfg.spotify.playlist_changes)) - granted)
    if not missing:
        return []
    return [_say("spotify_lacks", scopes=", ".join(missing))]


def _tool_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the checks for the programs Jarvis runs, and notes for the optional ones."""
    needed: list[str] = list(_KNOWS["tools"])
    if cfg.audio.listen_to_pc or not cfg.audio.follow_up_over_audio:
        # Who is playing: PC audio's source, and follow-ups shut over audio.
        needed.append(_KNOWS["graph_tool"])
    checks = [
        (shutil.which(t) is not None, _say("tool", tool=t), _say("tool_fix", tool=t))
        for t in needed
    ]
    notes = [
        _say("tool_missing", **optional)
        for optional in _KNOWS["optional_tools"]
        if not shutil.which(optional["tool"])
    ]
    if cfg.chat.browser or cfg.agent.browser:  # the headless browser is part of Jarvis
        program = shutil.which(browser.PROGRAM) is not None
        checks.append(
            (
                program,
                _say("tool", tool=browser.PROGRAM),
                _say("browser_fix"),
            )
        )
        if program:
            checks.append(
                (
                    browser.chrome_found(Path.home()),
                    _say("chrome", program=browser.PROGRAM),
                    _say("chrome_fix", program=browser.PROGRAM),
                )
            )
    return checks, notes


def _user_memlock_limit() -> str:
    """Return the hard limit on locked memory of this user's service manager, or "" if unknown."""
    try:
        done = subprocess.run(
            ["systemctl", "show", f"user@{os.getuid()}.service", "-p", "LimitMEMLOCK", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _model_bytes(cfg: config.Config) -> float:
    """Return the size of the model file the run config names; infinite when it is not known."""
    try:
        model = services.read_run_config(cfg).model
        return model.stat().st_size if model != Path() else float("inf")
    except services.StrataSetupError, OSError:
        return float("inf")


def _ram_report(
    cfg: config.Config, *, essential: bool
) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the doctor's line on whether the model fits in the memory available now.

    A server that runs holds its model, so its memory counts as free (`ramguard.held_by_unit`).
    The update's health check only notes it: an update is not undone because a game is running.
    """
    served = modes.effective(cfg, modes.current()) if cfg.strata.mode == "local" else cfg
    verdict = ramguard.check(
        ramguard.served_model(served),
        cfg.strata,
        credit=ramguard.held_by_unit(STRATA_UNIT),
    )
    if not verdict.known:
        return [], []
    if essential and verdict.short:
        return [], [_say("memory_note", figures=verdict.summary)]
    what = _say("memory", figures=verdict.summary)
    return [(not verdict.short, what, _say("memory_fix"))], []


def _memlock_notes(cfg: config.Config) -> list[str]:
    """Note that the model cannot be locked in RAM when the user manager's limit keeps it out."""
    limit = _user_memlock_limit()
    if limit in {"", "infinity"}:
        return []
    for each, where in (
        (cfg, ""),
        (modes.effective(cfg, "coding"), _say("in_coding")),
    ):
        if not each.strata.keep_in_ram:
            continue
        if limit.isdigit() and int(limit) >= _model_bytes(each):
            continue  # the whole model fits under the limit
        return [_say("not_locked", where=where, limit=limit)]
    return []


def _cache_note(cfg: config.Config) -> str:
    """Say how much RAM, how many slots and which prompts Strata may park between requests."""
    s = cfg.strata
    budget = (
        _say("cache_size", mib=s.conversation_cache_mib)
        if s.conversation_cache_mib
        else _say("cache_size_own")
    )
    slots = (
        _say("cache_slots", slots=s.conversation_cache_slots)
        if s.conversation_cache_slots
        else _say("cache_slots_own")
    )
    shortest = (
        _say("cache_shortest", tokens=s.conversation_cache_min_tokens)
        if s.conversation_cache_min_tokens
        else ""
    )
    return _say("cache", budget=budget, slots=slots, shortest=shortest)


# Strata 0.2.22 (Control 0.1.69) samples a request that names no sampling as its model card says,
# also on an engine that drafts with MTP (its #7070); 0.2.20 and 0.2.21 decoded it greedily.
_CONTROL_SAMPLES_MTP = services.version_key(_KNOWS["samples_with_mtp"])


def _greedy_notes(cfg: config.Config) -> list[str]:
    """Warn of a mode whose requests Strata would decode greedily.

    Strata before 0.2.22 fills in the model card's sampling only for a request that asks for
    some sampling; one that asks for none stays greedy while its engine drafts with MTP (`--mtp`),
    unless the run config's own `sampling` block sets it. A mode whose temperature is the model's
    own (`"model"`, sent as none) on such a run config is greedy, which can repeat itself endlessly.
    """
    if cfg.strata.mode != "local":
        return []
    control = services.control_folder(cfg)
    if control and services.version_key(control) >= _CONTROL_SAMPLES_MTP:
        return []
    notes: list[str] = []
    keys: tuple[tuple[modes.Mode, str], ...] = (
        ("normal", "model.temperature"),
        ("normal", "model.thinking_temperature"),
        ("coding", "coding.temperature"),
    )
    for mode, key in keys:
        served = modes.effective(cfg, mode)
        sent = (
            served.model.thinking_temperature
            if key.endswith("thinking_temperature")
            else served.model.temperature
        )
        if sent is not None and sent != "model":
            continue
        try:
            run = services.read_run_config(served)
        except services.StrataSetupError:
            continue  # the run config's own check says what is wrong with it
        if "--mtp" not in run.args or run.data.get("sampling"):
            continue
        notes.append(_say("greedy", mode=_say(f"{mode}_mode"), path=run.path, key=key))
    return notes


def effort_notes(cfg: config.Config) -> list[str]:
    """Say which of the model's thinking efforts each of Jarvis's is sent as, where they differ.

    The owner picks Jarvis's own words for every model; each mode's model gets its own (#158).
    """
    notes: list[str] = []
    for mode in modes.MODES:
        routing = services.routing_of(modes.effective(cfg, mode))
        if routing == efforts.CLASSIC:
            continue
        words = ", ".join(routing.words)
        notes.append(_say("efforts", mode=_say(f"{mode}_mode"), words=words, **routing.table()))
    return notes


def speech_process_checks(cfg: config.Config, *, no_service: bool) -> list[tuple[bool, str, str]]:
    """Return the checks on the speech process, which runs while the voice service or the web does.

    Not essential ones, like the speech server's: without it Jarvis still hears and acts.
    """
    if cfg.strata.mode == "backend":
        return []
    unit = services.unit_dir() / SPEECH_UNIT
    checks = [(unit.is_file(), _say("speech_unit", path=unit), _say("setup"))]
    users = (JARVIS_UNIT, WEBCHAT_UNIT)
    if not no_service and any(unit_state(user) == "active" for user in users):
        from jarvis_host.speechproc.client import SpeechClient  # ruff: ignore[import-outside-top-level] - only when it is used

        client = SpeechClient(cfg, "tool")
        with contextlib.closing(client):
            fix = _say("speech_process_fix", unit=SPEECH_UNIT)
            checks.append((client.ready(), _say("speech_process"), fix))
    return checks


def essential_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the local checks shared by doctor and the update health check."""
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis_host.rvc import doctor_checks as rvc_checks  # ruff: ignore[import-outside-top-level] - loads NumPy, as above
    from jarvis_host.sing.engines import doctor_checks  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as above

    config_check = (
        paths.config_file().is_file(),
        _say("config", path=paths.config_file()),
        _say("setup"),
    )
    key_check = _key_check(cfg)
    if cfg.strata.mode == "backend":  # only the model service lives here: check just that
        unit = services.unit_dir() / STRATA_UNIT
        unit_check = (unit.is_file(), _say("backend_unit", path=unit), _say("setup_backend"))
        return [config_check, key_check, unit_check, *_model_checks(cfg)], []
    wake_checks, wake_notes = _wake_checks(cfg)
    tool_checks, tool_notes = _tool_checks(cfg)
    sing_checks, sing_notes = doctor_checks(cfg)
    files = [
        cfg.data_dir / VAD_MODEL,
        *voice_files(
            cfg.data_dir,
            cfg.audio.synth_voice,
            bluetts=cfg.audio.bluetts,
            pockettts=cfg.audio.pockettts,
        ),
    ]
    local = cfg.strata.mode == "local"
    return [
        config_check,
        key_check,
        *wake_checks,
        *((f.is_file(), _say("file", path=f), FETCH_MODELS) for f in files),
        *rvc_checks(cfg.audio),
        *_whisper_model(cfg),
        *(_model_url(cfg) if local else []),
        *(_model_checks(cfg) if local else []),
        *(_coding_checks(cfg) if local else []),
        _workspace_check(cfg),
        *tool_checks,
        *sing_checks,
        *_source_checks(cfg),
        *_azure_checks(cfg),
        *_lock_checks(cfg),
    ], [*wake_notes, *tool_notes, *sing_notes]


def _key_check(cfg: config.Config) -> tuple[bool, str, str]:
    """The check of the model server's key, and why its file is refused, if it is."""
    fix = _say("setup" if cfg.strata.mode == "local" else f"setup_{cfg.strata.mode}")
    try:
        return bool(services.read_key(cfg)), _say("key"), fix
    except PermissionError as exc:  # setup refuses that file, too
        return False, _say("key_refused", why=exc), _say("key_refused_fix")
    except OSError, ValueError:
        return False, _say("key"), fix


def strata_status(cfg: config.Config) -> str | None:
    """Read Strata's state without generating tokens or loading its model."""
    if cfg.strata.mode != "local":
        probe = probe_strata(cfg)
        return (probe.state or "unknown") if probe.reachable else None
    try:
        key = read_api_key(strata_key_file())
    except OSError, ValueError:  # one that others can read is refused: the key's own check tells
        return None
    return strata_client(cfg).status() if key else None


def waited_status(cfg: config.Config, *, wait: bool) -> str | None:
    """`strata_status`, after the server had time to start when it should `wait`."""
    return update.wait_for(lambda: strata_status(cfg)) if wait else strata_status(cfg)


def _split_model_check(cfg: config.Config) -> tuple[bool, str, str]:
    """The reachability, model name and latency of a Strata that runs on another machine."""
    probe = probe_strata(cfg)
    if cfg.strata.mode == "remote":
        return (
            probe.reachable and probe.state != "failed",
            probe.report(cfg.model.model),
            _remote_fix(cfg),
        )
    return (
        probe.reachable and probe.state != "failed",
        probe.report(services.model_name(cfg), "Strata backend"),
        _say("backend_fix"),
    )


def far_server_check(cfg: config.Config, *, wait: bool) -> tuple[bool, str, str]:
    """`_split_model_check`, after the server had time to start when it should `wait`."""
    if wait:
        update.wait_for(lambda: strata_status(cfg))
    return _split_model_check(cfg)


def _remote_fix(cfg: config.Config) -> str:
    """Say what to try when the remote model server does not answer."""
    fix = _say("remote_fix")
    parts = urlsplit(cfg.strata.url)
    if parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return fix
    return _say("tunnel_fix", fix=fix, port=parts.port or 80)


def print_checks(checks: Sequence[tuple[bool, str, str]]) -> int:
    """Print the checks and return their failure count."""
    for ok, what, fix in checks:
        print(cliout.check(_printable(what), _printable(fix), ok=ok))
    return sum(not ok for ok, _, _ in checks)


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """What `jarvisctl doctor` found: its checks, its notes, and how many releases it verified."""

    checks: list[tuple[bool, str, str]]
    notes: list[str]
    verified: list[str]  # "name: release, sha256 verified", one per file it matched

    @classmethod
    def of(
        cls, checks: list[tuple[bool, str, str]], notes: list[str], verified: list[str]
    ) -> DoctorReport:
        """Return the report as it may be shown (`_printable`)."""
        return cls(
            [(ok, _printable(what), _printable(fix)) for ok, what, fix in checks],
            [_printable(note) for note in notes],
            [_printable(line) for line in verified],
        )

    @property
    def failed(self) -> int:
        """How many checks failed."""
        return sum(not ok for ok, _, _ in self.checks)

    @property
    def summary(self) -> str:
        """The closing line: how many checks ran and which failed."""
        return cliout.summary(self.checks, extra=len(self.verified))


def _t3_notes(cfg: config.Config) -> list[str]:
    """Say how to add Jarvis to T3 Code when it is set up here, recommend it when it is not.

    With `push_to_t3` on and T3 Code's program missing, the problem is said instead of the
    recommendation (it already says to install T3 Code), as the owner has asked for the pushes.
    """
    pusher = t3push.T3Push(cfg.acp.t3_command, cfg.acp.t3_provider, enabled=cfg.acp.push_to_t3)
    missing = pusher.missing_problem()
    has_home = t3push.t3_home().is_dir()
    notes: list[str] = []
    if has_home:
        program = shutil.which("jarvisctl") or "jarvisctl"
        notes.append(_say("t3_here", program=program))
    elif not t3push.installed(cfg.acp.t3_command) and not missing:
        notes.append(_say("t3_missing"))
    if missing:
        notes.append(f"note {missing}")
    if cfg.acp.push_to_t3 and has_home and (problem := pusher.provider_problem()):
        notes.append(f"note {problem}")
    return notes


def persona_notes(persona: config.PersonaConfig) -> list[str]:
    """Notes on `[persona]`: an old `tone`, still read as one more trait (ADR 0034)."""
    if not persona.tone:
        return []
    return [_say("tone")]


def _remote_notes(cfg: config.Config, *, no_service: bool) -> list[str]:
    """Notes for a client whose model runs on another machine."""
    notes: list[str] = []
    if cfg.strata.plain_lan():
        notes.append(_say("in_clear"))
    if not no_service and unit_state(STRATA_UNIT) in {"active", "activating"}:
        notes.append(_say("server_left", unit=STRATA_UNIT))
    return notes


def _write_migrated(cfg: config.Config) -> None:
    """Write a config file from an older release at this one's schema, once the update is ready.

    The last step of an update: the version that ran before reads only its own schema, so the file
    is written only when nothing is left to roll back. A failure leaves the old file, which this
    version reads as well.
    """
    try:
        if config.pending_migration() is not None:
            config.save(cfg, base=cfg)
    except (config.ConfigError, OSError, TimeoutError) as exc:
        print(f"jarvis: the config file stays as it was: {exc}", file=sys.stderr)


def _migration_notes() -> list[str]:
    """Say what the next save or update writes into a config file from an older release."""
    try:
        done = config.pending_migration()
    except config.ConfigError:
        return []  # loading said so already
    if done is None:
        return []
    kept = config.backup_file(paths.config_file(), done.found)
    return [
        _say("schema", found=done.found, newest=config.SCHEMA_VERSION, kept=kept),
        *(_say("migration", note=note) for note in done.notes),
    ]


def _update_notes(cfg: config.Config) -> list[str]:
    """Say what is newer online, of Jarvis and Strata and of the enabled plugins."""
    return [
        *update.doctor_notes(cfg, launch_for_update),
        *pluginsync.doctor_notes(cfg, launch_for_plugins),
    ]


type _Checks = tuple[list[tuple[bool, str, str]], list[str]]  # what is checked, and what to note


def own_program_check() -> _Checks:
    """Say whether `jarvisctl` starts the Rust program behind it, and why it never does."""
    environment = Path(sys.prefix).resolve()
    path = environment.parent / "host-rs" / "target" / "release" / CTL
    what = _say("program_ctl")
    if path.exists():
        why, fix = hostprogram.never_started(environment)
        if why:
            return [(False, _say("program_wrong", what=what, why=why), fix)], []
    protocol: int = _KNOWS["programs"][CTL]
    return _program_check(what, path, hostprogram.problem(path, CTL, protocol))


def web_program_check(cfg: config.Config) -> _Checks:
    """Say whether the program that is to hold Jarvis Web's address can (ADR 0070), if one is."""
    if cfg.webchat.server != "rust":
        return [], []
    from jarvis_host.webchat import front  # ruff: ignore[import-outside-top-level] - loads the web server, which no other check needs

    path = front.program(cfg.webchat)
    return _program_check(_say("program_web"), path, front.problem(path))


def engine_program_check(cfg: config.Config) -> _Checks:
    """Say whether the Rust engine can answer Jarvis Web's requests (ADR 0073)."""
    from jarvis_host import enginelink  # ruff: ignore[import-outside-top-level] - as above

    path = enginelink.program(cfg.webchat.engine_program)
    why = enginelink.problem(path)
    return _program_check(_say("program_web_engine"), path, why, needed="program_needed")


def agent_program_check(cfg: config.Config) -> _Checks:
    """Say whether the Rust engine can answer the owner's requests (ADR 0071)."""
    if cfg.agent.engine != "rust":
        return [], []

    from jarvis_host import enginelink  # ruff: ignore[import-outside-top-level] - as above

    path = enginelink.program(cfg.agent.engine_program)
    why = enginelink.problem(path)
    return _program_check(_say("program_engine"), path, why, needed="program_needed")


def tools_program_check(cfg: config.Config) -> _Checks:
    """Say whether the program that is to run some of the tools can (ADR 0072), if one is."""
    which = [name for key, name in _KNOWS["tools_of"] if getattr(cfg.tools, key) == "rust"]
    if not which:
        return [], []
    path = toolprogram.chosen(cfg.tools)
    names = " and ".join(filter(None, (", ".join(which[:-1]), which[-1])))
    what = _say("program_tools", names=names)
    return _program_check(what, path, toolprogram.problem(path))


def gate_program_check(cfg: config.Config) -> _Checks:
    """Say whether the program that decides about tool calls can (ADR 0086), if one is to."""
    if cfg.tools.gate != "rust":
        return [], []
    path = toolprogram.chosen(cfg.tools)
    why = toolprogram.problem(path)
    return _program_check(_say("program_gate"), path, why, needed="program_refuses")


def web_filter_notes(cfg: config.Config) -> list[str]:
    """Say which web filter is off, and when none can judge (ADR 0079)."""
    from jarvis_host.webchat import filterswitch  # ruff: ignore[import-outside-top-level] - as above

    notes = [_say("filter_off", name=name) for name in filterswitch.off()]
    if why := toolprogram.problem(toolprogram.chosen(cfg.tools)):
        notes.append(_say("filter_none", why=why))
    return notes


def _program_check(what: str, path: Path, why: str, *, needed: str = "") -> _Checks:
    """Fail for a program that is there and cannot be used. Without one Python does the work.

    One that is `needed` has nothing in its place, so it fails without the program as well, with the
    sentence of that name.
    """
    if not needed and not path.exists():
        return [], [_say("program_absent", what=what, why=why)]
    if not why:
        return [(True, what, "")], []
    checkouts = hostprogram.checkouts_of(path)
    folder = (*checkouts, hostprogram.CHECKOUT)[0] / "host-rs"
    manifest, target = (shlex.quote(str(folder / name)) for name in ("Cargo.toml", "target"))
    fix = _say("program_fix", manifest=manifest, target=target)
    if not checkouts:
        fix = _say("program_fix_place", fix=fix, path=path)
    is_damaged = path.is_file() and not hostprogram.is_whole(path)
    if is_damaged and checkouts:
        installer = shlex.quote(str(checkouts[0] / "install.sh"))
        fix = _say("program_damaged_fix", installer=installer)
    said = needed or "program_wrong"
    if is_damaged and path.name == CTL:
        said = "program_stopped"
    return [(False, _say(said, what=what, why=why), fix)], []


def doctor_report(args: argparse.Namespace) -> DoctorReport:
    """Run every check `jarvisctl doctor` runs; print nothing."""
    cfg = load_config()
    checks, notes = essential_checks(cfg)
    checks.append(privacy.doctor_check())
    programs = (
        own_program_check(),
        agent_program_check(cfg),
        web_program_check(cfg),
        engine_program_check(cfg),
        tools_program_check(cfg),
        gate_program_check(cfg),
    )
    checks.extend(check for found, _ in programs for check in found)
    notes.extend(note for _, noted in programs for note in noted)
    notes.extend(web_filter_notes(cfg))
    if cfg.strata.mode != "backend":
        # Not among the essential ones: no update mends a server that is off, so none is undone.
        speech, off = speech_server_check(cfg, essential=args.essential)
        checks.extend(speech)
        notes.extend(off)
        checks.extend(speech_process_checks(cfg, no_service=args.no_service))
    notes.extend(_migration_notes())
    if cfg.strata.mode == "backend":
        return _backend_report(
            cfg, checks, wait=args.wait, no_service=args.no_service, quick=args.quick
        )
    if cfg.spotify.client_id:
        login = spotify_login(cfg)
        if not login[0] and args.essential:
            notes.append(_say("spotify_note", what=login[1], fix=login[2]))
        else:
            checks.append(login)
        notes.extend(_spotify_scope_notes(cfg))
    else:
        notes.append(_say("spotify_off"))
    if not args.no_service:
        if cfg.strata.mode == "remote":
            checks.append(far_server_check(cfg, wait=args.wait))
        else:
            state = waited_status(cfg, wait=args.wait)
            checks.append(
                (
                    state is not None and state != "failed",
                    _say("server", state=(state or _say("server_gone"))[:STATE_CHARS]),
                    _say("server_fix"),
                )
            )
    # Gigabytes read and a look online: too much for a check that runs every minute.
    release_lines, unreadable = ([], []) if args.quick else _release_lines(cfg)
    checks.extend(unreadable)
    if cfg.strata.mode == "local":
        ram_checks, ram_notes = _ram_report(cfg, essential=args.essential)
        checks.extend(ram_checks)
        notes.extend(
            [
                *ram_notes,
                *_memlock_notes(cfg),
                *_greedy_notes(cfg),
                *effort_notes(cfg),
                _cache_note(cfg),
            ]
        )
    else:
        notes.extend(_remote_notes(cfg, no_service=args.no_service))
    notes.extend([*_t3_notes(cfg), *skills.doctor_notes()])
    notes.extend([] if args.quick else _update_notes(cfg))
    notes.extend(persona_notes(cfg.persona))
    verified = [line.removeprefix("ok").strip() for line in release_lines if line.startswith("ok ")]
    notes.extend(line for line in release_lines if not line.startswith("ok "))
    return DoctorReport.of(checks, notes, verified)


def _backend_report(
    cfg: config.Config,
    checks: list[tuple[bool, str, str]],
    *,
    wait: bool,
    no_service: bool,
    quick: bool,
) -> DoctorReport:
    """The doctor on a backend-only machine: its unit, key, model files, server and update."""
    if not no_service:
        checks.append(far_server_check(cfg, wait=wait))
    notes = [PLAIN_BACKEND] if cfg.strata.serves_beyond_loopback() else []
    ram_checks, ram_notes = _ram_report(cfg, essential=False)
    # `jarvisctl update --apply` updates it
    update_notes = [] if quick else update.strata_notes(cfg, launch_for_update)
    return DoctorReport.of(
        [*checks, *ram_checks], [*notes, *ram_notes, *_memlock_notes(cfg), *update_notes], []
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    """Print one line per check with its fix, then the notes; never loads the model."""
    report = doctor_report(args)
    print_checks(report.checks)
    for line in report.verified:
        print(cliout.check(line, ok=True))
    for line in report.notes:
        print(cliout.note(line))
    print(report.summary)
    return int(bool(report.failed))


FETCH_MODELS = _say("fetch_models")  # the fix for a missing model


def launch_for_update(  # ruff: ignore[too-many-parameters] - the launcher's own keyword options
    args: tuple[str, ...],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str],
    show: bool,
    abort_when: Callable[[], bool] | None = None,
    started_by: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Start one program `jarvisctl update` needs (git, uv, systemctl, the updated Jarvis).

    `started_by` is the program with its arguments that starts it, if another one does.

    Raises:
        FileNotFoundError: it is not there.
        update.UpdateError: it ran past `timeout` or `abort_when` said yes, and it was stopped.
    """
    if started_by and shutil.which(args[0], path=env.get("PATH")) is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), args[0])
    name = Path(args[0]).name
    args = (*started_by, *args)
    if abort_when is not None:
        return _launch_watched(name, args, cwd=cwd, timeout=timeout, env=env, abort_when=abort_when)
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            check=False,
            capture_output=not show,
            text=True,
            errors="replace",  # a file's name need not be text
            env=dict(env),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{name} ran past {timeout:g} s and was stopped"
        raise update.UpdateError(msg) from exc


def launch_for_plugins(  # ruff: ignore[too-many-parameters] - the launcher's own keyword options
    args: tuple[str, ...],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str],
    show: bool,
    abort_when: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Start Git for a repository of strangers, as `launch_for_update` does.

    It ends when Jarvis ends, however that does, and has a limit of memory.
    """
    return launch_for_update(
        args,
        cwd=cwd,
        timeout=timeout,
        env=env,
        show=show,
        abort_when=abort_when,
        started_by=plugingit.STARTED_BY,
    )


MOST_OUTPUT: Final = 16 * 2**20  # bytes that a watched program may say
TO_ASK_S: Final = 0.5  # how often it is asked whether that program is to be stopped


def _launch_watched(  # ruff: ignore[too-many-parameters] - the launcher's own options
    name: str,
    args: tuple[str, ...],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str],
    abort_when: Callable[[], bool],
) -> subprocess.CompletedProcess[str]:
    r"""Run a program, asking `abort_when` twice a second and stopping it once it says yes.

    Its lines end with `\n`, or with `\r\n`, which is read as that. A `\r` alone stays.

    Raises:
        update.UpdateError: it ran past `timeout` or `abort_when` said yes, and it was stopped.
        update.EndlessError: it said more than `MOST_OUTPUT` bytes, and it was stopped.
    """
    deadline = time.monotonic() + timeout
    too_slow = f"{name} ran past {timeout:g} s and was stopped"
    said = out, err = bytearray(), bytearray()
    with (
        subprocess.Popen(
            args,
            cwd=cwd,
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        ) as proc,
        selectors.DefaultSelector() as pipes,
    ):
        for pipe, kept in zip((proc.stdout, proc.stderr), said, strict=True):
            if pipe is not None:
                pipes.register(pipe, selectors.EVENT_READ, kept)
        asked = time.monotonic()
        while pipes.get_map():
            for key, _ in pipes.select(TO_ASK_S):
                some = os.read(key.fd, 65536)
                key.data.extend(some)
                if not some:
                    pipes.unregister(key.fileobj)
            if max(map(len, said)) > MOST_OUTPUT:
                proc.kill()
                msg = f"{name} said too much and was stopped"
                raise update.EndlessError(msg, _text(out))
            if time.monotonic() - asked >= TO_ASK_S:
                asked = time.monotonic()
                _stop_if(proc, f"{name} was stopped", needed=abort_when())
            _stop_if(proc, too_slow, needed=time.monotonic() > deadline)
        try:
            code = proc.wait(max(deadline - time.monotonic(), 1))
        except subprocess.TimeoutExpired:
            proc.kill()
            raise update.UpdateError(too_slow) from None
    return subprocess.CompletedProcess(args, code, _text(out), _text(err))


def _stop_if(proc: subprocess.Popen[bytes], why: str, *, needed: bool) -> None:
    if needed:
        proc.kill()
        raise update.UpdateError(why)


def _text(said: bytearray) -> str:
    return said.decode(errors="replace").replace("\r\n", "\n")


def _write_service_files(cfg: config.Config) -> None:
    """Write the units and the Strata profile as this version of Jarvis makes them."""
    match cfg.strata.mode:
        case "remote":
            services.write_voice_unit()
        case "backend":
            services.write_strata_profile(cfg)
            services.write_strata_unit(cfg, services.key_file(cfg))
        case _:
            served, _profile = write_mode_profiles(cfg)
            services.write_units(served, paths.strata_key_file(), pinned_bytes(cfg.audio))


def _enable_speech(cfg: config.Config) -> int:
    """Have the voice service and the web chat bring the speech process up; it starts nothing.

    Every version writes the unit, so that one from before it was always used gets it, too.
    """
    units, failed = speech_unit(cfg)
    try:
        if installed.read() is not None:
            installed.record(units=tuple(units))
    except (installed.RecordError, OSError) as exc:
        print(f"jarvis: {services.said('record_unwritten', why=exc)}", file=sys.stderr)
    return failed


def finish_update() -> int:
    """Run one phase of an update in the checkout's newly synced environment."""
    host_paths.activate()  # it runs as `python -c`, not through `jarvisctl`
    cfg = load_config()
    match sys.argv[1]:
        case "health":
            return _finish_health(cfg)
        case "programs":
            return _finish_programs(cfg, quiet="--quiet" in sys.argv[2:])
        case "ready":
            return _finish_ready(cfg)
        case _:
            return 2


def _finish_ready(cfg: config.Config) -> int:
    """Wait for the services the update started."""
    if "strata" in sys.argv[2:]:
        state = update.wait_for(lambda: strata_status(cfg))
        if state is None or state == "failed":
            print(f"jarvis: model server is {state or 'unreachable'}", file=sys.stderr)
            return 1
    if "voice" in sys.argv[2:]:
        reply = update.wait_for(lambda: control.send("status", timeout=1))
        if not reply or not reply.get("ok"):
            print("jarvis: voice service did not open its control socket", file=sys.stderr)
            return 1
    _write_migrated(cfg)
    return 0


def _finish_programs(cfg: config.Config, *, quiet: bool, hurry: bool = False) -> int:
    """See that the Rust programs of this checkout are there."""
    audit = AuditLog(paths.audit_file(), privacy=cfg.privacy)
    found = update.finish_host_programs(
        Path.cwd(), launch_for_update, audit, quiet=quiet, hurry=hurry
    )
    return int(not found)


def _finish_health(cfg: config.Config) -> int:
    """Load what the services load, write their files and run the essential checks."""
    # A stopped service would load its code only on its next start.
    for name in (
        "cli.entry",
        "voice.loop",
        "speechproc.server",
        "webchat.server",
        "webchat.toolhost",
    ):
        import_module(f"jarvis_host.{name}")
    _write_service_files(cfg)
    checks, _notes = essential_checks(cfg)
    if print_checks([check for check in checks if not check[0]]) or _enable_speech(cfg):
        return 1
    # An update has them ready by now, but not one that a Jarvis from before ADR 0077 makes. It goes
    # back when this check fails, so the programs are switched only once nothing else can fail it.
    if code := _finish_programs(cfg, quiet=True, hurry=True):
        return code
    if hostprogram.outdated(Path.cwd()):  # Cargo builds them once the services run (`programs`)
        return 0
    # An engine the settings name by its path is not brought by an update. When it is one for
    # another protocol, this version would start and answer nothing.
    checks, _notes = agent_program_check(cfg)
    if cfg.webchat.engine_program:
        checks = [*checks, *engine_program_check(cfg)[0]]
    return int(bool(print_checks([check for check in checks if not check[0]])))


def _wake_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the checks on the wake word files that are on, and notes for the rest.

    Jarvis listens with the models it finds, so only having none fails; a phrase that is on but
    not trained yet is a note. A file that is there but does not load, as the runtime would load
    it, fails too, and so does a note for each `wake_thresholds` name that is not on.
    """
    from jarvis_host.audio import wake_load_errors  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    files = wake_files(cfg)
    folder = cfg.data_dir / WAKE_DIR
    found = [path for path in files if path.is_file()]
    names = ", ".join(path.stem for path in found)
    check = (
        bool(found),
        _say("wake", names=names) if found else _say("wake_none", folder=folder),
        FETCH_MODELS,
    )
    checks: list[tuple[bool, str, str]] = [check]
    if found:
        checks.extend(
            (False, _say("wake_broken", name=path.stem, why=reason), _say("wake_broken_fix"))
            for path, reason in wake_load_errors(found).items()
        )
    notes = [
        _say("wake_untrained", name=path.stem, path=path) for path in files if path not in found
    ]
    notes.extend(
        _say("wake_threshold", name=name)
        for name in cfg.audio.wake_thresholds
        if name not in cfg.audio.wake_words
    )
    return checks, notes


def _source_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the check that a configured `audio.source` is a microphone PipeWire lists.

    A recorder is not pinned to its source, so PipeWire may move it to the default microphone
    instead of failing; the check is what tells a mistyped name from a working one. With no
    source set, the default microphone is used and there is nothing to check.
    """
    from jarvis_host.audio import pw_dump, source_found  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    source = cfg.audio.source
    if not source:
        return []
    graph = pw_dump()
    if not graph:  # a running PipeWire always lists its own nodes
        return [
            (
                False,
                _say("source_unknown", source=source),
                _say("source_unknown_fix"),
            )
        ]
    found = source_found(graph, source)
    return [
        (
            found,
            _say("source" if found else "source_missing", source=source),
            _say("source_fix"),
        )
    ]


def _lock_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the check that the lock screen can be asked about, when Jarvis must not listen there.

    With `audio.listen_when_locked` off, a lock state that cannot be read keeps Jarvis deaf.
    """
    from jarvis_host.audio import lock_state  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if cfg.audio.listen_when_locked:
        return []
    state = lock_state()
    shown = "unknown" if state is None else ("locked" if state else "unlocked")
    return [(state is not None, _say("lock", state=shown), _say("lock_fix"))]


def _azure_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the checks for the Azure wake word when `audio.wake_engine` is "azure".

    The last one runs the helper itself, with no network, to try the model as Jarvis would.
    """
    from jarvis_host.audio import azure_env, azure_wake_command  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if cfg.audio.wake_engine != "azure":
        return []
    model, python = azure_files(cfg)
    have_model = bool(cfg.audio.azure_keyword_model) and model.is_file()
    checks = [
        (
            have_model,
            _say("azure_model", model=cfg.audio.azure_keyword_model or _say("azure_unset")),
            _say("azure_model_fix"),
        ),
        (
            python.is_file(),
            _say("azure_python", path=python),
            _say("azure_python_fix"),
        ),
    ]
    if not (have_model and python.is_file()):
        return checks
    try:
        done = subprocess.run(
            azure_wake_command(python, model, check=True),
            capture_output=True,
            text=True,
            env=azure_env(),
            timeout=AZURE_CHECK_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = str(exc)
    else:
        reason = "" if done.returncode == 0 else (done.stderr.strip().splitlines() or ["?"])[0]
    checks.append(
        (
            not reason,
            _say("azure_loads", why=f" ({reason[:160]})" if reason else ""),
            _say("azure_loads_fix"),
        )
    )
    return checks

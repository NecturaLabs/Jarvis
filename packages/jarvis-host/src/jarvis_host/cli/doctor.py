"""`jarvisctl doctor`'s checks, and what `jarvisctl update` starts and ends with."""

import contextlib
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jarvis import (
    cliout,
    config,
    contract,
    efforts,
    paths,
)
from jarvis.audit import AuditLog
from jarvis.paths import spotify_token_file, strata_key_file
from jarvis.secretfile import read_api_key
from jarvis_host import (
    control,
    hostprogram,
    models,
    modes,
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
from jarvis_host.cli.setup import PLAIN_BACKEND, write_mode_profiles
from jarvis_host.cli.units import unit_state
from jarvis_host.pc.workspace import workspace_path, workspace_problem
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT
from jarvis_host.spotify.auth import TokenStore, scopes
from jarvis_host.web import browser

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping, Sequence


AZURE_CHECK_S = 30.0


def _workspace_check(cfg: config.Config) -> tuple[bool, str, str]:
    """The doctor's check of Jarvis's workspace: a folder of the owner's alone, or not made yet."""
    folder = workspace_path(cfg.files, Path.home())
    problem = workspace_problem(folder, create=False)
    if problem:
        return (
            False,
            f"workspace {folder} {problem}",
            "fix the folder, or set files.workspace to another one",
        )
    if not folder.is_dir():
        return True, f"workspace {folder} (made when Jarvis starts)", ""
    return True, f"workspace {folder}", ""


def _model_files(cfg: config.Config) -> list[tuple[str, Path]]:
    """Return the (role, file) pairs the doctor can check against a known release."""
    from jarvis_host.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        BLUETTS_PREFIX,
        KOKORO_PREFIX,
        POCKETTTS_PREFIX,
        voice_files,
    )
    from jarvis_host.sing.engines import singer_files  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as above

    found = [*(("wake", path) for path in wake_files(cfg)), ("vad", cfg.data_dir / VAD_MODEL)]
    if cfg.audio.synth_voice.startswith(KOKORO_PREFIX):
        model, voices = voice_files(cfg.data_dir, cfg.audio.synth_voice)
        found += [("kokoro-model", model), ("kokoro-voices", voices)]
    elif cfg.audio.synth_voice.startswith(BLUETTS_PREFIX):
        base = cfg.data_dir / "voices" / "bluetts"
        found += [
            ("bluetts-duration", base / "duration_predictor_style.onnx"),
            ("bluetts-text-encoder", base / "text_encoder.onnx"),
            ("bluetts-flow", base / "vector_estimator.int8.onnx"),
            ("bluetts-vocoder", base / "vocoder.onnx"),
            ("bluetts-renikud", base / "renikud_int8.onnx"),
        ]
    elif cfg.audio.synth_voice.startswith(POCKETTTS_PREFIX):
        base = cfg.data_dir / "voices" / "pockettts"
        found += [
            ("pockettts-text-cond", base / "text_conditioner.onnx"),
            ("pockettts-flow-main", base / "flow_lm_main_int8.onnx"),
            ("pockettts-flow-net", base / "flow_lm_flow.onnx"),
            ("pockettts-mimi-decoder", base / "mimi_decoder.onnx"),
            ("pockettts-mimi-encoder", base / "mimi_encoder.onnx"),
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
                (False, f"read {path} ({exc.strerror or exc})", "check its permissions")
            )
            continue
        known = verdict.known
        if known is None:
            lines.append(f"note {path.name}: not a known release (sha256 {verdict.digest})")
        else:
            release = f"{known.project} {known.version} ({known.licence})"
            lines.append(f"{'ok':4} {path.name}: {release}, sha256 verified")
    return lines, failures


def _model_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the checks that the files Strata loads are there (and its run config usable)."""
    try:
        run = services.read_run_config(cfg)
    except services.StrataSetupError as exc:
        return [(False, f"Strata run config {cfg.strata.run_config}", str(exc))]
    others = [f for f in services.missing_files(run) if Path(f) != run.model]
    checks = [
        (run.model.is_file(), f"model {run.model}", "mount its drive"),
        (
            not others,
            f"files the run config names{': ' + ', '.join(others) + ' missing' if others else ''}",
            "run `strata launch` for the model again, then jarvisctl setup",
        ),
    ]
    if services.learns_experts(cfg, run):
        learned = services.expert_profile_file(cfg)
        usable = learned.is_file() and learned.stat().st_size > 0
        checks.append((usable, f"expert profile {learned}", "run jarvisctl setup"))
    if (
        cfg.strata.mode == "local"
        and services.fills_the_card(run)
        and not cfg.strata.vram_reserve_mib
    ):
        checks.append(
            (False, "VRAM left for games", "set strata.vram_reserve_mib (docs/models.md)")
        )
    return checks


def _coding_checks(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the model checks for coding mode's own run config, when one is set."""
    if cfg.strata.coding_run_config == Path():
        return []
    try:
        services.strata_profile(modes.effective(cfg, "coding"))
    except config.ConfigError as exc:
        usable = [(False, "coding mode: a profile the model server can run", str(exc))]
    else:
        usable = []
    checks = _model_checks(modes.effective(cfg, "coding"))
    fixed = "jarvisctl setup --coding-run-config <its strata-<model>.json>"
    return [
        *(
            (ok, f"coding mode: {what}", fix.replace("jarvisctl setup", fixed))
            for ok, what, fix in checks
        ),
        *usable,
    ]


def speech_server_check(cfg: config.Config) -> list[tuple[bool, str, str]]:
    """Return the check that the owner's speech server answers, when one is set."""
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - loads numpy, which most commands never need

    server = speech_server(cfg.audio.speech_server)
    if server is None:
        return []
    fix = "start it there (docs/speech-server.md); until then Jarvis can't turn speech into text"
    return [(server.answers(), f"speech server {cfg.audio.speech_server}", fix)]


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
        fix = "download it, or point audio.transcribe_model at the model file"
        return [(Path(name).is_file(), f"speech model {name}", fix)]
    if audio.transcribe_engine not in {"", "whisper"} or not name:
        return []
    fix = "download it with `voxtype setup model`"
    installed = None if name.startswith("/") else audio_module.installed_models("whisper")
    if installed is not None:
        found = name in installed
        said = "installed" if found else "not installed"
        return [(found, f"speech model {name} (Voxtype reports it {said})", fix)]
    model = speech_model_file(audio)
    return [(model is not None and model.is_file(), f"speech model {model}", fix)]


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
            f"model.base_url {url} is not on Strata's port {cfg.strata.port}",
            "remove model.base_url from the config, or set it to Strata's port",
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
    note = (
        f"note Spotify login lacks {', '.join(missing)}: run `jarvisctl spotify-login` once to "
        "allow what needs them"
    )
    return [note]


def _tool_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the checks for the programs Jarvis runs, and notes for the optional ones."""
    needed = ["pw-record", "pw-play", "wpctl", "voxtype"]
    if cfg.audio.listen_to_pc or not cfg.audio.follow_up_over_audio:
        needed.append(
            "pw-dump"
        )  # who is playing: PC audio's source, and follow-ups shut over audio
    checks = [(shutil.which(t) is not None, f"tool {t}", f"install {t}") for t in needed]
    notes: list[str] = []
    if not shutil.which("playerctl"):
        notes.append(
            "note tool playerctl missing: other media players can't be paused or skipped "
            "(`pacman -S playerctl`)"
        )
    for tool, package, said in (
        ("grim", "grim", "screenshots can't be taken"),
        ("wl-copy", "wl-clipboard", "screenshots can't be copied to the clipboard"),
    ):
        if not shutil.which(tool):
            notes.append(f"note tool {tool} missing: {said} (`pacman -S {package}`)")
    if cfg.chat.browser or cfg.agent.browser:  # the headless browser is part of Jarvis
        program = shutil.which(browser.PROGRAM) is not None
        checks.append(
            (
                program,
                f"tool {browser.PROGRAM}",
                "install it as the README's Set up says (install.sh)",
            )
        )
        if program:
            checks.append(
                (
                    browser.chrome_found(Path.home()),
                    f"Chrome for {browser.PROGRAM}",
                    f"run `{browser.PROGRAM} install` (it downloads one into your home folder)",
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
    what = f"memory for the model ({verdict.summary})"
    if essential and verdict.short:
        return [], [
            f"note {what}: close a game or other heavy program, or set strata.allow_low_ram"
        ]
    fix = "close a game or other heavy program, or set strata.allow_low_ram = true"
    return [(not verdict.short, what, fix)], []


def _memlock_notes(cfg: config.Config) -> list[str]:
    """Note that the model cannot be locked in RAM when the user manager's limit keeps it out."""
    limit = _user_memlock_limit()
    if limit in {"", "infinity"}:
        return []
    for each, where in ((cfg, ""), (modes.effective(cfg, "coding"), " in coding mode")):
        if not each.strata.keep_in_ram:
            continue
        if limit.isdigit() and int(limit) >= _model_bytes(each):
            continue  # the whole model fits under the limit
        note = (
            f"note the model can't be locked in RAM{where}: your user services may lock {limit} "
            "bytes at most (it still stays out of swap); see "
            "docs/configuration.md#keeping-the-model-in-ram to raise it"
        )
        return [note]
    return []


def _cache_note(cfg: config.Config) -> str:
    """Say how much RAM, how many slots and which prompts Strata may park between requests."""
    s = cfg.strata
    budget = (
        f"{s.conversation_cache_mib} MiB (strata.conversation_cache_mib)"
        if s.conversation_cache_mib
        else "the run config's or Strata's own budget (strata.conversation_cache_mib = 0)"
    )
    slots = (
        f"{s.conversation_cache_slots} slots (strata.conversation_cache_slots)"
        if s.conversation_cache_slots
        else "Strata's own slots"
    )
    shortest = (
        f", prompts of {s.conversation_cache_min_tokens}+ tokens "
        "(strata.conversation_cache_min_tokens)"
        if s.conversation_cache_min_tokens
        else ""
    )
    return f"note conversation cache: {budget}, {slots}{shortest}"


# Strata 0.2.22 (Control 0.1.69) samples a request that names no sampling as its model card says,
# also on an engine that drafts with MTP (its #7070); 0.2.20 and 0.2.21 decoded it greedily.
_CONTROL_SAMPLES_MTP = (0, 1, 69)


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
        name = "the normal mode" if mode == "normal" else "coding mode"
        notes.append(
            f"warning: {name} is decoded greedily: its run config {run.path} drafts with MTP and "
            f'{key} is "model", so Strata uses none of the model card\'s sampling; set {key} to '
            "the temperature the model's card gives (or a `sampling` block in the run config)"
        )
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
        sent = list(routing.table().values())
        where = "the normal mode" if mode == "normal" else "coding mode"
        notes.append(
            f"thinking efforts: the model of {where} takes {', '.join(routing.words)}; "
            f"Jarvis's low, medium and high run as its {sent[0]}, {sent[1]} and {sent[2]}"
        )
    return notes


def speech_process_checks(cfg: config.Config, *, no_service: bool) -> list[tuple[bool, str, str]]:
    """Return the checks on the speech process, which runs while the voice service or the web does.

    Not essential ones, like the speech server's: without it Jarvis still hears and acts.
    """
    if not cfg.audio.speech_process:
        return []
    unit = services.unit_dir() / SPEECH_UNIT
    checks = [(unit.is_file(), f"speech unit {unit}", "run jarvisctl setup")]
    if not no_service and unit_state(JARVIS_UNIT) == "active":
        from jarvis_host.speechproc.client import SpeechClient  # ruff: ignore[import-outside-top-level] - only when it is used

        client = SpeechClient(cfg, "tool")
        with contextlib.closing(client):
            fix = f"systemctl --user restart {SPEECH_UNIT}, then jarvisctl logs"
            checks.append((client.ready(), "speech process", fix))
    return checks


def essential_checks(cfg: config.Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return the local checks shared by doctor and the update health check."""
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis_host.rvc import doctor_checks as rvc_checks  # ruff: ignore[import-outside-top-level] - loads NumPy, as above
    from jarvis_host.sing.engines import doctor_checks  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as above

    config_check = (
        paths.config_file().is_file(),
        f"config {paths.config_file()}",
        "run jarvisctl setup",
    )
    key_check = (_has_key(cfg), "Strata API key", _setup_fix(cfg))
    if cfg.strata.mode == "backend":  # only the model service lives here: check just that
        unit = services.unit_dir() / STRATA_UNIT
        unit_check = (unit.is_file(), f"backend unit {unit}", "run jarvisctl setup --backend")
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
        *((f.is_file(), f"file {f}", FETCH_MODELS) for f in files),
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


def _has_key(cfg: config.Config) -> bool:
    try:
        return bool(services.read_key(cfg))
    except OSError, ValueError:
        return False


def _setup_fix(cfg: config.Config) -> str:
    return {
        "local": "run jarvisctl setup",
        "remote": "run jarvisctl setup --remote <url>",
        "backend": "run jarvisctl setup --backend",
    }[cfg.strata.mode]


def strata_status(cfg: config.Config) -> str | None:
    """Read Strata's state without generating tokens or loading its model."""
    if cfg.strata.mode != "local":
        probe = probe_strata(cfg)
        return (probe.state or "unknown") if probe.reachable else None
    return strata_client(cfg).status() if read_api_key(strata_key_file()) else None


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
        "check the key, then run jarvisctl start on the backend",
    )


def _remote_fix(cfg: config.Config) -> str:
    """Say what to try when the remote model server does not answer."""
    fix = "check the backend, tunnel or TLS settings and the key from jarvisctl setup --remote"
    parts = urlsplit(cfg.strata.url)
    if parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return fix
    return (
        f"{fix}. An SSH tunnel ends at a reboot or logout; start it again with `ssh -fNT -o "
        f"ExitOnForwardFailure=yes -L 127.0.0.1:{parts.port or 80}:<backend listen address>:"
        "<backend port> -- <ssh-target>` (jarvisctl setup --backend on the backend prints it)"
    )


def print_checks(checks: Sequence[tuple[bool, str, str]]) -> int:
    """Print the checks and return their failure count."""
    for ok, what, fix in checks:
        print(cliout.check(what, fix, ok=ok))
    return sum(not ok for ok, _, _ in checks)


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """What `jarvisctl doctor` found: its checks, its notes, and how many releases it verified."""

    checks: list[tuple[bool, str, str]]
    notes: list[str]
    verified: list[str]  # "name: release, sha256 verified", one per file it matched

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
        where = "Settings, Providers, Add provider"
        head = (
            "note T3 Code is set up here: to talk to Jarvis in it, add a Local ACP command"
            f" ({where})"
        )
        notes.append(
            f"{head} with the executable {program} and the argument acp; "
            "it lists the normal and coding modes as models"
        )
    elif not t3push.installed(cfg.acp.t3_command) and not missing:
        notes.append(
            "note T3 Code is not installed here: it lets you type to Jarvis from T3 Code, in its "
            "normal and coding modes, from another device too (https://github.com/pingdotgg/t3code)"
        )
    if missing:
        notes.append(f"note {missing}")
    if cfg.acp.push_to_t3 and has_home and (problem := pusher.provider_problem()):
        notes.append(f"note {problem}")
    return notes


def persona_notes(persona: config.PersonaConfig) -> list[str]:
    """Notes on `[persona]`: an old `tone`, still read as one more trait (ADR 0034)."""
    if not persona.tone:
        return []
    note = (
        "note [persona] tone is the old setting: it is read as one more trait for now; move it "
        "into traits in your config"
    )
    return [note]


def _remote_notes(cfg: config.Config, *, no_service: bool) -> list[str]:
    """Notes for a client whose model runs on another machine."""
    notes: list[str] = []
    if cfg.strata.plain_lan():
        notes.append("warning: unencrypted HTTP sends the model's key and requests in cleartext")
    if not no_service and unit_state(STRATA_UNIT) in {"active", "activating"}:
        notes.append(
            f"note {STRATA_UNIT} still runs on this PC and holds RAM and VRAM this remote client "
            f"does not use; free them with: systemctl --user disable --now {STRATA_UNIT}"
        )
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
        (
            f"note config file is at schema {done.found}, this release reads "
            f"{config.SCHEMA_VERSION}: jarvisctl update or the next settings save writes it "
            f"(the old file is kept as {kept})"
        ),
        *(f"note config migration: {note}" for note in done.notes),
    ]


def _update_notes(cfg: config.Config) -> list[str]:
    """Say what is newer online, of Jarvis and Strata and of the enabled plugins."""
    return [
        *update.doctor_notes(cfg, launch_for_update),
        *pluginsync.doctor_notes(cfg, launch_for_update),
    ]


type _Checks = tuple[list[tuple[bool, str, str]], list[str]]  # what is checked, and what to note


def web_program_check(cfg: config.Config) -> _Checks:
    """Say whether the program that is to hold Jarvis Web's address can (ADR 0070), if one is."""
    if cfg.webchat.server != "rust":
        return [], []
    from jarvis_host.webchat import front  # ruff: ignore[import-outside-top-level] - loads the web server, which no other check needs

    path = front.program(cfg.webchat)
    return _program_check("Jarvis Web's Rust program", path, front.problem(path))


def engine_program_check(cfg: config.Config) -> _Checks:
    """Say whom the Rust engine answers in Jarvis Web, and whether it can (ADR 0073)."""
    listed = len(cfg.webchat.engine_accounts)
    if cfg.webchat.engine != "rust" and not listed:
        return [], []

    from jarvis_host import enginelink  # ruff: ignore[import-outside-top-level] - as above

    who = "all accounts" if cfg.webchat.engine == "rust" else f"{listed} of the accounts"
    if cfg.webchat.engine == "rust" and listed:
        who = f"all accounts but {listed}"
    path = enginelink.program(cfg.webchat.engine_program)
    what = f"the Rust engine for {who} in Jarvis Web"
    return _program_check(what, path, enginelink.problem(path))


def agent_program_check(cfg: config.Config) -> _Checks:
    """Say whether the Rust engine can answer the owner's requests (ADR 0071)."""
    if cfg.agent.engine != "rust":
        return [], []

    from jarvis_host import enginelink  # ruff: ignore[import-outside-top-level] - as above

    path = enginelink.program(cfg.agent.engine_program)
    why = enginelink.problem(path)
    return _program_check("the Rust engine for your requests", path, why, needed=True)


def tools_program_check(cfg: config.Config) -> _Checks:
    """Say whether the program that is to run some of the tools can (ADR 0072), if one is."""
    chosen = {
        "web tools": cfg.tools.web,
        "Spotify": cfg.tools.spotify,
        "videos": cfg.tools.media,
        "files": cfg.tools.pc,
        "windows and programs": cfg.tools.desktop,
        "long-term memory": cfg.tools.memory,
        "commands": cfg.tools.commands,
        "artifacts": cfg.tools.artifacts,
    }
    which = [name for name, side in chosen.items() if side == "rust"]
    if not which:
        return [], []
    path = toolprogram.chosen(cfg.tools)
    names = " and ".join(filter(None, (", ".join(which[:-1]), which[-1])))
    what = f"the Rust program for {names}"
    return _program_check(what, path, toolprogram.problem(path))


def web_filter_notes(cfg: config.Config) -> list[str]:
    """Say which web filter is off, and when none can judge (ADR 0079)."""
    from jarvis_host.webchat import filterswitch  # ruff: ignore[import-outside-top-level] - as above

    notes = [
        f"note the web filter {name} is off: jarvisctl webchat filter {name} on turns it on"
        for name in filterswitch.off()
    ]
    if why := toolprogram.problem(toolprogram.chosen(cfg.tools)):
        notes.append(f"note the web filters: {why}, so only owners have the web in Jarvis Web")
    return notes


def _program_check(what: str, path: Path, why: str, *, needed: bool = False) -> _Checks:
    """Fail for a program that is there and cannot be used. Without one Python does the work.

    One that is `needed` has nothing in its place, so it fails without the program as well.
    """
    if not needed and not path.exists():
        return [], [f"note {what}: {why}, so Python does this"]
    if not why:
        return [(True, what, "")], []
    checkouts = hostprogram.checkouts_of(path)
    folder = (*checkouts, hostprogram.CHECKOUT)[0] / "host-rs"
    fix = (
        "run jarvisctl update --apply. To build it yourself, "
        f"run cargo build --release --locked --manifest-path {folder / 'Cargo.toml'} "
        f"--target-dir {folder / 'target'}"
    )
    if not checkouts:
        fix += f" and put the new program at {path}"
    then = "so Jarvis answers none of them" if needed else "so Python does this"
    return [(False, f"{what}: {why}, {then}", fix)], []


def doctor_report(args: argparse.Namespace) -> DoctorReport:
    """Run every check `jarvisctl doctor` runs; print nothing."""
    cfg = load_config()
    checks, notes = essential_checks(cfg)
    checks.append(privacy.doctor_check())
    programs = (
        agent_program_check(cfg),
        web_program_check(cfg),
        engine_program_check(cfg),
        tools_program_check(cfg),
    )
    checks.extend(check for found, _ in programs for check in found)
    notes.extend(note for _, noted in programs for note in noted)
    notes.extend(web_filter_notes(cfg))
    if cfg.strata.mode != "backend":
        # Not among the essential ones: no update mends a server that is off, so none is undone.
        checks.extend(speech_server_check(cfg))
        checks.extend(speech_process_checks(cfg, no_service=args.no_service))
    notes.extend(_migration_notes())
    if cfg.strata.mode == "backend":
        return _backend_report(
            cfg, checks, wait=args.wait, no_service=args.no_service, quick=args.quick
        )
    if cfg.spotify.client_id:
        login = spotify_login(cfg)
        if not login[0] and args.essential:
            notes.append(f"note {login[1]}: {login[2]}")
        else:
            checks.append(login)
        notes.extend(_spotify_scope_notes(cfg))
    else:
        notes.append(
            "note Spotify is off; set a client ID and run jarvisctl spotify-login to connect it"
        )
    if not args.no_service:
        if cfg.strata.mode == "remote":
            if args.wait:
                update.wait_for(lambda: strata_status(cfg))
            checks.append(_split_model_check(cfg))
        else:
            state = update.wait_for(lambda: strata_status(cfg)) if args.wait else strata_status(cfg)
            checks.append(
                (
                    state is not None and state != "failed",
                    f"Strata server ({state or 'unreachable'})",
                    "jarvisctl start (it clears a start limit first)",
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
    return DoctorReport(checks, notes, verified)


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
        if wait:
            update.wait_for(lambda: strata_status(cfg))
        checks.append(_split_model_check(cfg))
    notes = [PLAIN_BACKEND] if cfg.strata.serves_beyond_loopback() else []
    ram_checks, ram_notes = _ram_report(cfg, essential=False)
    # `jarvisctl update --apply` updates it
    update_notes = [] if quick else update.strata_notes(cfg, launch_for_update)
    return DoctorReport(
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


FETCH_MODELS = "uv run tools/get_models.py (or see docs/models.md)"  # the fix for a missing model


def launch_for_update(  # ruff: ignore[too-many-parameters] - the launcher's own keyword options
    args: tuple[str, ...],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str],
    show: bool,
    abort_when: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Start one program `jarvisctl update` needs (git, uv, systemctl, the updated Jarvis).

    Raises:
        update.UpdateError: it ran past `timeout` or `abort_when` said yes, and it was stopped.
    """
    if abort_when is not None:
        return _launch_watched(args, cwd=cwd, timeout=timeout, env=env, abort_when=abort_when)
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            check=False,
            capture_output=not show,
            text=True,
            env=dict(env),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{Path(args[0]).name} ran past {timeout:g} s and was stopped"
        raise update.UpdateError(msg) from exc


def _launch_watched(
    args: tuple[str, ...],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str],
    abort_when: Callable[[], bool],
) -> subprocess.CompletedProcess[str]:
    """Run a program, asking `abort_when` twice a second and stopping it once it says yes.

    Raises:
        update.UpdateError: it ran past `timeout` or `abort_when` said yes, and it was stopped.
    """
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        args,
        cwd=cwd,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
            except subprocess.TimeoutExpired:
                reason = "was stopped" if abort_when() else ""
                if not reason and time.monotonic() > deadline:
                    reason = f"ran past {timeout:g} s and was stopped"
                if reason:
                    proc.kill()
                    proc.communicate()
                    msg = f"{Path(args[0]).name} {reason}"
                    raise update.UpdateError(msg) from None
            else:
                return subprocess.CompletedProcess(args, proc.returncode, out, err)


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
    if (services.unit_dir() / SPEECH_UNIT).is_file():
        services.write_speech_unit()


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
        "webchat.worker",
    ):
        import_module(f"jarvis_host.{name}")
    _write_service_files(cfg)
    checks, _notes = essential_checks(cfg)
    if print_checks([check for check in checks if not check[0]]):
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
        f"wake word files ({names})" if found else f"wake word files: none found in {folder}",
        FETCH_MODELS,
    )
    checks: list[tuple[bool, str, str]] = [check]
    if found:
        checks.extend(
            (False, f"wake word {path.stem} does not load: {reason}", "see docs/models.md")
            for path, reason in wake_load_errors(found).items()
        )
    notes = [
        f"note: wake word {path.stem} is on but has no file {path}; train it (docs/models.md) "
        "or drop it with `jarvisctl wake --words`"
        for path in files
        if path not in found
    ]
    notes.extend(
        f"note: wake_thresholds names {name}, which is not in wake_words, so it does nothing; "
        "check the spelling or turn it on with `jarvisctl wake --words`"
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
                f"audio.source {source} not checked: PipeWire's graph (pw-dump) could not be read",
                "check that PipeWire runs: `systemctl --user status pipewire`",
            )
        ]
    found = source_found(graph, source)
    return [
        (
            found,
            f"audio.source {source}" + ("" if found else " matches no microphone in pw-dump"),
            "list microphones with `pw-dump | grep node.name`, or clear audio.source",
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
    fix = "run Jarvis in the Omarchy session, or turn audio.listen_when_locked on"
    return [(state is not None, f"lock screen state ({shown})", fix)]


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
            f"Azure keyword model {cfg.audio.azure_keyword_model or '(not set)'}",
            "jarvisctl wake azure --model <file>.table",
        ),
        (
            python.is_file(),
            f"Azure wake Python {python}",
            "create it as docs/configuration.md says (Azure wake word)",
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
            "the Azure model loads in its helper, with no network"
            + (f" ({reason[:160]})" if reason else ""),
            (
                "a namespace needs user.max_user_namespaces above 0; a rejected model needs "
                "a fresh download from Speech Studio"
            ),
        )
    )
    return checks

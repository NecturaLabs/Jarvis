"""`jarvisctl start`, `stop`, `restart` and `logs`, and the bar shown while the model loads."""

import contextlib
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, cast

from jarvis import cliout, config, logread, paths
from jarvis.paths import strata_key_file
from jarvis_host import loadbar, logview, modes, ramguard, services, unfinished
from jarvis_host.cli.common import load_config, strata_client
from jarvis_host.cli.units import RUNNING, SYSTEMCTL_QUERY_S, reset_failed, systemctl, unit_state
from jarvis_host.services import (
    JARVIS_UNIT,
    SPEECH_UNIT,
    STRATA_UNIT,
    parse_systemd_time,
    said,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Generator, Iterator

    from jarvis.model import StrataModel


@contextlib.contextmanager
def _strata_journal() -> Generator[Iterator[str]]:
    """Yield the model server's new lines: its journal and its engine's own log, merged.

    The engine writes its counted steps (the experts copied, layer by layer) only to its log.
    Both readers stop when the block ends.
    """
    commands = (
        ["journalctl", "--user", "-u", STRATA_UNIT, "-o", "cat", "-f", "-n", "0"],
        ["tail", "-F", "-n", "0", str(paths.strata_log_file())],
    )
    readers = [
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
        )
        for command in commands
    ]
    lines: queue.Queue[str] = queue.Queue()

    def pump(reader: subprocess.Popen[str]) -> None:
        for line in reader.stdout or ():
            lines.put(line)

    for reader in readers:
        threading.Thread(
            target=pump, args=(reader,), name="jarvis-strata-lines", daemon=True
        ).start()

    def merged() -> Iterator[str]:
        while any(reader.poll() is None for reader in readers) or not lines.empty():
            try:
                yield lines.get(timeout=0.5)
            except queue.Empty:
                continue

    try:
        yield merged()
    finally:
        for reader in readers:
            reader.terminate()
            try:
                reader.wait(timeout=2)
            except subprocess.TimeoutExpired:
                reader.kill()
                reader.wait()
            if reader.stdout is not None:
                reader.stdout.close()


def load_bar(mode: modes.Mode) -> loadbar.LoadBar:
    """Return the progress line for loading `mode`'s model, measured by the last such load."""
    return loadbar.LoadBar(modes.read_state().load_s.get(mode), _strata_journal)


def _no_room(cfg: config.Config, where: str) -> bool:
    """Print why the model server must not load its model now, and return True when it must not.

    The memory the running server holds counts as free: a restart gives it back first. A load
    that would leave less than `strata.min_free_ram_mib` is refused, as the unit's own check
    refuses it too; `strata.allow_low_ram` lets it through.
    """
    why = ramguard.reload_reason(modes.effective(cfg, modes.current()), where)
    if why:
        print(f"jarvis: {why}", file=sys.stderr)
    return bool(why)


def _not_started(cfg: config.Config, where: str) -> bool:
    """Say so and return True when `systemctl` reported a start and the model server is not running.

    A unit whose condition fails is skipped without failing, so `systemctl start` says 0 with the
    server stopped: the memory check of its unit, a model file that is not there. When the load
    would not fit now, that reason is printed, as for a refusal up front.
    """
    if unit_state(STRATA_UNIT) in RUNNING:
        return False
    print(f"jarvis: {said('server_not_started')}", file=sys.stderr)
    _no_room(cfg, where)
    return True


def cmd_start(_args: argparse.Namespace) -> int:
    """Start both services, unless loading the model would take the memory a program needs."""
    cfg = load_config()
    if cfg.strata.mode != "local":
        return _split_lifecycle("start", cfg)
    if unit_state(STRATA_UNIT) not in RUNNING and _no_room(cfg, "start"):
        print("jarvis: nothing was started", file=sys.stderr)
        return 1
    reset_failed(STRATA_UNIT, JARVIS_UNIT)
    code = systemctl("start", STRATA_UNIT, JARVIS_UNIT)
    if not code and sys.stderr.isatty():  # where the progress line is drawn
        _wait_for_model(cfg)
    print(f"jarvis: {unit_state(JARVIS_UNIT)}, model server: {unit_state(STRATA_UNIT)}")
    return code or int(_not_started(cfg, "start"))


START_WAIT_S = 600.0  # the longest `jarvisctl start` shows the model's load before it stops waiting
START_POLL_S = 1.0


def _wait_for_model(cfg: config.Config) -> None:
    """Show the model's load on the terminal until it is loaded or the server stops.

    Ctrl+C ends only the wait: the model goes on loading in the background.
    """
    mode = modes.current()
    server = strata_client(modes.effective(cfg, mode))
    try:
        with load_bar(mode):
            loaded = _wait_until_loaded(server, time.monotonic() + START_WAIT_S)
    except KeyboardInterrupt:
        print(f"jarvis: {said('wait_ended')}")
        return
    if not loaded:
        print(f"jarvis: {said('still_loading')}")


def _wait_until_loaded(server: StrataModel, deadline: float) -> bool:
    """Wait until the model is loaded or no load can come; return False when time ran out."""
    while time.monotonic() < deadline:
        # Only the voice service asks the server to load: with either stopped, no load comes.
        stopped = {unit_state(STRATA_UNIT), unit_state(JARVIS_UNIT)} - RUNNING
        if stopped or server.status() == "loaded":
            return True
        time.sleep(START_POLL_S)
    return False


def cmd_stop(_args: argparse.Namespace) -> int:
    """Stop the voice service, then the model server (which frees the model)."""
    try:
        unfinished.turned_off()
    except OSError as exc:
        print(f"jarvis: {said('may_start_again', why=exc)}", file=sys.stderr)
    if paths.profile() == paths.SANDBOX:  # the model server is live's too (ADR 0043)
        code = systemctl("stop", JARVIS_UNIT)
        print(f"jarvis: {said('server_shared', state=unit_state(JARVIS_UNIT))}")
        return code
    cfg = load_config()
    if cfg.strata.mode != "local":
        return _split_lifecycle("stop", cfg)
    code = systemctl("stop", JARVIS_UNIT, STRATA_UNIT)
    print(f"jarvis: {unit_state(JARVIS_UNIT)}, model server: {unit_state(STRATA_UNIT)}")
    return code


def _split_lifecycle(action: str, cfg: config.Config) -> int:
    remote = cfg.strata.mode == "remote"
    unit = JARVIS_UNIT if remote else STRATA_UNIT
    loads = not remote and (action == "restart" or unit_state(unit) not in RUNNING)
    if action != "stop":
        if loads and _no_room(cfg, action):
            print("jarvis: nothing was changed", file=sys.stderr)
            return 1
        try:
            if _prepare_split_unit(cfg, action):
                return 1
        except modes.ModeLockedError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return 1
        except config.ConfigError, OSError, ValueError:
            print(f"jarvis: {said('unit_not_prepared', unit=unit)}", file=sys.stderr)
            return 1
        reset_failed(unit)
    code = _restart_voice() if remote and action == "restart" else systemctl(action, unit)
    label = "jarvis" if remote else "Strata backend"
    print(f"{label}: {unit_state(unit)}")
    return code or int(action != "stop" and not remote and _not_started(cfg, action))


def _prepare_split_unit(cfg: config.Config, action: str) -> int:
    if cfg.strata.mode == "remote":
        voice = services.unit_dir() / JARVIS_UNIT
        if voice.is_file() and STRATA_UNIT in voice.read_text(encoding="utf-8"):
            services.write_voice_unit()
    elif action == "restart":
        with modes.locked():
            services.write_strata_profile(cfg)
            services.write_strata_unit(cfg, services.key_file(cfg))
    else:
        return 0
    return systemctl("daemon-reload")


def _started_at(unit: str) -> float | None:
    """Return when `unit` last became active (Unix time, to the microsecond), or None if stopped.

    Whole seconds are not enough: `jarvisctl setup` writes Strata's files and starts it within the
    same second, and those files must not count as newer than the server.
    """
    show = ["show", unit, "-p", "ActiveEnterTimestamp", "--timestamp=us+utc", "--value"]
    try:
        done = subprocess.run(
            ["systemctl", "--user", *show],
            capture_output=True,
            text=True,
            check=False,
            timeout=SYSTEMCTL_QUERY_S,
        )
    except subprocess.TimeoutExpired:
        return None
    if unit_state(unit) != "active":
        return None
    return parse_systemd_time(done.stdout)


def _refresh_strata() -> None:
    """Write Strata's profile and unit from the config, so a setting changed there reaches it.

    Files that already hold the same text keep their time, so an unchanged Strata is not
    restarted. Only `jarvisctl setup` writes the voice unit, which names the profile Jarvis
    runs from, and before setup has written Strata's unit nothing is written. A config that
    cannot be read or built, or a file that cannot be written, is said and Jarvis restarts anyway.
    """
    try:
        cfg = config.load()
        if (
            cfg.strata.mode != "local"
            or cfg.strata.run_config == Path()
            or not (services.unit_dir() / STRATA_UNIT).is_file()
        ):
            return
        served = modes.effective(cfg, modes.current())
        services.write_strata_profile(served)
        services.write_strata_unit(served, strata_key_file())
    except (config.ConfigError, OSError) as exc:
        print(f"jarvis: {said('settings_left', why=exc)}")
        return
    systemctl("daemon-reload")


def _restart_voice() -> int:
    """Restart the voice service, and the speech process it uses when that runs."""
    reset_failed(JARVIS_UNIT)
    if (services.unit_dir() / SPEECH_UNIT).is_file():
        systemctl("try-restart", SPEECH_UNIT)
    return systemctl("restart", JARVIS_UNIT)


def cmd_restart(_args: argparse.Namespace) -> int:
    """Restart the voice service; restart Strata too when its settings changed since it started.

    Strata's profile and unit are written from the config first. A running Strata is otherwise
    left alone, so the model stays loaded. No switch of modes is made meanwhile, and while no
    request is being answered none begins until Strata is back. The restart is the owner's own,
    so it is made even when a request is being answered (in a chat window, say): it says that
    it cut one, and requests are not held off then. It is also made when the modes' lock cannot
    be opened, which is said, but not while another process holds that lock.
    """
    if paths.profile() == paths.SANDBOX:  # the sandbox's settings never reach the shared server
        return _restart_voice()
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"jarvis: {said('settings_left', why=exc)}")
        return _restart_voice()
    if cfg.strata.mode != "local":
        return _split_lifecycle("restart", cfg)
    reset_failed(STRATA_UNIT, JARVIS_UNIT)
    server = _restart_server(cfg)
    if server is None:
        return 1
    code, changed, cut = server
    code = code or _restart_voice()
    print(f"jarvis: {unit_state(JARVIS_UNIT)}" + (", model server restarted" if changed else ""))
    if cut:
        print(f"jarvis: {said('request_cut')}")
    return code


def _restart_server(cfg: config.Config) -> tuple[int, bool, bool] | None:
    """Restart Strata if its files are newer than it, else make sure that it runs.

    Return the exit code, whether it was restarted and whether that cut off a request, or None when
    the voice service is not to be restarted either.
    """
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(modes.locked())
            free = held.enter_context(modes.nobody_answering())
        except modes.ModeLockedError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return None
        except OSError as exc:
            print(f"jarvis: {said('without_lock', why=exc.strerror or exc)}")
            free = True
        _refresh_strata()
        started = _started_at(STRATA_UNIT)
        changed = started is not None and services.strata_changed_since(started)
        if (started is None or changed) and _no_room(cfg, "restart"):
            print("jarvis: nothing was restarted", file=sys.stderr)
            return None
        code = systemctl("restart" if changed else "start", STRATA_UNIT)
        if not code and _not_started(cfg, "restart"):
            print(f"jarvis: {said('voice_not_restarted')}", file=sys.stderr)
            return None
    return code, changed, changed and not free


def reads_log_files(args: argparse.Namespace) -> bool:
    """Say whether `logs` reads the log files: with `--files`, or any option that filters them.

    The bare `jarvisctl` overview, which has none of these options, follows the journal.
    """
    options = ("files", "follow", "since", "level", "request", "account", "program", "limit")
    given = (getattr(args, name, None) for name in options)
    return any(value is not None and value is not False for value in given)


def _read_log_files(args: argparse.Namespace) -> int:
    """Print the records of the JSON log files that match the options; `--agent` keeps them too."""
    query = logread.LogQuery(
        since=args.since,
        level=logging.getLevelNamesMapping()[(args.level or "debug").upper()],
        request=args.request,
        account=args.account,
        process=args.program,
        limit=logread.DEFAULT_LOG_RECORDS if args.limit is None else args.limit,
    )
    if args.follow:
        return _follow_log_files(query)
    records = logread.read(paths.logs_dir(), query)
    args.log_records = records
    if not records:
        print("no log records match")
    for record in records:
        print(logread.render(record))
    return 0


def _follow_log_files(query: logread.LogQuery) -> int:
    """Print the records that match, then each new one, until Ctrl+C or a closed pipe."""
    try:
        for record in logread.follow(paths.logs_dir(), query):
            print(logread.render(record), flush=True)
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        leave_closed_pipe()
    return 0


def leave_closed_pipe() -> None:
    """Python would try to flush the closed pipe again on exit."""
    with Path(os.devnull).open("wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())


def cmd_logs(args: argparse.Namespace) -> int:
    """Follow the local services' journals, or read the JSON log files when an option asks to."""
    if reads_log_files(args):
        return _read_log_files(args)
    cfg = load_config()
    units = {
        "local": ["-u", JARVIS_UNIT, "-u", STRATA_UNIT],
        "remote": ["-u", JARVIS_UNIT],
        "backend": ["-u", STRATA_UNIT],
    }[cfg.strata.mode]
    if cfg.audio.speech_process:
        units += ["-u", SPEECH_UNIT]
    cmd = [
        "journalctl",
        "--user",
        *units,
        "-f",
        "-n",
        "30",
        "-o",
        "json",
        f"--output-fields={logview.FIELDS}",
        "--all",
        "--no-pager",
        "--quiet",
    ]
    try:
        return _follow_journal(cmd)
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        leave_closed_pipe()
        return 0
    except OSError as exc:
        print(f"jarvis: could not read the journal: {exc}", file=sys.stderr)
        return 1


def _follow_journal(cmd: list[str]) -> int:
    view = logview.LogView(colour=cliout.colour())
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, encoding="utf-8") as journal:
        stream = cast("TextIO", journal.stdout)
        try:
            for entry in stream:
                line = view.format(entry)
                if line is not None:
                    print(line, flush=True)
            return journal.wait()
        finally:
            if journal.poll() is None:
                journal.terminate()

"""`jarvisctl setup` and `jarvisctl spotify-login`: the config, the Strata profile and the units."""

import contextlib
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import termios
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from pydantic import ValidationError

from jarvis import addresses, config, paths
from jarvis.model import tls_context
from jarvis.paths import spotify_token_file, strata_key_file
from jarvis.secretfile import MAX_KEY_INPUT, ensure_api_key, read_private, remote_key_input
from jarvis_host import installed, modes, services, update
from jarvis_host.choices import TRAIT_SEPARATOR
from jarvis_host.cli.common import load_config, pinned_bytes
from jarvis_host.cli.units import SYSTEMCTL_S, systemctl, unit_state
from jarvis_host.pc.workspace import workspace_path, workspace_problem
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT, said
from jarvis_host.spotify.auth import SpotifyAuthError, login, redirect_uri, scopes

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Generator


def _traits_of(text: str) -> tuple[str, ...]:
    return tuple(part for part in (part.strip() for part in text.split(TRAIT_SEPARATOR)) if part)


def setup_persona(args: argparse.Namespace, current: config.PersonaConfig) -> config.PersonaConfig:
    """Return `[persona]` with the flags given set; the rest stays as it is.

    Raises:
        ConfigError: a value is refused; the message names the key and the limit.
    """
    given: dict[str, object] = {
        key: value
        for key, value in {
            "name": args.name,
            "personality": args.personality,
            "traits": None if args.traits is None else _traits_of(args.traits),
            "address": args.address,
        }.items()
        if value is not None
    }
    try:
        return config.PersonaConfig.model_validate(current.model_dump() | given)
    except ValidationError as exc:
        msg = str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
        raise config.ConfigError(msg) from exc


KEY_INPUT_LIMIT = 4096
_TTY = Path("/dev/tty")


def _whole(path: Path) -> Path:
    """Return a path given to the command as it is from every folder; an empty one unsets it.

    Raises:
        ConfigError: it starts with `~name`, and there is no such user.
    """
    if path == Path():
        return path
    try:
        parts = path.expanduser().absolute().parts
    except RuntimeError as exc:
        raise config.ConfigError(said("setup_no_user", path=path)) from exc
    # What `..` leaves depends on the links before it, so those are followed; no others are.
    ups = [at for at, part in enumerate(parts, 1) if part == ".."]
    at = ups[-1] if ups else 0
    return Path(*parts[:at]).resolve().joinpath(*parts[at:]) if at else Path(*parts)


def _setup_mode(args: argparse.Namespace, current: config.StrataConfig) -> str:
    if args.remote is not None:
        return "remote"
    if args.backend:
        return "backend"
    return "local" if args.local else current.mode


def _setup_role(args: argparse.Namespace, current: config.Config) -> dict[str, object]:
    mode = _setup_mode(args, current.strata)
    if mode != "backend" and (args.listen is not None or args.ssh_target is not None):
        raise config.ConfigError(said("setup_backend_only"))
    if mode != "remote" and (args.tls_ca is not None or args.allow_plain_http):
        raise config.ConfigError(said("setup_remote_only"))
    updates: dict[str, object] = {"mode": mode}
    if mode != "remote":
        updates |= {
            "url": "",
            "tls_ca": Path(),
            "allow_plain_http": False,
            "remote_pictures": False,
        }
    if mode != "backend":
        updates["listen"] = "127.0.0.1"
    if args.listen is not None:
        updates["listen"] = args.listen
    if mode == "remote":
        updates.update(_remote_setup_settings(args, current.strata))
    return updates


def _remote_setup_settings(
    args: argparse.Namespace, current: config.StrataConfig
) -> dict[str, object]:
    updates: dict[str, object] = {}
    if args.remote is not None:
        updates["url"] = args.remote
        if args.remote != current.url:
            updates |= {"tls_ca": Path(), "allow_plain_http": False}
    if args.tls_ca is not None:
        updates["tls_ca"] = _whole(args.tls_ca)
    if args.allow_plain_http:
        updates["allow_plain_http"] = True
    return updates


def cmd_setup(args: argparse.Namespace) -> int:
    """Write the config, key and units for the selected role."""
    current = load_config()
    if args.has_run_config:
        return int(current.strata.mode == "local" and current.strata.run_config == Path())
    try:
        role = _setup_role(args, current)
        persona = setup_persona(args, current.persona)
        strata_updates: dict[str, object] = {
            key: _whole(path)
            for key, path in {
                "home": args.strata_home,
                "components_parent": args.strata_components_parent,
                "run_config": args.run_config,
                "coding_run_config": args.coding_run_config,
            }.items()
            if path is not None
        }
        data_dir = current.data_dir if args.data_dir is None else _whole(args.data_dir)
    except config.ConfigError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    if data_dir == Path():
        data_dir = paths.default_data_dir()
    spotify = current.spotify.model_copy(
        update={"client_id": args.spotify_client_id} if args.spotify_client_id is not None else {}
    )
    if args.strata_vram_reserve_mib is not None:
        strata_updates["vram_reserve_mib"] = args.strata_vram_reserve_mib
    audio = current.audio.model_copy(update={"source": args.mic} if args.mic is not None else {})
    updated = current.model_copy(
        update={
            "spotify": spotify,
            "strata": current.strata.model_copy(update=strata_updates | role),
            "audio": audio,
            "persona": persona,
            "model": current.model.model_copy(update={"base_url": ""})
            if role["mode"] != "local"
            else current.model,
            "update": current.update.model_copy(update={"branch": args.update_branch})
            if args.update_branch is not None
            else current.update,
            "data_dir": data_dir,
        }
    )
    try:
        updated = config.Config.model_validate(updated.model_dump())
    except ValueError as exc:
        print(f"jarvis: {said('setup_refused', why=exc)}", file=sys.stderr)
        return 2
    setups = {"local": _setup_local, "backend": _setup_backend, "remote": _setup_remote}
    try:
        return setups[updated.strata.mode](args, updated, current)
    except config.ConfigError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    except OSError, ValueError:  # a link, say, or a file that others can read
        print(f"jarvis: {said('setup_files')}", file=sys.stderr)
        return 2


def _check_setup_files(args: argparse.Namespace, updated: config.Config) -> None:
    """Render what a local setup writes, so nothing is saved that it cannot write.

    A `ConfigError` from any of them says why `updated` cannot be served.
    """
    for mode in modes.MODES:  # the other mode's profile too: the switch writes it later
        services.strata_profile(modes.effective(updated, mode))
    services.due_expert_seed(modes.effective(updated, modes.current()))
    if args.coding_run_config is not None:
        services.due_expert_seed(modes.effective(updated, "coding"))
    services.strata_unit(modes.effective(updated, modes.current()), strata_key_file())
    services.jarvis_unit()
    services.speech_unit()
    services.require_ours(STRATA_UNIT, JARVIS_UNIT)
    _own_speech_unit(updated)


def _own_speech_unit(cfg: config.Config) -> None:
    """Refuse when the speech process's unit is wanted and somebody else wrote one."""
    if cfg.audio.speech_process:
        services.require_ours(SPEECH_UNIT)


def _setup_local(args: argparse.Namespace, updated: config.Config, current: config.Config) -> int:
    if updated.strata.run_config != Path():
        # A run config that cannot be served is refused before anything is saved.
        _check_setup_files(args, updated)
    ensure_api_key(strata_key_file())
    config.save(updated, base=current)
    _setup_workspace(updated)
    if updated.strata.run_config == Path():
        _record_setup(updated, args)
        print(f"config: {paths.config_file()}")
        print(said("setup_next"))
        return 2 if args.enable else 0
    with modes.locked():  # not in the middle of a switch of modes, which writes them too
        served, profile = write_mode_profiles(updated)
        units = services.write_units(served, strata_key_file(), pinned_bytes(updated.audio))
    speech, failed = speech_unit(updated)
    _record_setup(updated, args, STRATA_UNIT, JARVIS_UNIT, *speech)
    print(f"config: {paths.config_file()}\nstrata profile: {profile}")
    print("units: " + ", ".join(str(u) for u in (*units, *speech.values())))
    result = _setup_units(STRATA_UNIT, JARVIS_UNIT, *speech, enable=args.enable) or failed
    _setup_spotify(updated, failed=result)
    return result


def write_mode_profiles(cfg: config.Config) -> tuple[config.Config, Path]:
    """Write the Strata profile for the mode Jarvis is in; return that mode's config and the file.

    The other mode's learned expert profile is started too, so the doctor finds it ready before
    the first switch. When it cannot be, this says why and goes on.
    """
    current = modes.current()
    served = modes.effective(cfg, current)  # a setup in coding mode keeps it
    profile = services.write_strata_profile(served)
    for mode in modes.MODES:
        if mode != current:
            _seed_other_mode(cfg, mode)
    return served, profile


def _seed_other_mode(cfg: config.Config, mode: modes.Mode) -> None:
    try:
        services.seed_expert_profile(modes.effective(cfg, mode))
    except config.ConfigError as exc:
        print(f"jarvis: {said('setup_other_mode', mode=mode, why=exc)}", file=sys.stderr)


def _setup_workspace(cfg: config.Config) -> None:
    """Make Jarvis's workspace folder if it is missing, and say if it cannot be used."""
    folder = workspace_path(cfg.files, Path.home())
    problem = workspace_problem(folder, create=True)
    if problem:
        unusable = said("workspace_unusable", folder=folder, why=problem)
        print(f"jarvis: {unusable}", file=sys.stderr)
    else:
        print(f"workspace: {folder}")


def _record_setup(cfg: config.Config, args: argparse.Namespace, *units: str) -> None:
    """Add what this setup made to the install record, which `jarvisctl uninstall` removes.

    That is the units it wrote, the update timer when automatic updates are on, and from the
    installer its environment and `jarvisctl` link. A model folder that is not there is made, and
    not recorded: nothing removes it.
    """
    if not cfg.data_dir.exists():
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
    if cfg.update.auto and (services.unit_dir() / update.TIMER).is_file():
        units = (*units, update.TIMER, update.JOB)
    venv, link = _installer_files() if args.from_installer else (None, None)
    try:
        installed.record(units=units, venv=venv, link=link)
    except OSError as exc:
        print(f"jarvis: {said('record_unwritten', why=exc)}", file=sys.stderr)


def _installer_files() -> tuple[Path | None, Path | None]:
    """Return the environment the installer synced and the `jarvisctl` link to it, made if missing.

    A file of another's at the link's place is left as it is, and said.
    """
    venv = Path(sys.prefix)
    if venv.name != ".venv" or not (venv / "pyvenv.cfg").is_file():
        print(f"jarvis: {said('no_installer_files', venv=venv)}")
        return None, None
    link, target = installed.link_file(), venv / "bin" / "jarvisctl"
    if not link.is_symlink() and not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    real_place = installed.real_place
    if link.is_symlink() and real_place(link.parent / link.readlink()) == real_place(target):
        print(f"command: {link}")
        return venv, link
    print(f"jarvis: {said('not_our_link', link=link, command=target)}")
    return venv, None


def speech_unit(cfg: config.Config) -> tuple[dict[str, Path], int]:
    """Write the speech process's unit when the setting is on, else take it away.

    It is enabled at once, which starts nothing by itself: the voice service and the web chat's
    bring it up. Return the unit by name when it is wanted, and 1 when systemd did not do its part,
    which is said. A unit that could not be stopped keeps its file and its place in the record, and
    one that somebody else wrote is left alone.
    """
    path = services.unit_dir() / SPEECH_UNIT
    if cfg.audio.speech_process:
        services.write_speech_unit()
        return {SPEECH_UNIT: path}, _told_systemd("enable", "enable", SPEECH_UNIT)
    if path.is_file() and services.is_ours(SPEECH_UNIT):
        if _told_systemd("stop", "disable", "--now", SPEECH_UNIT):
            return {}, 1
        path.unlink(missing_ok=True)
        try:
            installed.drop_units(SPEECH_UNIT)
        except OSError as exc:
            print(f"jarvis: {said('record_not_updated', why=exc)}", file=sys.stderr)
        print(said("speech_gone"))
    return {}, 0


def _told_systemd(what: str, *args: str) -> int:
    """Run `systemctl` for the speech process; return 1, having said so, when it fails."""
    try:
        code = systemctl(*args)
    except OSError as exc:
        print(f"jarvis: {said('no_systemctl', why=exc)}", file=sys.stderr)
        code = 1
    if code:
        print(f"jarvis: {said('setup_unit', what=what, unit=SPEECH_UNIT)}", file=sys.stderr)
    return min(code, 1)


def _setup_units(*units: str, enable: bool) -> int:
    commands = [["daemon-reload"]]
    if enable:
        # A unit stopped by its start limit refuses to start until its failed state is cleared.
        commands.extend((["reset-failed", *units], ["enable", "--now", *units]))
    for args in commands:
        try:
            done = subprocess.run(
                ["systemctl", "--user", *args],
                check=False,
                timeout=SYSTEMCTL_S,
                capture_output=args[0] == "reset-failed",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"jarvis: {said('no_systemctl', why=exc)}", file=sys.stderr)
            return 1
        if done.returncode and args[0] != "reset-failed":
            print(f"jarvis: {said('setup_units', what=args[0])}", file=sys.stderr)
            return 1
    return 0


def _setup_spotify(updated: config.Config, *, failed: int) -> None:
    if not failed and updated.spotify.client_id and read_private(spotify_token_file()) is None:
        print(said("spotify_next"))


# What ends or stops a program that asks for a key. Ctrl+C raises, so it needs no handler.
_LEAVE = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP)


@contextlib.contextmanager
def _unseen(terminal: TextIO, ask: Callable[[], None]) -> Generator[None]:
    """Hide what is typed at `terminal`, `ask`, and show typing again whatever happens.

    A signal that ends or stops the program does so once typing is shown again; a program that was
    stopped hides it and asks anew when it goes on.
    """
    shown = termios.tcgetattr(terminal)
    hidden = list(shown)
    hidden[3] &= ~termios.ECHO

    def begin() -> None:
        termios.tcsetattr(terminal, termios.TCSAFLUSH, hidden)
        ask()

    def end() -> None:
        with contextlib.suppress(termios.error):
            termios.tcsetattr(terminal, termios.TCSAFLUSH, shown)

    def leave(number: int, _frame: object) -> None:
        end()
        signal.signal(number, signal.SIG_DFL)
        signal.raise_signal(number)
        signal.signal(number, leave)  # it was stopped, and goes on
        begin()

    # A signal that is ignored, as `nohup` has it, stays so.
    leaves = [number for number in _LEAVE if signal.getsignal(number) == signal.SIG_DFL]
    for number in leaves:
        signal.signal(number, leave)
    try:
        begin()
        yield
    finally:
        end()
        for number in leaves:
            signal.signal(number, signal.SIG_DFL)


@contextlib.contextmanager
def _signalled() -> Generator[int]:
    """Yield a file that can be read once a signal came, also one from before it was looked at.

    Python runs a handler between its own steps. A signal in the moment before a read begins would
    wait for a line that may never be typed.
    """
    news, tell = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    before = signal.set_wakeup_fd(tell, warn_on_full_buffer=False)
    try:
        yield news
    finally:
        signal.set_wakeup_fd(before)
        os.close(news)
        os.close(tell)


def _typed_key() -> str:
    """Read one line from the terminal, which does not show what is typed meanwhile.

    Raises:
        ConfigError: the terminal does not take its echo switched off.
    """
    with _TTY.open(encoding="utf-8") as terminal, _TTY.open("w", encoding="utf-8") as prompt:
        try:
            with (
                _signalled() as news,
                _unseen(
                    terminal, lambda: print(said("key_prompt"), file=prompt, end="", flush=True)
                ),
            ):
                while terminal not in select.select([terminal, news], [], [])[0]:
                    os.read(news, 64)
                return terminal.readline(KEY_INPUT_LIMIT + 2)
        except termios.error as exc:
            raise config.ConfigError(said("key_no_echo")) from exc
        finally:
            print(file=prompt, flush=True)


def _read_remote_key() -> str:
    entered = _typed_key() if sys.stdin.isatty() else sys.stdin.read(MAX_KEY_INPUT + 1)
    key = remote_key_input(entered)
    if key is None:
        raise config.ConfigError(said("key_missing"))
    return key


PLAIN_BACKEND = said("backend_in_clear")


def _client_command(cfg: config.Config, target: str | None) -> str:
    ssh_destination = r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*"
    if target is not None and not re.fullmatch(ssh_destination, target):
        raise config.ConfigError(said("ssh_target"))
    destination = shlex.quote(target) if target else "<ssh-target>"
    bind = cfg.strata.listen
    host = f"[{bind}]" if ":" in bind else bind
    key_command = shlex.quote(f"cat -- {shlex.quote(str(services.key_file(cfg)))}")
    port = cfg.strata.port
    return said("client_command", host=host, port=port, target=destination, show_key=key_command)


def _setup_remote(args: argparse.Namespace, cfg: config.Config, current: config.Config) -> int:
    if cfg.strata.tls_ca != Path():
        tls_context(cfg.strata.tls_ca)
    if not addresses.private_endpoint(cfg.strata.host()):
        raise config.ConfigError(said("far_not_private"))
    services.require_ours(JARVIS_UNIT)
    _own_speech_unit(cfg)
    # An explicit endpoint always needs a key. A routine setup reuses private state.
    key = _read_remote_key() if args.remote is not None else services.read_key(cfg)
    if not key:
        raise config.ConfigError(said("key_file_missing"))
    with modes.locked():
        unit = services.write_voice_unit()
        if args.remote is not None:
            services.write_remote_key(cfg, key)
        config.save(cfg, base=current)
    _setup_workspace(cfg)
    speech, failed = speech_unit(cfg)
    _record_setup(cfg, args, JARVIS_UNIT, *speech)
    print(f"config: {paths.config_file()}\nvoice unit: {unit}")
    active = args.enable and unit_state(JARVIS_UNIT) == "active"
    code = _setup_units(JARVIS_UNIT, *speech, enable=args.enable)
    if code == 0 and active:
        code = systemctl("restart", JARVIS_UNIT)
    code = code or failed
    _setup_spotify(cfg, failed=code)
    return code


def _setup_backend(args: argparse.Namespace, cfg: config.Config, current: config.Config) -> int:
    command = _client_command(cfg, args.ssh_target)
    key_file = services.key_file(cfg)
    with modes.locked():
        if (services.unit_dir() / JARVIS_UNIT).exists():
            raise config.ConfigError(said("backend_has_voice"))
        services.strata_profile(cfg)
        services.require_ours(STRATA_UNIT)
        services.strata_unit(cfg, key_file)  # validate both before writing anything
        ensure_api_key(key_file)
        profile = services.write_strata_profile(cfg)
        unit = services.write_strata_unit(cfg, key_file)
        config.save(cfg, base=current)
    _record_setup(cfg, args, STRATA_UNIT)
    print(f"config: {paths.config_file()}\nstrata profile: {profile}\nbackend unit: {unit}")
    if cfg.strata.serves_beyond_loopback():
        print(PLAIN_BACKEND)
    where = "on_the_client" if args.ssh_target else "on_the_client_replace"
    print(f"{said(where)}\n{command}")
    active = args.enable and unit_state(STRATA_UNIT) == "active"
    code = _setup_units(STRATA_UNIT, enable=args.enable)
    return systemctl("restart", STRATA_UNIT) if code == 0 and active else code


def cmd_spotify_login(args: argparse.Namespace) -> int:
    """Run the PKCE login and store the tokens."""
    cfg = load_config()
    if not cfg.spotify.client_id:
        print(
            "jarvis: set the client ID first: jarvisctl setup --spotify-client-id <id>",
            file=sys.stderr,
        )
        return 2

    def show(url: str) -> None:
        print(f"Redirect URI your app must list: {redirect_uri(cfg.spotify.redirect_port)}")
        print(f"Open this link and allow access:\n\n{url}\n")
        if not args.no_browser and shutil.which("xdg-open"):
            subprocess.Popen(
                ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

    try:
        login(
            cfg.spotify.client_id,
            cfg.spotify.redirect_port,
            spotify_token_file(),
            show,
            asked=scopes(playlist_changes=cfg.spotify.playlist_changes),
        )
    except (SpotifyAuthError, OSError) as exc:
        print(f"jarvis: Spotify login failed: {exc}", file=sys.stderr)
        return 1
    print("Spotify connected.")
    return 0

"""Made-up homes for a switch of the mode, with stand-ins for `systemctl` and the model server.

The stand-in for `systemctl` keeps the one unit's state in files, and at a restart it gives the
server the profile that is on the disk then. So a test sees which model the server would run.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

from strata_fixture import engine_run_config, install_engine, touch

from jarvis import config, config_migrate, paths
from jarvis_host import modes, services

if TYPE_CHECKING:
    import random
    from collections.abc import Callable
    from pathlib import Path

    type Mode = modes.Mode
    type Files = dict[str, tuple[object, int]]

RUNS = ("active", "activating", "reloading")
OFF = ("inactive", "failed", "deactivating")
CHANGES = ("daemon-reload", "reset-failed", "restart", "try-restart", "start", "stop")
# Only what the shell has itself: a test's `PATH` leads to nothing else.
SYSTEMCTL = r"""
here='@'
[ "$1" = --user ] || exit 9
shift
printf '%s\n' "$*" >>"$here/calls"
state= ends=
read -r state <"$here/state"
took() {
  left=
  [ -s "$1" ] && read -r left <"$1"
  [ "${left:-0}" -gt 0 ] || return 1
  echo $((left - 1)) >"$1"
}
# The one that asks is ended at the call that `kill` counts down to: before it, or after it.
if took "$here/kill" && [ "$(read -r left <"$here/kill" && echo "$left")" = 0 ]; then
  read -r signal when <"$here/signal"
  if [ "$when" = before ]; then kill -s "$signal" "$PPID"; else ends="kill -s $signal $PPID;"; fi
fi
trap "$ends echo >>'$here/ended'" EXIT
# Who asked may be gone. Some shells would end at the first word to it, and leave out the trap.
trap '' PIPE
[ -f "$here/$1.does" ] && . "$here/$1.does"
# The voice service is a unit beside the server, with a state and nothing else.
case " $* " in
*" jarvis.service "*)
  voice=inactive
  [ -f "$here/voice" ] && read -r voice <"$here/voice"
  [ "$1" = is-active ] && echo "$voice" && [ "$voice" != active ] && exit 3
  exit 0
  ;;
*) ;;
esac
read -r state <"$here/state"
case "$1" in
is-active)
  [ -n "$state" ] && echo "$state"
  [ "$state" = active ]
  exit
  ;;
show)
  case "$2" in --property=LoadState*) ;; *) exit 0 ;; esac
  condition=yes since=0 result=success
  [ -f "$here/refused" ] && condition=no since=77
  [ -f "$here/result" ] && read -r result <"$here/result"
  echo LoadState=loaded
  echo "ActiveState=${state:-active}"
  echo "Result=$result"
  echo "ConditionResult=$condition"
  echo "ConditionTimestampMonotonic=$since"
  ;;
reset-failed) [ "$state" = failed ] && echo inactive >"$here/state" ;;
restart | try-restart)
  if [ "$1" = try-restart ]; then
    case "$state" in inactive | failed | deactivating) exit 0 ;; *) ;; esac
  fi
  if took "$here/fails"; then
    echo failed >"$here/state"
    echo "Job for $2 failed." >&2
    exit 1
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    printf '%s\n' "$line"
  done <"$here/profile/strata-profile.json" >"$here/served.json"
  echo unloaded >"$here/model"
  echo active >"$here/state"
  ;;
*) ;;
esac
exit 0
"""


@dataclass
class Machine:
    """One unit and its server, as files in a folder and an address."""

    folder: Path
    requests: list[str] = field(default_factory=list[str])
    load_takes: float = 0.0
    refuses_loads: int = 0
    on_request: Callable[[], None] = lambda: None
    on_load: Callable[[], None] = lambda: None
    leaves: bool = False  # the server goes with a load it was asked for
    goes_on: bool = False  # a load is still under way when the server answers

    def __post_init__(self) -> None:
        """Start the server."""
        self.folder.mkdir()
        self._server = _Listener(("127.0.0.1", 0), type("Handler", (_Handler,), {"machine": self}))
        self._server.daemon_threads = False  # closing waits for them: a killed switch leaves one
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    @property
    def port(self) -> int:
        """Where the server listens."""
        return self._server.server_address[1]

    def close(self) -> None:
        """Stop the server."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)

    def script(self) -> str:
        """Return the stand-in for `systemctl`."""
        (self.folder / "profile").unlink(missing_ok=True)
        (self.folder / "profile").symlink_to(paths.config_dir())
        return SYSTEMCTL.replace("@", str(self.folder))

    def read(self, name: str) -> str:
        """Return what a file of the unit says."""
        path = self.folder / name
        return path.read_text(encoding="utf-8").strip() if path.exists() else ""

    def keep(self, name: str, text: str) -> None:
        """Write a file of the unit, whole at once: someone may read it meanwhile."""
        half = self.folder / f".{name}.{threading.get_ident()}"
        half.write_text(f"{text}\n", encoding="utf-8")
        half.replace(self.folder / name)

    def serves(self) -> object:
        """Return the profile the server runs with, None when it is off."""
        if self.read("state") not in RUNS:
            return None
        text = self.read("served.json")
        try:
            return json.loads(text)
        except ValueError:
            return text

    def settled(self) -> None:
        """Wait for a call whose caller was killed."""
        until = time.monotonic() + 5
        while len(self.read("calls").splitlines()) != len(self._lines("ended")):
            assert time.monotonic() < until, "a stand-in for systemctl hangs"
            time.sleep(0.002)

    def _lines(self, name: str) -> list[str]:
        path = self.folder / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def changes(self) -> list[str]:
        """Return what was asked of systemd, but for what only looks."""
        return [line for line in self.read("calls").splitlines() if line.startswith(CHANGES)]


class _Listener(ThreadingHTTPServer):
    """Says nothing of a caller that is gone: a test looks at what is said."""

    @override
    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    """Answers as the model server does, as far as a switch asks it."""

    machine: ClassVar[Machine]

    def do_GET(self) -> None:
        if self.path == "/v1/models":
            model = {"id": "made-up", "status": {"value": self.machine.read("model")}}
            self._answer(HTTPStatus.OK, {"data": [model]})
        else:
            self._answer(HTTPStatus.NOT_FOUND, {})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self._gone():
            return
        self.machine.requests.append(self.path)
        self.machine.on_request()
        if self.path != "/v1/load" or self.machine.refuses_loads > 0:
            self.machine.refuses_loads -= 1
            self._answer(HTTPStatus.SERVICE_UNAVAILABLE, {})
            return
        self.machine.keep("model", "loading")
        self.machine.on_load()
        time.sleep(self.machine.load_takes)
        if self.machine.leaves:
            self.machine.keep("state", "failed")
            self.close_connection = True
            return
        self.machine.keep("model", "loading" if self.machine.goes_on else "loaded")
        self._answer(HTTPStatus.OK, {"ok": True})

    def _gone(self) -> bool:
        """Whether nothing listens there. The connection ends without an answer then."""
        self.close_connection = self.machine.read("state") != "active"
        return self.close_connection

    def _answer(self, code: HTTPStatus, body: dict[str, object]) -> None:
        if self._gone():
            return
        data = json.dumps(body).encode()
        with contextlib.suppress(OSError):  # who asked may be killed
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


@dataclass
class Setup:
    """A home before a switch: its settings, the server's files, the mode and the server."""

    own_model: bool = True
    where: str = "local"
    strata: dict[str, object] = field(default_factory=dict[str, object])
    coding: dict[str, object] = field(default_factory=dict[str, object])
    # Whose files the server has: a mode's, none, or broken ones.
    profile: str = "normal"
    unit: str = "normal"
    mode: str = json.dumps({"version": 1, "mode": "normal"})  # `mode.json`; "" for no such file
    state: str = "active"
    model: str = "loaded"
    missing: str = ""  # which mode's model is not there: "normal", "coding"

    def text(self, folder: Path, port: int) -> str:
        """Return `config.toml`, with the two run configs in `folder`."""
        usual = engine_run_config(folder)
        data = json.loads(usual.read_text(encoding="utf-8"))
        coder = touch(folder / "models" / "coder.gguf")
        data["args"] = [str(coder) if a.endswith("q4.gguf") else a for a in data["args"]]
        data["model_name"] = "flash-coder"
        own = folder / "install" / "strata-coder.json"
        own.write_text(json.dumps(data), encoding="utf-8")
        if self.missing == "coding":
            own.write_text("{", encoding="utf-8")
        elif self.missing == "normal":
            usual.write_text("[]", encoding="utf-8")
        install_engine(folder / "components")
        strata: dict[str, object] = {
            "mode": self.where,
            "home": str(folder / "strata-home"),
            "components_parent": str(folder / "components"),
            "run_config": str(usual),
            "port": port,
            "min_free_ram_mib": 0,
            **self.strata,
        }
        if self.where == "remote":
            strata["url"] = "http://127.0.0.1:9"
        if self.own_model:
            strata["coding_run_config"] = str(own)
        parts = {"strata": strata, "coding": self.coding}
        return (
            f"schema_version = {config_migrate.SCHEMA_VERSION}\n# Mine, which stays.\n"
            + "".join(
                f"[{name}]\n"
                + "".join(f"{key} = {json.dumps(is_)}\n" for key, is_ in table.items())
                for name, table in parts.items()
            )
        )

    def make(self, folder: Path, machine: Machine) -> None:
        """Write the home and put the unit and the server in their state."""
        made = paths.config_file()
        made.parent.mkdir(parents=True, exist_ok=True)
        broken, self.missing = self.missing, ""
        made.write_text(self.text(folder, machine.port), encoding="utf-8")
        cfg = config.load()
        paths.strata_key_file().parent.mkdir(parents=True, exist_ok=True)
        paths.strata_key_file().write_text("STRATA_API_KEY=made-up\n", encoding="utf-8")
        paths.strata_key_file().chmod(0o600)
        served: Mode = "coding" if self.profile == "coding" else "normal"
        if self.where == "local":
            services.write_strata_profile(modes.effective(cfg, served))
            shutil.copy(services.strata_profile_file(), machine.folder / "served.json")
            unit: Mode = "coding" if self.unit == "coding" else "normal"
            services.write_strata_unit(modes.effective(cfg, unit), paths.strata_key_file())
        for kind, file in (
            (self.profile, services.strata_profile_file()),
            (self.unit, services.unit_dir() / services.STRATA_UNIT),
        ):
            if kind == "none":
                file.unlink(missing_ok=True)
            elif kind == "broken":
                file.write_text("{", encoding="utf-8")
        if self.mode:
            state = paths.state_dir() / "mode.json"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(self.mode, encoding="utf-8")
            state.chmod(0o600)
        machine.keep("state", self.state)
        machine.keep("model", self.model)
        if broken:
            self.missing = broken
            self.text(folder, machine.port)


def in_step(machine: Machine) -> bool:
    """Whether the mode, the files and a server that runs are all of one mode."""
    state = modes.read_state()
    if state.pending is not None:
        return False
    wanted = services.strata_profile(modes.effective(config.load(), state.mode))
    profile = json.loads(services.strata_profile_file().read_text(encoding="utf-8"))
    served = machine.serves()
    return profile == wanted and (served is None or served == wanted)


def made_up(chance: random.Random) -> tuple[Setup, str]:
    """Return a home nobody thought of, and the mode to switch to."""
    pick = chance.choice
    states = ["", "{", "[]", '{"version": 9, "mode": "coding"}']
    for mode in ("normal", "coding", "other"):
        for more in ({}, {"pending": "coding"}, {"pending": "normal"}):
            loads = pick([{}, {"coding": 71.2, "normal": 33}, {"coding": 1e300, "x": "y"}, []])
            by = pick(["owner", "model", "idle", 3])
            state = {"version": 1, "mode": mode, "by": by, "used": 5, "load_s": loads, **more}
            states += [json.dumps(state)] * 3
    coding: dict[str, object] = {
        key: pick(of)
        for key, of in {
            "context": [32768, 49152, 65536],
            "memory_max": ["", "44G"],
            "vram_reserve_mib": [0, 4096],
            "back_after_s": [0.0, 600.0, 1800.0],
            "reasoning_budget_tokens": [512, 4096],
        }.items()
        if pick([True, True, False])
    }
    strata: dict[str, object] = {
        key: pick(of)
        for key, of in {
            "context": [32768, 49152],
            "keep_in_ram": [True, False],
            "min_free_ram_mib": [0, 1048576],
            "reasoning_budget_tokens": [512, 4096],
        }.items()
        if not chance.randrange(3)
    }
    files = ["normal"] * 5 + ["coding"] * 4 + ["none", "broken"]
    setup = Setup(
        own_model=pick([True, True, False]),
        where=pick(["local"] * 12 + ["remote", "backend"]),
        strata=strata,
        coding=coding,
        profile=pick(files),
        unit=pick(files),
        mode=pick(states),
        state=pick(["active"] * 6 + ["inactive"] * 4 + ["failed", "activating", ""]),
        model=pick(["loaded", "unloaded", "loading"]),
        missing=pick([""] * 8 + ["normal", "coding"]),
    )
    return setup, pick(["normal", "coding", "coding"])


def run_as_systemctl(stand_in: Path) -> Callable[..., Any]:
    """Return a `subprocess.run` that asks the stand-in, as the tests let none start `systemctl`."""
    run = cast("Callable[..., object]", subprocess.run)

    def asks(args: list[str], **how: object) -> object:
        return run([str(stand_in), *args[1:]] if args[0] == "systemctl" else args, **how)

    return asks

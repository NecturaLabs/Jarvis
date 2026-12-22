#!/usr/bin/env python3
"""Capture the Omarchy plugin's bar icon and open panel in each state, off the owner's screen.

    tools/plugin_preview.py [--out DIR] [--hidpi] [--hover] [SCENARIO ...]

Each scenario (`SCENARIOS`; all by default) becomes `DIR/<scenario>.png` (the open panel) and
`DIR/<scenario>-bar.png` (the bar icon). With `--hover`, a virtual mouse then swipes quickly back
and forth over the panel's two rows of buttons while the top of the panel is captured as fast as
it can be, into `DIR/<scenario>-hover.mp4` (played at 8 frames a second, so slowed down): one lit
button at a time, and none left lit, is what to see. That needs `ffmpeg`.

The plugin runs in its own Quickshell inside a headless sway, so nothing opens on the desktop and
the running Omarchy shell and Jarvis are untouched. A fake control socket in a private runtime
folder plays the scenario's status and announcements (the lines `src/jarvis/control.py` streams),
and a fake `jarvisctl` on the PATH answers `--agent voice` and `--agent speed`, so the panel reads
nothing of the owner's setup but the Omarchy theme and how far the desktop rounds its corners.

The runtime folder holds Unix sockets, whose paths are short (108 bytes): it is made under
`$JARVIS_PREVIEW_TMP` when set, else the system's temporary folder. Needs `sway`, `grim` and
`quickshell` (Omarchy ships the last two; `sway` is in Arch's repositories).
"""

import argparse
import contextlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "omarchy-plugin" / "nectura.jarvis"
OMARCHY = Path(os.environ.get("OMARCHY_PATH", "/usr/share/omarchy"))
WIDTH, HEIGHT = 520, 900  # the headless output, in logical pixels
BAR_CROP = 160  # logical pixels of bar, from the right edge, in the bar picture
WAIT_S = 20.0

type Line = dict[str, object]

_NOW = time.time()
_SAID: list[Line] = [
    {"id": 3, "at": _NOW - 40, "kind": "reminder", "text": "Reminder: stretch your legs"},
    {
        "id": 2,
        "at": _NOW - 23 * 60,
        "kind": "watch",
        "text": "The download you asked about is done",
    },
    {
        "id": 1,
        "at": _NOW - 3 * 3600,
        "kind": "schedule",
        "text": "Here is the news summary you scheduled for this morning, with the three stories "
        "that matter most",
    },
]
_HOSTILE: list[Line] = [
    {
        "id": 4,
        "at": _NOW - 5,
        "kind": "watch",
        "text": '<b>bold?</b> <img src="https://example.invalid/x.png"> stays text',
    },
    *_SAID,
]


def _status(state: str, model: str = "loaded", **more: object) -> Line:
    return {
        "state": state,
        "paused": state == "paused",
        "model": model,
        "mode": "normal",
        "profile": "live",
        **more,
    }


def _units(voice: str = "active", model: str = "active") -> list[Line]:
    return [
        {"unit": "jarvis.service", "load": "loaded", "active": voice},
        {"unit": "jarvis-strata.service", "load": "loaded", "active": model},
        {"unit": "jarvis-update.timer", "load": "loaded", "active": "active"},
    ]


_DOCTOR = {
    "command": "doctor",
    "checks": [
        *({"status": "ok", "what": f"check {n}", "fix": ""} for n in range(30)),
        {
            "status": "fail",
            "what": "tool pw-record",
            "fix": "install pipewire-audio so Jarvis can hear the microphone",
        },
    ],
}


@dataclass(frozen=True)
class Scenario:
    """What the fake Jarvis says, and what is set on the widget once its panel is open.

    `sets` gives widget properties values; its `__call` names a widget function to call.
    """

    status: Line | None  # None: no Jarvis serves the socket
    said: list[Line] = field(default_factory=list[Line])
    sets: Line = field(default_factory=dict[str, object])
    units: list[Line] = field(default_factory=_units)
    refuses: bool = False  # the fake Jarvis turns the subscription away
    alive: bool = False  # the fake Jarvis says it is alive once, then nothing more


SCENARIOS = {
    "idle": Scenario(_status("idle"), _SAID),
    "listening": Scenario(_status("listening"), _SAID),
    "thinking": Scenario(_status("thinking"), _SAID),
    "speaking": Scenario(_status("speaking"), _SAID),
    "paused": Scenario(_status("paused", "unloaded"), _SAID),
    "loading": Scenario(_status("model loading", "loading")),
    "unavailable": Scenario(_status("unavailable", "unreachable"), _SAID),
    "coding-sandbox": Scenario(_status("idle", mode="coding", profile="sandbox")),
    "muted": Scenario(_status("idle", mic_muted=True, pc_muted=True, hears_pc=True), _SAID),
    "muted-keyboard": Scenario(
        _status("idle", mic_muted=True, hears_pc=True),
        _SAID,
        {"cursorActive": True, "keyboardCursor": True, "cursorRow": "mic"},
    ),
    "pc-keyboard": Scenario(
        _status("idle"),
        _SAID,
        {"cursorActive": True, "keyboardCursor": True, "cursorRow": "pc"},
    ),
    "pc-turned-on": Scenario(
        _status("idle", pc_muted=True),
        _SAID,
        {
            "cursorActive": True,
            "keyboardCursor": True,
            "cursorRow": "pc",
            "__call": "listenToPc",
        },
    ),
    "hostile": Scenario(_status("idle"), _HOSTILE),
    "keyboard": Scenario(
        _status("idle"),
        _SAID,
        {"cursorActive": True, "keyboardCursor": True, "cursorRow": "actions", "cursorCol": 1},
    ),
    "voices": Scenario(_status("idle"), [], {"__call": "openVoices"}),
    "checked": Scenario(_status("idle"), _SAID[:1], {"__call": "runChecks"}),
    "not-running": Scenario(None, units=_units(voice="failed")),
    "refused": Scenario(_status("idle"), refuses=True),
    "silent": Scenario(_status("idle"), _SAID, {"silentAfterMs": 300}, alive=True),
    "stop-armed": Scenario(_status("unavailable", "unreachable"), _SAID, {"stopArmed": True}),
    "keyboard-said": Scenario(
        _status("idle"),
        _HOSTILE,
        {"cursorActive": True, "keyboardCursor": True, "cursorRow": "said0"},
    ),
    "coding": Scenario(_status("idle", mode="coding")),
}

_VOICES = {
    "command": "voice",
    "voice": "kokoro:af_bella",
    "voices": [
        {
            "id": "af_heart",
            "accent": "American",
            "gender": "female",
            "current": False,
            "default": True,
        },
        {"id": "af_bella", "accent": "American", "gender": "female", "current": True},
        {"id": "bm_george", "accent": "British", "gender": "male", "current": False},
    ],
}
_SPEED = {"command": "speed", "speech_speed": 1.3, "default": 1.0}

_SHELL = """import QtQuick
import Quickshell
import qs.Commons

ShellRoot {
  id: root
  property var widget
  property int step: 0

  PanelWindow {
    id: strip
    anchors { top: true; left: true; right: true }
    implicitHeight: Style.bar.sizeHorizontal
    color: (Color.bar && Color.bar.background) ? Color.bar.background : Color.background
    Item { id: host; anchors.fill: parent; anchors.rightMargin: Style.space(16) }
  }

  Timer {
    interval: 600
    repeat: true
    running: true
    onTriggered: {
      if (root.step === 0) {
        var component = Qt.createComponent(COMPONENT)
        if (component.status !== Component.Ready) {
          console.log("PREVIEW_ERROR " + component.errorString())
          Qt.quit()
          return
        }
        root.widget = component.createObject(host, { height: Style.bar.sizeHorizontal })
        root.widget.anchors.verticalCenter = host.verticalCenter
        root.widget.anchors.right = host.right
      } else if (root.step === 2) {
        console.log("PREVIEW_BAR " + Math.round(strip.height))
      } else if (root.step === 5) {
        root.widget.open()
      } else if (root.step === 7) {
        var sets = SETS
        for (var key in sets) {
          if (key === "__call") root.widget[sets[key]]()
          else root.widget[key] = sets[key]
        }
      } else if (root.step === 11) {
        console.log("PREVIEW_READY")
      }
      root.step++
    }
  }
}
"""


class FakeJarvis:
    """Serves the control socket the way the running Jarvis does, for one scenario."""

    def __init__(
        self,
        path: Path,
        status: Line,
        said: list[Line],
        *,
        refuses: bool = False,
        alive: bool = False,
    ) -> None:
        """Listen on `path`; a subscriber gets `status`, then `said` oldest first.

        With `refuses`, a subscriber is turned away as another profile's would be; with
        `alive`, it is told once that Jarvis is alive, and then nothing more.
        """
        super().__init__()
        self.refuses = refuses
        self.alive = alive
        self.status = status
        self.said = said
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        self.sock.listen(8)
        self.closed = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self.closed.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn: socket.socket) -> None:
        with conn, contextlib.suppress(OSError, ValueError):
            request = json.loads(conn.makefile("rb").readline() or b"{}")
            if request.get("command") != "subscribe":
                conn.sendall(json.dumps({"ok": True, **self.status}).encode() + b"\n")
                return
            if self.refuses:
                conn.sendall(b'{"ok": false, "error": "another environment"}\n')
                return
            lines: list[Line] = [{"ok": True, "subscribed": True}]
            lines.append({"status": {"ok": True, **self.status}})
            lines += [{"announcement": item} for item in reversed(self.said)]
            if self.alive:
                lines.append({"alive": True})
            conn.sendall(b"".join(json.dumps(item).encode() + b"\n" for item in lines))
            self.closed.wait()

    def close(self) -> None:
        """Stop serving; open streams end."""
        self.closed.set()
        self.sock.close()


def _corners() -> str:
    """Return the desktop's corner rounding as Hyprland says it, or "{}" where none runs.

    The shell draws its controls by it; sway in the preview has none to tell.
    """
    asked = ["hyprctl", "-j", "getoption", "decoration:rounding"]
    try:
        said = subprocess.run(asked, capture_output=True, text=True, timeout=5, check=True).stdout
        return json.dumps(json.loads(said))
    except OSError, ValueError, subprocess.SubprocessError:
        return "{}"


def fake_cli(folder: Path, units: list[Line]) -> Path:
    """Write the programs the panel and the shell ask, with their answers; return their folder."""
    folder.mkdir()
    (folder / "corners.json").write_text(_corners(), encoding="utf-8")
    answers = {"voice": _VOICES, "speed": _SPEED, "doctor": _DOCTOR, "units": units}
    for name, answer in answers.items():
        (folder / f"{name}.json").write_text(json.dumps(answer), encoding="utf-8")
    scripts = {
        "jarvisctl": '#!/bin/sh\ncase "$*" in\n'
        f'  "--agent voice") cat "{folder}/voice.json" ;;\n'
        f'  "--agent speed") cat "{folder}/speed.json" ;;\n'
        f'  "--agent doctor"*) cat "{folder}/doctor.json" ;;\n'
        "esac\n",
        "systemctl": f'#!/bin/sh\ncat "{folder}/units.json"\n',
        "hyprctl": f'#!/bin/sh\ncat "{folder}/corners.json"\n',
    }
    for name, text in scripts.items():
        (folder / name).write_text(text, encoding="utf-8")
        (folder / name).chmod(0o755)
    return folder


def _log_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def _wait_for(path: Path, text: str) -> str:
    until = time.monotonic() + WAIT_S
    while time.monotonic() < until:
        found = _log_text(path)
        if text in found or "PREVIEW_ERROR" in found:
            return found
        time.sleep(0.2)
    return _log_text(path)


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@dataclass
class Desktop:
    """A headless sway in a private runtime folder, and what runs in it."""

    runtime: Path
    scale: int
    processes: list[subprocess.Popen[bytes]] = field(default_factory=list[subprocess.Popen[bytes]])

    def env(self) -> dict[str, str]:
        """Return the environment of a program on this desktop and no other."""
        env = {
            **os.environ,
            "XDG_RUNTIME_DIR": str(self.runtime),
            "WLR_BACKENDS": "headless",
            "WLR_LIBINPUT_NO_DEVICES": "1",
            "WLR_RENDERER": "pixman",
            "WAYLAND_DISPLAY": "wayland-1",
        }
        for variable in ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK", "DISPLAY"):
            env.pop(variable, None)
        return env

    def start(self, argv: list[str], log: Path, env: dict[str, str] | None = None) -> None:
        """Run `argv` on this desktop, its output in `log`."""
        with log.open("wb") as out:
            self.processes.append(
                subprocess.Popen(argv, env=env or self.env(), stdout=out, stderr=out)
            )

    def open(self) -> None:
        """Start sway and wait for its display.

        Raises:
            RuntimeError: sway did not start.
        """
        config = self.runtime / "sway.conf"
        size = f"{WIDTH * self.scale}x{HEIGHT * self.scale}"
        config.write_text(f"output HEADLESS-1 resolution {size} scale {self.scale}\n")
        env = self.env()
        del env["WAYLAND_DISPLAY"]
        self.start(["sway", "-c", str(config)], self.runtime / "sway.log", env)
        until = time.monotonic() + WAIT_S
        while not (self.runtime / "wayland-1").exists():
            if time.monotonic() > until:
                msg = f"sway did not start:\n{_log_text(self.runtime / 'sway.log')[-2000:]}"
                raise RuntimeError(msg)
            time.sleep(0.1)

    def grab(self, picture: Path, region: str | None = None) -> None:
        """Save the desktop, or `region` of it, as `picture`."""
        argv = ["grim", *(["-g", region] if region else []), str(picture)]
        subprocess.run(argv, env=self.env(), check=True)

    def close(self) -> None:
        """Stop what this desktop runs, newest first."""
        for process in reversed(self.processes):
            _stop(process)


def _shell_config(folder: Path, sets: Line) -> Path:
    """Write the Quickshell config that hosts the plugin on a strip of bar."""
    folder.mkdir()
    for item in (OMARCHY / "shell").iterdir():
        if item.name != "shell.qml":
            (folder / item.name).symlink_to(item)
    url = json.dumps((PLUGIN / "Panel.qml").as_uri())
    shell = _SHELL.replace("COMPONENT", url).replace("SETS", json.dumps(sets))
    (folder / "shell.qml").write_text(shell, encoding="utf-8")
    return folder


class VirtualPointer:
    """A mouse for the headless desktop: `zwlr_virtual_pointer_v1` spoken over the raw socket.

    The headless sway has no input device, so nothing hovers without one; Python has no
    Wayland client in the dependencies, and the few requests this needs are simple to write.
    """

    def __init__(self, display: Path) -> None:
        """Connect to the Wayland `display` socket and make a pointer on its seat.

        Raises:
            RuntimeError: the compositor has no virtual pointer manager.
        """
        super().__init__()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(str(display))
        self._last = 1  # object 1 is the display
        self._buffer = b""
        registry = self._new()
        self._send(1, 1, struct.pack("<I", registry))  # wl_display.get_registry
        found = self._roundtrip(registry)
        interface = "zwlr_virtual_pointer_manager_v1"
        if interface not in found:
            msg = "the compositor has no virtual pointer"
            raise RuntimeError(msg)
        name, version = found[interface]
        manager = self._new()
        bind = struct.pack("<I", name) + _wl_string(interface)
        self._send(registry, 0, bind + struct.pack("<II", min(version, 2), manager))
        self._pointer = self._new()
        self._send(manager, 0, struct.pack("<II", 0, self._pointer))  # on the default seat
        self._roundtrip(None)
        self._started = time.monotonic()

    def move(self, x: float, y: float) -> None:
        """Put the pointer at logical (`x`, `y`) of the output."""
        extent = (WIDTH * 100, HEIGHT * 100)
        motion = struct.pack("<IIIII", self._ms(), round(x * 100), round(y * 100), *extent)
        self._send(self._pointer, 1, motion)  # motion_absolute
        self._send(self._pointer, 4, struct.pack("<I", self._ms()))  # frame

    def close(self) -> None:
        """Let the pointer go."""
        self._sock.close()

    def _new(self) -> int:
        self._last += 1
        return self._last

    def _ms(self) -> int:
        return int((time.monotonic() - self._started) * 1000)

    def _send(self, target: int, opcode: int, args: bytes) -> None:
        header = struct.pack("<II", target, ((8 + len(args)) << 16) | opcode)
        self._sock.sendall(header + args)

    def _roundtrip(self, registry: int | None) -> dict[str, tuple[int, int]]:
        """Wait until the compositor has answered; return the globals `registry` announced.

        Raises:
            RuntimeError: the compositor sent an error.
        """
        done = self._new()
        self._send(1, 0, struct.pack("<I", done))  # wl_display.sync
        found: dict[str, tuple[int, int]] = {}
        while True:
            target, opcode, body = self._event()
            if target == 1 and opcode == 0:
                msg = f"Wayland error: {body!r}"
                raise RuntimeError(msg)
            if target == registry and opcode == 0:  # wl_registry.global
                name, length = struct.unpack("<II", body[:8])
                interface = body[8 : 8 + length - 1].decode()
                (version,) = struct.unpack("<I", body[8 + _padded(length) :][:4])
                found[interface] = (name, version)
            if target == done:
                return found

    def _event(self) -> tuple[int, int, bytes]:
        while len(self._buffer) < _HEADER:
            self._buffer += self._sock.recv(65536)
        target, word = struct.unpack("<II", self._buffer[:8])
        size = word >> 16
        while len(self._buffer) < size:
            self._buffer += self._sock.recv(65536)
        body, self._buffer = self._buffer[8:size], self._buffer[size:]
        return target, word & 0xFFFF, body


_HEADER = 8  # bytes of a Wayland message's header: object, then size and opcode


def _padded(length: int) -> int:
    return length + (4 - length % 4) % 4


def _wl_string(text: str) -> bytes:
    data = text.encode() + b"\0"
    return struct.pack("<I", len(data)) + data.ljust(_padded(len(data)), b"\0")


# Where the buttons are, in logical pixels, in the idle panel: the quick actions, then
# Check, Restart and Stop.
_BUTTON_ROWS = (182, 634)
_BUTTON_COLUMNS = (107, 257, 408)


def hover(desktop: Desktop, out: Path) -> None:
    """Swipe a virtual mouse over the buttons quickly, capturing as it goes, into `out` (mp4)."""
    frames = out.with_suffix("")
    shutil.rmtree(frames, ignore_errors=True)
    frames.mkdir()
    pointer = VirtualPointer(desktop.runtime / "wayland-1")
    stop = threading.Event()
    count = 0

    def grab_until_stopped() -> None:
        nonlocal count
        while not stop.is_set():
            desktop.grab(frames / f"{count:04d}.png", f"0,140 {WIDTH}x540")
            count += 1

    grabber = threading.Thread(target=grab_until_stopped)
    try:
        pointer.move(20, 400)
        grabber.start()
        for y in _BUTTON_ROWS:
            for _ in range(3):
                for x in (*_BUTTON_COLUMNS, *reversed(_BUTTON_COLUMNS)):
                    pointer.move(x, y)
                    time.sleep(0.06)  # a quick swipe
            pointer.move(20, y + 60)  # off the row: nothing may stay lit
            time.sleep(0.8)
    finally:
        stop.set()
        if grabber.is_alive():
            grabber.join()
        pointer.close()
    pattern = str(frames / "%04d.png")
    encode = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", "8", "-i", pattern]
    subprocess.run([*encode, "-pix_fmt", "yuv420p", str(out)], check=True)
    shutil.rmtree(frames, ignore_errors=True)


def capture(name: str, out: Path, scale: int, *, swipe: bool = False) -> list[str]:
    """Capture one scenario into `out`; return the warnings the plugin's QML logged.

    Raises:
        RuntimeError: sway or the plugin did not start.
    """
    scenario = SCENARIOS[name]
    base = os.environ.get("JARVIS_PREVIEW_TMP") or tempfile.gettempdir()
    runtime = Path(tempfile.mkdtemp(prefix="jpv.", dir=base))
    desktop = Desktop(runtime, scale)
    fake: FakeJarvis | None = None
    try:
        (runtime / "jarvis").mkdir(mode=0o700)
        if scenario.status is not None:
            fake = FakeJarvis(
                runtime / "jarvis" / "control.sock",
                scenario.status,
                scenario.said,
                refuses=scenario.refuses,
                alive=scenario.alive,
            )
        cli = fake_cli(runtime / "bin", scenario.units)
        desktop.open()
        env = desktop.env() | {
            "PATH": f"{cli}:{os.environ.get('PATH', '')}",
            "QT_QPA_PLATFORM": "wayland",
            "QT_QPA_PLATFORMTHEME": "",
            "QT_STYLE_OVERRIDE": "",
        }
        config = _shell_config(runtime / "config", scenario.sets)
        log = runtime / "shell.log"
        desktop.start(["quickshell", "-p", str(config), "--no-color"], log, env)
        found = _wait_for(log, "PREVIEW_BAR")
        if "PREVIEW_BAR" not in found:
            msg = f"{name}: the plugin did not load\n{found[-3000:]}"
            raise RuntimeError(msg)
        strip = int(found.split("PREVIEW_BAR ", 1)[1].split()[0])
        time.sleep(0.3)
        desktop.grab(out / f"{name}-bar.png", f"{WIDTH - BAR_CROP},0 {BAR_CROP}x{strip}")
        found = _wait_for(log, "PREVIEW_READY")
        time.sleep(0.8)  # the panel's open animation
        desktop.grab(out / f"{name}.png")
        if swipe:
            hover(desktop, out / f"{name}-hover.mp4")
        return [line for line in found.splitlines() if "nectura.jarvis" in line]
    finally:
        desktop.close()
        if fake is not None:
            fake.close()
        shutil.rmtree(runtime, ignore_errors=True)


def main() -> int:
    """Capture the scenarios asked for and print the warnings each produced."""
    parser = argparse.ArgumentParser(description="Capture the Omarchy plugin in each state.")
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO", help=", ".join(SCENARIOS))
    parser.add_argument("--out", type=Path, default=Path.cwd() / "plugin-preview")
    parser.add_argument("--hidpi", action="store_true", help="capture at scale 2")
    parser.add_argument(
        "--hover", action="store_true", help="record a quick swipe over the buttons"
    )
    args = parser.parse_args()
    unknown = [name for name in args.scenarios if name not in SCENARIOS]
    if unknown:
        parser.error(f"no scenario {', '.join(unknown)}; there are {', '.join(SCENARIOS)}")
    for tool in ("sway", "grim", "quickshell", *(["ffmpeg"] if args.hover else [])):
        if shutil.which(tool) is None:
            print(f"plugin_preview: {tool} is not installed", file=sys.stderr)
            return 3
    args.out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in args.scenarios or list(SCENARIOS):
        try:
            warnings = capture(name, args.out, 2 if args.hidpi else 1, swipe=args.hover)
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            print(exc, file=sys.stderr)
            failed += 1
            continue
        print("\n  ".join([str(args.out / f"{name}.png"), *warnings]))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

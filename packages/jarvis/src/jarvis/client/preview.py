"""Opt-in, local-only static verification. Never attach to a user's own browser or server."""

from __future__ import annotations

import json
import os
import secrets
import selectors
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import paths
from jarvis.client import checks, project
from jarvis.client.gate import launch_preview, project_path
from jarvis.client.instructions import reserved
from jarvis.client.recovery import digest
from jarvis.operations import Operation, Result, current_request
from jarvis.policy import Origin

if TYPE_CHECKING:
    from jarvis.client.gate import CommandGate

_MAX_FILES = 1024
_MAX_BYTES = 48 * 1024 * 1024
_MAX_FILE = 20 * 1024 * 1024
_LIMIT = 128 * 1024
_MAX_VIEWS = 2
_HANDLE = {"type": "string", "pattern": "[0-9a-f]{16}"}
_SIZE = {"type": "integer", "minimum": 240, "maximum": 3000}
_DELTA = {"type": "integer", "minimum": -2000, "maximum": 2000}
_ACTIONS = {"click", "type", "key", "wheel", "viewport", "reload", "focus"}


def snapshot(root: Path, output: Path) -> str:
    """Copy only the regular files of a static build and return its content digest.

    Raises:
        ValueError: hidden, linked, oversized, incomplete or changing build.
    """
    output.mkdir(mode=0o700)
    manifest: dict[str, str] = {}
    size = 0
    private = [folder.resolve() for folder in paths.protected_dirs()]
    for path in root.rglob("*"):
        if any(path.is_relative_to(folder) for folder in private):
            raise ValueError("A protected directory cannot be previewed.")
        rel = path.relative_to(root)
        info = path.lstat()
        if path.is_symlink() or reserved(rel) or path.name.startswith("."):
            raise ValueError("Hidden files and links are not previewable.")
        if stat.S_ISDIR(info.st_mode):
            continue
        size += info.st_size
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or size > _MAX_BYTES
            or info.st_size > _MAX_FILE
            or len(manifest) >= _MAX_FILES
        ):
            raise ValueError("Build exceeds limits or contains a link.")
        with (
            project.parent(root, rel) as fd,
            os.fdopen(
                os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
            ) as stream,
        ):
            data = stream.read(_MAX_FILE + 1)
            after = os.fstat(stream.fileno())
        if project.revision(info) != project.revision(after) or len(data) != info.st_size:
            raise ValueError("Build changed while copying.")
        dest = output / rel
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o400)
        manifest[rel.as_posix()] = digest(data)
    if "index.html" not in manifest:
        raise ValueError("Build the static project with index.html first.")
    return digest(json.dumps(manifest, sort_keys=True).encode())


def _command(args: dict[str, Any]) -> list[str]:
    action = args["action"]
    if action == "key":
        return ["press", args["key"]]
    if action == "wheel":
        return ["mouse", "wheel", str(args["dy"]), str(args.get("dx", 0))]
    if action == "viewport":
        return ["set", "viewport", str(args["width"]), str(args["height"])]
    if action == "reload":
        return ["reload"]
    if action == "type":
        return ["fill", args["ref"], args["text"]]
    if action in {"click", "focus"}:
        return [action, args["ref"]]
    raise ValueError("Unsupported interaction.")


class _View:
    def __init__(self, root: Path, build: Path, lifetime: int) -> None:
        self.source = checks.inventory(root).key
        self.output = build.relative_to(root).as_posix()
        self.temp = tempfile.TemporaryDirectory()
        folder = Path(self.temp.name) / "build"
        try:
            self.digest = snapshot(build, folder)
            self.process = launch_preview(root, folder, self.digest)
        except BaseException:
            self.temp.cleanup()
            raise
        self.started = time.monotonic()
        self.timer = threading.Timer(lifetime, self.close)
        self.timer.name = "jarvis-preview-expiry"
        self.timer.daemon = True
        self.timer.start()

    def close(self) -> None:
        """End this private namespace and discard its profile and static copy."""
        self.timer.cancel()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=3)
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()
        self.temp.cleanup()

    def observe(self, command: list[str]) -> str:
        """Send one typed action on private pipes and bound the response.

        Raises:
            ValueError: no timely observation or a cancelled check.
        """
        source = self.process.stdout
        sink = self.process.stdin
        if not source or not sink:
            raise ValueError("No browser connection.")
        sink.write(json.dumps(command).encode() + b"\n")
        sink.flush()
        request = current_request()
        deadline = time.monotonic() + 20
        data = bytearray()
        with selectors.DefaultSelector() as poll:
            poll.register(source, selectors.EVENT_READ)
            while time.monotonic() < deadline and not (request and request.cancelled()):
                if not poll.select(0.1):
                    continue
                chunk = os.read(source.fileno(), 8192)
                data.extend(chunk)
                if not chunk or len(data) > _LIMIT:
                    break
                if data.endswith(b"\n"):
                    return data.decode()
        raise ValueError("No isolated browser observation. Reopen the preview.")


def _validate_measurement(args: dict[str, Any]) -> None:
    assertion = {"expected", "requirement"}
    if assertion.intersection(args) and not (assertion | {"metric"}) <= args.keys():
        raise ValueError("To test a value, supply requirement, metric and expected.")


def _build_directory(root: Path, path: str) -> Path:
    build = project_path(root, path)
    if build.name == "index.html" and build != root and build.is_file():
        build = build.parent
    if not build.is_dir() or not (build / "index.html").is_file():
        raise ValueError(
            "Choose a build directory containing index.html. Use . for the project root."
        )
    return build


class Previews:
    """Private preview handles live only within one runtime."""

    def __init__(self, root: Path, gate: CommandGate) -> None:
        """Keep browser state scoped to the current local root."""
        self.root = root
        self.gate = gate
        self.views: dict[str, _View] = {}

    def close(self) -> None:
        """Release all previews on session exit."""
        for view in self.views.values():
            view.close()
        self.views.clear()

    def _run(self, name: str, args: dict[str, Any]) -> Result:
        try:
            if name == "inspect":
                _validate_measurement(args)
            return self._action(name, args)
        except (OSError, ValueError, KeyError) as exc:
            reason = "The isolated browser could not start or respond."
            if isinstance(exc, KeyError):
                reason = "Use the newest preview handle or reopen the build."
            elif type(exc) is ValueError:
                reason = str(exc)
            self.gate.journal.observe("preview", "preview", "blocked", "not observed", "")
            return Result(
                f"Preview blocked. {reason}",
                ok=False,
                category="blocked",
            )

    def _action(self, name: str, args: dict[str, Any]) -> Result:
        if not self.gate.allowed():
            raise ValueError("Project permission changed.")
        for key, opened in list(self.views.items()):
            if opened.process.poll() is not None:
                self.views.pop(key).close()
        handle = str(args.get("handle", ""))
        if name == "close":
            self.views.pop(handle).close()
            return Result("Closed local preview.")
        if name == "open":
            if len(self.views) >= _MAX_VIEWS:
                raise ValueError("Close an existing preview.")
            build = _build_directory(self.root, args["path"])
            view = _View(self.root, build, args.get("lifetime", 180))
            command = ["open"]
        else:
            command = _command(args) if name == "interact" else []
            view = self.views.pop(handle)
        try:
            observed = view.observe(command)
        except BaseException:
            view.close()
            raise
        handle = secrets.token_hex(8)
        self.views[handle] = view
        stale = checks.inventory(self.root).key != view.source
        bound = self.gate.journal.builds.get(view.output) == view.source
        note = f"Local handle {handle}. Build {view.digest}. " + (
            "Source changed. Rebuild." if stale else "No screenshot sent."
        )
        if not bound:
            note += " Build unverified. Run a direct build check and reopen its output."
        if "expected" in args:
            values = json.loads(observed)["measurements"]
            row = self.gate.journal.measure(
                args, values, view.source, view.digest, stale=stale or not bound
            )
            status = row["status"]
            return Result(
                observed,
                origin=Origin.FILE,
                note=f"{note} {row['scope']}: {status}.",
                ok=status == "verified",
            )
        return Result(observed, origin=Origin.FILE, note=note, ok=not stale)

    def operations(self) -> list[Operation]:
        """Expose bounded actions only. Each observation rotates its handle."""
        interact = {
            "action": {"type": "string", "enum": sorted(_ACTIONS)},
            "ref": {"type": "string", "pattern": "@e[0-9]{1,6}"},
            "key": {
                "type": "string",
                "enum": [
                    "Tab",
                    "Shift+Tab",
                    "Enter",
                    "Escape",
                    "PageDown",
                    "PageUp",
                    "Space",
                    "End",
                    "Home",
                ],
            },
            "text": {"type": "string", "maxLength": 512},
            "dx": _DELTA,
            "dy": _DELTA,
            "width": _SIZE,
            "height": _SIZE,
        }
        inspect = {
            "handle": _HANDLE,
            "requirement": {"type": "string", "minLength": 1, "maxLength": 100},
            "metric": {
                "type": "string",
                "enum": [
                    "x",
                    "y",
                    "width",
                    "height",
                    "scrollWidth",
                    "scrollHeight",
                    "clippedCount",
                    "networkErrors",
                ],
            },
            "expected": {"type": "integer", "minimum": -1000000, "maximum": 1000000},
        }

        def schema(props: dict[str, Any], *required: str) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": props,
                "required": list(required),
                "additionalProperties": False,
            }

        return [
            Operation(
                "preview_open",
                "Open a muted build directory containing index.html. Use . for the "
                "project root. Always use the newest handle.",
                schema(
                    {
                        "path": {"type": "string", "minLength": 1, "maxLength": 200},
                        "lifetime": {"type": "integer", "minimum": 30, "maximum": 900},
                    },
                    "path",
                ),
                lambda args: self._run("open", args),
                audit_text=False,
                targets=("path",),
            ),
            Operation(
                "preview_inspect",
                "Read controls and measurements. To test a value pass requirement, "
                "metric and expected.",
                schema(inspect, "handle"),
                lambda args: self._run("inspect", args),
                audit_text=False,
                hashed=frozenset({"requirement"}),
                side_effect=False,
            ),
            Operation(
                "preview_interact",
                "Click, focus or type at @eN. Wheel dy/dx. Viewport width/height.",
                schema({"handle": _HANDLE, **interact}, "handle", "action"),
                lambda args: self._run("interact", args),
                audit_text=False,
                hashed=frozenset({"text"}),
                targets=("text",),
            ),
            Operation(
                "preview_close",
                "Discard this local browser and snapshot.",
                schema({"handle": _HANDLE}, "handle"),
                lambda args: self._run("close", args),
                audit_text=False,
                targets=(),
            ),
        ]

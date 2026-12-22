"""Opt-in, local-only static verification. Never attach to a user's own browser or server."""

from __future__ import annotations

import base64
import contextlib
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
from jarvis.client.gate import launch_preview, project_path, start_site, stop_site
from jarvis.client.instructions import reserved
from jarvis.client.recovery import digest
from jarvis.operations import Operation, Result, current_request
from jarvis.pictures import Picture, PictureError, prepare
from jarvis.policy import Origin

if TYPE_CHECKING:
    from jarvis.client.gate import CommandGate

_ASSETS = frozenset(
    [
        ".html",
        ".css",
        ".js",
        ".mjs",
        ".svg",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".avif",
        ".gif",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".pdf",
        ".webmanifest",
    ]
)
_MAX_FILES = 1024
_MAX_BYTES = 48 * 1024 * 1024
_MAX_FILE = 20 * 1024 * 1024
_LIMIT = 128 * 1024
_MAX_FRAME = 4 * 1024 * 1024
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
    required = {
        "key": ("key",),
        "wheel": ("dy",),
        "viewport": ("width",),
        "click": ("ref",),
        "focus": ("ref",),
        "type": ("ref", "text"),
    }
    for field in required.get(action, ()):
        if field not in args:
            raise ValueError(f"Provide {field} for {action}. Keep the same handle.")
    if action == "key":
        return ["press", args["key"]]
    if action == "wheel":
        return ["mouse", "wheel", str(args["dy"]), str(args.get("dx", 0))]
    if action == "viewport":
        return ["set", "viewport", str(args["width"]), str(args.get("height", 800))]
    if action == "reload":
        return ["reload"]
    if action == "type":
        return ["fill", "@" + args["ref"].removeprefix("@"), args["text"]]
    if action in {"click", "focus"}:
        return [action, "@" + args["ref"].removeprefix("@")]
    raise ValueError("Unsupported interaction.")


def _pixels(data: bytes) -> Picture | None:
    if not data or len(data) > _MAX_FRAME:
        return None
    try:
        return prepare(
            base64.b64decode(data, validate=True),
            "preview.png",
            max_side=1280,
            max_pixels=9_000_000,
            max_png_bytes=512 * 1024,
            drop_metadata=True,
        )
    except PictureError, ValueError:
        return None


class _View:
    def __init__(self, root: Path, build: Path, lifetime: int) -> None:
        self.picture: Picture | None = None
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
        self.picture = None
        source = self.process.stdout
        sink = self.process.stdin
        if not source or not sink:
            raise ValueError("No browser connection.")
        sink.write(json.dumps(command).encode() + b"\n")
        sink.flush()
        request = current_request()
        deadline = time.monotonic() + 20
        limit = _LIMIT + _MAX_FRAME if command[:1] == ["capture"] else _LIMIT
        data = bytearray()
        with selectors.DefaultSelector() as poll:
            poll.register(source, selectors.EVENT_READ)
            while time.monotonic() < deadline and not (request and request.cancelled()):
                if not poll.select(0.1):
                    continue
                chunk = os.read(source.fileno(), 8192)
                data.extend(chunk)
                if not chunk or len(data) > limit:
                    break
                if data.endswith(b"\n"):
                    return self._decode(data, capture=command[:1] == ["capture"])
        raise ValueError("No isolated browser observation. Reopen the preview.")

    def _decode(self, data: bytearray, *, capture: bool) -> str:
        if capture:
            frame, separator, data = data.partition(b"\t")
            if not separator:
                raise ValueError("Missing preview frame.")
            self.picture = _pixels(bytes(frame))
        if len(data) > _LIMIT:
            raise ValueError("Preview observation too large.")
        return data.decode()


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


def _link_feedback(observed: str) -> str:
    metrics = json.loads(observed).get("measurements", {})
    if (
        metrics.get("brokenAnchorCount")
        or metrics.get("exampleLinkCount")
        or metrics.get("downloadMismatchCount")
    ):
        return (
            " Check links and download labels. Keep mock profiles as plain text. "
            "Remove unavailable downloads or offer a working print action."
        )
    return ""


class Previews:
    """Private preview handles live only within one runtime."""

    def __init__(self, root: Path, gate: CommandGate, *, visual: bool = False) -> None:
        """Keep browser state scoped to the current local root."""
        self.root = root
        self.gate = gate
        self.visual = visual
        self.views: dict[str, _View] = {}
        self.site = contextlib.ExitStack()

    def close(self) -> None:
        """Release all previews on session exit."""
        self.site.close()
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

    def _make_room(self, build: Path) -> None:
        if len(self.views) < _MAX_VIEWS:
            return
        output = build.relative_to(self.root).as_posix()
        source = checks.inventory(self.root).key
        for key, view in self.views.items():
            if view.output == output and view.source != source:
                self.views.pop(key).close()
                return
        raise ValueError("Close an existing preview.")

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
            build = _build_directory(self.root, args["path"])
            self._make_room(build)
            view = _View(self.root, build, args.get("lifetime", 180))
            command = ["open"]
        else:
            command = _command(args) if name == "interact" else []
            view = self.views.pop(handle)
        capture = self.visual and (
            name == "open" or args.get("action") == "viewport" or args.get("screenshot", False)
        )
        try:
            observed = view.observe(["capture", *command] if capture else command)
        except BaseException:
            view.close()
            raise
        return self._observation(args, view, observed, capture=capture)

    def _observation(
        self, args: dict[str, Any], view: _View, observed: str, *, capture: bool
    ) -> Result:
        handle = secrets.token_hex(8)
        self.views[handle] = view
        stale = checks.inventory(self.root).key != view.source
        bound = self.gate.journal.builds.get(view.output) == view.source
        picture = view.picture if capture and not stale else None
        view.picture = None
        note = f"Local handle {handle}. Build {view.digest}." + _link_feedback(observed)
        if stale:
            note += " Source changed. Rebuild."
        elif capture and not picture:
            note += " Screenshot unavailable. Use measurements only."
        if not bound:
            note += (
                " Build unverified. Use observations only for plain HTML. For compiled sites "
                "run a direct build check and reopen its output."
            )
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
                look=picture,
            )
        return Result(observed, origin=Origin.FILE, note=note, ok=not stale, look=picture)

    def site_operation(self, runtime: str) -> Operation:
        """Expose a public asset snapshot only for the lifetime of interactive chat."""
        return Operation(
            "serve_site",
            "Serve a static site with Bun on loopback until chat closes. Pass the exact "
            "entry file path, e.g. public/index.html. Its folder must contain only public "
            "assets. Omit port to pick a free one. Returns a checked URL.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "port": {"type": "integer", "minimum": 1024, "maximum": 65535},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            lambda args: self._serve(runtime, args),
            audit_text=False,
            targets=("path",),
        )

    def _serve(self, runtime: str, args: dict[str, Any]) -> Result:
        request = current_request()
        if not self.gate.allowed() or (
            request and request.blocked.intersection({"write_file", "run_command", "serve_site"})
        ):
            return Result(
                "Local serving is not permitted for this request.", ok=False, category="denied"
            )
        try:
            with contextlib.ExitStack() as stack:
                return self._launch_site(runtime, args, stack)
        except (OSError, ValueError) as exc:
            reason = str(exc) if type(exc) is ValueError else "Could not start local Bun."
            return Result(reason, ok=False, category="blocked")

    def _launch_site(
        self, runtime: str, args: dict[str, Any], stack: contextlib.ExitStack
    ) -> Result:
        build = _build_directory(self.root, args["path"])
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        assets = directory / "build"
        snapshot(build, assets)
        if any(p.is_file() and p.suffix.lower() not in _ASSETS for p in assets.rglob("*")):
            raise ValueError("Choose a folder containing only public static assets.")
        port = int(args.get("port", 0))
        label = (
            f"Serve {build.relative_to(self.root)} with Bun on 127.0.0.1 (port {port or 'auto'})"
        )
        if not self.gate.approve(label) or not self.gate.allowed():
            return Result("Serving declined.", ok=False, category="denied")
        child, actual = start_site(runtime, directory, port)
        stack.callback(stop_site, child)
        request = current_request()
        if not self.gate.allowed() or (request and request.cancelled()):
            return Result("Serving cancelled.", ok=False, category="denied")
        self.site.close()
        self.site = stack.pop_all()
        if request:
            request.served_ports[:] = [lambda: actual if child.poll() is None else None]
        return Result(
            f"Bun checked http://127.0.0.1:{actual}/ against index.html. "
            "Share that URL exactly. The site stays up until this chat closes.",
            acted=True,
            dispatched=True,
        )

    def operations(self) -> list[Operation]:
        """Expose bounded actions only. Each observation rotates its handle."""
        interact = {
            "action": {"type": "string", "enum": sorted(_ACTIONS)},
            "ref": {"type": "string", "pattern": "@?e[0-9]{1,6}"},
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
                    "ArrowLeft",
                    "ArrowRight",
                    "ArrowUp",
                    "ArrowDown",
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
                    "brokenAnchorCount",
                    "exampleLinkCount",
                    "hiddenMainCount",
                    "networkErrors",
                ],
            },
            "expected": {"type": "integer", "minimum": -1000000, "maximum": 1000000},
        }

        if self.visual:
            inspect["screenshot"] = {"type": "boolean"}
            interact["screenshot"] = {"type": "boolean"}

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
                "project root. Returns controls and measurements. Make one call at a time. "
                "Each observation replaces the handle. Use only its newest value."
                + (" Opening and resizing include a screenshot." if self.visual else ""),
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
                "Read controls and measurements from the latest handle. For plain HTML use "
                "observations only. Assertions require a verified build, requirement, "
                "metric and expected."
                + (" Set screenshot=true to see the current viewport." if self.visual else ""),
                schema(inspect, "handle"),
                lambda args: self._run("inspect", args),
                audit_text=False,
                hashed=frozenset({"requirement"}),
                side_effect=False,
            ),
            Operation(
                "preview_interact",
                "Use the latest handle once. Click, focus or type at eN or @eN. "
                "Wheel dy/dx up to 2000 pixels per action. "
                "Viewport requires width, height defaults to 800. Wait for the next handle.",
                schema({"handle": _HANDLE, **interact}, "handle", "action"),
                lambda args: self._run("interact", args),
                audit_text=False,
                hashed=frozenset({"text"}),
                clamped=frozenset({"dx", "dy"}),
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

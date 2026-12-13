#!/usr/bin/env python3
"""Build the cross-platform Jarvis tester wheel (`jarvis-tester`) without owner-only modules.

Reads the package version and pinned tester dependencies from `pyproject.toml`, copies only the
explicitly allow-listed tester modules from `src/jarvis/`, bakes `TESTER_BUILD = True` and an
optional `--server-url` into `jarvis/tester/build_info.py`, and writes a PEP 427 wheel plus a
`.sha256` checksum file. Uses only the Python standard library so it runs on Linux, macOS, and
Windows identically.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import tomllib
import zipfile
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "jarvis"
PYPROJECT = REPO / "pyproject.toml"
DIST_NAME: Final = "jarvis_tester"
PKG_NAME: Final = "jarvis-tester"

# Only lightweight, cross-OS dependencies from pyproject.toml reach the tester wheel.
TESTER_DEPS: Final = frozenset(
    {"h2", "httpcore", "httpx", "pillow", "pydantic", "tomlkit", "trafilatura"}
)

# Allow-list of directories/files under src/jarvis/ included in the tester wheel (default-deny).
ALLOWED_DIRS: Final = ("agent", "longterm", "tester")
ALLOWED_FILES: Final = (
    "__init__.py",
    "addresses.py",
    "artifacts.py",
    "audit.py",
    "cliout.py",
    "clock.py",
    "config.py",
    "config_merge.py",
    "config_migrate.py",
    "config_testers.py",
    "efforts.py",
    "filedefaults.py",
    "files.py",
    "grounding.py",
    "jsonutil.py",
    "logfiles.py",
    "memory.py",
    "model.py",
    "numbersource.py",
    "operations.py",
    "paths.py",
    "pictures.py",
    "policy.py",
    "posixutil.py",
    "profiles.py",
    "ramguard.py",
    "ratelimit.py",
    "redact.py",
    "replyguard.py",
    "secretfile.py",
    "sentences.py",
    "services.py",
    "shortcuts.py",
    "speechlang.py",
    "statefile.py",
    "statusbell.py",
    "todos.py",
    "toolgroups.py",
    "transcript.py",
    "voiceconfig.py",
    "wording.py",
    "web/__init__.py",
    "web/guard.py",
    "web/page.py",
    "web/structured.py",
)

_LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_server_url(raw: str) -> str:
    """Validate an optional `--server-url` baked into the tester wheel.

    Raises:
        ValueError: the URL is not empty and not a valid HTTPS (or loopback HTTP) origin.
    """
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if not host or "@" in parts.netloc or parts.query or parts.fragment:
        msg = "TESTER_SERVER_URL must be a canonical https:// origin without userinfo or query."
        raise ValueError(msg)
    if not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK)):
        msg = "TESTER_SERVER_URL must use https:// (plain http:// is allowed only for localhost)."
        raise ValueError(msg)
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc.lower()}{path}"


def _read_project() -> tuple[str, str, list[str]]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = data["project"]
    version = str(project["version"])
    requires_python = str(project["requires-python"])
    deps: list[str] = []
    for req in project["dependencies"]:
        name = req.split("==")[0].split(">=")[0].split("<=")[0].split(";")[0].strip().lower()
        if name in TESTER_DEPS:
            deps.append(req)
    return version, requires_python, sorted(deps)


def _render_build_info(server_url: str) -> bytes:
    source = (
        '"""Build-time markers for the tester distribution (ADR 0061)."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Final\n\n"
        "TESTER_BUILD: Final[bool] = True\n"
        f"DEFAULT_SERVER_URL: Final[str] = {server_url!r}\n"
    )
    return source.encode("utf-8")


def _collect_sources(server_url: str) -> list[tuple[str, bytes]]:
    entries: dict[str, bytes] = {}
    for rel in ALLOWED_FILES:
        src = SRC / rel
        if not src.is_file():
            msg = f"Missing allow-listed tester module: {src}"
            raise FileNotFoundError(msg)
        entries[f"jarvis/{rel}"] = src.read_bytes()
    for folder in ALLOWED_DIRS:
        base = SRC / folder
        for file in sorted(base.rglob("*.py")):
            if "__pycache__" in file.parts:
                continue
            rel = file.relative_to(SRC).as_posix()
            entries[f"jarvis/{rel}"] = file.read_bytes()
    entries["jarvis/tester/build_info.py"] = _render_build_info(server_url)
    return sorted(entries.items())


def _record_line(arcname: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
    return f"{arcname},sha256={digest},{len(data)}"


def _metadata(version: str, requires_python: str, deps: list[str]) -> bytes:
    lines = [
        "Metadata-Version: 2.3",
        f"Name: {PKG_NAME}",
        f"Version: {version}",
        "Summary: Jarvis tester CLI: local tools with your owner's remote model gateway.",
        "License: GPL-3.0-or-later",
        f"Requires-Python: {requires_python}",
        *(f"Requires-Dist: {dep}" for dep in deps),
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def build_wheel(out_dir: Path, *, server_url: str = "") -> Path:
    """Build `jarvis_tester-<version>-py3-none-any.whl` and its `.sha256` file in `out_dir`."""
    normalized_url = validate_server_url(server_url)
    version, requires_python, deps = _read_project()
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / f"{DIST_NAME}-{version}-py3-none-any.whl"
    dist_info = f"{DIST_NAME}-{version}.dist-info"

    files = _collect_sources(normalized_url)
    wheel_meta = (
        b"Wheel-Version: 1.0\n"
        b"Generator: jarvis-build-tester\n"
        b"Root-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )
    entry_points = b"[console_scripts]\njarvis = jarvis.tester.dispatch:main\n"
    files.append((f"{dist_info}/METADATA", _metadata(version, requires_python, deps)))
    files.append((f"{dist_info}/WHEEL", wheel_meta))
    files.append((f"{dist_info}/entry_points.txt", entry_points))
    license_file = REPO / "LICENSE"
    if license_file.is_file():
        files.append((f"{dist_info}/licenses/LICENSE", license_file.read_bytes()))

    records: list[str] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in sorted(files):
            info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
            records.append(_record_line(arcname, data))
        record_arc = f"{dist_info}/RECORD"
        records.append(f"{record_arc},,")
        record_info = zipfile.ZipInfo(record_arc, date_time=(2026, 1, 1, 0, 0, 0))
        record_info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(record_info, ("\n".join(records) + "\n").encode("utf-8"))

    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    (wheel_path.with_suffix(".whl.sha256")).write_text(
        f"{digest}  {wheel_path.name}\n", encoding="utf-8"
    )
    return wheel_path


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for building the tester wheel."""
    parser = argparse.ArgumentParser(description="Build the Jarvis tester wheel.")
    parser.add_argument("--out", type=Path, default=REPO / "dist" / "tester", help="output folder")
    parser.add_argument(
        "--server-url",
        default="",
        help="optional gateway HTTPS URL baked into jarvis/tester/build_info.py",
    )
    args = parser.parse_args(argv)
    wheel = build_wheel(args.out, server_url=args.server_url)
    print(f"Built tester wheel: {wheel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

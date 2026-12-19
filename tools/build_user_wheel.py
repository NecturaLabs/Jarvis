#!/usr/bin/env python3
"""Build the cross-platform Jarvis user wheel (`jarvis`) from `packages/jarvis/`.

Reads version and dependencies from `packages/jarvis/pyproject.toml`, bundles all Python sources
and prompt assets from `packages/jarvis/src/jarvis/`, bakes an optional `--server-url` into
`jarvis/client/build_info.py`, and writes a PEP 427 wheel plus a `.sha256` checksum file.
Standard library only so it runs identically on Linux, macOS, and Windows.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, TypedDict
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO / "packages" / "jarvis"
SRC = PKG_ROOT / "src" / "jarvis"
PYPROJECT = PKG_ROOT / "pyproject.toml"
DIST_NAME: Final = "jarvis"
PKG_NAME: Final = "jarvis"

_LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_INCLUDED_SUFFIXES: Final = frozenset({".py", ".md"})


def validate_server_url(raw: str) -> str:
    """Validate an optional `--server-url` baked into the user wheel.

    Raises:
        ValueError: the URL is not empty and not a valid HTTPS (or loopback HTTP) origin.
    """
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if not host or "@" in parts.netloc or parts.query or parts.fragment:
        msg = "JARVIS_DEFAULT_SERVER_URL must be a canonical https:// origin without userinfo."
        raise ValueError(msg)
    if not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK)):
        msg = (
            "JARVIS_DEFAULT_SERVER_URL must use https:// "
            "(plain http:// is allowed only for localhost)."
        )
        raise ValueError(msg)
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc.lower()}{path}"


class _Package(TypedDict):
    version: str
    dependencies: list[dict[str, str]]


def _pins(packages: dict[str, _Package], roots: list[dict[str, str]]) -> list[str]:
    """Traverse only the client part of the lock, carrying conditional dependency edges."""
    found: dict[str, set[str]] = {}

    def visit(edge: dict[str, str], condition: str = "") -> None:
        name = edge["name"]
        if marker := edge.get("marker"):
            condition = f"({condition}) and ({marker})" if condition else marker
        conditions = found.setdefault(name, set())
        if "" in conditions or condition in conditions:
            return
        conditions.add(condition)
        for child in packages[name].get("dependencies", []):
            visit(child, condition)

    for edge in roots:
        visit(edge)
    return [
        f"{name}=={packages[name]['version']}"
        + ("" if "" in markers else "; " + " or ".join(sorted(markers)))
        for name, markers in sorted(found.items())
    ]


def release_number() -> int:
    """Count commits reachable from the release, accepting a count from a full checkout.

    Raises:
        ValueError: the number is outside the range supported by existing clients.
    """
    supplied = os.environ.get("JARVIS_BUILD_NUMBER")
    if supplied is None:
        git = ["git", "-C", str(REPO)]
        shallow = subprocess.check_output([*git, "rev-parse", "--is-shallow-repository"], text=True)
        if shallow.strip() != "false":
            raise ValueError("Set JARVIS_BUILD_NUMBER from a full checkout or fetch full history.")
        supplied = subprocess.check_output([*git, "rev-list", "--count", "HEAD"], text=True)
    number = int(supplied)
    if not 0 < number < 10**10:
        raise ValueError("JARVIS_BUILD_NUMBER must be a positive integer below 10 billion.")
    return number


def _render_build_info(server_url: str, update_source: str, build_number: int) -> bytes:
    date = datetime.now(UTC).strftime("%d/%m/%Y") if build_number else ""
    source = (
        '"""Build-time markers for the Jarvis user CLI package (ADR 0062)."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Final\n\n"
        "TESTER_BUILD: Final[bool] = True\n"
        f"BUILD_NUMBER: Final[int] = {build_number}\n"
        f"BUILD_DATE: Final[str] = {date!r}\n"
        f"UPDATE_SOURCE: Final[str] = {update_source!r}\n"
        f"DEFAULT_SERVER_URL: Final[str] = {server_url!r}\n"
    )
    return source.encode("utf-8")


def _collect_sources(info: bytes) -> list[tuple[str, bytes]]:
    entries: dict[str, bytes] = {}
    for file in sorted(SRC.rglob("*")):
        if not file.is_file() or "__pycache__" in file.parts:
            continue
        if file.suffix not in _INCLUDED_SUFFIXES and file != SRC / "client/office_namespaces.xml":
            continue
        rel = file.relative_to(SRC).as_posix()
        entries[f"jarvis/{rel}"] = file.read_bytes()
    entries["jarvis/client/build_info.py"] = info
    return sorted(entries.items())


def _record_line(arcname: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
    return f"{arcname},sha256={digest},{len(data)}"


def _metadata(version: str, requires_python: str, deps: list[str]) -> bytes:
    lines = [
        "Metadata-Version: 2.3",
        f"Name: {PKG_NAME}",
        f"Version: {version}",
        "Summary: Jarvis cross-platform CLI and inline TUI.",
        "License: GPL-3.0-or-later",
        f"Requires-Python: {requires_python}",
        *(f"Requires-Dist: {dep}" for dep in deps),
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _read_project() -> tuple[str, str, list[str], bytes]:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    version, requires_python = project["version"], project["requires-python"]
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    packages = {pkg["name"]: pkg for pkg in lock["package"]}
    client = packages["jarvis"]
    deps = _pins(packages, client["dependencies"])
    voice = {
        group: _pins(packages, roots) for group, roots in client["optional-dependencies"].items()
    }
    return version, requires_python, deps, json.dumps(voice).encode()


def build_wheel(
    out_dir: Path, *, server_url: str = "", update_source: str = "", build_number: int | None = None
) -> Path:
    """Build `jarvis-<version>-py3-none-any.whl` and its `.sha256` file in `out_dir`.

    Raises:
        ValueError: the server or update source is invalid.
    """
    server_url = validate_server_url(server_url)
    version, requires_python, deps, voice = _read_project()
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / f"{DIST_NAME}-{version}-py3-none-any.whl"
    dist_info = f"{DIST_NAME}-{version}.dist-info"

    if update_source and not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]+)?", update_source):
        raise ValueError("Expected an HTTPS installer origin.")
    if build_number is None:
        build_number = release_number() if update_source else 0
    files = _collect_sources(_render_build_info(server_url, update_source, build_number))
    files.append(("jarvis/voice_client/packages.json", voice))
    if update_source:
        files.append(
            ("jarvis/_site.json", json.dumps({"build": build_number, "requires": deps}).encode())
        )
    files.append(
        (
            f"{dist_info}/WHEEL",
            (
                b"Wheel-Version: 1.0\n"
                b"Generator: jarvis-build-user-wheel\n"
                b"Root-Is-Purelib: true\n"
                b"Tag: py3-none-any\n"
            ),
        )
    )
    files.append((f"{dist_info}/METADATA", _metadata(version, requires_python, deps)))

    files.append(
        (f"{dist_info}/entry_points.txt", b"[console_scripts]\njarvis = jarvis.cli:main\n")
    )
    license_file = PKG_ROOT / "LICENSE"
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
    if update_source:
        (out_dir / "latest.json").write_text(
            json.dumps({"version": version, "sha256": digest, "build": build_number}) + "\n",
            encoding="utf-8",
        )
    return wheel_path


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for building the user wheel."""
    default_url = os.environ.get("JARVIS_DEFAULT_SERVER_URL") or os.environ.get(
        "TESTER_SERVER_URL", ""
    )
    parser = argparse.ArgumentParser(description="Build the Jarvis cross-platform user wheel.")
    parser.add_argument("--out", type=Path, default=REPO / "dist" / "user", help="output folder")
    parser.add_argument(
        "--server-url",
        default=default_url,
        help="optional default backend HTTPS URL baked into jarvis/client/build_info.py",
    )
    args = parser.parse_args(argv)
    wheel = build_wheel(args.out, server_url=args.server_url, build_number=release_number())
    print(f"Built user wheel: {wheel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

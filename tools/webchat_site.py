#!/usr/bin/env python3
"""Build the browser chat's page as a static site for a host such as Netlify.

The page talks to a Jarvis Chat backend at `--api` (started with `--page` set to this site's
origin), so it can be served apart from the PC. The output folder holds the page, its
`_headers` (the same security headers the backend sends, with the backend added to
`connect-src`) and `_redirects`. Deploy it with, for example:

    python3 tools/webchat_site.py --api https://chat-api.example.com --out /tmp/site
    netlify deploy --dir /tmp/site --prod --site <site id>
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

UI = Path(__file__).resolve().parents[1] / "packages/jarvis-host/src/jarvis_host" / "webchat" / "ui"
FONT_ASSETS = (
    "schibsted-grotesk-latin.woff2",
    "schibsted-grotesk-latin-ext.woff2",
    "young-serif-jarvis.woff2",
    "ibm-plex-sans-latin.woff2",
    "ibm-plex-sans-latin-ext.woff2",
    "ibm-plex-sans-hebrew-400.woff2",
    "ibm-plex-sans-hebrew-600.woff2",
    "ibm-plex-mono-400-latin.woff2",
    "ibm-plex-mono-500-latin.woff2",
)
# Math typesetting: KaTeX's fonts, and its script, which loads only when a reply holds math.
KATEX_ASSETS = (*sorted(font.name for font in UI.glob("KaTeX_*.woff2")), "chat-katex.js")
LEAF_ASSETS = (
    *FONT_ASSETS,
    *KATEX_ASSETS,
    "chat-wake.js",
    "wake-engine.wasm.gz",
    "theme.js",
    "recorder.js",
    "mark.svg",
    "mark-busy.svg",
    "mark-ready.svg",
    "google-signin.png",
)
PAGES = ("index.html", "terms.html")
AVATARS = "https://cdn.discordapp.com https://lh3.googleusercontent.com"


def origin(value: str) -> str:
    """Validate that `value` is a canonical HTTPS origin without userinfo.

    Raises:
        argparse.ArgumentTypeError: `value` is not a canonical HTTPS origin.
    """
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or "@" in parts.netloc
        or value != f"https://{parts.netloc.lower()}"
    ):
        msg = "Use the backend's canonical HTTPS origin, such as https://chat-api.example.com."
        raise argparse.ArgumentTypeError(msg)
    return value


def _hashed_name(name: str, data: bytes) -> str:
    stem, dot, suffix = name.partition(".")
    digest = hashlib.sha256(data).hexdigest()[:8]
    return f"{stem}.{digest}{dot}{suffix}"


def _rewrite(text: str, mapping: dict[str, str]) -> str:
    for original, hashed in mapping.items():
        text = text.replace(f'"/{original}"', f'"/{hashed}"')
        text = text.replace(f"'/{original}'", f"'/{hashed}'")
        text = text.replace(f"url(/{original})", f"url(/{hashed})")
        text = text.replace(f'import("./{original}")', f'import("./{hashed}")')
    return text


def _copy_voice_demos(out: Path) -> str:
    """Copy pre-generated voice demo MP3s into `out/voice-demos/` and return their digest.

    Raises:
        SystemExit: no voice demo MP3 clips are bundled under `UI / "voice-demos"`.
    """
    clips = sorted((UI / "voice-demos").glob("*.mp3"))
    if not clips:
        msg = "No voice demo MP3 clips found under src/jarvis/webchat/ui/voice-demos"
        raise SystemExit(msg)
    demos_out = out / "voice-demos"
    demos_out.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    for clip in clips:
        clip_data = clip.read_bytes()
        (demos_out / clip.name).write_bytes(clip_data)
        digest.update(clip.name.encode("utf-8"))
        digest.update(clip_data)
    return digest.hexdigest()[:8]


CLIENT = Path(__file__).with_name("web-client")
TARGETS = (  # Macs with an Intel processor are paused (2026-12-26); they keep the build they have
    "aarch64-unknown-linux-musl",
    "aarch64-apple-darwin",
    "aarch64-pc-windows-msvc",
    "x86_64-unknown-linux-musl",
    "x86_64-pc-windows-msvc",
)


def _binary(page: str, path: Path) -> bytes:
    """Carry pinned files forward from the live site on automatic rebuilds."""
    return subprocess.run(
        [
            "curl",
            "--disable",
            "--fail",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--max-filesize",
            "67108864",
            "--retry",
            "2",
            f"{page}/{path.as_posix()}",
        ],
        check=True,
        stdout=subprocess.PIPE,
        timeout=180,
    ).stdout


def _installers(api: str, page: str, out: Path, client_dir: Path | None) -> str:
    """Bundle the verified binaries and generate the two platform installers.

    Raises:
        ValueError: an origin or client digest is invalid.
    """
    for value in (api, page):
        if not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]+)?", value):
            raise ValueError("Expected a plain HTTPS origin for the client installer.")
    pins = json.loads((CLIENT / "sha256.json").read_text(encoding="utf-8"))
    lines: dict[str, list[str]] = {"sh": [], "ps1": []}
    builds: set[int] = set()
    for target in TARGETS:
        expected = pins[target]
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError(f"Invalid SHA256 for {target}")
        windows = target.endswith("-msvc")
        name = f"jarvis-{target}" + (".exe" if windows else "")
        path = Path("cli") / expected / name
        data = (client_dir / name).read_bytes() if client_dir else _binary(page, path)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"SHA256 mismatch for {name}")
        identities = re.findall(
            rb"JARVIS-WEB:([0-9]+):" + re.escape(f"{target}:{page};".encode()), data
        )
        if not identities:
            raise ValueError(f"Missing release identity for {name}")
        builds.update(map(int, identities))
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_bytes(data)
        if windows:
            lines["ps1"].append(f"'{target}' = '{expected}'")
        else:
            lines["sh"].append(f"{target}) expected={expected} ;;")
    if len(builds) != 1:
        raise ValueError("Mixed Jarvis Web builds")
    build_number = builds.pop()
    (out / "cli/release.json").write_text(
        json.dumps({"build": build_number, "sha256": pins}), encoding="utf-8"
    )
    for suffix, entries in lines.items():
        script = (CLIENT / f"install.{suffix}.in").read_text(encoding="utf-8")
        script = script.replace("@@PAGE@@", page).replace("@@API@@", api)
        (out / f"install.{suffix}").write_text(
            script.replace("@@HASHES@@", "\n  ".join(entries)), encoding="utf-8"
        )
    return f'<meta name="jarvis-install" content="{page}">'


def build(api: str, out: Path, *, page: str = "", client_dir: Path | None = None) -> None:
    """Write the page, pointed at `api`, with content-hashed assets and host settings into `out`.

    Raises:
        SystemExit: the page has no place to name the backend.
    """
    out.mkdir(parents=True, exist_ok=True)
    client = _installers(api, page, out, client_dir) if page else ""
    hashed: dict[str, str] = {}
    for name in LEAF_ASSETS:
        data = (UI / name).read_bytes()
        target = _hashed_name(name, data)
        (out / target).write_bytes(data)
        hashed[name] = target

    # Rewrite font and asset references inside chat.css and chat.js before hashing them.
    chat_css = _rewrite((UI / "chat.css").read_text(encoding="utf-8"), hashed).encode("utf-8")
    hashed["chat.css"] = _hashed_name("chat.css", chat_css)
    (out / hashed["chat.css"]).write_bytes(chat_css)

    chat_js = _rewrite((UI / "chat.js").read_text(encoding="utf-8"), hashed).encode("utf-8")
    hashed["chat.js"] = _hashed_name("chat.js", chat_js)
    (out / hashed["chat.js"]).write_bytes(chat_js)

    demos_digest = _copy_voice_demos(out)

    marker = '<meta name="jarvis-api" content="">'
    build_marker = '<meta name="jarvis-build" content="">'
    build_id = ""
    for name in PAGES:
        html = _rewrite((UI / name).read_text(encoding="utf-8"), hashed)
        if name == "index.html":
            if marker not in html:
                msg = "index.html has no jarvis-api meta tag to fill"
                raise SystemExit(msg)
            html = html.replace(
                marker,
                f'<meta name="jarvis-api" content="{api}">\n  {client}\n'
                f'  <link rel="preconnect" href="{api}" crossorigin>',
            )
            build_id = hashlib.sha256(
                ("".join(sorted(hashed.values())) + demos_digest + html).encode("utf-8")
            ).hexdigest()[:8]
            if build_marker in html:
                html = html.replace(
                    build_marker, f'<meta name="jarvis-build" content="{build_id}">'
                )
        (out / name).write_text(html, encoding="utf-8")
    (out / "version.json").write_text(json.dumps({"build": build_id}) + "\n", encoding="utf-8")

    csp = (
        "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
        f"connect-src 'self' {api} {api.replace('https:', 'wss:')}; "
        f"img-src 'self' blob: {AVATARS}; "
        f"frame-src {api}/api/artifact/preview; "
        "media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'"
    )
    immutable_rules = "".join(
        f"\n/{target}\n  Cache-Control: public, max-age=31536000, immutable\n"
        for target in hashed.values()
    )
    (out / "_headers").write_text(
        "/*\n"
        f"  Content-Security-Policy: {csp}\n"
        "  X-Content-Type-Options: nosniff\n"
        "  Referrer-Policy: no-referrer\n"
        "  Strict-Transport-Security: max-age=86400\n"
        "  Permissions-Policy: microphone=(self), camera=(), geolocation=(), payment=(), usb=()\n"
        "  Cache-Control: no-cache\n"
        f"{immutable_rules}"
        "\n/install.ps1\n  Content-Type: text/plain; charset=utf-8\n"
        "/install.sh\n  Content-Type: text/plain; charset=utf-8\n"
        "\n/voice-demos/*\n"
        "  Cache-Control: public, max-age=86400\n",
        "utf-8",
    )
    (out / "_redirects").write_text("/terms /terms.html 200\n/device /index.html 200\n", "utf-8")


def main() -> None:
    """Parse the backend's origin and the output folder, then build the site."""
    parser = argparse.ArgumentParser(description="Build the browser chat page as a static site.")
    parser.add_argument("--api", type=origin, required=True, help="the backend's HTTPS origin")
    parser.add_argument("--out", type=Path, required=True, help="the folder to write")
    parser.add_argument(
        "--page",
        type=origin,
        default=os.environ.get("URL") if os.environ.get("NETLIFY") else None,
        help="Public site origin for the CLI and ACP installers (automatic on Netlify).",
    )
    parser.add_argument("--client-dir", type=Path, help="Folder with all six native binaries")
    args = parser.parse_args()
    build(args.api, args.out, page=args.page or "", client_dir=args.client_dir)
    print(f"Wrote the page for {args.api} to {args.out}")


if __name__ == "__main__":
    main()

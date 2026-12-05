#!/usr/bin/env python3
"""Build the browser chat's page as a static site for a host such as Netlify.

The page talks to a Jarvis Chat backend at `--api` (started with `--page` set to this site's
origin), so it can be served apart from the PC. The output folder holds the page, its
`_headers` (the same security headers the backend sends, with the backend added to
`connect-src`) and `_redirects`. Deploy it with, for example:

    uv run python tools/webchat_site.py --api https://chat-api.example.com --out /tmp/site
    netlify deploy --dir /tmp/site --prod --site <site id>
"""

import argparse
import shutil
from pathlib import Path
from urllib.parse import urlsplit

UI = Path(__file__).resolve().parents[1] / "src" / "jarvis" / "webchat" / "ui"
FILES = ("index.html", "chat.css", "chat.js", "theme.js", "recorder.js", "mark.svg", "terms.html")
AVATARS = "https://cdn.discordapp.com"


def _origin(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or value != f"https://{parts.netloc}":
        msg = "Use the backend's canonical HTTPS origin, such as https://chat-api.example.com."
        raise argparse.ArgumentTypeError(msg)
    return value


def build(api: str, out: Path) -> None:
    """Write the page, pointed at `api`, and its host settings into `out`.

    Raises:
        SystemExit: the page has no place to name the backend.
    """
    out.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copyfile(UI / name, out / name)
    page = out / "index.html"
    marker = '<meta name="jarvis-api" content="">'
    html = page.read_text(encoding="utf-8")
    if marker not in html:
        msg = "index.html has no jarvis-api meta tag to fill"
        raise SystemExit(msg)
    page.write_text(html.replace(marker, f'<meta name="jarvis-api" content="{api}">'), "utf-8")
    csp = (
        f"default-src 'self'; connect-src 'self' {api}; img-src 'self' {AVATARS}; "
        "media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'"
    )
    (out / "_headers").write_text(
        "/*\n"
        f"  Content-Security-Policy: {csp}\n"
        "  X-Content-Type-Options: nosniff\n"
        "  Referrer-Policy: no-referrer\n"
        "  Permissions-Policy: microphone=(self), camera=(), geolocation=(), payment=(), usb=()\n"
        "  Cache-Control: no-cache\n",
        "utf-8",
    )
    (out / "_redirects").write_text("/terms /terms.html 200\n", "utf-8")


def main() -> None:
    """Parse the backend's origin and the output folder, then build the site."""
    parser = argparse.ArgumentParser(description="Build the browser chat page as a static site.")
    parser.add_argument("--api", type=_origin, required=True, help="the backend's HTTPS origin")
    parser.add_argument("--out", type=Path, required=True, help="the folder to write")
    args = parser.parse_args()
    build(args.api, args.out)
    print(f"Wrote the page for {args.api} to {args.out}")


if __name__ == "__main__":
    main()

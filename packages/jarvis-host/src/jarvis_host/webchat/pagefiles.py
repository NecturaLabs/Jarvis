"""The page's built files, as the web chat's server sends them, and the policy they run under."""

import hashlib
from pathlib import Path

from jarvis_host import voices
from jarvis_host.webchat.auth import GOOGLE_AVATAR_ORIGIN

ASSET_DIR = Path(__file__).parent / "ui"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/device": ("index.html", "text/html; charset=utf-8"),  # a tester allows `jarvis login` here
    "/chat.css": ("chat.css", "text/css; charset=utf-8"),
    "/chat.js": ("chat.js", "text/javascript; charset=utf-8"),
    "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
    "/mark.svg": ("mark.svg", "image/svg+xml"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/mark-busy.svg": ("mark-busy.svg", "image/svg+xml"),
    "/mark-ready.svg": ("mark-ready.svg", "image/svg+xml"),
    "/google-signin.png": ("google-signin.png", "image/png"),
    "/recorder.js": ("recorder.js", "text/javascript; charset=utf-8"),
    # Hands-free listening: the wake word's worker and its engine, loaded when it is turned on.
    "/chat-wake.js": ("chat-wake.js", "text/javascript; charset=utf-8"),
    "/wake-engine.wasm.gz": ("wake-engine.wasm.gz", "application/gzip"),
    "/schibsted-grotesk-latin.woff2": ("schibsted-grotesk-latin.woff2", "font/woff2"),
    "/schibsted-grotesk-latin-ext.woff2": ("schibsted-grotesk-latin-ext.woff2", "font/woff2"),
    "/young-serif-jarvis.woff2": ("young-serif-jarvis.woff2", "font/woff2"),
    "/ibm-plex-sans-latin.woff2": ("ibm-plex-sans-latin.woff2", "font/woff2"),
    "/ibm-plex-sans-latin-ext.woff2": ("ibm-plex-sans-latin-ext.woff2", "font/woff2"),
    "/ibm-plex-sans-hebrew-400.woff2": ("ibm-plex-sans-hebrew-400.woff2", "font/woff2"),
    "/ibm-plex-sans-hebrew-600.woff2": ("ibm-plex-sans-hebrew-600.woff2", "font/woff2"),
    "/ibm-plex-mono-400-latin.woff2": ("ibm-plex-mono-400-latin.woff2", "font/woff2"),
    "/ibm-plex-mono-500-latin.woff2": ("ibm-plex-mono-500-latin.woff2", "font/woff2"),
    "/terms": ("terms.html", "text/html; charset=utf-8"),
    # Math typesetting: the script loads when a reply first holds math, each font when it is used.
    "/chat-katex.js": ("chat-katex.js", "text/javascript; charset=utf-8"),
    **{
        f"/{font.name}": (font.name, "font/woff2")
        for font in sorted(ASSET_DIR.glob("KaTeX_*.woff2"))
    },
    **{
        f"/voice-demos/{voice.id}.mp3": (f"voice-demos/{voice.id}.mp3", "audio/mpeg")
        for voice in voices.VOICES
        if voice.prefix == voices.KOKORO
    },
    **{
        f"/voice-demos/bluetts_{voice.id}.mp3": (
            f"voice-demos/bluetts_{voice.id}.mp3",
            "audio/mpeg",
        )
        for voice in voices.BLUETTS_VOICES
    },
}
AVATARS = f"https://cdn.discordapp.com {GOOGLE_AVATAR_ORIGIN}"
CSP = (
    # WebAssembly runs the wake word's engine; no other code is allowed by it.
    f"default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; img-src 'self' blob: {AVATARS}; "
    "media-src 'self' blob:; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def _ui_build() -> str:
    """Fingerprint the shipped UI files so open tabs notice a newly deployed backend."""
    digest = hashlib.sha256()
    for name in sorted({asset[0] for asset in ASSETS.values()}):
        path = ASSET_DIR / name
        if path.is_file():
            digest.update(name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:8]


UI_BUILD = _ui_build()

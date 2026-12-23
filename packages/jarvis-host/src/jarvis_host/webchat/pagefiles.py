"""The page's built files, as the web chat's server sends them, and the policy they run under."""

import hashlib
from pathlib import Path

from jarvis import contract
from jarvis_host import voices

ASSET_DIR = Path(__file__).parent / "ui"
_PAGE = contract.page()
_FONTS: dict[str, str] = _PAGE["fonts"]
_DEMOS: dict[str, str] = _PAGE["demos"]


def _demo(name: str) -> tuple[str, tuple[str, str]]:
    path = f"{_DEMOS['folder']}/{name}.mp3"
    return f"/{path}", (path, _DEMOS["type"])


# Each address of a file, with the file and its type.
ASSETS: dict[str, tuple[str, str]] = {
    **{path: (name, kind) for path, (name, kind) in _PAGE["files"].items()},
    # Math typesetting: the browser loads each font when it is used.
    **{
        f"/{font.name}": (font.name, _FONTS["type"])
        for font in sorted(ASSET_DIR.glob(f"{_FONTS['starts']}*{_FONTS['ends']}"))
    },
    **dict(_demo(voice.id) for voice in voices.VOICES if voice.prefix == voices.KOKORO),
    **dict(_demo(f"bluetts_{voice.id}") for voice in voices.BLUETTS_VOICES),
}
_SIGN_IN = contract.sign_in()
AVATARS = f"{_SIGN_IN['discord']['pictures']} {_SIGN_IN['google']['pictures']}"
# WebAssembly runs the wake word's engine; no other code is allowed by it.
CSP: str = _PAGE["policy"].format(pictures=AVATARS)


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

"""Recognize UTF-8 and BOM-marked UTF-16 without guessing from a filename."""

import codecs

from jarvis import contract

BINARY_PROBE = 8192
_SAID: dict[str, str] = contract.FILES["append"]  # after the name of the file


def text_encoding(data: bytes) -> tuple[str, int] | None:
    """Return the encoding and BOM length, or None for binary or unsupported UTF-32."""
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return None
    if data.startswith(codecs.BOM_UTF16_LE):
        return "utf-16-le", len(codecs.BOM_UTF16_LE)
    if data.startswith(codecs.BOM_UTF16_BE):
        return "utf-16-be", len(codecs.BOM_UTF16_BE)
    if b"\x00" in data[:BINARY_PROBE]:
        return None
    return "utf-8", 0


def preview_text(data: bytes, *, truncated: bool = False) -> str | None:
    """Decode preview bytes; a cut-off UTF-16 character is not a binary file."""
    detected = text_encoding(data)
    if detected is None:
        return None
    encoding, bom = detected
    if not bom:
        return data.removeprefix(codecs.BOM_UTF8).decode(encoding, errors="replace")
    try:
        text = codecs.getincrementaldecoder(encoding)().decode(data[bom:], final=not truncated)
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text

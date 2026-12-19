"""Recognize UTF-8 and BOM-marked UTF-16 without guessing from a filename."""

import codecs
import os
import stat

BINARY_PROBE = 8192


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


class TextWriteError(Exception):
    """An open file does not satisfy the checks required to write text."""


def _state(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _append_bytes(fd: int, info: os.stat_result, data: bytes, limit: int) -> bytes:
    """Validate existing text on the writing descriptor and retain its encoding.

    Raises:
        TextWriteError: existing data is unsupported or cannot be validated.
    """
    probe = os.pread(fd, BINARY_PROBE, 0)
    detected = text_encoding(probe)
    unsupported = "is not supported text, so nothing was added."
    if detected is None:
        raise TextWriteError(unsupported)
    encoding, bom = detected
    if bom:
        if info.st_size > limit:
            msg = "is too large to check before adding UTF-16 text."
            raise TextWriteError(msg)
        old = os.pread(fd, info.st_size, 0)
        if (
            len(old) != info.st_size
            or preview_text(old) is None
            or _state(os.fstat(fd)) != _state(info)
        ):
            msg = "is not intact UTF-16 text, or changed before the write."
            raise TextWriteError(msg)
        return data.decode("utf-8").encode(encoding)
    try:
        codecs.getincrementaldecoder(encoding)().decode(probe, final=len(probe) >= info.st_size)
    except UnicodeDecodeError as exc:
        raise TextWriteError(unsupported) from exc
    return data


def _target_info(fd: int, *, single: bool) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        msg = "is not a regular file, so it was not written."
        raise TextWriteError(msg)
    if single and info.st_nlink > 1:
        msg = "has another name on disk (a hard link), so it was not written."
        raise TextWriteError(msg)
    return info


def write_text_fd(fd: int, data: bytes, *, append: bool, single: bool, limit: int) -> None:
    """Check the opened file, write text, and close the descriptor even on refusal."""
    try:
        info = _target_info(fd, single=single)
        if append:
            data = _append_bytes(fd, info, data, limit)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)

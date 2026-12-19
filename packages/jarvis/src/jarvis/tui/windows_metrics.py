"""Read Windows system counters without a shell or localized command output."""

from __future__ import annotations

import ctypes as c
import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from _ctypes import _CData
    from collections.abc import Callable

_dll = getattr(c, "WinDLL", c.CDLL)
_function = getattr(c, "WINFUNCTYPE", c.CFUNCTYPE)
_SYSTEM32 = 0x800
_MORE_DATA = 0x800007D2
_DOUBLE = 0x200
_MAX_BUFFER = 16 * 1024 * 1024
_ENGINE = re.compile(r"pid_\d+_(luid_0x[\da-f]+_0x[\da-f]+)_phys_(\d+)_eng_(\d+)_")


def busiest(values: dict[str, float], adapter: str = "") -> int | None:
    """Sum clients sharing one engine, then take the busiest engine on the adapter."""
    engines: dict[tuple[str, ...], float] = defaultdict(float)
    for name, value in values.items():
        match = _ENGINE.match(name.lower())
        if match and (not adapter or adapter == match[1]) and math.isfinite(value) and value >= 0:
            engines[match.groups()] += value
    return min(100, round(max(engines.values()))) if engines else None


class _Memory(c.Structure):
    _fields_ = [("length", c.c_uint32), ("load", c.c_uint32), ("sizes", c.c_uint64 * 7)]


class _Value(c.Structure):
    _fields_ = [("name", c.c_wchar_p), ("status", c.c_uint32), ("number", c.c_double)]


class _Adapter(c.Structure):
    _fields_ = [
        ("name", c.c_wchar * 128),
        ("ids", c.c_uint32 * 4),
        ("dedicated", c.c_size_t),
        ("system", c.c_size_t),
        ("shared", c.c_size_t),
        ("low", c.c_uint32),
        ("high", c.c_uint32),
    ]


def _method(obj: c.c_void_p, index: int, *arguments: type[_CData]) -> Callable[..., int]:
    table = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p)))[0]
    return _function(c.c_long, c.c_void_p, *arguments)(table[index])


def _adapter() -> tuple[str, int]:
    # IDXGIFactory::EnumAdapters and IDXGIAdapter::GetDesc. Match the LUID to PDH.
    dxgi = _dll("dxgi.dll", winmode=_SYSTEM32)
    iid = UUID("7b7166ec-21c7-44ae-b21a-c9ae321ae369").bytes_le
    factory = c.c_void_p()
    best = ("", 0)
    if dxgi.CreateDXGIFactory(iid, c.byref(factory)):
        return best
    try:
        enumerate_adapter = _method(factory, 7, c.c_uint, c.POINTER(c.c_void_p))
        for index in range(32):
            device = c.c_void_p()
            if enumerate_adapter(factory, index, c.byref(device)):
                break
            try:
                info = _Adapter()
                status = _method(device, 8, c.POINTER(_Adapter))(device, c.byref(info))
                if not status and info.dedicated > best[1]:
                    best = (f"luid_0x{info.high:08x}_0x{info.low:08x}", info.dedicated)
            finally:
                _method(device, 2)(device)
    finally:
        _method(factory, 2)(factory)
    return best


class Counters:
    """Keep a single PDH query open between samples. GPU counters are optional."""

    def __init__(self) -> None:
        """Use the native system libraries even when the project contains other DLLs."""
        self.system = _dll("kernel32.dll", winmode=_SYSTEM32)
        self.query = c.c_void_p()
        self.engine = c.c_void_p()
        self.memory = c.c_void_p()
        self.adapter, self.capacity = "", 0
        try:
            self.pdh = _dll("pdh.dll", winmode=_SYSTEM32)
            if self.pdh.PdhOpenQueryW(None, 0, c.byref(self.query)):
                return
            self.pdh.PdhAddEnglishCounterW(
                self.query, r"\GPU Engine(*)\Utilization Percentage", 0, c.byref(self.engine)
            )
            self.pdh.PdhAddEnglishCounterW(
                self.query, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, c.byref(self.memory)
            )
            self.adapter, self.capacity = _adapter()
        except OSError, AttributeError:
            self.close()

    def close(self) -> None:
        """Free native counter handles when the monitor stops."""
        if self.query:
            self.pdh.PdhCloseQuery(self.query)
            self.query = c.c_void_p()

    def times(self) -> tuple[int, int, int] | None:
        """Return cumulative idle, kernel (including idle) and user ticks."""
        idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()
        if self.system.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
            return idle.value, kernel.value, user.value
        return None

    def physical(self) -> tuple[int, int] | None:
        """Count physical bytes visible to the OS and currently available."""
        data = _Memory()
        data.length = c.sizeof(data)
        if self.system.GlobalMemoryStatusEx(c.byref(data)):
            return data.sizes[0], data.sizes[1]
        return None

    def _values(self, handle: c.c_void_p) -> dict[str, float]:
        if not handle:
            return {}
        size, count = c.c_uint32(), c.c_uint32()
        read = self.pdh.PdhGetFormattedCounterArrayW
        args = (handle, _DOUBLE, c.byref(size), c.byref(count))
        if read(*args, None) & 0xFFFFFFFF != _MORE_DATA or not 0 < size.value <= _MAX_BUFFER:
            return {}
        buf = c.create_string_buffer(size.value)
        if read(*args, buf) or count.value * c.sizeof(_Value) > len(buf):
            return {}
        return {
            item.name.lower(): item.number
            for item in (_Value * count.value).from_buffer(buf)
            if item.status in {0, 1} and item.name and math.isfinite(item.number)
        }

    def graphics(self) -> tuple[int | None, tuple[int, int] | None]:
        """Keep utilization and dedicated memory tied to the same adapter."""
        if not self.query or self.pdh.PdhCollectQueryData(self.query):
            return None, None
        load = busiest(self._values(self.engine), self.adapter)
        used = self._values(self.memory).get(self.adapter + "_phys_0")
        return load, (round(used), self.capacity) if used is not None and self.capacity else None

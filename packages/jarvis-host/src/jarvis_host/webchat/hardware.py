"""The diagnostics' hardware readings: CPU, RAM and GPU, sampled at most every 1.5 seconds."""

import threading
import time

from jarvis_host.sysinfo import Sampler, short_cpu_name

HARDWARE_TTL_S = 1.5


class _HardwareMonitor:
    """Cache static CPU/GPU names and throttle live `/proc` + `/sys` sampling across requests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sampler = Sampler()
        self._cpu_name = ""
        self._cpu_threads = 0
        self._cpu_cores = 0
        self._gpu_name = ""
        self._initialized = False
        self._sampled_at = -10.0
        self._cached: dict[str, object] | None = None

    def snapshot(self) -> dict[str, object]:
        now = time.monotonic()
        with self._lock:
            if self._cached is not None and now - self._sampled_at < HARDWARE_TTL_S:
                return self._cached
            if not self._initialized:
                specs = self._sampler.specs()
                self._cpu_name = short_cpu_name(specs.cpu_model)
                self._cpu_threads = specs.cpu_threads
                self._cpu_cores = specs.cpu_cores
                self._gpu_name = self._sampler.gpu_name()
                self._sampler.sample()  # prime CPU tick baseline
                self._initialized = True
            sample = self._sampler.sample()
            gpu = sample.gpu
            report: dict[str, object] = {
                "cpu": {
                    "name": self._cpu_name,
                    "threads": self._cpu_threads,
                    "cores": self._cpu_cores,
                    "percent": sample.cpu_percent,
                    "temp_c": round(sample.cpu_temperature_c, 1)
                    if sample.cpu_temperature_c is not None
                    else None,
                },
                "ram": {
                    "used": sample.ram_used,
                    "total": sample.ram_total,
                },
                "gpu": (
                    {
                        "name": self._gpu_name,
                        "percent": gpu.busy_percent,
                        "vram_used": gpu.vram_used,
                        "vram_total": gpu.vram_total,
                        "temp_c": round(gpu.temperature_c, 1)
                        if gpu.temperature_c is not None
                        else None,
                    }
                    if gpu is not None
                    else None
                ),
            }
            self._cached = report
            self._sampled_at = now
            return report


HARDWARE = _HardwareMonitor()

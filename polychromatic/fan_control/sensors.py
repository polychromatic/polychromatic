# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Temperature sensors for the fan control daemon.

CPU package temperature comes from hwmon (coretemp, k10temp or zenpower).
Discrete GPU temperature is read through NVML when the GPU's runtime power
management state permits querying it; NVML is initialised lazily and held for
the daemon's lifetime.
"""

import ctypes
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("polychromatic.fan")

CPU_REDISCOVER_AFTER_FAILURES = 5
NVML_TEMPERATURE_GPU = 0


def parse_cpu_temp(raw: str) -> Optional[float]:
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    celsius = value / 1000.0
    if 1.0 <= celsius <= 125.0:
        return celsius
    return None


def parse_sysfs_int(raw: str) -> Optional[int]:
    try:
        return int(raw.strip(), 10)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class RuntimePmSnapshot:
    control: Optional[str] = None
    status: Optional[str] = None
    usage: Optional[str] = None

    @classmethod
    def read(cls, directory) -> "RuntimePmSnapshot":
        def _value(filename):
            try:
                return (Path(directory) / filename).read_text().strip()
            except OSError:
                return None

        return cls(
            control=_value("control"),
            status=_value("runtime_status"),
            usage=_value("runtime_usage"),
        )

    def should_query_gpu(self) -> bool:
        if self.control != "auto":
            return True
        if self.status != "active":
            return False
        if self.usage is None:
            return True
        try:
            users = int(self.usage, 10)
        except ValueError:
            return True
        return users > 0

    def gpu_asleep(self) -> bool:
        return self.status == "suspended"


@dataclass(frozen=True)
class Readings:
    cpu_temp_c: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_asleep: bool = False


class NvmlReader:
    """Minimal NVML binding using ctypes so no extra Python module is needed."""

    UNTRIED = "untried"
    READY = "ready"
    UNAVAILABLE = "unavailable"

    def __init__(self):
        self.state = self.UNTRIED
        self.lib = None
        self.handle = None

    def _initialise(self) -> bool:
        if self.state == self.READY:
            return True
        if self.state == self.UNAVAILABLE:
            return False
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            lib.nvmlInit_v2.restype = ctypes.c_int
            if lib.nvmlInit_v2() != 0:
                raise RuntimeError("nvmlInit_v2 failed")
            handle = ctypes.c_void_p()
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [
                ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
            ]
            lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                raise RuntimeError("no NVML device")
            lib.nvmlDeviceGetTemperature.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)
            ]
            lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
            lib.nvmlShutdown.argtypes = []
            lib.nvmlShutdown.restype = ctypes.c_int
            self.lib = lib
            self.handle = handle
            self.state = self.READY
            logger.info("NVML initialised (NVIDIA GPU temperature available)")
            return True
        except Exception as error:  # libc loader or driver errors
            logger.info("NVML unavailable (%s); GPU telemetry disabled", error)
            self.state = self.UNAVAILABLE
            return False

    def read(self) -> Optional[float]:
        if not self._initialise():
            return None
        try:
            temperature = ctypes.c_uint(0)
            result = self.lib.nvmlDeviceGetTemperature(
                self.handle,
                NVML_TEMPERATURE_GPU,
                ctypes.byref(temperature),
            )
            if result != 0:
                return None
            value = float(temperature.value)
            if not math.isfinite(value) or not 0.0 <= value <= 150.0:
                return None
            return value
        except Exception:
            return None

    def close(self) -> None:
        if self.state == self.READY and self.lib is not None:
            try:
                self.lib.nvmlShutdown()
            except Exception:
                pass
        self.lib = None
        self.handle = None


class Sensors:
    def __init__(self, hwmon_root="/sys/class/hwmon",
                 pci_devices_root="/sys/bus/pci/devices", nvml=None):
        self.hwmon_root = Path(hwmon_root)
        self.pci_devices_root = Path(pci_devices_root)
        self.nvml = nvml if nvml is not None else NvmlReader()
        self.cpu_temp_file = self._find_cpu_temp()
        self.cpu_temp_failures = 0
        if self.cpu_temp_file is None:
            logger.warning(
                "no coretemp/k10temp hwmon found; CPU temperature unavailable"
            )
        else:
            logger.info("CPU temperature source: %s", self.cpu_temp_file)
        self.nvidia_pm_dir = self._find_nvidia_pm_dir()

    def _find_cpu_temp(self) -> Optional[Path]:
        try:
            entries = sorted(self.hwmon_root.iterdir(), key=lambda p: p.name)
        except OSError:
            return None
        supported = []
        for directory in entries:
            try:
                name = (directory / "name").read_text().strip()
            except OSError:
                continue
            if name in ("coretemp", "k10temp", "zenpower"):
                supported.append(directory)
        if not supported:
            return None

        # Prefer the package/Tctl/Tdie sensor across all supported hwmon
        # devices, then fall back to their first available temperature input.
        fallback = None
        for directory in supported:
            for index in range(1, 11):
                candidate = directory / f"temp{index}_input"
                if not candidate.exists():
                    continue
                if fallback is None:
                    fallback = directory / "temp1_input"
                    if not fallback.exists():
                        fallback = candidate
                try:
                    label = (directory / f"temp{index}_label").read_text().strip()
                except OSError:
                    label = ""
                if label.startswith("Package") or label in ("Tctl", "Tdie"):
                    return candidate
        return fallback

    def _find_nvidia_pm_dir(self) -> Optional[Path]:
        try:
            entries = sorted(
                self.pci_devices_root.iterdir(), key=lambda p: p.name
            )
        except OSError:
            return None
        for directory in entries:
            try:
                vendor = (directory / "vendor").read_text().strip()
                device_class = (directory / "class").read_text().strip()
            except OSError:
                continue
            if vendor == "0x10de" and device_class.startswith("0x03"):
                return directory / "power"
        return None

    def cpu_temperature(self) -> Optional[float]:
        reading = None
        if self.cpu_temp_file is not None:
            try:
                reading = parse_cpu_temp(self.cpu_temp_file.read_text())
            except OSError:
                reading = None
        if reading is not None:
            self.cpu_temp_failures = 0
            return reading

        self.cpu_temp_failures += 1
        if self.cpu_temp_failures < CPU_REDISCOVER_AFTER_FAILURES:
            return None
        previous = self.cpu_temp_file
        self.cpu_temp_file = self._find_cpu_temp()
        self.cpu_temp_failures = 0
        if self.cpu_temp_file != previous:
            if self.cpu_temp_file is not None:
                logger.info(
                    "rediscovered CPU temperature source: %s",
                    self.cpu_temp_file,
                )
            else:
                logger.warning(
                    "CPU temperature source disappeared; continuing max-fan "
                    "failsafe"
                )
        if self.cpu_temp_file is None:
            return None
        try:
            return parse_cpu_temp(self.cpu_temp_file.read_text())
        except OSError:
            return None

    def read(self) -> Readings:
        cpu_temp_c = self.cpu_temperature()
        pm = None
        if self.nvidia_pm_dir is not None:
            pm = RuntimePmSnapshot.read(self.nvidia_pm_dir)
        gpu_asleep = pm.gpu_asleep() if pm is not None else False
        should_query = pm.should_query_gpu() if pm is not None else True
        gpu_temp_c = self.nvml.read() if should_query else None
        return Readings(
            cpu_temp_c=cpu_temp_c,
            gpu_temp_c=gpu_temp_c,
            gpu_asleep=gpu_asleep,
        )

    def close(self) -> None:
        close = getattr(self.nvml, "close", None)
        if callable(close):
            close()

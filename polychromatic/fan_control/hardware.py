# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Hardware backends for the fan control daemon.

``RazerHardware`` talks to the Razer Blade embedded controller through the
``hidraw`` character device; ``MockHardware`` simulates a Blade for development
and for the mock test suite. The EC command flow (feature reports, retries,
transactional apply, rollback to automatic fan control) follows the behaviour
documented by the vFang project.
"""

import copy
import fcntl
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from . import protocol, sensors
from .models import FALLBACK, LaptopModel, ModelInfo, by_pid
from .protocol import Report, ReportError
from .state import BOOST_TO_EC, BOOSTS, PERF_TO_EC

logger = logging.getLogger("polychromatic.fan")

RAZER_VID = protocol.RAZER_VID
REPORT_LEN = protocol.REPORT_LEN
HIDIOCSFEATURE_CODE = 6
HIDIOCGFEATURE_CODE = 7
HIDRAW_DEFAULT_ROOT = "/sys/class/hidraw"
CONNECTION_RETRY_SECONDS = 5.0
UNVERIFIED_PID_ENV = "POLYCHROMATIC_FAN_ALLOW_UNVERIFIED_PID"


class HardwareError(Exception):
    """Hardware could not be discovered, written or read."""


def _ioc(direction: int, kind: str, number: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(kind) << 8) | number


# _IOC_READ | _IOC_WRITE == 3 on Linux. The size is the 91-byte feature report.
HIDIOCSFEATURE = _ioc(3, "H", HIDIOCSFEATURE_CODE, REPORT_LEN)
HIDIOCGFEATURE = _ioc(3, "H", HIDIOCGFEATURE_CODE, REPORT_LEN)


@dataclass
class Sample:
    cpu_temp_c: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_asleep: bool = False
    cpu_power_w: Optional[float] = None
    gpu_power_w: Optional[float] = None
    fan_rpm: List[int] = field(default_factory=list)


class FanRpmFilter:
    """
    Filter glitchy EC actual-RPM readings before publishing them.

    Some Blade ECs occasionally return a lone zero for one zone while the
    other is spinning, and require two consecutive stopped readings before a
    zero pair is believable. Running speeds publish immediately so ramps are
    not smoothed or delayed.
    """

    def __init__(self):
        self.published: Optional[List[int]] = None
        self.stop_pending = False

    def reset(self) -> None:
        self.published = None
        self.stop_pending = False

    def accept(self, sample: List[int]) -> List[int]:
        if len(sample) == 1:
            if self.published is not None:
                return list(self.published)
            return [int(sample[0])]
        if len(sample) != 2:
            return []
        fan1, fan2 = int(sample[0]), int(sample[1])
        if (fan1 == 0) != (fan2 == 0):
            return list(self.published) if self.published is not None else []
        if fan1 == 0 and fan2 == 0:
            if not self.stop_pending:
                self.stop_pending = True
                return list(self.published) if self.published is not None else []
        else:
            self.stop_pending = False
        self.published = [fan1, fan2]
        return list(self.published)


def parse_approved_pid(value: str) -> int:
    """Parse one exact hexadecimal USB product ID, mirroring vFang's policy."""
    if not isinstance(value, str):
        raise ValueError(
            "expected one hexadecimal USB product id (for example 02b8)"
        )
    value = value.strip()
    if value[:2] in ("0x", "0X"):
        value = value[2:]
    if not value or len(value) > 4 or not re.fullmatch(r"[0-9A-Fa-f]+", value):
        raise ValueError(
            "expected one hexadecimal USB product id (for example 02b8)"
        )
    pid = int(value, 16)
    if pid == 0:
        raise ValueError("USB product id 0000 cannot be approved")
    return pid


def choose_laptop(
    candidates: Sequence[Tuple[int, int]],
    approved_unverified: Optional[int] = None,
) -> Optional[int]:
    """
    Choose the laptop among Razer HID interface 0 candidates.

    Each candidate is ``(product_id, usage_page)``. A recognised laptop PID
    always wins. An unknown vendor-defined interface is eligible only when its
    exact PID was explicitly approved.
    """
    for index, (pid, _usage_page) in enumerate(candidates):
        if by_pid(pid) is not None:
            return index
    if approved_unverified is None:
        return None
    for index, (pid, usage_page) in enumerate(candidates):
        if pid == approved_unverified and usage_page >= 0xFF00:
            return index
    return None


def parse_report_usage_page(descriptor: bytes) -> int:
    """Return the first HID Usage Page global item, or 0 when unavailable."""
    offset = 0
    length = len(descriptor)
    while offset < length:
        prefix = descriptor[offset]
        offset += 1
        if prefix == 0xFE:  # long item
            if offset + 2 > length:
                return 0
            size = descriptor[offset]
            offset += 2 + size
            continue
        size_code = prefix & 0x03
        size = 4 if size_code == 3 else size_code
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F
        if offset + size > length:
            return 0
        if item_type == 1 and tag == 0:  # global: usage page
            value = 0
            for index, byte in enumerate(descriptor[offset:offset + size]):
                value |= byte << (8 * index)
            return value
        offset += size
    return 0


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_hid_id(value: str) -> Optional[Tuple[int, int, int]]:
    # HID_ID=0003:00001532:0000028B (bus, vendor, product)
    try:
        bus, vendor, product = (int(part, 16) for part in value.split(":"))
    except (ValueError, TypeError):
        return None
    return bus, vendor, product


def _interface_number(device_dir: Path) -> Optional[int]:
    """Determine the USB interface number for a HID device sysfs directory."""
    try:
        resolved = device_dir.resolve()
    except OSError:
        resolved = device_dir
    # The USB interface directory is the parent of the HID device directory
    # (.../3-7:1.0/0003:1532:028B.0005) and exposes bInterfaceNumber.
    interface_dir = resolved.parent
    raw = _read_text(interface_dir / "bInterfaceNumber")
    if raw is not None:
        try:
            return int(raw.strip(), 16)
        except ValueError:
            pass
    match = re.search(r":\d+\.(\d+)$", interface_dir.name)
    if match:
        return int(match.group(1))
    return None


def _discover_candidates(
    sysfs_root: str = HIDRAW_DEFAULT_ROOT,
    dev_root: str = "/dev",
) -> List[dict]:
    """
    Enumerate hidraw nodes for Razer interface 0 devices.

    Returns a list of dicts with keys: path, pid, usage_page, name.
    """
    root = Path(sysfs_root)
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return []
    found = []
    for entry in entries:
        device_dir = entry / "device"
        uevent = _read_text(device_dir / "uevent")
        if uevent is None:
            continue
        fields = {}
        for line in uevent.splitlines():
            key, separator, value = line.partition("=")
            if separator:
                fields[key] = value
        ids = _parse_hid_id(fields.get("HID_ID", ""))
        if ids is None:
            continue
        _bus, vendor, pid = ids
        if vendor != RAZER_VID:
            continue
        if _interface_number(device_dir) != 0:
            continue
        descriptor_path = device_dir / "report_descriptor"
        try:
            descriptor = descriptor_path.read_bytes()
        except OSError:
            descriptor = b""
        usage_page = parse_report_usage_page(descriptor)
        path = os.path.join(dev_root, entry.name)
        found.append({
            "path": path,
            "pid": pid,
            "usage_page": usage_page,
            "name": fields.get("HID_NAME", "Razer laptop").strip(),
        })
    return found


class HidrawDevice:
    """One open hidraw character device."""

    def __init__(self, path: str):
        flags = os.O_RDWR | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            self.fd = os.open(path, flags)
        except OSError as error:
            raise HardwareError(
                f"open hidraw {path}: {error} (running as root?)"
            ) from error
        self.path = path

    def send_feature_report(self, buf: bytes) -> None:
        if self.fd is None:
            raise OSError("hidraw device is closed")
        fcntl.ioctl(self.fd, HIDIOCSFEATURE, buf)

    def get_feature_report(self) -> bytes:
        if self.fd is None:
            raise OSError("hidraw device is closed")
        # An immutable buffer causes fcntl.ioctl to return the updated buffer
        # as a bytes object, which is exactly what the HIDIOCGFEATURE ioctl
        # writes into (report number 0).
        result = fcntl.ioctl(self.fd, HIDIOCGFEATURE, bytes(REPORT_LEN))
        if not isinstance(result, (bytes, bytearray)):
            raise OSError("unexpected HIDIOCGFEATURE return type")
        return bytes(result)

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


@dataclass
class RazerEc:
    device: object
    model: LaptopModel
    verified: bool
    name: str


def _open_razer_ec(
    *,
    sysfs_root: str = HIDRAW_DEFAULT_ROOT,
    dev_root: str = "/dev",
    approved_pid: Optional[int] = None,
    opener: Callable[[str], object] = HidrawDevice,
) -> RazerEc:
    candidates = _discover_candidates(sysfs_root, dev_root)
    signature = [(candidate["pid"], candidate["usage_page"]) for candidate in candidates]
    chosen = choose_laptop(signature, approved_pid)
    if chosen is None:
        if not candidates:
            raise HardwareError(
                "no USB device with Razer vendor id 0x1532 on interface 0"
            )
        unknown = [
            candidate for candidate in candidates
            if by_pid(candidate["pid"]) is None
            and candidate["usage_page"] >= 0xFF00
        ]
        if unknown:
            pid = unknown[0]["pid"]
            raise HardwareError(
                f"unrecognized Razer EC interface (pid {pid:04x}); controls "
                "are disabled by default. Add a verified model entry or "
                f"explicitly approve this exact PID with {UNVERIFIED_PID_ENV}="
                f"{pid:04x}"
            )
        raise HardwareError(
            "found a Razer USB device but no laptop EC — a Razer mouse or "
            "keyboard is not a Blade (add your model's PID to models.py if "
            "this is an unrecognized laptop)"
        )
    candidate = candidates[chosen]
    pid = candidate["pid"]
    device = opener(candidate["path"])
    model = by_pid(pid)
    verified = model is not None
    if model is None:
        model = FALLBACK
        name = f"{candidate['name'] or 'Razer laptop'} (pid {pid:04x}, unverified)"
        logger.warning(
            "controlling explicitly approved, unverified Razer PID %04x with "
            "conservative limits", pid
        )
    else:
        name = model.name
    logger.info("found %s", name)
    return RazerEc(device=device, model=model, verified=verified, name=name)


def apply_state_once(state: dict, model: LaptopModel, send: Callable[[Report], object]) -> None:
    """Send a complete hardware state once. Raises HardwareError on failure."""
    fan = state.get("fan") or {"mode": "auto"}
    manual = fan.get("mode") in ("manual", "curve")
    perf_mode = state.get("perf_mode", "balanced")
    try:
        mode = PERF_TO_EC[perf_mode]
    except KeyError as error:
        raise HardwareError(f"invalid performance mode {perf_mode!r}") from error

    boosts = None
    if perf_mode == "silent":
        # Silent rides on Custom mode with both boosts pinned Low.
        boosts = ("low", "low")
    elif perf_mode == "custom":
        cpu_boost = state.get("cpu_boost", "medium")
        if not model.has_cpu_boost_oc and cpu_boost == "boost":
            cpu_boost = "high"
        gpu_boost = state.get("gpu_boost", "medium")
        if gpu_boost == "boost":
            gpu_boost = "high"
        if cpu_boost not in BOOSTS or gpu_boost not in BOOSTS:
            raise HardwareError("invalid boost level")
        boosts = (cpu_boost, gpu_boost)

    def _send(report: Report) -> None:
        try:
            send(report)
        except HardwareError:
            raise
        except Exception as error:  # report validation etc.
            raise HardwareError(str(error)) from error

    for zone in protocol.ZONES:
        _send(protocol.set_power_mode(zone, mode, manual))
        if manual:
            # Software-controlled modes enter at the safest target. If this
            # write fails, the caller's recovery restores EC automatic control.
            _send(protocol.set_fan_rpm(zone, model.fan_rpm_max // 100))
    if boosts is not None:
        cpu_boost, gpu_boost = boosts
        _send(protocol.set_cpu_boost(BOOST_TO_EC[cpu_boost]))
        _send(protocol.set_gpu_boost(BOOST_TO_EC[gpu_boost]))
    if model.has_bho:
        _send(protocol.set_bho(
            bool(state.get("bho_enabled", False)),
            int(state.get("bho_threshold", 80)),
        ))


def restore_auto_commands(perf_mode: str, send: Callable[[Report], object]) -> None:
    """Restore both fan zones even if one command fails."""
    try:
        mode = PERF_TO_EC[perf_mode]
    except KeyError:
        mode = 0
    errors = []

    def _send(report: Report) -> None:
        try:
            send(report)
        except HardwareError:
            raise
        except Exception as error:
            raise HardwareError(str(error)) from error

    for zone in protocol.ZONES:
        try:
            _send(protocol.set_power_mode(zone, mode, False))
        except HardwareError as error:
            errors.append(f"zone {zone:#04x}: {error}")
    if errors:
        raise HardwareError("; ".join(errors))


def apply_state_with_recovery(
    state: dict,
    model: LaptopModel,
    send: Callable[[Report], object],
) -> None:
    """
    Apply a state with an immediate fan-safe fallback.

    On any failure both fan zones are returned to EC automatic control before
    the error is surfaced. The core may then try to restore its previous full
    state.
    """
    try:
        apply_state_once(state, model, send)
    except HardwareError as apply_error:
        try:
            restore_auto_commands(state.get("perf_mode", "balanced"), send)
        except HardwareError as recovery_error:
            raise HardwareError(
                f"{apply_error}; restoring EC automatic fan control also "
                f"failed: {recovery_error}"
            ) from recovery_error
        raise HardwareError(
            f"{apply_error}; restored EC automatic fan control"
        ) from apply_error


class RazerHardware:
    """Real hardware backend: Razer EC over hidraw."""

    def __init__(
        self,
        *,
        sensors_reader: Optional[sensors.Sensors] = None,
        sysfs_root: str = HIDRAW_DEFAULT_ROOT,
        dev_root: str = "/dev",
        approved_pid: Optional[int] = None,
        opener: Callable[[str], object] = HidrawDevice,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.sensors = sensors_reader if sensors_reader is not None else sensors.Sensors()
        self.sysfs_root = sysfs_root
        self.dev_root = dev_root
        self.approved_pid = approved_pid
        self.opener = opener
        self.clock = clock
        self._fan_rpm_filter = FanRpmFilter()
        self._current: Optional[RazerEc] = None
        self._lost = False
        self._retry_at = self.clock() + CONNECTION_RETRY_SECONDS
        try:
            self._current = self._open()
        except HardwareError as error:
            logger.warning(
                "Razer EC unavailable: %s; monitoring while discovery retries",
                error,
            )

    def _open(self) -> RazerEc:
        approved = self.approved_pid
        if approved is None:
            raw = os.environ.get(UNVERIFIED_PID_ENV)
            if raw:
                try:
                    approved = parse_approved_pid(raw)
                except ValueError as error:
                    logger.warning(
                        "ignoring invalid %s=%r: %s",
                        UNVERIFIED_PID_ENV, raw, error,
                    )
        return _open_razer_ec(
            sysfs_root=self.sysfs_root,
            dev_root=self.dev_root,
            approved_pid=approved,
            opener=self.opener,
        )

    def _get(self) -> Optional[RazerEc]:
        if self._lost:
            return None
        return self._current

    def _invalidate(self) -> None:
        self._lost = True

    def _release(self) -> None:
        if self._current is not None:
            close = getattr(self._current.device, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self._current = None

    def reconnect(self) -> bool:
        """Retry opening the EC at bounded intervals. True on recovery."""
        if self._get() is not None:
            return False
        now = self.clock()
        if now < self._retry_at:
            return False
        self._retry_at = now + CONNECTION_RETRY_SECONDS
        self._release()
        try:
            self._current = self._open()
        except HardwareError as error:
            logger.warning("Razer EC discovery retry failed: %s", error)
            self._lost = True
            return False
        self._lost = False
        self._fan_rpm_filter.reset()
        logger.info("Razer EC connection recovered")
        return True

    def info(self) -> ModelInfo:
        ec = self._get()
        if ec is None:
            return ModelInfo(
                name="No Razer device found (retrying)",
                device_present=False,
                verified=False,
                mock=False,
                fan_rpm_min=0,
                fan_rpm_max=0,
                has_cpu_boost_oc=False,
                has_bho=False,
                has_logo=False,
            )
        model = ec.model
        return ModelInfo(
            name=ec.name,
            device_present=True,
            verified=ec.verified,
            mock=False,
            fan_rpm_min=model.fan_rpm_min,
            fan_rpm_max=model.fan_rpm_max,
            has_cpu_boost_oc=model.has_cpu_boost_oc,
            has_bho=model.has_bho,
            has_logo=model.has_logo,
        )

    def _command(self, report: Report) -> Report:
        ec = self._get()
        if ec is None:
            raise HardwareError("no Razer laptop device present; discovery will retry")
        device = ec.device

        def exchange() -> bytes:
            try:
                device.send_feature_report(report.to_feature_report())
                time.sleep(0.0015)
                response = device.get_feature_report()
            except OSError as error:
                self._invalidate()
                raise HardwareError(f"hidraw transport error: {error}") from error
            except HardwareError as error:
                self._invalidate()
                raise HardwareError(f"hidraw transport error: {error}") from error
            if not isinstance(response, (bytes, bytearray)):
                self._invalidate()
                raise HardwareError("hidraw transport error: invalid response buffer")
            return bytes(response)

        try:
            return protocol.command_with_retry(report, exchange, wait=time.sleep)
        except ReportError as error:
            raise HardwareError(str(error)) from error
        except RuntimeError as error:
            raise HardwareError(str(error)) from error

    def _send_report(self, report: Report) -> None:
        self._command(report)

    def apply(self, state: dict) -> None:
        ec = self._get()
        if ec is None:
            raise HardwareError("no Razer laptop device present")
        apply_state_with_recovery(state, ec.model, self._send_report)

    def set_fan_target(self, rpm: int) -> None:
        ec = self._get()
        if ec is None:
            raise HardwareError("no Razer laptop device present")
        model = ec.model
        clamped = max(model.fan_rpm_min, min(model.fan_rpm_max, int(rpm)))
        rpm_100 = clamped // 100
        for zone in protocol.ZONES:
            self._command(protocol.set_fan_rpm(zone, rpm_100))

    def restore_auto_fan(self, perf_mode: str) -> None:
        if self._get() is None:
            raise HardwareError(
                "no usable Razer EC handle; automatic fan recovery was not "
                "confirmed"
            )
        restore_auto_commands(perf_mode, self._send_report)

    def sample(self) -> Sample:
        readings = self.sensors.read()
        raw_fan_rpm: List[int] = []
        for zone in protocol.ZONES:
            try:
                response = self._command(protocol.get_fan_actual_rpm(zone))
                if response.args[1] != zone:
                    raise HardwareError(
                        f"fan rpm response zone {response.args[1]:#04x}, "
                        f"expected {zone:#04x}"
                    )
                raw_fan_rpm.append(response.args[2] * 100)
            except HardwareError as error:
                logger.debug("fan rpm read (zone %#04x): %s", zone, error)
        if not raw_fan_rpm:
            self._fan_rpm_filter.reset()
        fan_rpm = self._fan_rpm_filter.accept(raw_fan_rpm)
        return Sample(
            cpu_temp_c=readings.cpu_temp_c,
            gpu_temp_c=readings.gpu_temp_c,
            gpu_asleep=readings.gpu_asleep,
            fan_rpm=fan_rpm,
        )

    def close(self) -> None:
        self._release()
        close = getattr(self.sensors, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class MockHardware:
    """Simulated Razer Blade 18 for development and tests."""

    MODEL = LaptopModel(
        pid=0x02B8,
        name="Razer Blade 18 (simulated)",
        fan_rpm_min=2200,
        fan_rpm_max=5000,
        has_cpu_boost_oc=True,
        has_bho=True,
        has_logo=True,
    )

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        state: Optional[dict] = None,
    ):
        self.clock = clock
        self.started = clock()
        self.state = copy.deepcopy(state) if state else {"perf_mode": "balanced", "fan": {"mode": "auto"}}
        self.rpm = [2300.0, 2280.0]
        self.cpu_temp = 52.0
        self.gpu_temp = 46.0
        self.software_fan_target: Optional[int] = None
        self.cpu_power_w = 28.0
        self.gpu_power_w = 18.0
        self.gpu_asleep = False
        self.apply_calls = 0
        self.fan_target_calls = 0
        self.restore_calls = 0
        self.fail_apply_once = False
        self.fail_set_target_once = False

    def info(self) -> ModelInfo:
        model = self.MODEL
        return ModelInfo(
            name=model.name,
            device_present=True,
            verified=True,
            mock=True,
            fan_rpm_min=model.fan_rpm_min,
            fan_rpm_max=model.fan_rpm_max,
            has_cpu_boost_oc=model.has_cpu_boost_oc,
            has_bho=model.has_bho,
            has_logo=model.has_logo,
        )

    def reconnect(self) -> bool:
        return False

    def _target_rpm(self) -> float:
        fan = self.state.get("fan") or {"mode": "auto"}
        mode = fan.get("mode", "auto")
        if mode in ("manual", "curve"):
            if self.software_fan_target is not None:
                return float(self.software_fan_target)
            return float(self.MODEL.fan_rpm_max if mode == "curve" else fan.get("rpm", self.MODEL.fan_rpm_max))
        perf = self.state.get("perf_mode", "balanced")
        return {
            "silent": 2200.0,
            "balanced": 2600.0,
            "gaming": 3800.0,
            "custom": 3400.0,
        }.get(perf, 2600.0)

    def _target_temps(self) -> Tuple[float, float]:
        return {
            "silent": (54.0, 48.0),
            "balanced": (58.0, 52.0),
            "gaming": (74.0, 70.0),
            "custom": (70.0, 66.0),
        }.get(self.state.get("perf_mode", "balanced"), (58.0, 52.0))

    def _target_power(self) -> Tuple[float, float]:
        return {
            "silent": (16.0, 9.0),
            "balanced": (28.0, 18.0),
            "gaming": (58.0, 92.0),
            "custom": (50.0, 70.0),
        }.get(self.state.get("perf_mode", "balanced"), (28.0, 18.0))

    def apply(self, state: dict) -> None:
        self.apply_calls += 1
        if self.fail_apply_once:
            self.fail_apply_once = False
            raise HardwareError("mock apply failure")
        fan = state.get("fan") or {"mode": "auto"}
        if fan.get("mode") in ("manual", "curve"):
            self.software_fan_target = self.MODEL.fan_rpm_max
        else:
            self.software_fan_target = None
        self.state = copy.deepcopy(state)

    def set_fan_target(self, rpm: int) -> None:
        self.fan_target_calls += 1
        if self.fail_set_target_once:
            self.fail_set_target_once = False
            raise HardwareError("mock fan target failure")
        clamped = max(self.MODEL.fan_rpm_min, min(self.MODEL.fan_rpm_max, int(rpm)))
        self.software_fan_target = clamped

    def restore_auto_fan(self, perf_mode: str) -> None:
        self.restore_calls += 1
        self.state = copy.deepcopy(self.state)
        self.state["perf_mode"] = perf_mode
        self.state["fan"] = {"mode": "auto"}
        self.software_fan_target = None

    def sample(self) -> Sample:
        now = self.clock()
        t = max(0.0, now - self.started)
        wiggle = math.sin(t * 0.7) * 1.2 + math.sin(t * 0.13) * 2.0
        target_cpu, target_gpu = self._target_temps()
        self.cpu_temp += (target_cpu + wiggle - self.cpu_temp) * 0.08
        self.gpu_temp += (target_gpu + wiggle * 0.8 - self.gpu_temp) * 0.06
        target_rpm = self._target_rpm()
        for index, value in enumerate(self.rpm):
            jitter = math.sin(t * 1.9 + index) * 25.0
            self.rpm[index] = value + (target_rpm + jitter - value) * 0.15
        cpu_w, gpu_w = self._target_power()
        self.cpu_power_w = cpu_w + wiggle
        self.gpu_power_w = gpu_w + wiggle * 1.4
        return Sample(
            cpu_temp_c=self.cpu_temp,
            gpu_temp_c=self.gpu_temp,
            gpu_asleep=self.gpu_asleep,
            cpu_power_w=self.cpu_power_w,
            gpu_power_w=self.gpu_power_w,
            fan_rpm=[int(round(value)) for value in self.rpm],
        )

    def close(self) -> None:
        pass

# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Shared daemon core: hardware handle, desired state and status assembly.

The thermal guard is deliberately not configurable. It overrides software
fan control at the model's maximum fan target, using lower release thresholds
to avoid rapidly toggling around the boundary. Missing CPU readings force
maximum fan speed once they are stale.
"""

import copy
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from . import hardware as hw_module
from .hardware import HardwareError, Sample
from .state import (
    BOOSTS,
    PERF_MODES,
    curve_target,
    effective_fan,
    normalize_fan,
    normalize_rpm,
    save_state,
    sanitize_state,
)

logger = logging.getLogger("polychromatic.fan")

API_VERSION = 2
DAEMON_VERSION = "0.9.8"

CPU_OVERRIDE_ON_C = 95.0
CPU_OVERRIDE_OFF_C = 88.0
GPU_OVERRIDE_ON_C = 87.0
GPU_OVERRIDE_OFF_C = 82.0
CPU_SENSOR_MISS_LIMIT = 3
POWER_RETRY_INTERVAL = 5.0


@dataclass
class ControlledSample:
    hw: Sample
    fan_target_rpm: Optional[int]
    thermal_override_active: bool
    thermal_sensor_ok: bool
    thermal_override_reason: Optional[str]
    status_changed: bool


def hottest_temp(cpu: Optional[float], gpu: Optional[float]) -> Optional[float]:
    if cpu is not None and gpu is not None:
        return max(cpu, gpu)
    if cpu is not None:
        return cpu
    if gpu is not None:
        return gpu
    return None


def thermal_override_next(
    active: bool,
    cpu: Optional[float],
    gpu: Optional[float],
) -> bool:
    """Hysteresis for the mandatory thermal override (ported from vFang)."""
    if active:
        # If every sensor vanishes while already protecting the machine, stay
        # at max until a cool reading proves it is safe to release.
        if cpu is None and gpu is None:
            return True
        return (
            (cpu is not None and cpu >= CPU_OVERRIDE_OFF_C)
            or (gpu is not None and gpu >= GPU_OVERRIDE_OFF_C)
        )
    return (
        (cpu is not None and cpu >= CPU_OVERRIDE_ON_C)
        or (gpu is not None and gpu >= GPU_OVERRIDE_ON_C)
    )


def _normalize_power(power) -> dict:
    if not isinstance(power, dict):
        power = {}
    on_ac = power.get("on_ac")
    if on_ac not in (True, False, None):
        on_ac = None
    percent = power.get("battery_percent")
    if type(percent) is not int or not 0 <= percent <= 100:
        percent = None
    status = power.get("battery_status")
    if not isinstance(status, str):
        status = None
    return {
        "on_ac": on_ac,
        "battery_percent": percent,
        "battery_status": status,
    }


class Core:
    def __init__(
        self,
        hw,
        raw_state: dict,
        state_path: str,
        *,
        power: Optional[dict] = None,
        clock=time.monotonic,
    ):
        self.hw = hw
        self.state_path = state_path
        self.clock = clock
        self.power = _normalize_power(power)
        self._sanitize_loaded_state(raw_state)

        self.last_device_present = self.hw.info().device_present
        self.hardware_state_applied = False
        self.applied_spec: Optional[dict] = None
        self.hardware_retry_at: Optional[float] = None
        self.power_retry_at: Optional[float] = None
        self.active_fan = copy.deepcopy(self.state["fan"])
        self.active_fan_source = {"type": "manual"}
        self.fan_target_rpm: Optional[int] = None
        self.thermal_override_active = False
        self.thermal_override_reason: Optional[str] = None
        self.last_cpu_temp_c: Optional[float] = None
        self.last_gpu_temp_c: Optional[float] = None
        self.cpu_missed_samples = CPU_SENSOR_MISS_LIMIT
        self.last_sample = Sample()
        self._refresh_active_fan()
        self._last_active_key = self._active_key()

    # ---- State loading -------------------------------------------------

    def _sanitize_loaded_state(self, raw_state: dict) -> None:
        clean, changed = sanitize_state(raw_state, self.hw.info())
        self.state = clean
        if changed:
            logger.warning("normalized persisted state for the detected model")
            try:
                save_state(self.state_path, clean)
            except Exception as error:
                logger.error("could not persist normalized state: %s", error)

    # ---- Helpers -------------------------------------------------------

    def _refresh_active_fan(self) -> None:
        fan, source = effective_fan(
            self.state,
            self.power.get("on_ac"),
            self.power.get("battery_percent"),
        )
        self.active_fan = fan
        self.active_fan_source = source

    def _active_key(self):
        source = self.active_fan_source
        if isinstance(source, dict) and source.get("type") == "battery_band":
            return (
                "battery_band",
                source.get("min_percent"),
                source.get("max_percent"),
            )
        return ("manual",)

    @staticmethod
    def _hardware_spec(state: dict, active_fan: dict) -> dict:
        return {
            "perf_mode": state["perf_mode"],
            "cpu_boost": state["cpu_boost"],
            "gpu_boost": state["gpu_boost"],
            "fan": copy.deepcopy(active_fan),
            "bho_enabled": state["bho_enabled"],
            "bho_threshold": state["bho_threshold"],
        }

    def _desired_spec(self) -> dict:
        return self._hardware_spec(self.state, self.active_fan)

    def _policy(self) -> Optional[dict]:
        if self.hardware_state_applied and self.applied_spec is not None:
            return self.applied_spec.get("fan")
        return None

    # ---- Hardware transaction handling ---------------------------------

    def _mark_hardware_unapplied(self, now: Optional[float] = None) -> None:
        if now is None:
            now = self.clock()
        self.hardware_state_applied = False
        self.applied_spec = None
        self.hardware_retry_at = now + hw_module.CONNECTION_RETRY_SECONDS
        self.fan_target_rpm = None
        self.thermal_override_active = False
        self.thermal_override_reason = None

    def _apply_spec_transaction(
        self,
        spec: dict,
        *,
        rollback_spec: Optional[dict],
        fallback_perf_mode: str,
        now: Optional[float] = None,
    ) -> None:
        """
        Apply one complete hardware spec transactionally.

        On failure, re-apply ``rollback_spec`` if one was supplied. If that is
        not possible, restore EC automatic fan control and mark hardware
        unapplied. Raises HardwareError in every failure case.
        """
        if now is None:
            now = self.clock()
        apply_error = None
        try:
            self.hw.apply(spec)
        except HardwareError as error:
            apply_error = str(error)
        except Exception as error:
            apply_error = str(error)
        if apply_error is None:
            self.applied_spec = copy.deepcopy(spec)
            self.hardware_state_applied = True
            self.hardware_retry_at = None
            self.power_retry_at = None
            return

        rollback_error = None
        if rollback_spec is not None:
            try:
                self.hw.apply(copy.deepcopy(rollback_spec))
            except Exception as error:
                rollback_error = str(error)
            else:
                self.applied_spec = copy.deepcopy(rollback_spec)
                self.hardware_state_applied = True
                self.hardware_retry_at = None
                self._reset_runtime_fan_target()
                raise HardwareError(
                    f"{apply_error}; previous hardware state restored"
                )

        auto_error = None
        try:
            self.hw.restore_auto_fan(fallback_perf_mode)
        except Exception as error:
            auto_error = str(error)
        self._mark_hardware_unapplied(now)

        message = apply_error
        if rollback_error is not None:
            message += (
                f"; restoring the previous state failed: {rollback_error}"
            )
        if auto_error is not None:
            message += f"; EC automatic fan recovery also failed: {auto_error}"
        else:
            message += "; fell back to EC automatic fan control"
        raise HardwareError(message)

    def _reset_runtime_fan_target(self) -> None:
        policy = self._policy()
        if policy is None:
            self.fan_target_rpm = None
            self.thermal_override_active = False
            self.thermal_override_reason = None
            return
        if policy.get("mode") == "auto":
            self.fan_target_rpm = None
            self.thermal_override_active = False
            self.thermal_override_reason = None
            return
        info = self.hw.info()
        # Software control always starts at the safest target. It stays there
        # until the mandatory CPU sensor is fresh and cool.
        self.fan_target_rpm = info.fan_rpm_max if info.device_present else None
        self.thermal_override_active = True
        self.thermal_override_reason = "sensor_unavailable"

    # ---- Public hardware operations ------------------------------------

    def reapply(self, now: Optional[float] = None) -> None:
        """Re-push the persisted state to the EC (startup, resume, recovery)."""
        if now is None:
            now = self.clock()
        # Pre-reapply readings cannot release the max-fan startup guard, even
        # when the next CPU read fails within the ordinary missed-read grace.
        self.last_cpu_temp_c = None
        self.last_gpu_temp_c = None
        self.cpu_missed_samples = CPU_SENSOR_MISS_LIMIT
        self._refresh_active_fan()
        desired = self._desired_spec()
        rollback = self.applied_spec if self.hardware_state_applied else None
        try:
            self._apply_spec_transaction(
                desired,
                rollback_spec=rollback,
                fallback_perf_mode=self.state["perf_mode"],
                now=now,
            )
        except HardwareError as error:
            if not self.hardware_state_applied:
                self.hardware_retry_at = now + hw_module.CONNECTION_RETRY_SECONDS
            logger.warning("could not apply state to hardware: %s", error)
            return
        self.power_retry_at = None
        self._reset_runtime_fan_target()
        self.update_fan_policy(now)

    def restore_auto_fan(self) -> None:
        """Restore EC automatic fan control without changing saved state."""
        try:
            self.hw.restore_auto_fan(self.state["perf_mode"])
        finally:
            self._mark_hardware_unapplied(self.clock())

    def _sync_effective_fan(self, now: float) -> bool:
        """
        Apply the derived battery/AC fan policy when it changes the hardware
        policy. Returns True when the applied spec changed successfully.
        """
        self._refresh_active_fan()
        if not self.hardware_state_applied:
            return False
        desired = self._desired_spec()
        if desired == self.applied_spec:
            self.power_retry_at = None
            return False
        if self.power_retry_at is not None and now < self.power_retry_at:
            return False
        rollback = self.applied_spec
        try:
            self._apply_spec_transaction(
                desired,
                rollback_spec=rollback,
                fallback_perf_mode=self.state["perf_mode"],
                now=now,
            )
        except HardwareError as error:
            self.power_retry_at = now + POWER_RETRY_INTERVAL
            logger.warning(
                "could not apply power source fan policy: %s", error
            )
            return False
        self._reset_runtime_fan_target()
        return True

    def update_fan_policy(self, now: Optional[float] = None) -> None:
        policy = self._policy()
        if policy is None:
            self.fan_target_rpm = None
            self.thermal_override_active = False
            self.thermal_override_reason = None
            return
        info = self.hw.info()
        if not info.device_present:
            self.fan_target_rpm = None
            self.thermal_override_active = False
            self.thermal_override_reason = None
            return
        if policy.get("mode") == "auto":
            self.fan_target_rpm = None
            self.thermal_override_active = False
            self.thermal_override_reason = None
            return

        if policy.get("mode") == "manual":
            requested = policy.get("rpm", info.fan_rpm_max)
        else:
            hottest = hottest_temp(self.last_cpu_temp_c, self.last_gpu_temp_c)
            if hottest is None:
                requested = info.fan_rpm_max
            else:
                requested = curve_target(policy.get("points", []), hottest)

        sensor_unavailable = not self.thermal_sensor_ok()
        temperature_override = thermal_override_next(
            self.thermal_override_active,
            self.last_cpu_temp_c,
            self.last_gpu_temp_c,
        )
        override_active = sensor_unavailable or temperature_override
        if sensor_unavailable:
            reason = "sensor_unavailable"
        elif temperature_override:
            reason = "temperature"
        else:
            reason = None
        target = (
            info.fan_rpm_max
            if override_active
            else normalize_rpm(requested, info.fan_rpm_min, info.fan_rpm_max)
        )

        if override_active != self.thermal_override_active:
            if override_active:
                logger.warning(
                    "thermal fan override active (%s; cpu %s C, gpu %s C); "
                    "forcing %d RPM",
                    reason, self.last_cpu_temp_c, self.last_gpu_temp_c,
                    info.fan_rpm_max,
                )
            else:
                logger.info("thermal fan override released")
        self.thermal_override_active = override_active
        self.thermal_override_reason = reason

        if self.fan_target_rpm == target:
            return
        try:
            self.hw.set_fan_target(target)
        except HardwareError as error:
            logger.warning(
                "could not update software fan target to %d RPM: %s",
                target, error,
            )
            # A two-zone target update can fail halfway through. Reapply the
            # complete current state (starts at max RPM); a later sensor tick
            # may safely lower it again.
            recovery_now = now if now is not None else self.clock()
            desired = self._desired_spec()
            rollback = self.applied_spec if self.hardware_state_applied else None
            try:
                self._apply_spec_transaction(
                    desired,
                    rollback_spec=rollback,
                    fallback_perf_mode=self.state["perf_mode"],
                    now=recovery_now,
                )
            except HardwareError as recovery_error:
                logger.warning("fan-target recovery: %s", recovery_error)
            else:
                self._reset_runtime_fan_target()
        else:
            self.fan_target_rpm = target

    def thermal_sensor_ok(self) -> bool:
        return (
            self.last_cpu_temp_c is not None
            and self.cpu_missed_samples < CPU_SENSOR_MISS_LIMIT
        )

    # ---- Sampling ------------------------------------------------------

    def sample(self, power: Optional[dict] = None, now: Optional[float] = None) -> ControlledSample:
        if now is None:
            now = self.clock()
        if power is not None:
            self.power = _normalize_power(power)

        previous_active_key = self._last_active_key
        recovered = self.hw.reconnect()
        if recovered:
            self._mark_hardware_unapplied(now)
            self._sanitize_loaded_state(self.state)
            self._refresh_active_fan()
            self.reapply(now)
        elif (
            not self.hardware_state_applied
            and self.hw.info().device_present
            and self.hardware_retry_at is not None
            and now >= self.hardware_retry_at
        ):
            self.reapply(now)
        else:
            self._sync_effective_fan(now)

        hw_sample = self.hw.sample()
        self.last_sample = hw_sample
        if hw_sample.cpu_temp_c is not None:
            self.last_cpu_temp_c = hw_sample.cpu_temp_c
            self.cpu_missed_samples = 0
        else:
            self.cpu_missed_samples = min(
                CPU_SENSOR_MISS_LIMIT, self.cpu_missed_samples + 1
            )
        self.last_gpu_temp_c = hw_sample.gpu_temp_c
        self.update_fan_policy(now)

        device_present = self.hw.info().device_present
        if not device_present and self.hardware_state_applied:
            self._mark_hardware_unapplied(now)
            self.update_fan_policy(now)
        current_active_key = self._active_key()
        active_changed = (
            previous_active_key is not None
            and current_active_key != previous_active_key
        )
        self._last_active_key = current_active_key
        status_changed = (
            recovered
            or device_present != self.last_device_present
            or active_changed
        )
        self.last_device_present = device_present
        return ControlledSample(
            hw=hw_sample,
            fan_target_rpm=self.fan_target_rpm,
            thermal_override_active=self.thermal_override_active,
            thermal_sensor_ok=self.thermal_sensor_ok(),
            thermal_override_reason=self.thermal_override_reason,
            status_changed=status_changed,
        )

    # ---- Committing desired state --------------------------------------

    def commit_state(self, next_state: dict, now: Optional[float] = None) -> None:
        if now is None:
            now = self.clock()
        previous_state = self.state
        previous_applied = (
            copy.deepcopy(self.applied_spec) if self.hardware_state_applied else None
        )
        next_active, next_source = effective_fan(
            next_state,
            self.power.get("on_ac"),
            self.power.get("battery_percent"),
        )
        next_spec = self._hardware_spec(next_state, next_active)
        hw_changed = (
            not self.hardware_state_applied
            or self.applied_spec != next_spec
        )
        if hw_changed:
            self._apply_spec_transaction(
                next_spec,
                rollback_spec=previous_applied,
                fallback_perf_mode=previous_state["perf_mode"],
                now=now,
            )
        try:
            save_state(self.state_path, next_state)
        except Exception as error:
            recovery = "saved state was not changed"
            if hw_changed:
                previous_spec = self._hardware_spec(
                    previous_state, self.active_fan
                )
                try:
                    self._apply_spec_transaction(
                        previous_spec,
                        rollback_spec=None,
                        fallback_perf_mode=previous_state["perf_mode"],
                        now=now,
                    )
                except HardwareError as recovery_error:
                    recovery = str(recovery_error)
                else:
                    self._reset_runtime_fan_target()
                    self.update_fan_policy(now)
                    recovery = "previous hardware state restored"
            raise HardwareError(
                f"failed to persist state to {self.state_path}: {error}; "
                f"{recovery}"
            ) from error

        self.state = next_state
        self.active_fan = next_active
        self.active_fan_source = next_source
        self.power_retry_at = None
        if hw_changed:
            self._reset_runtime_fan_target()
            self.update_fan_policy(now)

    def handle_set(self, command: dict) -> bool:
        """
        Handle one state-changing command object (the JSON request fields).
        Returns True when state should be broadcast. Raises ValueError or
        HardwareError on validation/hardware failure.
        """
        if not isinstance(command, dict):
            raise ValueError("request must be an object")
        name = command.get("cmd")
        next_state = copy.deepcopy(self.state)
        info = self.hw.info()

        if name == "set_perf_mode":
            perf_mode = command.get("perf_mode")
            if perf_mode not in PERF_MODES:
                raise ValueError(
                    "perf_mode must be one of: " + ", ".join(PERF_MODES)
                )
            next_state["perf_mode"] = perf_mode
            for field in ("cpu_boost", "gpu_boost"):
                if field in command and command[field] is not None:
                    value = command[field]
                    if value not in BOOSTS:
                        raise ValueError(
                            f"{field} must be one of: " + ", ".join(BOOSTS)
                        )
                    if field == "gpu_boost" and value == "boost":
                        raise ValueError("GPU boost overclock is CPU-only")
                    next_state[field] = value
            if (
                next_state["cpu_boost"] == "boost"
                and info.device_present
                and not info.has_cpu_boost_oc
            ):
                next_state["cpu_boost"] = "high"
            # GPU boost can never be boost, even if persisted state was bad.
            if next_state["gpu_boost"] == "boost":
                next_state["gpu_boost"] = "high"
            self.commit_state(next_state)
            return True

        if name == "set_fan":
            fan_fields = {
                key: command[key]
                for key in ("mode", "rpm", "points")
                if key in command
            }
            fan = normalize_fan(fan_fields, info, require_device=True)
            if fan["mode"] == "curve":
                next_state["fan_curve"] = copy.deepcopy(fan["points"])
            next_state["fan"] = fan
            self.commit_state(next_state)
            return True

        if name == "set_battery_profiles":
            if "enabled" not in command and "profiles" not in command:
                raise ValueError("enabled or profiles is required")
            if "enabled" in command:
                if not isinstance(command["enabled"], bool):
                    raise ValueError("enabled must be a boolean")
                next_state["battery_profiles_enabled"] = command["enabled"]
            if "profiles" in command:
                from .state import validate_battery_profiles

                next_state["battery_profiles"] = validate_battery_profiles(
                    command["profiles"], info, require_device=True
                )
            self.commit_state(next_state)
            return True

        if name == "set_bho":
            if not info.has_bho:
                raise ValueError(
                    "battery health optimizer not supported on this model"
                )
            if not isinstance(command.get("enabled"), bool):
                raise ValueError("enabled must be a boolean")
            threshold = command.get("threshold")
            if type(threshold) is not int or not 0 <= threshold <= 255:
                raise ValueError("threshold must be an integer between 0 and 255")
            next_state["bho_enabled"] = command["enabled"]
            next_state["bho_threshold"] = max(50, min(80, threshold))
            self.commit_state(next_state)
            return True

        raise ValueError(f"unsupported command: {name!r}")

    # ---- Status --------------------------------------------------------

    def status(self) -> dict:
        info = self.hw.info()
        sample = self.last_sample
        return {
            "api_version": API_VERSION,
            "daemon_version": DAEMON_VERSION,
            "model": info.name,
            "device_present": info.device_present,
            "verified": info.verified,
            "mock": info.mock,
            "perf_mode": self.state["perf_mode"],
            "cpu_boost": self.state["cpu_boost"],
            "gpu_boost": self.state["gpu_boost"],
            "fan": copy.deepcopy(self.state["fan"]),
            "fan_curve": copy.deepcopy(self.state["fan_curve"]),
            "active_fan": copy.deepcopy(self.active_fan),
            "active_fan_source": copy.deepcopy(self.active_fan_source),
            "battery_profiles_enabled": self.state["battery_profiles_enabled"],
            "battery_profiles": copy.deepcopy(self.state["battery_profiles"]),
            "fan_rpm_min": info.fan_rpm_min,
            "fan_rpm_max": info.fan_rpm_max,
            "has_cpu_boost_oc": info.has_cpu_boost_oc,
            "has_bho": info.has_bho,
            "bho_enabled": self.state["bho_enabled"],
            "bho_threshold": self.state["bho_threshold"],
            "has_logo": info.has_logo,
            "on_ac": self.power.get("on_ac"),
            "battery_percent": self.power.get("battery_percent"),
            "battery_status": self.power.get("battery_status"),
            "cpu_temp_c": sample.cpu_temp_c,
            "gpu_temp_c": sample.gpu_temp_c,
            "gpu_asleep": sample.gpu_asleep,
            "fan_rpm": list(sample.fan_rpm),
            "fan_target_rpm": self.fan_target_rpm,
            "thermal_override_active": self.thermal_override_active,
            "thermal_override_reason": self.thermal_override_reason,
            "thermal_sensor_ok": self.thermal_sensor_ok(),
            "hardware_state_applied": self.hardware_state_applied,
        }

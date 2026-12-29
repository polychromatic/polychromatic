# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Persistent desired state for the fan control daemon, plus validation of fan
modes and battery-level fan profile bands.
"""

import copy
import json
import logging
import os

logger = logging.getLogger("polychromatic.fan")

MIN_CURVE_POINTS = 2
MAX_CURVE_POINTS = 8
MIN_CURVE_TEMP = 30
MAX_CURVE_TEMP = 100
MIN_BATTERY_BANDS = 1
MAX_BATTERY_BANDS = 10
MIN_BHO_THRESHOLD = 50
MAX_BHO_THRESHOLD = 80

PERF_MODES = ("balanced", "gaming", "silent", "custom")
PERF_TO_EC = {"balanced": 0, "gaming": 1, "silent": 4, "custom": 4}
BOOSTS = ("low", "medium", "high", "boost")
BOOST_TO_EC = {"low": 0, "medium": 1, "high": 2, "boost": 3}

# Five fixed bands as presented in the GUI; the daemon API accepts any
# contiguous, non-overlapping set of bands covering 0..100%.
DEFAULT_BAND_RANGES = ((81, 100), (61, 80), (41, 60), (21, 40), (0, 20))


def default_battery_profiles():
    return [
        {
            "min_percent": minimum,
            "max_percent": maximum,
            "fan": {"mode": "auto"},
        }
        for minimum, maximum in DEFAULT_BAND_RANGES
    ]


def default_state():
    return {
        "perf_mode": "balanced",
        "cpu_boost": "medium",
        "gpu_boost": "medium",
        "fan": {"mode": "auto"},
        "fan_curve": [],
        "bho_enabled": False,
        "bho_threshold": 80,
        "battery_profiles_enabled": True,
        "battery_profiles": default_battery_profiles(),
    }


def _is_int(value) -> bool:
    return type(value) is int  # bool is a subclass of int; reject it


def normalize_rpm(rpm: int, minimum: int, maximum: int) -> int:
    """Clamp to the model limits and round to the nearest 100 RPM."""
    clamped = max(minimum, min(maximum, int(rpm)))
    rounded = ((clamped + 50) // 100) * 100
    return max(minimum, min(maximum, rounded))


def _validate_rpm_value(value, field="RPM") -> int:
    if not _is_int(value) or value < 0 or value > 65535:
        raise ValueError(f"{field} must be an integer between 0 and 65535")
    return value


def normalize_fan(fan, info, *, require_device=True) -> dict:
    """
    Validate a fan mode and normalize RPM values for the active model.

    Returns a fresh dictionary:
        {"mode": "auto"}
        {"mode": "manual", "rpm": 4000}
        {"mode": "curve", "points": [{"temp_c": 45, "rpm": 3500}, ...]}
    """
    if not isinstance(fan, dict):
        raise ValueError("fan mode must be an object")
    mode = fan.get("mode")
    if mode == "auto":
        return {"mode": "auto"}
    if mode not in ("manual", "curve"):
        raise ValueError("fan mode must be 'auto', 'manual' or 'curve'")
    if not info.device_present and require_device:
        raise ValueError("fan control is unavailable without a Razer device")
    if mode == "manual":
        rpm = _validate_rpm_value(fan.get("rpm"))
        if info.device_present:
            rpm = normalize_rpm(rpm, info.fan_rpm_min, info.fan_rpm_max)
        return {"mode": "manual", "rpm": rpm}

    points = fan.get("points")
    if not isinstance(points, list):
        raise ValueError("fan curve points must be a list")
    if not MIN_CURVE_POINTS <= len(points) <= MAX_CURVE_POINTS:
        raise ValueError(
            f"fan curve needs {MIN_CURVE_POINTS}..={MAX_CURVE_POINTS} points"
        )
    normalized = []
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("fan curve points must be objects")
        temp_c = point.get("temp_c")
        if not _is_int(temp_c) or not MIN_CURVE_TEMP <= temp_c <= MAX_CURVE_TEMP:
            raise ValueError(
                f"fan-curve temperatures must be integers between "
                f"{MIN_CURVE_TEMP} and {MAX_CURVE_TEMP} C"
            )
        rpm = _validate_rpm_value(point.get("rpm"))
        if info.device_present:
            rpm = normalize_rpm(rpm, info.fan_rpm_min, info.fan_rpm_max)
        if normalized:
            previous = normalized[-1]
            if temp_c <= previous["temp_c"]:
                raise ValueError(
                    "fan-curve temperatures must be strictly increasing"
                )
            if rpm < previous["rpm"]:
                raise ValueError(
                    "fan-curve RPM must not decrease as temperature rises"
                )
        normalized.append({"temp_c": temp_c, "rpm": rpm})
    return {"mode": "curve", "points": normalized}


def normalize_fan_or_auto(fan, info, label="fan") -> dict:
    try:
        return normalize_fan(fan, info)
    except ValueError as error:
        logger.warning("invalid %s policy (%s); using Auto", label, error)
        return {"mode": "auto"}


def validate_battery_profiles(profiles, info, *, require_device=True) -> list:
    """
    Validate battery-level fan profile bands.

    Bands must be integers 0..100, inclusive, with no gaps or overlaps, and
    together cover the whole 0..100% range. The returned list is sorted from
    the highest band to the lowest.
    """
    if not isinstance(profiles, list):
        raise ValueError("battery profiles must be a list")
    if not MIN_BATTERY_BANDS <= len(profiles) <= MAX_BATTERY_BANDS:
        raise ValueError(
            f"battery profiles need {MIN_BATTERY_BANDS}..={MAX_BATTERY_BANDS} bands"
        )
    normalized = []
    for band in profiles:
        if not isinstance(band, dict):
            raise ValueError("each battery profile band must be an object")
        minimum = band.get("min_percent")
        maximum = band.get("max_percent")
        if not _is_int(minimum) or not 0 <= minimum <= 100:
            raise ValueError("battery band minimum must be between 0 and 100")
        if not _is_int(maximum) or not 0 <= maximum <= 100:
            raise ValueError("battery band maximum must be between 0 and 100")
        if minimum > maximum:
            raise ValueError("battery band minimum cannot exceed its maximum")
        fan = normalize_fan(
            band.get("fan"), info, require_device=require_device
        )
        normalized.append({
            "min_percent": minimum,
            "max_percent": maximum,
            "fan": fan,
        })

    normalized.sort(key=lambda band: band["min_percent"])
    expected = 0
    for band in normalized:
        if band["min_percent"] != expected:
            raise ValueError(
                "battery profile bands must cover 0-100% without gaps or overlaps"
            )
        expected = band["max_percent"] + 1
    if expected != 101:
        raise ValueError(
            "battery profile bands must cover 0-100% without gaps or overlaps"
        )
    normalized.reverse()
    return normalized


def find_band(profiles, percent: int):
    for band in profiles:
        if band["min_percent"] <= percent <= band["max_percent"]:
            return band
    return None


def effective_fan(state, on_ac, battery_percent):
    """
    Derive the active fan policy and its source from the desired state.

    Battery-level bands apply only while running on battery power. On AC
    power, when battery status is unknown, or when battery-level profiles are
    disabled, the manual/plugged-in fan policy is used.
    """
    if (
        state.get("battery_profiles_enabled")
        and on_ac is False
        and battery_percent is not None
    ):
        band = find_band(state["battery_profiles"], battery_percent)
        if band is not None:
            source = {
                "type": "battery_band",
                "min_percent": band["min_percent"],
                "max_percent": band["max_percent"],
                "percent": battery_percent,
            }
            return copy.deepcopy(band["fan"]), source
    return copy.deepcopy(state["fan"]), {"type": "manual"}


def sanitize_state(raw_state, info):
    """
    Normalize persisted state for the detected model.

    Returns (clean_state, changed). Extra/unknown fields are dropped and
    invalid fan policies or bands fall back to safe defaults.
    """
    state = default_state()
    if not isinstance(raw_state, dict):
        return state, True

    if raw_state.get("perf_mode") in PERF_MODES:
        state["perf_mode"] = raw_state["perf_mode"]

    for key in ("cpu_boost", "gpu_boost"):
        if raw_state.get(key) in BOOSTS:
            state[key] = raw_state[key]
    # The overclock boost level is CPU-only and must never be sent to the GPU.
    if state["gpu_boost"] == "boost":
        state["gpu_boost"] = "high"
    if (
        info.device_present
        and state["cpu_boost"] == "boost"
        and not info.has_cpu_boost_oc
    ):
        state["cpu_boost"] = "high"

    if "fan" in raw_state:
        try:
            state["fan"] = normalize_fan(
                raw_state["fan"], info, require_device=info.device_present
            )
        except ValueError as error:
            logger.warning("invalid persisted fan policy (%s); using Auto", error)
            state["fan"] = {"mode": "auto"}

    def _clean_curve(value):
        if not isinstance(value, list) or not value:
            return []
        try:
            curve = normalize_fan(
                {"mode": "curve", "points": value},
                info,
                require_device=info.device_present,
            )
            return curve["points"]
        except ValueError as error:
            logger.warning("invalid saved fan curve (%s); discarding it", error)
            return []

    if state["fan"]["mode"] == "curve":
        state["fan_curve"] = copy.deepcopy(state["fan"]["points"])
    elif "fan_curve" in raw_state:
        state["fan_curve"] = _clean_curve(raw_state["fan_curve"])

    if state["fan"]["mode"] != "curve" and "fan_curve" not in raw_state:
        state["fan_curve"] = []

    if isinstance(raw_state.get("bho_enabled"), bool):
        state["bho_enabled"] = raw_state["bho_enabled"]
    if _is_int(raw_state.get("bho_threshold")):
        state["bho_threshold"] = max(
            MIN_BHO_THRESHOLD,
            min(MAX_BHO_THRESHOLD, raw_state["bho_threshold"]),
        )
    if info.device_present and not info.has_bho:
        state["bho_enabled"] = False

    if isinstance(raw_state.get("battery_profiles_enabled"), bool):
        state["battery_profiles_enabled"] = raw_state["battery_profiles_enabled"]

    if "battery_profiles" in raw_state:
        try:
            state["battery_profiles"] = validate_battery_profiles(
                raw_state["battery_profiles"],
                info,
                require_device=info.device_present,
            )
        except ValueError as error:
            logger.warning(
                "invalid persisted battery fan profiles (%s); using defaults",
                error,
            )
            state["battery_profiles"] = default_battery_profiles()

    return state, state != raw_state


def curve_target(points, temp_c: float) -> int:
    """Linearly interpolate a validated fan curve at the given temperature."""
    first = points[0]
    if temp_c <= first["temp_c"]:
        return first["rpm"]
    for low, high in zip(points, points[1:]):
        if temp_c <= high["temp_c"]:
            span = high["temp_c"] - low["temp_c"]
            fraction = (temp_c - low["temp_c"]) / span
            return int(
                low["rpm"] + (high["rpm"] - low["rpm"]) * fraction + 0.5
            )
    return points[-1]["rpm"]


def default_state_path() -> str:
    return "/var/lib/polychromatic-fan/state.json"


def load_state(path: str) -> dict:
    """Read persisted state. Invalid or missing files yield defaults."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
        return data
    except FileNotFoundError:
        return default_state()
    except (OSError, ValueError) as error:
        logger.warning(
            "state file %s unreadable (%s); using defaults", path, error
        )
        return default_state()


def save_state(path: str, state: dict) -> None:
    """Atomically write state with root-only permissions."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(parent or ".", os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

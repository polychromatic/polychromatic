# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Read the power source and battery charge level from Linux sysfs.

Adapter and battery names are driver-specific, so detection relies on the
kernel's ``type`` and ``online`` values instead of fixed names.
"""

import os
from typing import Optional

EXTERNAL_SUPPLY_TYPES = frozenset({
    "Mains",
    "USB",
    "USB_DCP",
    "USB_CDP",
    "USB_ACA",
    "USB_C",
    "USB_TYPE_C",  # compatibility alias used by some out-of-tree drivers
    "USB_PD",
    "USB_PD_DRP",
    "BrickID",
    "Wireless",
})


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def parse_online(value: str) -> Optional[bool]:
    value = value.strip()
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def on_ac_at(root: str = "/sys/class/power_supply") -> Optional[bool]:
    """
    Return True on external power, False when every readable external supply
    is offline, and None when no external supply state can be read.
    """
    try:
        with os.scandir(root) as iterator:
            entries = list(iterator)
    except OSError:
        return None
    saw_offline = False
    for entry in entries:
        kind = _read_text(os.path.join(entry.path, "type"))
        if kind is None or kind.strip() not in EXTERNAL_SUPPLY_TYPES:
            continue
        raw_online = _read_text(os.path.join(entry.path, "online"))
        online = parse_online(raw_online) if raw_online is not None else None
        if online is True:
            # Any live adapter wins, regardless of enumeration order.
            return True
        if online is False:
            saw_offline = True
    return False if saw_offline else None


def parse_capacity(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    if 0 <= value <= 100:
        return value
    return None


def battery_at(root: str = "/sys/class/power_supply") -> dict:
    """
    Return the first readable battery's charge percentage and status as
    {"battery_percent": int|None, "battery_status": str|None}.
    """
    result = {"battery_percent": None, "battery_status": None}
    try:
        with os.scandir(root) as iterator:
            entries = list(iterator)
    except OSError:
        return result
    entries.sort(key=lambda entry: entry.name)
    for entry in entries:
        kind = _read_text(os.path.join(entry.path, "type"))
        if kind is None or kind.strip() != "Battery":
            continue
        percent = parse_capacity(
            _read_text(os.path.join(entry.path, "capacity"))
        )
        if percent is None:
            # Some drivers expose energy counters instead of capacity.
            now = _read_text(os.path.join(entry.path, "energy_now"))
            full = _read_text(os.path.join(entry.path, "energy_full"))
            try:
                if now is not None and full is not None:
                    full_value = int(full.strip())
                    if full_value > 0:
                        raw = int(now.strip()) * 100 // full_value
                        percent = max(0, min(100, raw))
            except ValueError:
                percent = None
        if percent is None:
            continue
        status = _read_text(os.path.join(entry.path, "status"))
        result["battery_percent"] = percent
        result["battery_status"] = status.strip() if status else None
        return result
    return result


def read_power(root: str = "/sys/class/power_supply") -> dict:
    """Read one snapshot of external power and battery status."""
    battery = battery_at(root)
    return {
        "on_ac": on_ac_at(root),
        "battery_percent": battery["battery_percent"],
        "battery_status": battery["battery_status"],
    }

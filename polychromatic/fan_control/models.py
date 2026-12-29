# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Supported Razer Blade laptop models for the fan control daemon.

The model table is derived from the hardware database of Razer-Control and
vFang. Product IDs uniquely identify a laptop, and the fan limits and feature
flags describe the embedded controller (EC) capabilities for that model.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class LaptopModel:
    pid: int
    name: str
    fan_rpm_min: int
    fan_rpm_max: int
    has_cpu_boost_oc: bool
    has_bho: bool
    has_logo: bool


# Only known laptop product IDs may be driven by default. Peripherals such as
# mice and keyboards share Razer's USB vendor ID and must never be selected.
MODELS = (
    LaptopModel(0x0205, "Razer Blade Stealth 2015", 3500, 5000, False, False, True),
    LaptopModel(0x020F, "Razer Blade QHD", 3500, 5000, False, False, True),
    LaptopModel(0x0210, "Razer Blade Pro 2017 v2", 3500, 5000, False, False, True),
    LaptopModel(0x0220, "Razer Blade Stealth Late 2016", 3500, 5000, False, False, True),
    LaptopModel(0x0224, "Razer Blade 15 2016", 3500, 5000, False, False, True),
    LaptopModel(0x0225, "Razer Blade Pro 2017", 3500, 5000, False, False, True),
    LaptopModel(0x022D, "Razer Blade Stealth 2017", 3500, 5000, False, False, True),
    LaptopModel(0x022F, "Razer Blade Pro 2018 FHD", 3500, 5000, False, False, True),
    LaptopModel(0x0232, "Razer Blade Stealth Late 2017", 3500, 5000, False, False, True),
    LaptopModel(0x0233, "Razer Blade 15 2018 Advanced", 3500, 5000, False, False, True),
    LaptopModel(0x0234, "Razer Blade Pro 2019", 3500, 5300, False, False, True),
    LaptopModel(0x0239, "Razer Blade Stealth 2019", 3500, 5300, False, False, True),
    LaptopModel(0x023A, "Razer Blade 15 2019 Advanced", 3500, 5300, False, False, True),
    LaptopModel(0x023B, "Razer Blade 15 2018 Base", 3500, 5000, False, False, True),
    LaptopModel(0x0240, "Razer Blade 15 2018 Mercury", 3500, 5000, False, False, True),
    LaptopModel(0x0245, "Razer Blade 15 2019 Mercury", 3500, 5300, False, False, True),
    LaptopModel(0x0246, "Razer Blade 15 2019 Base", 3500, 5000, False, False, True),
    LaptopModel(0x024A, "Razer Blade Stealth 2019 GTX", 3500, 5000, False, False, True),
    LaptopModel(0x024B, "Razer Blade 15 Late 2019 Advanced", 3500, 5300, False, False, True),
    LaptopModel(0x024C, "Razer Blade Pro Late 2019", 3500, 5300, False, False, True),
    LaptopModel(0x024D, "Razer Blade 15 Studio Edition 2019", 3500, 5300, False, False, True),
    LaptopModel(0x0252, "Razer Blade Stealth 2020", 3500, 5000, False, False, True),
    LaptopModel(0x0253, "Razer Blade 15 2020 Advanced", 3500, 5300, True, False, True),
    LaptopModel(0x0255, "Razer Blade 15 2020 Base", 3500, 5000, False, False, True),
    LaptopModel(0x0256, "Razer Blade Pro 2020", 3500, 5300, False, False, True),
    LaptopModel(0x0259, "Razer Blade Stealth Late 2020", 3500, 5000, False, False, True),
    LaptopModel(0x0268, "Razer Blade 15 Late 2020 Base", 3500, 5000, False, False, True),
    LaptopModel(0x026A, "Razer Book 13 2020", 3500, 5000, False, False, False),
    LaptopModel(0x026D, "Razer Blade 15 Late 2021 Advanced", 3500, 5000, True, False, True),
    LaptopModel(0x026E, "Razer Blade Pro 17 Early 2021", 2300, 4300, True, False, True),
    LaptopModel(0x026F, "Razer Blade 15 2021 Base", 3500, 5000, False, False, True),
    LaptopModel(0x0270, "Razer Blade 14 2021", 3500, 5000, False, False, True),
    LaptopModel(0x0276, "Razer Blade 15 2021 Advanced", 3500, 5000, True, False, True),
    LaptopModel(0x0279, "Razer Blade Pro 17 Mid 2021", 2300, 4300, True, False, True),
    LaptopModel(0x027A, "Razer Blade 15 Late 2021 Base", 3500, 5000, False, False, True),
    LaptopModel(0x028A, "Razer Blade 15 Early 2022 Advanced", 3500, 5000, True, True, True),
    LaptopModel(0x028B, "Razer Blade 17 2022", 3500, 5000, True, False, True),
    LaptopModel(0x028C, "Razer Blade 14 2022", 3500, 5000, True, True, True),
    LaptopModel(0x029D, "Razer Blade 14 2023", 2200, 5000, True, True, True),
    LaptopModel(0x029E, "Razer Blade 15 2023", 2200, 5000, True, True, True),
    LaptopModel(0x029F, "Razer Blade 16 2023", 2200, 5000, True, True, True),
    LaptopModel(0x02A0, "Razer Blade 18 2023", 2200, 5000, True, True, True),
    LaptopModel(0x02B6, "Razer Blade 14 2024", 2200, 5000, True, True, True),
    LaptopModel(0x02B7, "Razer Blade 16 2024", 2200, 5000, True, True, True),
    LaptopModel(0x02B8, "Razer Blade 18 2024", 2200, 5000, True, True, True),
    LaptopModel(0x02C5, "Razer Blade 14 2025", 2200, 5000, True, True, True),
    LaptopModel(0x02C6, "Razer Blade 16 2025", 2200, 5000, True, True, True),
    LaptopModel(0x02C7, "Razer Blade 18 2025", 2200, 5000, True, True, True),
    LaptopModel(0x02E0, "Razer Blade 16 2026", 2200, 5000, True, True, True),)

FALLBACK = LaptopModel(0x0000, "Unknown Razer laptop", 2200, 5000, False, False, False)

_BY_PID = {model.pid: model for model in MODELS}


@dataclass(frozen=True)
class ModelInfo:
    """Capabilities reported by the active hardware backend."""
    name: str
    device_present: bool
    verified: bool
    mock: bool
    fan_rpm_min: int
    fan_rpm_max: int
    has_cpu_boost_oc: bool
    has_bho: bool
    has_logo: bool


def by_pid(pid: int) -> Optional[LaptopModel]:
    """Return the known laptop entry for a USB product ID, or None."""
    return _BY_PID.get(pid)

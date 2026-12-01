#!/usr/bin/python3
#
# Polychromatic is licensed under the GPLv3.
#
"""
Backend for the Logitech G102/G203 LIGHTSYNC mouse.

Each setting has exactly one owner:
    - Lighting: OpenRGB, through its command line interface.
    - DPI stage: ratbagd (libratbag), through D-Bus.

The mouse is detected through sysfs. If one of the two tools is unavailable,
the controls it owns are omitted and the others keep working.

Project URLs:
    https://openrgb.org
    https://github.com/libratbag/libratbag
"""
import glob
import json
import os
import shutil
import subprocess

from .. import common
from ._backend import Backend as Backend

VENDOR_ID = "046D"
PRODUCT_IDS = ["C092", "C09D"]

# Both product IDs are registered under this name by OpenRGB
OPENRGB_DEVICE_NAME = "Logitech G203 Lightsync"
OPENRGB_TIMEOUT = 30

# OpenRGB can exit successfully after rejecting a request, so check its output too
OPENRGB_FAILURES = ["Error:", "Wrong number of colors"]

RATBAG_BUS = "org.freedesktop.ratbag1"
RATBAG_PATH = "/org/freedesktop/ratbag1"

DEFAULT_COLOURS = ["#00FF00", "#00FF00", "#00FF00"]

# Polychromatic effect ID -> OpenRGB mode with its own brightness setting
HARDWARE_MODES = {
    "spectrum": "cycle",
    "wave": "wave"
}


def _dim_colour(colour, brightness):
    """
    Scale a "#RRGGBB" string by a brightness percentage.
    """
    channels = (int(colour.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    return "#" + "".join("{0:02X}".format(round(channel * brightness / 100)) for channel in channels)


class OpenRGBClient(object):
    """
    Sends lighting requests using the 'openrgb' executable.
    """
    def __init__(self):
        self.path = shutil.which("openrgb")

    def is_available(self):
        return self.path is not None

    def set_mode(self, mode, colours=None, brightness=None):
        """
        Set the mouse to an OpenRGB mode. Raises RuntimeError on failure.

        colours     (list)  Optional "#RRGGBB" strings. One colour applies to
                            all LEDs. Three apply to left, centre and right.
        brightness  (int)   Optional percentage, only honoured by hardware
                            effects. OpenRGB assumes 100 when omitted.
        """
        args = [self.path, "--device", OPENRGB_DEVICE_NAME, "--mode", mode]
        if colours:
            args += ["--color", ",".join(colour.lstrip("#").upper() for colour in colours)]
        if brightness is not None:
            args += ["--brightness", str(brightness)]

        result = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=OPENRGB_TIMEOUT)
        output = result.stdout + result.stderr

        if result.returncode != 0 or any(text in output for text in OPENRGB_FAILURES):
            raise RuntimeError("OpenRGB rejected the request (exit code {0}):\n{1}".format(result.returncode, output.strip()))


class RatbagClient(object):
    """
    Minimal D-Bus client for the parts of ratbagd that control DPI stages.
    """
    def __init__(self):
        # Imported here so lighting still works without python3-dbus
        import dbus  # pylint: disable=import-error
        self._dbus = dbus
        self._bus = dbus.SystemBus()

    def _object(self, path):
        return self._bus.get_object(RATBAG_BUS, path)

    def _get(self, path, interface, name):
        properties = self._dbus.Interface(self._object(path), "org.freedesktop.DBus.Properties")
        return properties.Get(f"{RATBAG_BUS}.{interface}", name)

    def _call(self, path, interface, method):
        function = self._object(path).get_dbus_method(method, f"{RATBAG_BUS}.{interface}")
        result = function()
        if result != 0:
            raise RuntimeError(f"ratbagd: {interface}.{method}() returned error code {int(result)}")

    def find_device(self, pid):
        """
        Return the object path of the mouse with this product ID, or None.
        """
        model = f"usb:{VENDOR_ID}:{pid}:".lower()
        for path in self._get(RATBAG_PATH, "Manager", "Devices"):
            if str(self._get(path, "Device", "Model")).lower().startswith(model):
                return str(path)
        return None

    def get_stages(self, device_path):
        """
        Return the enabled DPI stages of the active profile, as a list of dicts:
            {"path": (str), "dpi": (int), "active": (bool)}
        """
        for profile in self._get(device_path, "Device", "Profiles"):
            if not self._get(profile, "Profile", "IsActive"):
                continue

            stages = []
            for path in self._get(profile, "Profile", "Resolutions"):
                if self._get(path, "Resolution", "IsDisabled"):
                    continue

                # Either an integer, or (x, y) for devices with separate axes
                dpi = self._get(path, "Resolution", "Resolution")
                if isinstance(dpi, (tuple, list)):
                    dpi = dpi[0]

                stages.append({
                    "path": str(path),
                    "dpi": int(dpi),
                    "active": bool(self._get(path, "Resolution", "IsActive"))
                })
            return stages
        return []

    def set_active_stage(self, device_path, stage_path):
        self._call(stage_path, "Resolution", "SetActive")
        self._call(device_path, "Device", "Commit")


class LightingState(object):
    """
    OpenRGB's CLI cannot report the current effect, so remember what was last
    applied by this application.
    """
    def __init__(self, path):
        self.path = path
        self.effect = None
        self.variant = "single"
        self.colours = list(DEFAULT_COLOURS)
        self.brightness = 100

    def load(self):
        try:
            with open(self.path, "r") as f:
                data = json.load(f)
            self.effect = data["effect"]
            self.variant = data["variant"]
            self.colours = self.pad_colours(data["colours"])
            self.brightness = int(data.get("brightness", 100))
        except (OSError, ValueError, KeyError, TypeError):
            # Nothing saved yet, or the file is damaged
            pass

    def save(self):
        with open(self.path, "w") as f:
            json.dump({
                "effect": self.effect,
                "variant": self.variant,
                "colours": self.colours,
                "brightness": self.brightness
            }, f)

    def pad_colours(self, colours):
        """
        The interfaces index up to three colours. Keep any not being replaced.
        """
        colours = list(colours)[:3]
        return colours + self.colours[len(colours):]


class LogitechBackend(Backend):
    """
    Integration for Logitech mice through OpenRGB and ratbagd.
    """
    sysfs_usb_path = "/sys/bus/usb/devices"

    def __init__(self, *args):
        super().__init__(*args)
        self.backend_id = "logitech"
        self.name = "OpenRGB + libratbag"
        self.logo = "polychromatic.svg"
        self.version = "0.1.0"
        self.project_url = "https://openrgb.org"
        self.bug_url = "https://gitlab.com/CalcProgrammer1/OpenRGB/-/issues"
        self.releases_url = "https://openrgb.org/releases.html"
        self.license = "GPLv2"

        self.openrgb = OpenRGBClient()
        self.ratbag = None

    def init(self):
        """
        Only load when a supported mouse is connected and can be controlled, so
        systems without one behave exactly as before.
        """
        if not self._find_mice():
            return False

        try:
            self.ratbag = RatbagClient()
        except Exception as e:
            self.debug(f"DPI control unavailable: {e}")

        return self.openrgb.is_available() or self.ratbag is not None

    def _find_mice(self):
        """
        Return a list of {"pid": (str), "serial": (str)} for connected mice.
        """
        def _read(directory, name):
            try:
                with open(os.path.join(directory, name), "r") as f:
                    return f.read().strip()
            except OSError:
                return ""

        mice = []
        for directory in sorted(glob.glob(os.path.join(self.sysfs_usb_path, "*"))):
            pid = _read(directory, "idProduct").upper()
            if _read(directory, "idVendor").upper() != VENDOR_ID or pid not in PRODUCT_IDS:
                continue

            serial = _read(directory, "serial") or f"LOGITECH{VENDOR_ID}{pid}"
            mice.append({"pid": pid, "serial": serial})
        return mice

    def get_devices(self):
        """
        See Backend.get_devices() and Backend.DeviceItem()
        """
        return [self._get_device(mouse) for mouse in self._find_mice()]

    def get_device_by_name(self, name):
        for device in self.get_devices():
            if device.name == name:
                return device
        return None

    def get_device_by_serial(self, serial):
        for device in self.get_devices():
            if device.serial == serial:
                return device
        return None

    def _get_device(self, mouse):
        class LogitechDeviceItem(Backend.DeviceItem):
            def refresh(self):
                for zone in self.zones:
                    for option in zone.options:
                        option.refresh()

        device = LogitechDeviceItem()
        device.backend = self
        device.name = "Logitech G102 LIGHTSYNC"
        device.form_factor = self.get_form_factor("mouse")
        device.serial = mouse["serial"]
        device.vid = VENDOR_ID
        device.pid = mouse["pid"]

        zone = Backend.DeviceItem.Zone()
        zone.zone_id = "main"
        zone.label = device.form_factor["label"]
        zone.icon = device.form_factor["icon"]
        device.zones = [zone]

        if self.openrgb.is_available():
            zone.options += self._get_lighting_options(device.serial)

        dpi = self._get_dpi_option(mouse["pid"])
        if dpi:
            zone.options.append(dpi)

        return device

    def _send_lighting(self, effect, variant, colours, brightness):
        """
        Show an effect on the mouse at a brightness percentage.
        """
        if effect == "none" or brightness == 0:
            # Hardware effects stay faintly lit at 0%, so turn the LEDs off
            self.openrgb.set_mode("off")

        elif effect == "static":
            # Direct mode has no brightness setting, so dim the colours instead
            count = 3 if variant == "triple" else 1
            self.openrgb.set_mode("direct", [_dim_colour(colour, brightness) for colour in colours[:count]])

        else:
            self.openrgb.set_mode(HARDWARE_MODES[effect], brightness=brightness)

    def _get_lighting_options(self, serial):
        """
        Return the brightness slider followed by the effects.
        """
        backend = self
        state = LightingState(os.path.join(self.get_backend_storage_path(), f"{serial}.json"))
        state.load()

        class BrightnessOption(Backend.SliderOption):
            def __init__(self):
                super().__init__()
                self.uid = "brightness"
                self.min = 0
                self.max = 100
                self.step = 5
                self.suffix = "%"
                self.suffix_plural = "%"

            def refresh(self):
                state.load()
                self.value = state.brightness

            def apply(self, value=100):
                value = max(self.min, min(self.max, int(value)))
                state.load()

                # While lighting is off, only remember the value for later.
                # If no effect has been chosen yet, show the static colour.
                effect = state.effect or "static"
                if effect != "none":
                    backend._send_lighting(effect, state.variant, state.colours, value)

                self.value = value
                state.effect = effect
                state.brightness = value
                state.save()

        class HardwareEffect(Backend.EffectOption):
            def __init__(self, uid):
                super().__init__()
                self.uid = uid

            def refresh(self):
                state.load()
                self.active = state.effect == self.uid

            def apply(self, param=None):
                state.load()
                backend._send_lighting(self.uid, state.variant, state.colours, state.brightness)
                state.effect = self.uid
                state.save()

        class StaticEffect(Backend.EffectOption):
            def __init__(self):
                super().__init__()
                self.uid = "static"
                self.colours_required = 1
                self.colours = list(state.colours)

            def refresh(self):
                state.load()
                self.active = state.effect == self.uid
                self.colours = list(state.colours)
                for param in self.parameters:
                    param.active = param.data == state.variant

            def apply(self, param="single"):
                state.load()
                colours = state.pad_colours(self.colours)
                backend._send_lighting(self.uid, param, colours, state.brightness)

                self.colours = colours
                state.effect = self.uid
                state.variant = param
                state.colours = list(colours)
                state.save()

        brightness = BrightnessOption()
        brightness.label = self._("Brightness")
        brightness.icon = self.get_icon("options", "brightness")
        brightness.refresh()

        static = StaticEffect()
        for data, label, count in [
            ("single", self._("Single"), 1),
            ("triple", self._("Triple"), 3),
        ]:
            param = Backend.Option.Parameter()
            param.data = data
            param.label = label
            param.icon = self.get_icon("params", data)
            param.colours_required = count
            param.default = data == "single"
            static.parameters.append(param)

        options = [
            (HardwareEffect("none"), self._("None"), "none"),
            (HardwareEffect("spectrum"), self._("Spectrum"), "spectrum"),
            (HardwareEffect("wave"), self._("Wave"), "wave"),
            (static, self._("Static"), "static"),
        ]

        # Breathing is omitted: OpenRGB cannot set its colour on this mouse
        for option, label, icon in options:
            option.label = label
            option.icon = self.get_icon("options", icon)
            option.refresh()

        return [brightness] + [option for option, label, icon in options]

    def _get_dpi_option(self, pid):
        """
        Return a dropdown for choosing between the DPI stages stored on the
        mouse, or None if ratbagd cannot provide them.
        """
        if not self.ratbag:
            return None

        ratbag = self.ratbag
        try:
            device_path = ratbag.find_device(pid)
            if not device_path:
                return None
            stages = ratbag.get_stages(device_path)
        except Exception as e:
            self.debug(f"DPI control unavailable: {e}")
            return None

        if not stages:
            return None

        class DPIStageOption(Backend.MultipleChoiceOption):
            def refresh(self):
                current = ratbag.get_stages(device_path)
                active = [stage["dpi"] for stage in current if stage["active"]]
                for param in self.parameters:
                    param.active = param.data in active

            def apply(self, dpi=None):
                for stage in ratbag.get_stages(device_path):
                    if stage["dpi"] == int(dpi):
                        ratbag.set_active_stage(device_path, stage["path"])
                        for param in self.parameters:
                            param.active = param.data == int(dpi)
                        return
                raise ValueError(f"No DPI stage with value {dpi}")

        option = DPIStageOption()
        option.uid = "dpi_stage"
        option.label = self._("DPI")
        option.icon = common.get_icon("general", "dpi")

        for stage in stages:
            param = Backend.Option.Parameter()
            param.data = stage["dpi"]
            param.label = f"{stage['dpi']} DPI"
            param.active = stage["active"]
            option.parameters.append(param)

        return option

#!/usr/bin/python3
#
# Polychromatic is licensed under the GPLv3.
#
"""
Backend for the Logitech G102/G203 LIGHTSYNC mouse.

Each setting has exactly one owner:
    - Lighting: HID++ reports written directly to the mouse's hidraw node.
    - DPI stage: ratbagd (libratbag), through D-Bus.

The mouse is detected through sysfs. If one of the two paths is unavailable,
the controls it owns are omitted and the others keep working.

Writing to the hidraw node needs permission. OpenRGB's udev rules grant it,
otherwise add a rule such as:
    KERNEL=="hidraw*", ATTRS{idVendor}=="046d", ATTRS{idProduct}=="c092", TAG+="uaccess"

The lighting protocol follows OpenRGB's LogitechG203LController
(GPL-2.0-or-later): https://openrgb.org

DPI project URL: https://github.com/libratbag/libratbag
"""
import errno
import glob
import json
import os
import select
import time

from .. import common
from ._backend import Backend as Backend

VENDOR_ID = "046D"
PRODUCT_IDS = ["C092", "C09D"]

# Usage page 0xFF00, usage 2: the HID interface that accepts lighting reports
HIDPP_DESCRIPTOR = bytes([0x06, 0x00, 0xFF, 0x09, 0x02])

# Long HID++ report: ID, device index, feature index, function, 16 data bytes
REPORT_LENGTH = 20
REPLY_TIMEOUT = 0.5

# The device node can vanish or be renumbered when the mouse reconnects, and
# is briefly not usable (permissions not applied yet). Try again for a while.
NODE_RETRIES = 4
NODE_RETRY_DELAY = 0.5
NODE_ERRORS = (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.EIO, errno.EACCES, errno.EPERM)

# Cycle and wave period, the same value the OpenRGB CLI sends by default
EFFECT_SPEED = 0x6010

RATBAG_BUS = "org.freedesktop.ratbag1"
RATBAG_PATH = "/org/freedesktop/ratbag1"

# Resolution.Capabilities value for a stage that can be switched off
RESOLUTION_CAP_DISABLE = 2

DEFAULT_COLOURS = ["#00FF00", "#00FF00", "#00FF00"]

# Polychromatic effect ID -> the mouse's effect number
HARDWARE_MODES = {
    "spectrum": 0x02,
    "wave": 0x03
}


def _dim_colour(colour, brightness):
    """
    Scale a "#RRGGBB" string by a brightness percentage.
    """
    channels = (int(colour.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    return "#" + "".join("{0:02X}".format(round(channel * brightness / 100)) for channel in channels)


class MouseLighting(object):
    """
    Controls the LEDs by writing HID++ reports to a hidraw node.

    "node" is a path, or a function returning the current path. A function is
    needed for anything that lives longer than the mouse stays connected: after
    sleep or replugging, the same mouse gets a different node.
    """
    def __init__(self, node):
        self.node = node

    def _current_node(self):
        node = self.node() if callable(self.node) else self.node
        if not node:
            raise FileNotFoundError(errno.ENODEV, "The mouse's lighting interface is not available")
        return node

    def set_off(self):
        self._run([self._effect_report(0x00)])

    def set_effect(self, mode, brightness):
        """
        Start a hardware effect. "mode" is a value from HARDWARE_MODES.
        """
        self._run([self._effect_report(mode, brightness)])

    def set_colours(self, colours):
        """
        Set the left, centre and right LEDs from a list of "#RRGGBB" strings.
        One colour applies to all of them.
        """
        if len(colours) == 1:
            colours = colours * 3

        data = []
        for led, colour in enumerate(colours[:3], start=1):
            data += [led] + list(bytes.fromhex(colour.lstrip("#")))

        frame = self._report(0x12, 0x10, data + [0xFF])
        commit = self._report(0x12, 0x70)

        # Sent twice, as OpenRGB does to work around the colours lagging
        self._run([frame, commit] * 2)

    def _effect_report(self, mode, brightness=0):
        data = [0] * 13
        data[1] = mode
        high, low = EFFECT_SPEED >> 8, EFFECT_SPEED & 0xFF

        # The mouse takes 1-100, in steps of 5
        level = max(1, brightness * 20 // 100 * 5)

        if mode == HARDWARE_MODES["spectrum"]:
            data[7:10] = [high, low, level]
        elif mode == HARDWARE_MODES["wave"]:
            data[8:12] = [low, 0x06, level, high]

        data[12] = 0x01
        return self._report(0x0E, 0x10, data)

    def _report(self, feature, function, data=()):
        report = bytes([0x11, 0xFF, feature, function]) + bytes(data)
        return report.ljust(REPORT_LENGTH, b"\x00")

    def _open(self):
        return os.open(self._current_node(), os.O_RDWR)

    def _run(self, reports):
        """
        Take software control of the LEDs, then send each report and wait for
        the mouse to acknowledge it. Raises on failure.
        """
        take_control = self._report(0x0E, 0x50, [0x01, 0x03, 0x07])

        for attempt in range(NODE_RETRIES):
            try:
                self._send(take_control, reports)
                return
            except OSError as e:
                # A missing reply is not a node problem, so do not wait on it again
                if isinstance(e, TimeoutError) or e.errno not in NODE_ERRORS or attempt + 1 == NODE_RETRIES:
                    raise
                time.sleep(NODE_RETRY_DELAY)

    def _send(self, take_control, reports):
        fd = self._open()
        try:
            for report in [take_control] + reports:
                os.write(fd, report)
                self._wait_for_reply(fd, report)
        finally:
            os.close(fd)

    def _wait_for_reply(self, fd, report):
        """
        The node also delivers unrelated input, so skip until the matching reply.
        """
        deadline = time.monotonic() + REPLY_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise TimeoutError(f"The mouse did not reply to: {report.hex()}")

            reply = os.read(fd, 64)
            if reply[:4] == report[:4]:
                return

            # HID++ error: 11 FF FF <feature> <function> <code>
            if len(reply) > 5 and reply[:3] == b"\x11\xff\xff" and reply[3:5] == report[2:4]:
                raise RuntimeError(f"The mouse returned HID++ error {reply[5]} for: {report.hex()}")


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

    def _set(self, path, interface, name, value):
        properties = self._dbus.Interface(self._object(path), "org.freedesktop.DBus.Properties")
        properties.Set(f"{RATBAG_BUS}.{interface}", name, value)

    def _active_profile(self, device_path):
        for profile in self._get(device_path, "Device", "Profiles"):
            if self._get(profile, "Profile", "IsActive"):
                return str(profile)

    def _try(self, path, interface, name, fallback):
        try:
            return self._get(path, interface, name)
        except Exception:
            return fallback

    def get_profile(self, device_path):
        """
        Return everything about the active profile that the sensitivity page
        edits, or None:
            {"path": (str), "rate": (int), "rates": [int], "can_disable": (bool),
             "stages": [{"path", "dpi", "active", "default", "enabled", "allowed": [int]}]}
        Disabled stages are included.
        """
        profile = self._active_profile(device_path)
        if not profile:
            return None

        stages = []
        can_disable = False
        for path in self._get(profile, "Profile", "Resolutions"):
            dpi = self._get(path, "Resolution", "Resolution")
            if isinstance(dpi, (tuple, list)):
                dpi = dpi[0]

            capabilities = [int(cap) for cap in self._try(path, "Resolution", "Capabilities", [])]
            can_disable = can_disable or RESOLUTION_CAP_DISABLE in capabilities
            stages.append({
                "path": str(path),
                "dpi": int(dpi),
                "active": bool(self._get(path, "Resolution", "IsActive")),
                "default": bool(self._try(path, "Resolution", "IsDefault", False)),
                "enabled": not bool(self._try(path, "Resolution", "IsDisabled", False)),
                "allowed": [int(value) for value in self._try(path, "Resolution", "Resolutions", [])]
            })

        return {
            "path": profile,
            "rate": int(self._try(profile, "Profile", "ReportRate", 0)),
            "rates": [int(rate) for rate in self._try(profile, "Profile", "ReportRates", [])],
            "can_disable": can_disable,
            "stages": stages
        }

    def set_stage_dpi(self, device_path, stage_path, dpi):
        dbus = self._dbus
        current = self._get(stage_path, "Resolution", "Resolution")
        if isinstance(current, (tuple, list)):
            # Separate X and Y axes: keep both the same
            value = dbus.Struct((dbus.UInt32(dpi), dbus.UInt32(dpi)), signature="uu")
        else:
            value = dbus.UInt32(dpi)
        self._set(stage_path, "Resolution", "Resolution", value)
        self._call(device_path, "Device", "Commit")

    def set_default_stage(self, device_path, stage_path):
        self._call(stage_path, "Resolution", "SetDefault")
        self._call(device_path, "Device", "Commit")

    def set_stage_enabled(self, device_path, stage_path, enabled):
        self._set(stage_path, "Resolution", "IsDisabled", self._dbus.Boolean(not enabled))
        self._call(device_path, "Device", "Commit")

    def set_report_rate(self, device_path, profile_path, rate):
        self._set(profile_path, "Profile", "ReportRate", self._dbus.UInt32(rate))
        self._call(device_path, "Device", "Commit")


class MouseSensitivity(Backend.DeviceItem.Sensitivity):
    """
    DPI stages and polling rate, kept by the mouse and edited through ratbagd.
    """
    def __init__(self, ratbag, device_path):
        super().__init__()
        self._ratbag = ratbag
        # A path, or a function returning the current one
        self._find_path = device_path if callable(device_path) else (lambda: device_path)
        self._device_path = self._find_path()
        self._profile = ""
        self._paths = []
        self.refresh()

    def _reload_paths(self):
        """
        The mouse may have reconnected, which changes where ratbagd has it.
        """
        self._device_path = self._find_path()
        if not self._device_path:
            raise OSError(errno.ENODEV, "ratbagd does not see the mouse")
        info = self._ratbag.get_profile(self._device_path)
        if not info:
            raise RuntimeError("ratbagd has no active profile for this mouse")
        self._profile = info["path"]
        self._paths = [stage["path"] for stage in info["stages"]]

    def _write(self, action):
        """
        Run action(device path, stage paths, profile path). If it fails, find the
        mouse again and give it one more go.
        """
        try:
            action()
        except Exception:
            self._reload_paths()
            action()

    def refresh(self):
        self._device_path = self._find_path() or self._device_path
        info = self._ratbag.get_profile(self._device_path)
        if not info:
            raise RuntimeError("ratbagd has no active profile for this mouse")

        self._profile = info["path"]
        self._paths = [stage["path"] for stage in info["stages"]]
        self.stages = []
        for item in info["stages"]:
            stage = Backend.DeviceItem.Sensitivity.Stage()
            stage.dpi, stage.active = item["dpi"], item["active"]
            stage.default, stage.enabled = item["default"], item["enabled"]
            self.stages.append(stage)

        allowed = sorted({value for item in info["stages"] for value in item["allowed"]})
        self._allowed = allowed
        if len(allowed) > 1:
            self.dpi_min, self.dpi_max = allowed[0], allowed[-1]
            steps = [b - a for a, b in zip(allowed, allowed[1:])]
            self.dpi_step = min(steps) if len(allowed) > 2 else 50
        self.can_add_remove = info["can_disable"]
        self.rate, self.rates = info["rate"], sorted(info["rates"])

    def _stage(self, index):
        if not 0 <= index < len(self.stages):
            raise ValueError(f"No DPI stage {index}")
        return self.stages[index]

    def _snap(self, dpi):
        dpi = int(dpi)
        if self._allowed:
            return min(self._allowed, key=lambda value: abs(value - dpi))
        dpi = max(self.dpi_min, min(self.dpi_max, dpi))
        return self.dpi_min + round((dpi - self.dpi_min) / self.dpi_step) * self.dpi_step

    def set_dpi(self, index, dpi):
        stage = self._stage(index)
        dpi = self._snap(dpi)
        self._write(lambda: self._ratbag.set_stage_dpi(self._device_path, self._paths[index], dpi))
        stage.dpi = dpi

    def set_active(self, index):
        stage = self._stage(index)
        if not stage.enabled:
            raise ValueError("That DPI stage is not in use")
        self._write(lambda: self._ratbag.set_active_stage(self._device_path, self._paths[index]))
        for other in self.stages:
            other.active = other is stage

    def set_default(self, index):
        stage = self._stage(index)
        if not stage.enabled:
            raise ValueError("That DPI stage is not in use")
        self._write(lambda: self._ratbag.set_default_stage(self._device_path, self._paths[index]))
        for other in self.stages:
            other.default = other is stage

    def set_enabled(self, index, enabled):
        stage = self._stage(index)
        if stage.enabled == bool(enabled):
            return
        if not self.can_add_remove:
            raise ValueError("This mouse cannot add or remove DPI stages")

        if not enabled:
            others = [i for i, other in enumerate(self.stages) if other.enabled and i != index]
            if not others:
                raise ValueError("At least one DPI stage must stay in use")
            # The mouse needs an active and a default stage that are in use
            if stage.active:
                self.set_active(others[0])
            if stage.default:
                self.set_default(others[0])

        self._write(lambda: self._ratbag.set_stage_enabled(self._device_path, self._paths[index], bool(enabled)))
        stage.enabled = bool(enabled)
        if not enabled:
            stage.active = stage.default = False

    def set_rate(self, rate):
        rate = int(rate)
        if rate not in self.rates:
            raise ValueError(f"The mouse does not support {rate} Hz")
        self._write(lambda: self._ratbag.set_report_rate(self._device_path, self._profile, rate))
        self.rate = rate


class LightingState(object):
    """
    The mouse's current effect is not read back, so remember what was last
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
    Integration for Logitech mice through HID++ and ratbagd.
    """
    sysfs_usb_path = "/sys/bus/usb/devices"
    sysfs_hidraw_path = "/sys/class/hidraw"

    def __init__(self, *args):
        super().__init__(*args)
        self.backend_id = "logitech"
        self.name = "Logitech HID++ + libratbag"
        self.logo = "polychromatic.svg"
        self.version = "0.2.0"
        self.project_url = "https://github.com/libratbag/libratbag"
        self.bug_url = "https://github.com/libratbag/libratbag/issues"
        self.releases_url = "https://github.com/libratbag/libratbag/releases"
        self.license = "GPLv3"

        self.ratbag = None

    def init(self):
        """
        Only load when a supported mouse is connected and can be controlled, so
        systems without one behave exactly as before.
        """
        mice = self._find_mice()
        if not mice:
            return False

        try:
            self.ratbag = RatbagClient()
        except Exception as e:
            self.debug(f"DPI control unavailable: {e}")

        has_lighting = any(self._find_hidraw(mouse["pid"]) for mouse in mice)
        return has_lighting or self.ratbag is not None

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

    def lighting_signature(self):
        """
        Returns a tuple that changes when a mouse is added, removed or
        reconnected (its device node changes).
        """
        return tuple((mouse["serial"], self._find_hidraw(mouse["pid"])) for mouse in self._find_mice())

    def restore_lighting(self):
        """
        Send the lighting last applied to each mouse again, for when the mouse
        has lost it (after sleep, or being unplugged). Raises if a mouse that
        had lighting saved cannot be reached. Returns the number restored.
        """
        restored = 0
        failure = None
        for mouse in self._find_mice():
            state = LightingState(os.path.join(self.get_backend_storage_path(), f"{mouse['serial']}.json"))
            state.load()
            if not state.effect:
                continue

            node = self._find_hidraw(mouse["pid"])
            if not node:
                failure = failure or OSError(f"{mouse['serial']}: lighting interface is not available yet")
                continue

            try:
                self._send_lighting(MouseLighting(node), state.effect, state.variant, state.colours, state.brightness)
                restored += 1
            except (OSError, TimeoutError) as e:
                failure = failure or e

        if failure:
            raise failure
        return restored

    def _find_hidraw(self, pid):
        """
        Return the /dev path of the mouse's lighting interface, or None.
        """
        hid_id = f"HID_ID=0003:0000{VENDOR_ID}:0000{pid}"
        for directory in sorted(glob.glob(os.path.join(self.sysfs_hidraw_path, "hidraw*"))):
            try:
                with open(os.path.join(directory, "device", "uevent"), "r") as f:
                    if hid_id not in f.read().upper().split():
                        continue
                with open(os.path.join(directory, "device", "report_descriptor"), "rb") as f:
                    if HIDPP_DESCRIPTOR in f.read():
                        return os.path.join("/dev", os.path.basename(directory))
            except OSError:
                continue
        return None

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
                if self.sensitivity:
                    self.sensitivity.refresh()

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

        pid = mouse["pid"]
        if self._find_hidraw(pid):
            # Found again on every use: the node changes when the mouse reconnects
            zone.options += self._get_lighting_options(device.serial, MouseLighting(lambda: self._find_hidraw(pid)))

        dpi = self._get_dpi_option(mouse["pid"])
        if dpi:
            zone.options.append(dpi)
            device.sensitivity = self._get_sensitivity(mouse["pid"])

        return device

    def _get_sensitivity(self, pid):
        """
        Return the editable DPI stages and polling rate, or None if ratbagd
        cannot provide them.
        """
        try:
            return MouseSensitivity(self.ratbag, lambda: self.ratbag.find_device(pid))
        except Exception as e:
            self.debug(f"Sensitivity editing unavailable: {e}")
            return None

    def _send_lighting(self, lighting, effect, variant, colours, brightness):
        """
        Show an effect on the mouse at a brightness percentage.
        """
        if effect == "none" or brightness == 0:
            # Hardware effects stay faintly lit at 0%, so turn the LEDs off
            lighting.set_off()

        elif effect == "static":
            # Static colours have no brightness setting, so dim the colours
            count = 3 if variant == "triple" else 1
            lighting.set_colours([_dim_colour(colour, brightness) for colour in colours[:count]])

        else:
            lighting.set_effect(HARDWARE_MODES[effect], brightness)

    def _get_lighting_options(self, serial, lighting):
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
                    backend._send_lighting(lighting, effect, state.variant, state.colours, value)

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
                backend._send_lighting(lighting, self.uid, state.variant, state.colours, state.brightness)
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
                backend._send_lighting(lighting, self.uid, param, colours, state.brightness)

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
            if count == 3:
                # Names for each colour, used by the Controller
                param.colour_labels = [self._("Left"), self._("Centre"), self._("Right")]
            static.parameters.append(param)

        options = [
            (HardwareEffect("none"), self._("None"), "none"),
            (HardwareEffect("spectrum"), self._("Spectrum"), "spectrum"),
            (HardwareEffect("wave"), self._("Wave"), "wave"),
            (static, self._("Static"), "static"),
        ]

        # Breathing has not worked on this mouse during testing, so it is omitted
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

        def device_path():
            # ratbagd numbers devices again when the mouse reconnects
            path = ratbag.find_device(pid)
            if not path:
                raise OSError(errno.ENODEV, "ratbagd does not see the mouse")
            return path

        try:
            stages = ratbag.get_stages(device_path())
        except Exception as e:
            self.debug(f"DPI control unavailable: {e}")
            return None

        if not stages:
            return None

        class DPIStageOption(Backend.MultipleChoiceOption):
            def refresh(self):
                current = ratbag.get_stages(device_path())
                active = [stage["dpi"] for stage in current if stage["active"]]
                for param in self.parameters:
                    param.active = param.data in active

            def apply(self, dpi=None):
                path = device_path()
                for stage in ratbag.get_stages(path):
                    if stage["dpi"] == int(dpi):
                        ratbag.set_active_stage(path, stage["path"])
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

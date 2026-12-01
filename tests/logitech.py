"""
Tests for the Logitech backend against fake sysfs, OpenRGB and ratbagd.
"""
import polychromatic.backends.logitech as logitech
import polychromatic.common as common
from polychromatic.backends._backend import Backend

import os
import tempfile
import unittest
from unittest import mock


class FakeBase(object):
    def __init__(self, config):
        self.common = common
        self.paths = mock.Mock(config=config)
        self.dbg = mock.Mock()
        self._ = lambda text: text


class FakeRatbag(object):
    def __init__(self):
        self.dpi = [800, 1400, 1600, 3200]
        self.active = 1400

    def find_device(self, pid):
        return "/device"

    def get_stages(self, device_path):
        return [{"path": f"/res/{dpi}", "dpi": dpi, "active": dpi == self.active} for dpi in self.dpi]

    def set_active_stage(self, device_path, stage_path):
        self.active = int(stage_path.split("/")[-1])


class TestLogitechBackend(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        common.paths = mock.Mock(data_dir=os.path.join(os.path.dirname(__file__), "..", "data"))

        self._add_usb("1-1", "046d", "c092", "SERIAL1")

        self.backend = logitech.LogitechBackend(FakeBase(self.temp.name))
        self.backend.sysfs_usb_path = os.path.join(self.temp.name, "usb")
        self.backend.openrgb.path = "/usr/bin/openrgb"
        self.backend.ratbag = FakeRatbag()

        patcher = mock.patch.object(logitech.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr=""))
        self.run = patcher.start()
        self.addCleanup(patcher.stop)

    def _add_usb(self, name, vid, pid, serial):
        directory = os.path.join(self.temp.name, "usb", name)
        os.makedirs(directory)
        for key, value in [("idVendor", vid), ("idProduct", pid), ("serial", serial)]:
            with open(os.path.join(directory, key), "w") as f:
                f.write(value + "\n")

    def _option(self, uid):
        device = self.backend.get_device_by_serial("SERIAL1")
        return next(option for option in device.zones[0].options if option.uid == uid)

    def test_only_supported_mice_are_listed(self):
        self._add_usb("1-2", "046d", "c52b", "RECEIVER")
        self._add_usb("1-3", "1532", "c092", "OTHER")
        self.assertEqual([device.serial for device in self.backend.get_devices()], ["SERIAL1"])

    def test_not_loaded_without_mouse(self):
        self.backend.sysfs_usb_path = os.path.join(self.temp.name, "empty")
        self.assertFalse(self.backend.init())

    def test_lookup_of_unknown_device(self):
        self.assertIsNone(self.backend.get_device_by_serial("NOPE"))
        self.assertIsNone(self.backend.get_device_by_name("NOPE"))

    def test_effects(self):
        for uid, mode in [("none", "off"), ("spectrum", "cycle"), ("wave", "wave")]:
            self._option(uid).apply()
            expected = ["--device", "Logitech G203 Lightsync", "--mode", mode]
            if mode != "off":
                expected += ["--brightness", "100"]
            self.assertEqual(self.run.call_args[0][0][1:], expected)
            self.assertTrue(self._option(uid).active)

    def test_static_single_uses_direct_mode(self):
        option = self._option("static")
        option.colours = ["#ff0000"]
        option.apply("single")
        self.assertEqual(self.run.call_args[0][0][-3:], ["direct", "--color", "FF0000"])
        self.assertEqual(self._option("static").colours, ["#ff0000", "#00FF00", "#00FF00"])

    def test_static_triple_is_remembered(self):
        option = self._option("static")
        option.colours = ["#FF0000", "#00FF00", "#0000FF"]
        option.apply("triple")
        self.assertEqual(self.run.call_args[0][0][-1], "FF0000,00FF00,0000FF")

        option = self._option("static")
        self.assertEqual([param.data for param in option.parameters if param.active], ["triple"])
        self.assertEqual(option.colours[2], "#0000FF")

    def test_hardware_effect_keeps_static_colours(self):
        option = self._option("static")
        option.colours = ["#123456"]
        option.apply("single")
        wave = self._option("wave")
        wave.colours = []
        wave.apply()
        self.assertEqual(self._option("static").colours[0], "#123456")

    def test_rejection_with_zero_exit_code(self):
        self.run.return_value.stdout = "Wrong number of colors specified for mode Static"
        with self.assertRaises(RuntimeError):
            self._option("wave").apply()
        self.assertFalse(self._option("wave").active)

    def test_unrelated_warnings_are_ignored(self):
        self.run.return_value.stdout = "Connection attempt failed\n[i2c_smbus_linux] Failed to read i2c device PCI device ID"
        self._option("wave").apply()

    def test_dpi_stage(self):
        self._option("dpi_stage").apply(3200)
        self.assertEqual(self.backend.ratbag.active, 3200)
        self.assertEqual([param.data for param in self._option("dpi_stage").parameters if param.active], [3200])

    def test_unknown_dpi_stage(self):
        with self.assertRaises(ValueError):
            self._option("dpi_stage").apply(999)

    def test_lighting_works_without_ratbagd(self):
        self.backend.ratbag.find_device = mock.Mock(side_effect=OSError("no daemon"))
        options = self.backend.get_devices()[0].zones[0].options
        self.assertEqual([option.uid for option in options], ["brightness", "none", "spectrum", "wave", "static"])

    def test_dpi_works_without_openrgb(self):
        self.backend.openrgb.path = None
        options = self.backend.get_devices()[0].zones[0].options
        self.assertEqual([option.uid for option in options], ["dpi_stage"])
        self.assertIsInstance(options[0], Backend.MultipleChoiceOption)

    def _sent(self):
        return self.run.call_args[0][0][3:]

    def test_brightness_of_hardware_effect(self):
        self._option("wave").apply()
        self._option("brightness").apply(40)
        self.assertEqual(self._sent(), ["--mode", "wave", "--brightness", "40"])

        # Kept when switching to another effect
        self._option("spectrum").apply()
        self.assertEqual(self._sent(), ["--mode", "cycle", "--brightness", "40"])
        self.assertEqual(self._option("brightness").value, 40)

    def test_brightness_dims_static_without_losing_colour(self):
        option = self._option("static")
        option.colours = ["#FF8000", "#00FF00", "#0000FF"]
        option.apply("triple")
        self._option("brightness").apply(50)
        self.assertEqual(self._sent(), ["--mode", "direct", "--color", "804000,008000,000080"])

        self._option("brightness").apply(100)
        self.assertEqual(self._sent()[-1], "FF8000,00FF00,0000FF")

    def test_zero_brightness_turns_off_and_keeps_effect(self):
        self._option("wave").apply()
        self._option("brightness").apply(0)
        self.assertEqual(self._sent(), ["--mode", "off"])
        self.assertTrue(self._option("wave").active)

    def test_brightness_does_not_wake_lighting_set_to_none(self):
        self._option("none").apply()
        self.run.reset_mock()
        self._option("brightness").apply(30)
        self.run.assert_not_called()
        self.assertEqual(self._option("brightness").value, 30)

    def test_brightness_before_any_effect_shows_static(self):
        self._option("brightness").apply(20)
        self.assertEqual(self._sent(), ["--mode", "direct", "--color", "003300"])
        self.assertTrue(self._option("static").active)

    def test_failed_brightness_is_not_saved(self):
        self._option("wave").apply()
        self.run.return_value.returncode = 1
        with self.assertRaises(RuntimeError):
            self._option("brightness").apply(10)
        self.assertEqual(self._option("brightness").value, 100)

    def test_stale_device_object_keeps_newer_brightness(self):
        stale = self._option("wave")
        self._option("brightness").apply(25)
        stale.apply()
        self.assertEqual(self._sent(), ["--mode", "wave", "--brightness", "25"])

    def test_state_saved_without_brightness_still_loads(self):
        path = os.path.join(self.backend.get_backend_storage_path(), "SERIAL1.json")
        with open(path, "w") as f:
            f.write('{"effect": "wave", "variant": "single", "colours": ["#FF0000"]}')
        self.assertTrue(self._option("wave").active)
        self.assertEqual(self._option("brightness").value, 100)

"""
Tests for the Logitech backend against fake sysfs, OpenRGB and ratbagd.
"""
import polychromatic.backends.logitech as logitech
import polychromatic.common as common
from polychromatic.backends._backend import Backend

import errno
import os
import socket
import tempfile
import threading
import unittest
from unittest import mock


class FakeBase(object):
    def __init__(self, config):
        self.common = common
        self.paths = mock.Mock(config=config)
        self.dbg = mock.Mock()
        self._ = lambda text: text


class FakeRatbag(object):
    """
    Five stages (like the G102) of which the first four are in use.
    """
    def __init__(self):
        self.dpi = [800, 1400, 1600, 3200, 6400]
        self.enabled = [True, True, True, True, False]
        self.active = 1400
        self.default = 800
        self.rate = 1000
        self.can_disable = True
        self.commits = 0
        # Where ratbagd has the mouse. It changes when the mouse reconnects.
        self.current = "/device"

    def find_device(self, pid):
        return self.current

    def _check(self, path):
        if not path.startswith(self.current):
            raise RuntimeError(f"ratbagd: no object at {path}")

    def _index(self, stage_path):
        self._check(stage_path)
        return int(stage_path.split("/")[-1])

    def get_stages(self, device_path):
        self._check(device_path)
        return [{"path": f"{self.current}/res/{i}", "dpi": dpi, "active": dpi == self.active}
                for i, dpi in enumerate(self.dpi) if self.enabled[i]]

    def set_active_stage(self, device_path, stage_path):
        self._check(device_path)
        self.active = self.dpi[self._index(stage_path)]

    def get_profile(self, device_path):
        self._check(device_path)
        return {
            "path": f"{self.current}/profile", "rate": self.rate, "rates": [125, 250, 500, 1000], "can_disable": self.can_disable,
            "stages": [{"path": f"{self.current}/res/{i}", "dpi": dpi, "active": dpi == self.active and self.enabled[i],
                        "default": dpi == self.default, "enabled": self.enabled[i],
                        "allowed": list(range(200, 8001, 50))} for i, dpi in enumerate(self.dpi)]}

    def set_stage_dpi(self, device_path, stage_path, dpi):
        self._check(device_path)
        index = self._index(stage_path)
        if self.active == self.dpi[index]:
            self.active = dpi
        if self.default == self.dpi[index]:
            self.default = dpi
        self.dpi[index] = dpi
        self.commits += 1

    def set_default_stage(self, device_path, stage_path):
        self._check(device_path)
        self.default = self.dpi[self._index(stage_path)]

    def set_stage_enabled(self, device_path, stage_path, enabled):
        self._check(device_path)
        self.enabled[self._index(stage_path)] = enabled

    def set_report_rate(self, device_path, profile_path, rate):
        self._check(device_path)
        self._check(profile_path)
        self.rate = rate


class FakeMouse(object):
    """
    Answers HID++ reports over a socket pair that keeps packet boundaries.
    """
    def __init__(self):
        self.reports = []
        self.mode = "ok"
        self.threads = []

    def open(self):
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)

        def _serve():
            with theirs:
                while True:
                    report = theirs.recv(64)
                    if not report:
                        return
                    self.reports.append(report)
                    if self.mode == "silent":
                        continue
                    # Unrelated input arrives on the same node
                    theirs.send(b"\x02\x00\x01\x00")
                    if self.mode == "error":
                        theirs.send((b"\x11\xff\xff" + report[2:4] + b"\x05").ljust(20, b"\x00"))
                    else:
                        theirs.send(report)

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        self.threads.append(thread)
        return ours.detach()


# Captured from OpenRGB's LogitechG203LController.cpp
TAKE_CONTROL = "11ff0e5001030700000000000000000000000000"
OFF = "11ff0e1000000000000000000000000001000000"
CYCLE_100 = "11ff0e1000020000000000601064000001000000"
WAVE_40 = "11ff0e1000030000000000001006286001000000"
FRAME = "11ff121001ff80000200ff00030000ffff000000"
COMMIT = "11ff127000000000000000000000000000000000"


class TestLogitechBackend(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        common.paths = mock.Mock(data_dir=os.path.join(os.path.dirname(__file__), "..", "data"))

        self._add_usb("1-1", "046d", "c092", "SERIAL1")
        self._add_hidraw("hidraw4", "C092", b"\x05\x01\x09\x02")
        self._add_hidraw("hidraw5", "C092", b"\x06\x00\xff\x09\x02\xa1\x01")

        self.backend = logitech.LogitechBackend(FakeBase(self.temp.name))
        self.backend.sysfs_usb_path = os.path.join(self.temp.name, "usb")
        self.backend.sysfs_hidraw_path = os.path.join(self.temp.name, "hidraw")
        self.backend.ratbag = FakeRatbag()

        self.mouse = FakeMouse()
        self.opened = []
        self.open_errors = []

        def fake_open(lighting):
            # Looks the node up as the real one does, then fails or answers
            self.opened.append(lighting._current_node())
            if self.open_errors:
                raise self.open_errors.pop(0)
            return self.mouse.open()

        patcher = mock.patch.object(logitech.MouseLighting, "_open", fake_open)
        patcher.start()
        self.addCleanup(patcher.stop)
        delay = mock.patch.object(logitech, "NODE_RETRY_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)

    def _add_hidraw(self, name, pid, descriptor):
        directory = os.path.join(self.temp.name, "hidraw", name, "device")
        os.makedirs(directory)
        with open(os.path.join(directory, "uevent"), "w") as f:
            f.write(f"DRIVER=hid-generic\nHID_ID=0003:0000046D:0000{pid}\nHID_NAME=Logitech G102\n")
        with open(os.path.join(directory, "report_descriptor"), "wb") as f:
            f.write(descriptor)

    def _sent(self):
        """
        Reports from the last request, without the take control report.
        """
        for thread in self.mouse.threads:
            thread.join(1)
        reports = [report.hex() for report in self.mouse.reports]
        start = len(reports) - 1 - reports[::-1].index(TAKE_CONTROL)
        return reports[start + 1:]

    def _colour_frames(self):
        """
        The left, centre and right colours of the last frame sent.
        """
        frame = self._sent()[0]
        return [frame[10:16], frame[18:24], frame[26:32]]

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

    def test_lighting_interface_is_selected(self):
        self.assertEqual(self.backend._find_hidraw("C092"), "/dev/hidraw5")
        self.assertIsNone(self.backend._find_hidraw("C09D"))

    def test_effects(self):
        for uid, report in [("none", OFF), ("spectrum", CYCLE_100)]:
            self._option(uid).apply()
            self.assertEqual(self._sent(), [report])
            self.assertTrue(self._option(uid).active)

    def test_static_triple_matches_openrgb(self):
        option = self._option("static")
        option.colours = ["#FF8000", "#00FF00", "#0000FF"]
        option.apply("triple")
        self.assertEqual(self._sent(), [FRAME, COMMIT, FRAME, COMMIT])

        option = self._option("static")
        self.assertEqual([param.data for param in option.parameters if param.active], ["triple"])
        self.assertEqual(option.colours[2], "#0000FF")

    def test_static_single_fills_all_leds(self):
        option = self._option("static")
        option.colours = ["#ff0000"]
        option.apply("single")
        self.assertEqual(self._colour_frames(), ["ff0000"] * 3)
        self.assertEqual(self._option("static").colours, ["#ff0000", "#00FF00", "#00FF00"])

    def test_hardware_effect_keeps_static_colours(self):
        option = self._option("static")
        option.colours = ["#123456"]
        option.apply("single")
        wave = self._option("wave")
        wave.colours = []
        wave.apply()
        self.assertEqual(self._option("static").colours[0], "#123456")

    def test_error_reply(self):
        self.mouse.mode = "error"
        with self.assertRaisesRegex(RuntimeError, "HID\\+\\+ error 5"):
            self._option("wave").apply()
        self.assertFalse(self._option("wave").active)

    def test_no_reply(self):
        self.mouse.mode = "silent"
        with mock.patch.object(logitech, "REPLY_TIMEOUT", 0.05):
            with self.assertRaises(TimeoutError):
                self._option("wave").apply()
        self.assertFalse(self._option("wave").active)

    def test_dpi_stage(self):
        self._option("dpi_stage").apply(3200)
        self.assertEqual(self.backend.ratbag.active, 3200)
        self.assertEqual([param.data for param in self._option("dpi_stage").parameters if param.active], [3200])

    def _sensitivity(self):
        return self.backend.get_devices()[0].sensitivity

    def test_sensitivity_lists_stages_and_limits(self):
        sensitivity = self._sensitivity()
        self.assertEqual([(s.dpi, s.enabled) for s in sensitivity.stages],
                         [(800, True), (1400, True), (1600, True), (3200, True), (6400, False)])
        self.assertEqual([s.dpi for s in sensitivity.stages if s.active], [1400])
        self.assertEqual([s.dpi for s in sensitivity.stages if s.default], [800])
        self.assertEqual((sensitivity.dpi_min, sensitivity.dpi_max, sensitivity.dpi_step), (200, 8000, 50))
        self.assertEqual((sensitivity.rate, sensitivity.rates), (1000, [125, 250, 500, 1000]))
        self.assertTrue(sensitivity.can_add_remove)

    def test_sensitivity_dpi_snaps_to_the_mouse_steps(self):
        sensitivity = self._sensitivity()
        sensitivity.set_dpi(2, 1723)
        self.assertEqual(self.backend.ratbag.dpi[2], 1700)
        self.assertEqual(sensitivity.stages[2].dpi, 1700)
        sensitivity.set_dpi(2, 99999)
        self.assertEqual(self.backend.ratbag.dpi[2], 8000)
        sensitivity.set_dpi(2, 5)
        self.assertEqual(self.backend.ratbag.dpi[2], 200)

    def test_sensitivity_active_and_default(self):
        sensitivity = self._sensitivity()
        sensitivity.set_active(3)
        sensitivity.set_default(1)
        self.assertEqual((self.backend.ratbag.active, self.backend.ratbag.default), (3200, 1400))
        self.assertEqual([s.active for s in sensitivity.stages], [False, False, False, True, False])
        with self.assertRaises(ValueError):
            sensitivity.set_active(4)
        with self.assertRaises(ValueError):
            sensitivity.set_active(9)

    def test_add_stage_uses_the_first_unused_one(self):
        sensitivity = self._sensitivity()
        self.assertEqual(sensitivity.add_stage(), 4)
        self.assertTrue(self.backend.ratbag.enabled[4])
        self.assertEqual(self.backend.ratbag.dpi[4], 3200 + 8 * 50)
        self.assertIsNone(sensitivity.add_stage())

    def test_removing_the_active_stage_moves_to_another(self):
        sensitivity = self._sensitivity()
        sensitivity.set_enabled(1, False)
        self.assertFalse(self.backend.ratbag.enabled[1])
        self.assertEqual(self.backend.ratbag.active, 800)

    def test_removing_the_default_stage_moves_the_default(self):
        sensitivity = self._sensitivity()
        sensitivity.set_enabled(0, False)
        self.assertEqual(self.backend.ratbag.default, 1400)

    def test_last_stage_cannot_be_removed(self):
        sensitivity = self._sensitivity()
        for index in (0, 1, 2):
            sensitivity.set_enabled(index, False)
        with self.assertRaises(ValueError):
            sensitivity.set_enabled(3, False)
        self.assertTrue(self.backend.ratbag.enabled[3])

    def test_mouse_without_add_remove(self):
        self.backend.ratbag.can_disable = False
        sensitivity = self._sensitivity()
        self.assertFalse(sensitivity.can_add_remove)
        with self.assertRaises(ValueError):
            sensitivity.set_enabled(4, True)

    def test_polling_rate(self):
        sensitivity = self._sensitivity()
        sensitivity.set_rate(500)
        self.assertEqual(self.backend.ratbag.rate, 500)
        with self.assertRaises(ValueError):
            sensitivity.set_rate(8000)
        sensitivity.refresh()
        self.assertEqual(sensitivity.rate, 500)

    def test_no_sensitivity_without_ratbagd(self):
        self.backend.ratbag.find_device = mock.Mock(side_effect=OSError("no daemon"))
        self.assertIsNone(self.backend.get_devices()[0].sensitivity)

    def test_restore_sends_the_saved_lighting_again(self):
        # What a mouse that lost its lighting needs: the same reports as when chosen
        option = self._option("static")
        option.colours = ["#FF8000", "#00FF00", "#0000FF"]
        option.apply("triple")
        chosen = self._sent()
        self.mouse.reports.clear()

        self.assertEqual(self.backend.restore_lighting(), 1)
        self.assertEqual(self._sent(), chosen)

    def test_restore_keeps_effect_and_brightness(self):
        self._option("brightness").apply(40)
        self._option("wave").apply()
        chosen = self._sent()
        self.mouse.reports.clear()
        self.assertEqual(self.backend.restore_lighting(), 1)
        self.assertEqual(self._sent(), chosen)

    def test_restore_restores_off(self):
        self._option("none").apply()
        self.mouse.reports.clear()
        self.assertEqual(self.backend.restore_lighting(), 1)
        self.assertEqual(self._sent(), [OFF])

    def test_restore_does_nothing_when_nothing_was_chosen(self):
        self.assertEqual(self.backend.restore_lighting(), 0)
        self.assertEqual(self.mouse.reports, [])

    def test_restore_fails_loudly_when_the_mouse_cannot_be_reached(self):
        self._option("spectrum").apply()
        self.mouse.mode = "silent"
        with mock.patch.object(logitech, "REPLY_TIMEOUT", 0.05):
            with self.assertRaises(TimeoutError):
                self.backend.restore_lighting()

    def test_restore_fails_while_the_lighting_interface_is_missing(self):
        self._option("spectrum").apply()
        self.backend.sysfs_hidraw_path = os.path.join(self.temp.name, "empty")
        with self.assertRaises(OSError):
            self.backend.restore_lighting()

    def test_signature_changes_when_the_mouse_reconnects(self):
        before = self.backend.lighting_signature()
        self.assertEqual(before, (("SERIAL1", "/dev/hidraw5"),))
        self.backend.sysfs_usb_path = os.path.join(self.temp.name, "empty")
        self.assertEqual(self.backend.lighting_signature(), ())

    def _reconnect(self, old="hidraw5", new="hidraw7"):
        """
        The mouse comes back on another node, as after sleep or replugging.
        """
        import shutil
        shutil.move(os.path.join(self.temp.name, "hidraw", old), os.path.join(self.temp.name, "hidraw", new))

    def test_lighting_follows_the_mouse_to_a_new_node(self):
        # A tray applet holds the device from before the mouse reconnected
        option = self._option("spectrum")
        option.apply()
        self.assertEqual(self.opened[-1], "/dev/hidraw5")
        self._reconnect()
        option.apply()
        self.assertEqual(self.opened[-1], "/dev/hidraw7")
        self.assertEqual(self._sent(), [CYCLE_100])

    def test_brightness_and_static_colours_follow_the_mouse_too(self):
        brightness, static = self._option("brightness"), self._option("static")
        self._reconnect()
        brightness.apply(60)
        static.colours = ["#FF0000"]
        static.apply("single")
        self.assertEqual(set(self.opened), {"/dev/hidraw7"})

    def test_lighting_waits_for_the_mouse_to_come_back(self):
        option = self._option("spectrum")
        self.backend.sysfs_hidraw_path = os.path.join(self.temp.name, "empty")
        sysfs = os.path.join(self.temp.name, "hidraw")
        calls = []

        def back_after_two_tries(lighting):
            calls.append(1)
            if len(calls) == 3:
                self.backend.sysfs_hidraw_path = sysfs

        with mock.patch.object(logitech.time, "sleep", lambda seconds: back_after_two_tries(None)):
            option.apply()
        self.assertEqual(self.opened[-1], "/dev/hidraw5")
        self.assertEqual(self._sent(), [CYCLE_100])

    def test_lighting_retries_a_node_that_is_not_usable_yet(self):
        # The permissions of a new node are applied a moment after it appears
        self.open_errors = [PermissionError(errno.EACCES, "no access yet")] * 2
        self._option("spectrum").apply()
        self.assertEqual(len(self.opened), 3)
        self.assertEqual(self._sent(), [CYCLE_100])

    def test_lighting_gives_up_when_the_node_never_works(self):
        self.open_errors = [OSError(errno.ENODEV, "gone")] * 20
        with self.assertRaises(OSError):
            self._option("spectrum").apply()
        self.assertEqual(len(self.opened), logitech.NODE_RETRIES)

    def test_other_errors_are_not_retried(self):
        self.open_errors = [OSError(errno.EMFILE, "too many open files")]
        with self.assertRaises(OSError):
            self._option("spectrum").apply()
        self.assertEqual(len(self.opened), 1)

    def test_no_reply_is_not_retried(self):
        self.mouse.mode = "silent"
        with mock.patch.object(logitech, "REPLY_TIMEOUT", 0.05):
            with self.assertRaises(TimeoutError):
                self._option("spectrum").apply()
        self.assertEqual(len(self.opened), 1)

    def test_failed_apply_after_reconnect_is_not_saved(self):
        option = self._option("wave")
        self.open_errors = [OSError(errno.ENODEV, "gone")] * 20
        with self.assertRaises(OSError):
            option.apply()
        self.assertEqual(self.backend.restore_lighting(), 0)

    def test_dpi_follows_the_mouse_to_a_new_path(self):
        option = self._option("dpi_stage")
        self.backend.ratbag.current = "/device2"
        option.apply(3200)
        self.assertEqual(self.backend.ratbag.active, 3200)

    def test_sensitivity_follows_the_mouse_to_a_new_path(self):
        sensitivity = self._sensitivity()
        self.backend.ratbag.current = "/device2"
        sensitivity.set_dpi(2, 1700)
        self.assertEqual(self.backend.ratbag.dpi[2], 1700)
        self.backend.ratbag.current = "/device3"
        sensitivity.set_active(3)
        sensitivity.set_default(1)
        sensitivity.set_enabled(3, False)
        self.backend.ratbag.current = "/device4"
        sensitivity.set_rate(500)
        self.assertEqual((self.backend.ratbag.rate, self.backend.ratbag.default), (500, 1400))

    def test_sensitivity_errors_still_show_when_the_mouse_is_gone(self):
        sensitivity = self._sensitivity()
        self.backend.ratbag.current = "/gone"
        self.backend.ratbag.find_device = mock.Mock(return_value=None)
        with self.assertRaises(OSError):
            sensitivity.set_dpi(2, 1700)

    def test_unknown_dpi_stage(self):
        with self.assertRaises(ValueError):
            self._option("dpi_stage").apply(999)

    def test_lighting_works_without_ratbagd(self):
        self.backend.ratbag.find_device = mock.Mock(side_effect=OSError("no daemon"))
        options = self.backend.get_devices()[0].zones[0].options
        self.assertEqual([option.uid for option in options], ["brightness", "none", "spectrum", "wave", "static"])

    def test_dpi_works_without_hidraw(self):
        self.backend.sysfs_hidraw_path = os.path.join(self.temp.name, "empty")
        options = self.backend.get_devices()[0].zones[0].options
        self.assertEqual([option.uid for option in options], ["dpi_stage"])
        self.assertIsInstance(options[0], Backend.MultipleChoiceOption)

    def test_brightness_of_hardware_effect(self):
        self._option("wave").apply()
        self._option("brightness").apply(40)
        self.assertEqual(self._sent(), [WAVE_40])

        # Kept when switching to another effect
        self._option("spectrum").apply()
        self.assertEqual(self._sent()[0][26:28], "28")
        self.assertEqual(self._option("brightness").value, 40)

    def test_brightness_dims_static_without_losing_colour(self):
        option = self._option("static")
        option.colours = ["#FF8000", "#00FF00", "#0000FF"]
        option.apply("triple")
        self._option("brightness").apply(50)
        self.assertEqual(self._colour_frames(), ["804000", "008000", "000080"])

        self._option("brightness").apply(100)
        self.assertEqual(self._sent()[0], FRAME)

    def test_zero_brightness_turns_off_and_keeps_effect(self):
        self._option("wave").apply()
        self._option("brightness").apply(0)
        self.assertEqual(self._sent(), [OFF])
        self.assertTrue(self._option("wave").active)

    def test_brightness_does_not_wake_lighting_set_to_none(self):
        self._option("none").apply()
        self._sent()
        count = len(self.mouse.reports)
        self._option("brightness").apply(30)
        self.assertEqual(len(self.mouse.reports), count)
        self.assertEqual(self._option("brightness").value, 30)

    def test_brightness_before_any_effect_shows_static(self):
        self._option("brightness").apply(20)
        self.assertEqual(self._colour_frames(), ["003300"] * 3)
        self.assertTrue(self._option("static").active)

    def test_failed_brightness_is_not_saved(self):
        self._option("wave").apply()
        self.mouse.mode = "error"
        with self.assertRaises(RuntimeError):
            self._option("brightness").apply(10)
        self.assertEqual(self._option("brightness").value, 100)

    def test_stale_device_object_keeps_newer_brightness(self):
        stale = self._option("wave")
        self._option("brightness").apply(40)
        stale.apply()
        self.assertEqual(self._sent(), [WAVE_40])

    def test_state_saved_without_brightness_still_loads(self):
        path = os.path.join(self.backend.get_backend_storage_path(), "SERIAL1.json")
        with open(path, "w") as f:
            f.write('{"effect": "wave", "variant": "single", "colours": ["#FF0000"]}')
        self.assertTrue(self._option("wave").active)
        self.assertEqual(self._option("brightness").value, 100)

import os
import sys
import time
import types
import unittest
from unittest import mock

import polychromatic.base as base
import polychromatic.middleman as middleman

# Never open a visible window while running tests.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

try:
    from PyQt6 import uic
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QApplication, QMainWindow, QTabWidget
    PYQT_PRESENT = True
except ImportError:
    PYQT_PRESENT = False


class FakeRazerDevice(object):
    """
    Simulates a RazerDevice() proxy, which fails once the daemon removes it.
    """
    type = "mouse"

    def __init__(self, daemon, serial, name):
        self._daemon = daemon
        self._vid = 0x1532
        self._pid = 0x0001
        self.serial = serial
        self.name = name
        self.device_image = ""
        self.fx = mock.MagicMock()
        self.fx.has.return_value = False

    def has(self, capability):
        return capability in ["serial", "brightness"]

    @property
    def brightness(self):
        if self.serial not in self._daemon.connected:
            raise RuntimeError("org.freedesktop.DBus.Error.UnknownMethod: getBrightness")
        return 50.0


class FakeDaemon(object):
    """
    Simulates the daemon, and the D-Bus connection that delivers its signals.
    """
    def __init__(self):
        self.connected = {}
        self.managers_created = 0
        self.slots = []

    def device_manager(self):
        """Like the real DeviceManager(), the devices list is never updated."""
        self.managers_created += 1
        return types.SimpleNamespace(devices=[
            FakeRazerDevice(self, serial, name) for serial, name in self.connected.items()
        ])

    def sessionBus(self):
        return self

    def connect(self, service, path, interface, name, slot):
        # Same restriction as the real QDBusConnection
        if not isinstance(slot.__self__, QObject) or not hasattr(slot, "__pyqtSignature__"):
            raise TypeError("callable must be a method of a QObject decorated by pyqtSlot")
        self.slots.append(((service, path, interface, name), slot))
        return True

    def emit(self, name):
        for signal, slot in self.slots:
            if signal == ("org.razer", "/org/razer", "razer.devices", name):
                slot()

    def add(self, serial, name):
        self.connected[serial] = name
        self.emit("device_added")

    def remove(self, serial):
        del self.connected[serial]
        self.emit("device_removed")


@unittest.skipUnless(PYQT_PRESENT, "PyQt6 is not installed")
class TestHotplug(unittest.TestCase):
    """
    Test the device list follows devices being added and removed by the daemon.
    """
    @classmethod
    def setUpClass(cls):
        # The OpenRazer library is not required, and must not reach a real daemon.
        cls.rclient = types.ModuleType("openrazer.client")
        cls.rclient.__version__ = "3.12.1"
        cls.rclient.DeviceManager = None
        openrazer = types.ModuleType("openrazer")
        openrazer.client = cls.rclient
        modules = mock.patch.dict(sys.modules, {
            "openrazer": openrazer,
            "openrazer.client": cls.rclient,
        })
        modules.start()
        cls.addClassCleanup(modules.stop)
        sys.modules.pop("polychromatic.backends.openrazer", None)

        import polychromatic.backends.openrazer as openrazer_backend
        import polychromatic.controller.devices as devices
        cls.openrazer_backend = openrazer_backend
        cls.devices = devices

        # QtWebEngine (imported by the controller) must be imported before this.
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        self.daemon = FakeDaemon()
        self.daemon.connected = {"SERIAL_A": "Mouse A", "SERIAL_B": "Mouse B"}
        self.middleman = middleman.Middleman()
        backend_class = self.openrazer_backend.OpenRazerBackend

        for patcher in [
            mock.patch.object(self.rclient, "DeviceManager", self.daemon.device_manager),
            mock.patch.object(self.devices, "QDBusConnection", self.daemon, create=True),
            mock.patch.object(base.PolychromaticBase, "middleman", self.middleman),
            mock.patch.object(backend_class, "get_unsupported_devices", return_value=[]),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

        base.PolychromaticBase.init_base("", [])
        backend = backend_class(self.middleman._base)
        backend.init()
        self.middleman.backends.append(backend)

        self.window = QMainWindow()
        uic.loadUi(os.path.join(base.PolychromaticBase.paths.data_dir, "qt", "main.ui"), self.window)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.tabs = self.window.findChild(QTabWidget, "MainTabWidget")
        self.tabs.setCurrentIndex(0)

        appdata = base.PolychromaticBase()
        appdata.main_window = self.window
        appdata.menubar = None
        appdata.locales = appdata.i18n
        appdata.system_qt_theme = True
        self.tab = self.devices.DevicesTab(appdata)
        self.addCleanup(self.tab.battery_timer.stop)
        self.tab.widgets.open_dialog = mock.Mock()
        self.tab.widgets.populate_empty_state = mock.Mock()
        self.window.show()
        self.tab.set_tab()

    def devices_branch(self):
        return self.tab.SidebarTree.invisibleRootItem().child(1)

    def sidebar(self):
        branch = self.devices_branch()
        return [branch.child(i).text(0) for i in range(branch.childCount())]

    def click(self, item):
        self.tab.SidebarTree.setCurrentItem(item)
        self.tab.SidebarTree.itemClicked.emit(item, 0)

    def wait_for(self, condition):
        deadline = time.monotonic() + 2
        while not condition() and time.monotonic() < deadline:
            self.qapp.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition())

    def assert_no_errors(self):
        self.tab.widgets.open_dialog.assert_not_called()

    def test_cache_is_kept_when_unchanged(self):
        cached = self.middleman.get_devices()
        created = self.daemon.managers_created
        self.assertIs(self.middleman.get_devices(), cached)
        self.tab.set_tab()
        self.assertEqual(self.daemon.managers_created, created)

    def test_removed_device_is_not_cached(self):
        self.daemon.remove("SERIAL_A")
        self.assertEqual([d.serial for d in self.middleman.get_devices()], ["SERIAL_B"])

    def test_added_device_is_not_missing_from_cache(self):
        self.daemon.add("SERIAL_C", "Mouse C")
        self.assertEqual([d.serial for d in self.middleman.get_devices()], ["SERIAL_A", "SERIAL_B", "SERIAL_C"])

    def test_removing_open_device_opens_another(self):
        self.assertEqual(self.tab.current_device.serial, "SERIAL_A")
        self.daemon.remove("SERIAL_A")
        self.wait_for(lambda: self.sidebar() == ["Mouse B"])
        self.assertEqual(self.tab.current_device.serial, "SERIAL_B")
        self.assert_no_errors()

    def test_added_device_appears_and_keeps_selection(self):
        self.click(self.devices_branch().child(1))
        self.daemon.add("SERIAL_0", "Mouse 0")
        self.wait_for(lambda: self.sidebar() == ["Mouse 0", "Mouse A", "Mouse B"])
        self.assertEqual(self.tab.current_device.serial, "SERIAL_B")
        self.assertEqual([i.text(0) for i in self.tab.SidebarTree.selectedItems()], ["Mouse B"])
        self.assert_no_errors()

    def test_apply_to_all_stays_open(self):
        tasks = self.tab.SidebarTree.invisibleRootItem().child(0)
        with mock.patch.object(self.tab, "open_apply_to_all") as open_apply_to_all:
            self.click(tasks.child(0))
            self.daemon.add("SERIAL_C", "Mouse C")
            self.wait_for(lambda: len(self.sidebar()) == 3)
            self.assertEqual(open_apply_to_all.call_count, 2)

            # Not applicable when there's one device left
            self.daemon.remove("SERIAL_C")
            self.daemon.remove("SERIAL_B")
            self.wait_for(lambda: self.sidebar() == ["Mouse A"])
            self.assertEqual(open_apply_to_all.call_count, 2)
        self.assertEqual([i.text(0) for i in self.tab.SidebarTree.selectedItems()], ["Mouse A"])

    def test_all_devices_removed_then_added(self):
        self.daemon.remove("SERIAL_A")
        self.daemon.remove("SERIAL_B")
        self.wait_for(lambda: self.sidebar() == [])
        self.assertFalse(self.tab.SidebarTree.isVisible())
        self.daemon.add("SERIAL_A", "Mouse A")
        self.wait_for(lambda: self.sidebar() == ["Mouse A"])
        self.assertTrue(self.tab.SidebarTree.isVisible())
        self.assert_no_errors()

    def test_burst_of_signals_reloads_once(self):
        created = self.daemon.managers_created
        self.daemon.remove("SERIAL_A")
        self.daemon.add("SERIAL_C", "Mouse C")
        self.daemon.add("SERIAL_D", "Mouse D")
        self.wait_for(lambda: self.sidebar() == ["Mouse B", "Mouse C", "Mouse D"])
        self.assertEqual(self.daemon.managers_created, created + 1)

    def test_clicking_stale_device_before_reload(self):
        stale_item = self.devices_branch().child(1)
        self.daemon.remove("SERIAL_B")
        self.click(stale_item)
        self.wait_for(lambda: self.sidebar() == ["Mouse A"])
        self.assertEqual(self.tab.current_device.serial, "SERIAL_A")
        self.assert_no_errors()

    def test_retry_loads_new_device_list(self):
        # The signal was never received
        del self.daemon.connected["SERIAL_B"]
        self.click(self.devices_branch().child(1))
        self.tab.widgets.open_dialog.assert_called_once()
        self.tab.widgets.open_dialog.reset_mock()

        buttons = self.tab.widgets.populate_empty_state.call_args.kwargs["buttons"]
        buttons[0]["action"]()
        self.assertEqual(self.sidebar(), ["Mouse A"])
        self.assertEqual(self.tab.current_device.serial, "SERIAL_A")
        self.assert_no_errors()

    def test_other_tab_is_not_disturbed(self):
        self.tabs.setCurrentIndex(1)
        created = self.daemon.managers_created
        with mock.patch.object(self.tab, "set_tab") as set_tab:
            self.daemon.add("SERIAL_C", "Mouse C")
            self.wait_for(lambda: self.daemon.managers_created == created + 1)
            set_tab.assert_not_called()

        # The effect editor looks up the device by name
        self.assertEqual(self.middleman.get_device_by_name("Mouse C").serial, "SERIAL_C")

    def test_reload_failure_is_recoverable(self):
        with mock.patch.object(self.middleman, "reload_device_cache", side_effect=RuntimeError("D-Bus")) as reload:
            self.daemon.remove("SERIAL_A")
            self.wait_for(lambda: reload.called)
        self.daemon.add("SERIAL_C", "Mouse C")
        self.wait_for(lambda: self.sidebar() == ["Mouse B", "Mouse C"])

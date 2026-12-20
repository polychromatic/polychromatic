import os
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

from polychromatic.backends._backend import Backend


def _import_openrazer_backend():
    """
    Import OpenRazerBackend even in test environments where openrazer.client
    is not installed.
    """
    try:
        import openrazer.client  # pylint: disable=unused-import,import-error
        from polychromatic.backends.openrazer import OpenRazerBackend
        return OpenRazerBackend
    except ImportError:
        pass

    fake_openrazer = types.ModuleType("openrazer")
    fake_client = types.ModuleType("openrazer.client")
    fake_client.__version__ = "3.12.5"
    fake_openrazer.client = fake_client

    with patch.dict(sys.modules, {"openrazer": fake_openrazer, "openrazer.client": fake_client}):
        from polychromatic.backends.openrazer import OpenRazerBackend
        return OpenRazerBackend


def _import_wireless_pairing_dialog():
    """
    Import WirelessPairingDialog even in test environments where PyQt6 is not installed.
    """
    try:
        from polychromatic.controller.devices import WirelessPairingDialog
        return WirelessPairingDialog
    except ImportError:
        pass

    class _DummyMeta(type):
        def __getattr__(cls, _name):
            return cls

    class _DummyBase(metaclass=_DummyMeta):
        def __init__(self, *args, **kwargs):
            pass

    class _StubModule(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__") and name.endswith("__"):
                raise AttributeError(name)
            return _DummyBase

    pyqt6 = _StubModule("PyQt6")
    pyqt6.__path__ = []
    pyqt6_modules = {
        "PyQt6": pyqt6,
        "PyQt6.uic": _StubModule("PyQt6.uic"),
        "PyQt6.QtCore": _StubModule("PyQt6.QtCore"),
        "PyQt6.QtGui": _StubModule("PyQt6.QtGui"),
        "PyQt6.QtSvg": _StubModule("PyQt6.QtSvg"),
        "PyQt6.QtWidgets": _StubModule("PyQt6.QtWidgets"),
        "PyQt6.QtWebEngineCore": _StubModule("PyQt6.QtWebEngineCore"),
        "PyQt6.QtWebEngineWidgets": _StubModule("PyQt6.QtWebEngineWidgets"),
    }
    pyqt6.uic = pyqt6_modules["PyQt6.uic"]

    with patch.dict(sys.modules, pyqt6_modules):
        from polychromatic.controller.devices import WirelessPairingDialog
        return WirelessPairingDialog


class TestWirelessPairingBackend(unittest.TestCase):
    def setUp(self):
        self.OpenRazerBackend = _import_openrazer_backend()
        self.backend = self.OpenRazerBackend.__new__(self.OpenRazerBackend)

    def test_device_item_default_wireless_pairing_is_none(self):
        device = Backend.DeviceItem()
        self.assertIsNone(device.wireless_pairing)

    def test_matrix_retains_brightness_method(self):
        self.assertTrue(hasattr(Backend.DeviceItem.Matrix, "brightness"))
        self.assertFalse(hasattr(Backend.DeviceItem.WirelessPairing, "brightness"))

    def test_normalize_usb_pid_valid(self):
        self.assertEqual(self.OpenRazerBackend._normalize_usb_pid("0x00cd"), "0x00CD")
        self.assertEqual(self.OpenRazerBackend._normalize_usb_pid("0X00CD"), "0x00CD")
        self.assertEqual(self.OpenRazerBackend._normalize_usb_pid("00cd"), "0x00CD")
        self.assertEqual(self.OpenRazerBackend._normalize_usb_pid(" cd "), "0x00CD")
        self.assertEqual(self.OpenRazerBackend._normalize_usb_pid("0xFFFF"), "0xFFFF")

    def test_normalize_usb_pid_invalid(self):
        for bad in ["", "0x", "0x0000", "0x10000", "0xZZZZ", "12345", None, 205]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.OpenRazerBackend._normalize_usb_pid(bad)

    def test_has_wireless_pairing_via_capability(self):
        rdevice = MagicMock()
        rdevice.has.side_effect = lambda cap: cap == "hyperpolling_pair"
        self.assertTrue(self.backend._has_wireless_pairing(rdevice))

    def test_has_wireless_pairing_via_dbus_fallback(self):
        rdevice = MagicMock()
        rdevice.has.return_value = False
        rdevice._has_feature.return_value = True
        self.assertTrue(self.backend._has_wireless_pairing(rdevice))
        rdevice._has_feature.assert_called_once_with(
            "razer.device.misc",
            ("setHyperPollingPair", "setHyperPollingUnpair"),
        )

    def test_has_wireless_pairing_false_when_unsupported(self):
        rdevice = MagicMock()
        rdevice.has.return_value = False
        rdevice._has_feature.return_value = False
        self.assertFalse(self.backend._has_wireless_pairing(rdevice))

    def test_has_wireless_pairing_handles_dbus_introspection_error(self):
        self.backend.debug = MagicMock()
        rdevice = MagicMock()
        rdevice.name = "Test Dock"
        rdevice.has.return_value = False
        rdevice._has_feature.side_effect = RuntimeError("D-Bus error")
        self.assertFalse(self.backend._has_wireless_pairing(rdevice))
        self.assertFalse(self.backend._has_wireless_paired_devices(rdevice))
        self.assertEqual(self.backend.debug.call_count, 2)

    def test_pair_and_unpair_via_pylib_capability(self):
        rdevice = MagicMock()
        rdevice.has.side_effect = lambda cap: cap == "hyperpolling_pair"

        wp = self.backend._get_wireless_pairing_object(rdevice)
        self.assertGreater(len(wp.compatible_devices), 0)

        wp.pair("00cd")
        rdevice.set_hyperpolling_pair.assert_called_once_with("0x00CD")

        wp.unpair("0x00cd")
        rdevice.set_hyperpolling_unpair.assert_called_once_with("0x00CD")

    def test_pair_and_unpair_via_dbus_fallback(self):
        rdevice = MagicMock()
        rdevice.has.return_value = False
        dbus_iface = MagicMock()
        rdevice._dbus_interfaces = {"device": dbus_iface}

        wp = self.backend._get_wireless_pairing_object(rdevice)
        wp.pair("0x00cd")
        dbus_iface.setHyperPollingPair.assert_called_once_with("0x00CD")

        wp.unpair("00cd")
        dbus_iface.setHyperPollingUnpair.assert_called_once_with("0x00CD")

    def test_get_paired_devices_via_pylib_capability(self):
        rdevice = MagicMock()
        rdevice.has.side_effect = lambda cap: cap in ("hyperpolling_pair", "hyperpolling_paired_devices")
        rdevice.get_hyperpolling_paired_devices.return_value = ["0x00cd", "0x1234"]

        wp = self.backend._get_wireless_pairing_object(rdevice)
        self.assertTrue(wp.can_list_paired)
        self.assertEqual(
            wp.get_paired_devices(),
            [
                {"name": "Razer Basilisk V3 Pro 35K", "pid": "0x00CD"},
                {"name": "", "pid": "0x1234"},
            ],
        )

    def test_get_paired_devices_via_dbus_fallback(self):
        rdevice = MagicMock()
        rdevice.has.return_value = False
        rdevice._has_feature.side_effect = lambda iface, methods: methods == "getHyperPollingPairedDevices"
        dbus_iface = MagicMock()
        dbus_iface.getHyperPollingPairedDevices.return_value = ["0x00C1"]
        rdevice._dbus_interfaces = {"device": dbus_iface}

        wp = self.backend._get_wireless_pairing_object(rdevice)
        self.assertTrue(wp.can_list_paired)
        self.assertEqual(
            wp.get_paired_devices(),
            [{"name": "Razer Viper V3 Pro", "pid": "0x00C1"}],
        )

    def _get_keyboard_receiver(self, paired):
        rdevice = MagicMock()
        rdevice._vid = 0x1532
        rdevice._pid = 0x0296
        rdevice.has.side_effect = lambda cap: cap in ("hyperpolling_pair", "hyperpolling_paired_devices")
        rdevice.get_hyperpolling_paired_devices.return_value = paired
        return self.backend._get_wireless_pairing_object(rdevice)

    def test_keyboard_receiver_hides_its_own_keyboard(self):
        self.assertEqual(
            self._get_keyboard_receiver(["0x009C", "0x0296"]).get_paired_devices(),
            [{"name": "Razer DeathAdder V2 X HyperSpeed", "pid": "0x009C"}],
        )

    def test_keyboard_receiver_without_mouse_is_empty(self):
        self.assertEqual(self._get_keyboard_receiver(["0x0296"]).get_paired_devices(), [])

    def test_keyboard_receiver_names_a_known_mouse(self):
        self.assertEqual(
            self._get_keyboard_receiver(["0x00C1", "0x0296"]).get_paired_devices(),
            [{"name": "Razer Viper V3 Pro", "pid": "0x00C1"}],
        )

    def test_keyboard_receiver_offers_its_own_mice(self):
        self.assertEqual([item["pid"] for item in self._get_keyboard_receiver([]).compatible_devices], ["0x009C"])

    def test_get_paired_devices_unsupported_returns_empty(self):
        rdevice = MagicMock()
        rdevice.has.return_value = False
        rdevice._has_feature.return_value = False

        wp = self.backend._get_wireless_pairing_object(rdevice)
        self.assertFalse(wp.can_list_paired)
        self.assertEqual(wp.get_paired_devices(), [])

    def test_dialog_parse_pid_input_valid(self):
        dialog_cls = _import_wireless_pairing_dialog()
        self.assertEqual(dialog_cls.parse_pid_input("00cd"), "0x00CD")
        self.assertEqual(dialog_cls.parse_pid_input("0x00CD"), "0x00CD")
        self.assertEqual(dialog_cls.parse_pid_input("  0x00cd  "), "0x00CD")
        self.assertEqual(
            dialog_cls.parse_pid_input("Razer Basilisk V3 Pro 35K (0x00CD)"),
            "0x00CD",
        )
        self.assertEqual(
            dialog_cls.parse_pid_input(
                "Razer Basilisk V3 Pro 35K (0x00CD)",
                selected_data="0x00CD",
                selected_text="Razer Basilisk V3 Pro 35K (0x00CD)",
            ),
            "0x00CD",
        )

    def test_dialog_parse_pid_input_invalid(self):
        dialog_cls = _import_wireless_pairing_dialog()
        for bad in ["", "   ", "0x", "0x0000", "0xFFFF", "0x10000", "0xZZZZ", "invalid"]:
            with self.subTest(bad=bad):
                self.assertIsNone(dialog_cls.parse_pid_input(bad))

    def test_ui_file_is_valid_xml_with_expected_widgets(self):
        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "qt",
            "wireless-pairing.ui",
        )
        self.assertTrue(os.path.exists(ui_path))
        tree = ET.parse(ui_path)
        root = tree.getroot()
        widget_names = {el.attrib.get("name") for el in root.iter("widget")}
        layout_names = {el.attrib.get("name") for el in root.iter("layout")}
        for expected in [
            "WirelessPairing",
            "DeviceIcon",
            "DeviceName",
            "DeviceSubtitle",
            "PairedSection",
            "PairedHintLabel",
            "PairSection",
            "RefreshButton",
            "DeviceSelector",
            "StatusLabel",
            "PairButton",
            "UnpairButton",
            "CloseButton",
        ]:
            self.assertIn(expected, widget_names)
        self.assertIn("PairedListLayout", layout_names)

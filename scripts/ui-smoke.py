#!/usr/bin/env python3
"""
Opens every page of the Controller in both themes without showing a window,
saves a screenshot of each and reports errors.

No settings are applied to devices. Save data goes to a temporary directory.

Usage: scripts/ui-smoke.py [output directory]
"""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import traceback

# Leave no cache files in the repository
sys.dont_write_bytecode = True

REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
OUTPUT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "ui-smoke-output")

# Must be set before Polychromatic is imported
SAVE_DATA = tempfile.mkdtemp(prefix="polychromatic-smoke-")
os.environ["XDG_CONFIG_HOME"] = os.path.join(SAVE_DATA, "config")
os.environ["XDG_CACHE_HOME"] = os.path.join(SAVE_DATA, "cache")
os.environ.pop("POLYCHROMATIC_DEV_CFG", None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.makedirs(os.environ["XDG_CONFIG_HOME"])
os.makedirs(os.environ["XDG_CACHE_HOME"])
sys.path.insert(0, REPO_ROOT)

from PyQt6.QtCore import qInstallMessageHandler  # noqa: E402
from PyQt6.QtWidgets import QApplication, QPushButton, QTabWidget  # noqa: E402

errors = []


def _record_exception(kind, value, trace):
    errors.append("".join(traceback.format_exception(kind, value, trace)))


def _record_qt_message(mode, context, message):
    if "style" in message.lower():
        errors.append("Qt: " + message)


def _load_controller():
    path = os.path.join(REPO_ROOT, "polychromatic-controller")
    loader = importlib.machinery.SourceFileLoader("polychromatic_controller", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def main():
    sys.excepthook = _record_exception
    qInstallMessageHandler(_record_qt_message)
    os.makedirs(OUTPUT, exist_ok=True)

    controller = _load_controller()
    from polychromatic import effects
    from polychromatic.controller import shared

    # A dialog would wait forever for a click
    def _record_dialog(widgets, dialog_type, title, text, *args, **kwargs):
        errors.append("Dialog: {0}: {1}\n{2}".format(title, text, kwargs.get("details", "")))

    shared.PolychromaticWidgets.open_dialog = _record_dialog

    controller.base = controller.PolychromaticBase()
    controller.dbg = controller.base.dbg
    controller._ = controller.base._
    controller.VERSIONS = controller.get_versions()
    sys.argv = [os.path.join(REPO_ROOT, "polychromatic-controller")]
    controller.args = controller.parse_parameters()

    qapp = QApplication(sys.argv)
    app = controller.ApplicationData(qapp)
    controller.app = app
    app.load()

    # A sample effect, so the effects page has a card to show
    fileman = effects.EffectFileManagement()
    sample = fileman.init_data("Sample effect", effects.TYPE_SEQUENCE)
    sample.update({"icon": "img/effects/sequence.svg", "summary": "Created by the interface check.", "map_device": "Sample keyboard"})
    os.makedirs(app.paths.effects, exist_ok=True)
    fileman.save_item(sample)

    window = app.main_window
    window.resize(1280, 860)
    pages = window.findChild(QTabWidget, "MainTabWidget")

    def _capture(name):
        for attempt in range(3):
            qapp.processEvents()
        filename = os.path.join(OUTPUT, name + ".png")
        window.grab().save(filename)
        print("Saved " + filename)

    def _check(name, action):
        try:
            action()
            _capture(name)
        except Exception:
            errors.append("{0}:\n{1}".format(name, traceback.format_exc()))

    for mode in ["light", "dark"]:
        app.theme.set_preference(mode)
        qapp.processEvents()
        pages.setCurrentIndex(0)

        for number, key in enumerate(list(app.tab_devices.nav_buttons.keys())):
            _check(f"{mode}-device-{number}-{key[0]}", lambda: app.tab_devices.nav_buttons[key].click())

        _check(f"{mode}-effects", lambda: window.findChild(QPushButton, "EffectsNav").click())
        _check(f"{mode}-preferences", lambda: window.findChild(QPushButton, "PreferencesNav").click())

        tabs = app.ui_preferences.dialog.findChild(QTabWidget, "PreferencesTabs")
        for index in range(1, tabs.count()):
            if tabs.isTabEnabled(index):
                _check(f"{mode}-preferences-{index}", lambda: app.ui_preferences.dialog.findChild(QTabWidget, "PreferencesTabs").setCurrentIndex(index))

        pages.setCurrentIndex(0)
        _check(f"{mode}-state-no-devices", lambda: app.tab_devices._open_no_backend_found(0))

        for device in app.middleman.get_devices():
            if device.backend.backend_id == "logitech":
                _check(f"{mode}-state-permission", lambda: app.tab_devices.open_permission_error(device))
                break

    if errors:
        print("\n{0} problem(s):\n".format(len(errors)))
        print("\n".join(errors))
        return 1

    print("\nNo errors. Check the screenshots in " + OUTPUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())

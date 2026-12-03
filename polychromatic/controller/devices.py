# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2020-2024 Luke Horwell <code@horwell.me>
"""
This module controls the 'Devices' tab of the Controller GUI.
"""

import json
import os
import shutil
import subprocess
import webbrowser

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox,
                             QDialog, QDialogButtonBox, QGridLayout,
                             QHBoxLayout, QLabel, QPushButton, QScrollArea,
                             QSizePolicy, QSlider, QTableWidget, QTableWidgetItem,
                             QTabWidget, QToolButton, QTreeWidget,
                             QTreeWidgetItem, QVBoxLayout, QWidget)

from polychromatic.backends._backend import compare_version_strings
from polychromatic.procpid import DeviceSoftwareState

from .. import bulkapply, common
from .. import preferences as pref
from ..backends._backend import Backend as Backend
from . import components, lighting, motion, preview, shared

# Error codes
ERROR_NO_DEVICE = 0
ERROR_BACKEND_IMPORT = 1
ERROR_NO_BACKEND = 2

# Saved colours offered on the page. The colour picker lists all of them.
SWATCH_LIMIT = 8


class DevicesTab(shared.TabData):
    """
    Allows the user to quickly change the existing state of the device right now.
    """
    def __init__(self, appdata):
        super().__init__(appdata)
        self.special_controls = SpecialControls(appdata)

        # Session
        self.current_device = None
        self.selected = None        # Key of the chosen sidebar entry
        self.nav_buttons = {}
        self.preview = None
        self.zone_colour_positions = {}
        self.rendered = None        # Key of the page showing now
        self.reloading = False
        self.last_lighting = {}     # Serial: ZoneLightings last drawn
        self.sections = {}          # Serial: "lighting" or "sensitivity"

        # UI Elements
        self.Contents = self.main_window.findChild(QWidget, "DeviceContents")
        self.nav_layout = self.main_window.findChild(QVBoxLayout, "DeviceNavLayout")
        self.tabs = self.main_window.findChild(QTabWidget, "MainTabWidget")

        # Useful complimentary software
        self.input_remapper = shutil.which("input-remapper-gtk")

        # Avoid garbage collection cleaning up invisible controls
        self.btn_grps = {}

    def set_tab(self):
        """
        Device tab opened. Refresh the list of devices and show the chosen one,
        or the first device.
        """
        devices, unknown = self.refresh_nav()

        pages = {}
        for device in devices:
            pages[("device", device.serial)] = lambda d=device: self.open_device(d)
        for device in unknown:
            pages[("unknown", device.vid, device.pid)] = lambda d=device: self.open_unknown_device(d)
        if len(devices) > 1:
            pages[("all",)] = self.open_apply_to_all

        if self.selected in pages:
            pages[self.selected]()
        elif pages:
            # Supported devices are listed first
            next(iter(pages.values()))()
        elif len(self.middleman.backends) == 0 and len(self.middleman.import_errors) > 0:
            self._open_no_backend_found(ERROR_BACKEND_IMPORT)
        elif len(self.middleman.backends) == 0 and len(self.middleman.not_installed) > 0:
            self._open_no_backend_found(ERROR_NO_BACKEND)
        else:
            self._open_no_backend_found(ERROR_NO_DEVICE)

    def refresh_nav(self):
        """
        Rebuild the list of devices in the sidebar.

        Returns a tuple: (supported devices, unsupported devices)
        """
        devices = sorted(self.middleman.get_devices(), key=lambda device: device.name)
        unknown = self._get_unknown_devices()

        shared.clear_layout(self.nav_layout)
        self.nav_buttons = {}

        for device in devices:
            self._add_nav_button(("device", device.serial), device.name, self._get_nav_detail(device), lambda d=device: self.open_device(d))

        for device in unknown:
            self._add_nav_button(("unknown", device.vid, device.pid), device.name, self._("Not set up"), lambda d=device: self.open_unknown_device(d))

        if len(devices) > 1:
            self._add_nav_button(("all",), self._("All devices"), "", self.open_apply_to_all)

        self.nav_layout.addStretch()
        self._highlight_nav()
        return devices, unknown

    def clear_nav_selection(self):
        """
        Another page is open, so no device is highlighted.
        """
        for button in self.nav_buttons.values():
            button.setChecked(False)

    def _add_nav_button(self, key, name, detail, opener):
        button = components.NavButton(name, detail)
        button.clicked.connect(lambda *args: self._nav_clicked(key, opener))
        self.nav_buttons[key] = button
        self.nav_layout.addWidget(button)

    def _nav_clicked(self, key, opener):
        # Another page being shown fades in as a whole
        if key != self.selected and self.tabs.currentIndex() == 0:
            motion.fade_in(self.Contents)
        self.selected = key

        if self.tabs.currentIndex() != 0:
            # Switching pages calls set_tab(), which opens the selection
            self.tabs.setCurrentIndex(0)
        else:
            opener()

        self._highlight_nav()

    def _highlight_nav(self):
        on_device_page = self.tabs.currentIndex() == 0
        for key, button in self.nav_buttons.items():
            button.setChecked(on_device_page and key == self.selected)

    def _get_nav_detail(self, device: Backend.DeviceItem):
        """
        The second line of a device's sidebar entry.
        """
        parts = [device.form_factor["label"]]

        dpi_option = self._find_dpi_stage_option(device)
        if device.sensitivity:
            active = [stage for stage in device.sensitivity.stages if stage.active and stage.enabled]
            if active:
                parts.append(f"{active[0].dpi} DPI")
        elif dpi_option:
            active = self.middleman.get_active_parameter(dpi_option)
            if active:
                parts.append(active.label)
        elif device.dpi:
            parts.append(f"{device.dpi.x} DPI")

        return " · ".join(parts)

    def _update_nav_detail(self, device):
        button = self.nav_buttons.get(("device", device.serial))
        if button:
            button.set_detail(self._get_nav_detail(device))

    def _find_dpi_stage_option(self, device):
        for zone in device.zones:
            for option in zone.options:
                if isinstance(option, Backend.MultipleChoiceOption) and option.uid == "dpi_stage":
                    return option

    def _get_unknown_devices(self):
        """
        Devices that are connected, but cannot be controlled yet.
        """
        unknown_devices = self.middleman.get_unsupported_devices()
        if not unknown_devices:
            return []

        # Check support status using the local index
        with open(f"{self.paths.data_dir}/devices/openrazer.json", "r") as f:
            device_index = json.load(f)

        openrazer = self.middleman.get_backend("openrazer")
        openrazer_version = openrazer.version if openrazer else "0.0.0"

        for device in unknown_devices:
            assert isinstance(device, Backend.UnknownDeviceItem)
            vidpid = f"{device.vid}:{device.pid}"

            if vidpid in device_index:
                device.name = device_index[vidpid].get("name", device.name)
                device.supported = True

                # Check if OpenRazer needs upgrading
                device.supported_after_upgrade = False
                since_version = device_index[vidpid].get("since")
                if since_version and compare_version_strings(openrazer_version, since_version) == -1:
                    device.supported_after_upgrade = True

        return unknown_devices

    def _clear_page(self):
        layout = self.Contents.layout()
        shared.clear_layout(layout)
        self.preview = None
        self.rendered = None
        return layout

    def open_device(self, device: Backend.DeviceItem):
        """
        Show details and controls for changing the current hardware state
        of the specified device.
        """
        # Drawing waits until the page is complete, so it does not flicker
        self.Contents.setUpdatesEnabled(False)
        try:
            self._open_device(device)
        finally:
            self.Contents.setUpdatesEnabled(True)

    def _open_device(self, device: Backend.DeviceItem):
        self.current_device = device
        self.selected = ("device", device.serial)

        # Reloading the page after a change keeps what was on screen to blend from
        self.reloading = self.rendered == self.selected
        self._highlight_nav()

        # Keyboard users stay on the same control when the page is rebuilt
        focused = QApplication.focusWidget()
        focus_key = focused.property("focusKey") if focused else None

        self.set_cursor_busy()
        self.set_title(device.name)
        layout = self._clear_page()

        try:
            device.refresh()
        except Exception as e:
            # State may have changed, reload the device tab.
            self.middleman.invalidate_cache()
            self._catch_command_error(device, e)

            layout = self._clear_page()
            self.widgets.populate_empty_state(layout, self._("Unable to open device"), self._("The last line of the exception was:") + "\n" + str(e), buttons=[
                {"label": self._("Retry"), "action": self._reload_all},
                {"label": self._("Troubleshoot"), "action": self._start_troubleshooter}
            ])
            self.set_cursor_normal()
            return

        self.set_title(device.name, self._get_subtitle(device), (self._("Device info"), self.show_device_info))
        self._update_nav_detail(device)

        sw_effect = DeviceSoftwareState(device.serial).get_effect()
        if sw_effect:
            # The hardware effects are not what is showing right now
            for zone in device.zones:
                for option in zone.options:
                    if isinstance(option, Backend.EffectOption):
                        option.active = False

        single_zone = len(device.zones) == 1
        sensitivity = device.sensitivity
        section = self.sections.get(device.serial, "lighting") if sensitivity else "lighting"
        hero_brightness = self._find_brightness(device.zones[0]) if single_zone and section == "lighting" else None

        if any(self._zone_has_lighting(zone) for zone in device.zones):
            layout.addWidget(self._create_hero(device, hero_brightness, sw_effect))

        if sensitivity:
            layout.addWidget(self._create_section_switcher(device, section))

        if sensitivity and section == "sensitivity":
            self._create_sensitivity_page(layout, device)
            layout.addStretch()
            self._restore_focus(focus_key)
            self.rendered = self.selected
            self.set_cursor_normal()
            return

        main_cards = []
        other_widgets = []

        for zone in device.zones:
            effect_card = self._create_effect_card(device, zone, sw_effect, single_zone)
            controls = []
            for option in zone.options:
                if isinstance(option, Backend.EffectOption) or option is hero_brightness:
                    continue
                if isinstance(option, Backend.MultipleChoiceOption) and option.uid == "dpi_stage":
                    continue
                control = self._create_row_control(device, option)
                if control:
                    controls.append(control)

            if single_zone:
                if effect_card:
                    main_cards.append(effect_card)
                other_widgets += controls
            else:
                if not effect_card and not controls:
                    continue
                if not effect_card:
                    effect_card = components.Card(zone.label)
                for control in controls:
                    effect_card.add(control)
                main_cards.append(effect_card)

        # General device controls. Mice with editable stages have a page for them.
        dpi_card = None if sensitivity else self._create_pointer_card(device)

        # -- Information about OpenRazer daemon's built-in macro feature (deprecated)
        if device.has_macro_keys:
            other_widgets.append(self.special_controls.create_openrazer_macro_control())

        # -- Information about programmable keys
        if device.has_programmable_keys and self.input_remapper:
            other_widgets.append(self.special_controls.create_programmable_keys_control(self.input_remapper))

        if single_zone and dpi_card and main_cards:
            columns = QWidget()
            columns_layout = QHBoxLayout(columns)
            columns_layout.setContentsMargins(0, 0, 0, 0)
            columns_layout.setSpacing(20)
            columns_layout.addWidget(main_cards[0], 2)
            columns_layout.addWidget(dpi_card, 1)
            layout.addWidget(columns)
        else:
            for card in main_cards:
                layout.addWidget(card)
            if dpi_card:
                layout.addWidget(dpi_card)

        if other_widgets:
            card = components.Card(self._("Settings"))
            for widget in other_widgets:
                card.add(widget)
            layout.addWidget(card)

        layout.addStretch()
        self._restore_focus(focus_key)
        self.rendered = self.selected
        self.set_cursor_normal()

    def reload_device(self):
        """
        Reloads the current device page, staying at the same place on it.
        """
        scroll_area = self.main_window.findChild(QScrollArea, "DeviceScrollArea")
        scroll_bar = scroll_area.verticalScrollBar() if scroll_area else None
        position = scroll_bar.value() if scroll_bar else 0

        self.open_device(self.current_device)

        # The new page has no height until the layout has run
        if scroll_bar and position:
            QTimer.singleShot(0, lambda: scroll_bar.setValue(position))

    def _reload_all(self):
        """
        Look for devices again.
        """
        self.middleman.invalidate_cache()
        self.set_tab()

    def _restore_focus(self, focus_key):
        if not focus_key:
            return

        layout = self.Contents.layout()
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if not widget:
                continue
            for child in widget.findChildren(QWidget):
                if child.property("focusKey") == focus_key:
                    child.setFocus(Qt.FocusReason.OtherFocusReason)
                    return

    def _get_subtitle(self, device):
        parts = [device.form_factor["label"]]

        if device.vid:
            parts.append(self._("connected over USB"))

        if device.battery:
            battery = self._("Battery 0%").replace("0", str(device.battery.percentage))
            if device.battery.is_charging:
                battery += " (" + self._("charging") + ")"
            parts.append(battery)

        return " · ".join(parts)

    def _find_brightness(self, zone):
        for option in zone.options:
            if isinstance(option, Backend.SliderOption) and option.uid == "brightness":
                return option

    def _zone_has_lighting(self, zone):
        return any(isinstance(option, Backend.EffectOption) or option.uid == "brightness" for option in zone.options)

    def _get_preview_lighting(self, device, sw_effect):
        """
        Returns a lighting.ZoneLighting for each zone that has lighting, with
        what is selected for it: the effect, its option, colours and
        brightness.
        """
        zones = []
        form_factor = device.form_factor["id"]

        for zone in device.zones:
            brightness = 1.0
            for option in zone.options:
                if option.uid != "brightness":
                    continue
                if isinstance(option, Backend.SliderOption):
                    brightness = (option.value - option.min) / max(1, option.max - option.min)
                elif isinstance(option, Backend.ToggleOption):
                    brightness = 1.0 if option.active else 0.0

            effect = self.middleman.get_active_effect(zone)
            if not effect:
                continue

            if sw_effect:
                zones.append(lighting.ZoneLighting(zone.zone_id, "software", level=brightness))
                continue

            parameter = self.middleman.get_active_parameter(effect)
            required = self.middleman.get_active_colours_required(effect)
            zones.append(lighting.describe(
                zone.zone_id, effect.uid, parameter.data if parameter else None,
                effect.colours[:required] if required else [], brightness, form_factor))

        return zones

    def _refresh_preview(self):
        if not self.preview:
            return

        sw_effect = DeviceSoftwareState(self.current_device.serial).get_effect()
        zones = self._get_preview_lighting(self.current_device, sw_effect)
        self.last_lighting[self.current_device.serial] = zones
        self.preview.set_lighting(zones)

    def _create_hero(self, device, brightness, sw_effect):
        """
        The top of the page: a preview of the device and, for single zone
        devices, its brightness.
        """
        card = components.Card(role="hero")
        contents = QWidget()
        layout = QHBoxLayout(contents)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(24)

        zones = self._get_preview_lighting(device, sw_effect)
        previous = self.last_lighting.get(device.serial) if self.reloading else None
        self.preview = preview.DevicePreview(device.form_factor["id"], zones, previous)
        self.last_lighting[device.serial] = zones
        layout.addWidget(self.preview, 1)

        if isinstance(brightness, Backend.SliderOption):
            side = QWidget()
            side_layout = QVBoxLayout(side)
            side_layout.setContentsMargins(0, 0, 0, 0)
            side_layout.setSpacing(10)
            side_layout.addStretch()
            side_layout.addWidget(components.label(brightness.label, "muted"))

            number = components.label(str(brightness.value), "number", False)
            unit = components.label(brightness.suffix_plural.strip(), "unit", False)
            unit.setAlignment(Qt.AlignmentFlag.AlignBottom)
            side_layout.addWidget(components.row([number, unit]))

            slider = self._create_slider(device, brightness, lambda value: number.setText(str(value)))
            side_layout.addWidget(slider)

            if device.backend.backend_id == "logitech":
                side_layout.addWidget(components.label(self._("0% turns the lights off and keeps the effect."), "small"))

            side_layout.addStretch()
            layout.addWidget(side, 1)

        elif brightness:
            layout.addWidget(self._create_row_control(device, brightness), 1)

        card.add(contents)
        return card

    def _attempt(self, device, action):
        """
        Send a command to a device. Returns True on success. On failure, the
        error is shown and the page reloaded to reflect the actual state.
        """
        try:
            action()
            return True
        except Exception as e:
            if not self._catch_command_error(device, e):
                self.reload_device()
            return False

    def _create_row_control(self, device, option):
        """
        Returns a labelled widget for the specified option.
        """
        if isinstance(option, Backend.SliderOption):
            value = components.label("", "muted", False)

            def _update_label(number):
                suffix = option.suffix if number == 1 else option.suffix_plural
                value.setText(str(number) + suffix)

            _update_label(option.value)
            slider = self._create_slider(device, option, _update_label)
            slider.setMaximumWidth(360)
            return self.widgets.create_row_widget(option.label, [slider, value])

        elif isinstance(option, Backend.ToggleOption):
            return self.widgets.create_row_widget(option.label, [self._create_control_toggle(device, option)])

        elif isinstance(option, Backend.MultipleChoiceOption):
            return self.widgets.create_row_widget(option.label, [self._create_control_select(device, option)])

    def _create_slider(self, device, option: Backend.SliderOption, on_moved):
        """
        Returns a slider that applies its value shortly after it stops moving.
        """
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(option.min, option.max)
        slider.setSingleStep(option.step)
        slider.setPageStep(option.step * 2)
        slider.setValue(option.value)
        slider.setAccessibleName(option.label)
        slider.setProperty("focusKey", f"slider:{option.uid}:{id(option)}")

        # The light follows the handle while it is dragged. A change is sent
        # at once, then no more often than every 60 ms; the last value always
        # gets sent.
        throttle_timer = QTimer(slider)
        throttle_timer.setSingleShot(True)
        pending = []

        def _slider_changed(value):
            # Some sliders only take certain values, such as every 50 DPI
            if getattr(option, "snap", False) and option.step > 1:
                snapped = option.min + round((value - option.min) / option.step) * option.step
                if snapped != value:
                    slider.setValue(snapped)
                    return
            on_moved(value)
            if throttle_timer.isActive():
                pending[:] = [True]
                return
            _apply_value()
            throttle_timer.start(60)

        def _throttle_ended():
            if pending:
                pending.clear()
                _apply_value()
                throttle_timer.start(60)

        def _apply_value():
            value = slider.value()
            self.dbg.stdout(f"{device.name}: Applying option {option.uid} with value: {value}", self.dbg.action, 1)
            if not self._attempt(device, lambda: option.apply(value)):
                return

            option.value = value
            suffix = option.suffix if value == 1 else option.suffix_plural
            self.show_status(self._("[] set to {}.").replace("[]", option.label).replace("{}", str(value) + suffix))
            self._refresh_preview()

        slider.valueChanged.connect(_slider_changed)
        throttle_timer.timeout.connect(_throttle_ended)
        return slider

    def _create_control_toggle(self, device, option: Backend.ToggleOption):
        """
        Returns a switch for a binary choice.
        """
        checkbox = QCheckBox(option.label_toggle)
        checkbox.setProperty("role", "switch")
        checkbox.setAccessibleName(option.label)
        checkbox.setChecked(bool(option.active))

        def _state_changed():
            checked = checkbox.isChecked()
            self.dbg.stdout(f"{device.name}: Turning {'on' if checked else 'off'} option {option.uid}", self.dbg.action, 1)
            if self._attempt(device, lambda: option.apply(checked)):
                option.active = checked
                self.show_status(self._("[] applied.").replace("[]", option.label))
                self._refresh_preview()

        checkbox.stateChanged.connect(_state_changed)
        return checkbox

    def _create_control_select(self, device, option: Backend.MultipleChoiceOption):
        """
        Returns a multiple choice dropdown.
        """
        params = option.parameters
        selected_index = 0
        combo = QComboBox()
        combo.setIconSize(QSize(16, 16))
        combo.setAccessibleName(option.label)

        for index, param in enumerate(params):
            assert isinstance(param, Backend.Option.Parameter)
            combo.addItem(param.label)
            if param.icon:
                combo.setItemIcon(combo.count() - 1, QIcon(param.icon))
            if param.active:
                selected_index = index

        combo.setCurrentIndex(selected_index)

        def _current_index_changed(index):
            param = params[index]
            self.dbg.stdout(f"{device.name}: Setting option {option.uid} to {param.data}", self.dbg.action, 1)
            if self._attempt(device, lambda: option.apply(param.data)):
                self.show_status(self._("[] applied.").replace("[]", param.label))

        combo.currentIndexChanged.connect(_current_index_changed)
        return combo

    def _apply_and_reload(self, device, action, message):
        if self._attempt(device, action):
            self.reload_device()
            self.show_status(message)

    def _create_effect_card(self, device, zone: Backend.DeviceItem.Zone, sw_effect, single_zone):
        """
        Returns a card with the zone's effects, their modes and colours, or
        None if the zone has no effects.
        """
        effects = [option for option in zone.options if isinstance(option, Backend.EffectOption)]
        if not effects:
            return None

        card = components.Card(self._("Lighting effect") if single_zone else zone.label)

        def _apply_effect(option):
            param = self.middleman.get_default_parameter(option)

            def _action():
                self.middleman.stop_software_effect(device.serial)
                if param:
                    self.dbg.stdout(f"{device.name}: Setting effect {option.uid} (with parameter {param.data})", self.dbg.action, 1)
                    option.apply(param.data)
                else:
                    self.dbg.stdout(f"{device.name}: Setting effect {option.uid} (no parameters)", self.dbg.action, 1)
                    option.apply()

            self._apply_and_reload(device, _action, self._("[] applied.").replace("[]", option.label))

        card.add(components.flow([
            components.button(option.label, checked=bool(option.active), focus_key=f"effect:{zone.zone_id}:{option.uid}",
                              on_click=lambda o=option: _apply_effect(o))
            for option in effects
        ]))

        if sw_effect:
            card.add(components.label(self._("Playing the custom effect \"[]\". Choosing an effect here stops it.").replace("[]", str(sw_effect.get("name"))), "muted"))

        active = self.middleman.get_active_effect(zone)
        if not active:
            return card

        notes = {
            "none": self._("Lights are off."),
            "spectrum": self._("Cycles through all colours."),
        }
        if active.uid in notes:
            card.add(components.label(notes[active.uid], "muted"))

        parameter_row = self._create_effect_parameter_controls(device, zone, active)
        if parameter_row:
            card.add(parameter_row)

        if self.middleman.get_active_colours_required(active) > 0:
            card.add(self._create_colour_controls(device, zone, active))

        return card

    def _create_effect_parameter_controls(self, device: Backend.DeviceItem, zone: Backend.DeviceItem.Zone, option: Backend.EffectOption):
        """
        Returns buttons that change the active effect's mode.
        """
        if not option.parameters:
            return None

        if len(option.parameters) == 1 and option.parameters[0].active:
            return None

        def _apply_parameter(param):
            self.dbg.stdout(f"{device.name}: Setting parameter for '{option.uid}' to '{param.data}'", self.dbg.action, 1)
            self._apply_and_reload(device, lambda: option.apply(param.data), self._("[] applied.").replace("[]", param.label))

        buttons = [
            components.button(param.label, checked=bool(param.active), focus_key=f"param:{zone.zone_id}:{param.data}",
                              on_click=lambda p=param: _apply_parameter(p))
            for param in option.parameters
        ]

        return self.widgets.create_row_widget(self._("Effect Mode"), [components.flow(buttons)], vertical=True)

    def _create_colour_controls(self, device, zone, option):
        """
        Returns controls to set the colours of the active effect. When it takes
        several, one is chosen to edit at a time.
        """
        required = self.middleman.get_active_colours_required(option)
        param = self.middleman.get_active_parameter(option)
        labels = list(getattr(param, "colour_labels", None) or [])
        defaults = [self._("Primary Colour"), self._("Secondary Colour"), self._("Tertiary Colour")]
        for position in range(len(labels), required):
            labels.append(defaults[position] if position < len(defaults) else self._("Colour 4").replace("4", str(position + 1)))

        key = (device.serial, zone.zone_id)
        selected = min(self.zone_colour_positions.get(key, 0), required - 1)
        current_hex = option.colours[selected]

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        if required > 1:
            def _choose_position(position):
                self.zone_colour_positions[key] = position
                self.reload_device()

            buttons = []
            for position in range(required):
                button = components.button(labels[position], checked=position == selected, focus_key=f"position:{zone.zone_id}:{position}",
                                           on_click=lambda p=position: _choose_position(p))
                button.setIcon(components.dot_icon(option.colours[position], self.appdata.theme.tokens["ctl"]))
                buttons.append(button)
            layout.addWidget(components.flow(buttons))

        def _set_colour(new_hex, name):
            self.dbg.stdout(f"{device.name}: Setting colour {selected + 1} to {new_hex} for active option in zone {zone.zone_id}", self.dbg.action, 1)
            message = self._("[] applied.").replace("[]", name) if name else self._("Colour applied.")
            self._apply_and_reload(device, lambda: self.middleman.set_colour_for_active_effect_zone(zone, new_hex, selected), message)

        def _edit_colour():
            title = self._("Change []").replace("[]", labels[selected])
            shared.ColourPicker(self.appdata, lambda new_hex, data: _set_colour(new_hex, ""), None, current_hex, title, device.monochromatic, None)

        widgets = []

        # Monochromatic devices only offer shades in the colour picker
        if not device.monochromatic:
            for index, colour in enumerate(pref.get_colour_list(self._)[:SWATCH_LIMIT]):
                widgets.append(components.Swatch(colour["hex"], colour["name"],
                                                 checked=colour["hex"].lower() == current_hex.lower(),
                                                 focus_key=f"swatch:{zone.zone_id}:{index}",
                                                 on_click=lambda c=colour: _set_colour(c["hex"], c["name"])))

        widgets.append(components.button(current_hex.upper() + " · " + self._("Edit"), focus_key=f"edit:{zone.zone_id}", on_click=_edit_colour))

        heading = labels[selected] if required > 1 else self._("Colour")
        layout.addWidget(self.widgets.create_row_widget(heading, [components.flow(widgets)], vertical=True))
        return container

    def _create_section_switcher(self, device, section):
        """
        Pills for switching between what a mouse's page shows, like the
        sections of the manufacturer's own software.
        """
        buttons = []
        for key, text in (("lighting", self._("Lighting")), ("sensitivity", self._("Sensitivity"))):
            def _choose(key=key):
                if self.sections.get(device.serial, "lighting") != key:
                    self.sections[device.serial] = key
                    self.reload_device()
            buttons.append(components.button(text, checked=(key == section), focus_key=f"section:{key}", on_click=_choose))
        return components.flow(buttons)

    def _create_sensitivity_page(self, layout, device):
        """
        Adds the DPI stages and polling rate of a mouse to the page.
        """
        sensitivity = device.sensitivity
        enabled = [index for index, stage in enumerate(sensitivity.stages) if stage.enabled]

        card = components.Card(self._("DPI stages"))
        active = [stage for stage in sensitivity.stages if stage.active and stage.enabled]
        number = components.label(str(active[0].dpi) if active else "–", "figure", False)
        unit = components.label("DPI", "unit", False)
        unit.setAlignment(Qt.AlignmentFlag.AlignBottom)
        card.add(components.row([number, unit]))

        for index in enabled:
            card.add(self._create_stage_row(device, index, number, len(enabled) > 1))

        if sensitivity.can_add_remove and len(enabled) < len(sensitivity.stages):
            def _add():
                if self._attempt(device, sensitivity.add_stage):
                    self.reload_device()
                    self.show_status(self._("Stage added."))
            card.add(components.button(self._("Add stage"), focus_key="stage:add", on_click=_add))

        card.add(components.label(self._("Stages are stored on the mouse. Its DPI button cycles through them."), "small"))
        layout.addWidget(card)

        if sensitivity.rates:
            rate_card = components.Card(self._("Polling rate"))
            buttons = []
            for rate in sensitivity.rates:
                def _set_rate(rate=rate):
                    self.dbg.stdout(f"{device.name}: Setting polling rate to {rate} Hz", self.dbg.action, 1)
                    if self._attempt(device, lambda: sensitivity.set_rate(rate)):
                        for button, other in zip(buttons, sensitivity.rates):
                            button.setChecked(other == rate)
                        self.show_status(self._("Polling rate set to [] Hz.").replace("[]", str(rate)))
                    else:
                        for button, other in zip(buttons, sensitivity.rates):
                            button.setChecked(other == sensitivity.rate)
                buttons.append(components.button(f"{rate} Hz", checked=(rate == sensitivity.rate),
                                                 focus_key=f"rate:{rate}", on_click=_set_rate))
            rate_card.add(components.flow(buttons))
            rate_card.add(components.label(self._("A higher rate reports movement more often. 1000 Hz is the usual choice for games."), "small"))
            layout.addWidget(rate_card)

    def _create_stage_row(self, device, index, number, can_remove):
        """
        One DPI stage: use it, set its value, make it the default or remove it.
        """
        sensitivity = device.sensitivity
        stage = sensitivity.stages[index]

        def _reload_after(action, message):
            if self._attempt(device, action):
                self._update_nav_detail(device)
                self.reload_device()
                self.show_status(message)

        use = components.button(str(index + 1), checked=stage.active, focus_key=f"stage:use:{index}",
                                on_click=lambda: _reload_after(lambda: sensitivity.set_active(index),
                                                               self._("Using stage [].").replace("[]", str(index + 1))))
        use.setAccessibleName(self._("Use stage []").replace("[]", str(index + 1)))
        use.setMinimumWidth(40)

        option = Backend.SliderOption()
        option.uid = f"dpi_stage_{index}"
        option.label = self._("Stage [] DPI").replace("[]", str(index + 1))
        option.min, option.max, option.step = sensitivity.dpi_min, sensitivity.dpi_max, sensitivity.dpi_step
        option.value = stage.dpi
        option.suffix = option.suffix_plural = " DPI"
        option.snap = True

        def _apply(value):
            sensitivity.set_dpi(index, value)
            self._update_nav_detail(device)
            if stage.active:
                number.setText(str(stage.dpi))
        option.apply = _apply

        value = components.label(f"{stage.dpi} DPI", "muted", False)
        value.setMinimumWidth(72)

        def _moved(dpi):
            value.setText(f"{dpi} DPI")
            if stage.active:
                number.setText(str(dpi))

        slider = self._create_slider(device, option, _moved)

        default = components.button(self._("Default"), checked=stage.default, focus_key=f"stage:default:{index}",
                                    on_click=lambda: _reload_after(lambda: sensitivity.set_default(index),
                                                                   self._("Stage [] is the default.").replace("[]", str(index + 1))))
        widgets = [use, slider, value, default]

        if can_remove and sensitivity.can_add_remove:
            widgets.append(components.button(self._("Remove"), focus_key=f"stage:remove:{index}",
                                             on_click=lambda: _reload_after(lambda: sensitivity.set_enabled(index, False),
                                                                            self._("Stage removed."))))

        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(10)
        for widget in widgets:
            row_layout.addWidget(widget, 1 if widget is slider else 0)
        return row

    def _create_pointer_card(self, device):
        """
        Returns a card for the pointer speed, or None if it cannot be changed.
        """
        option = self._find_dpi_stage_option(device)

        if not option and not device.dpi:
            return None

        card = components.Card(self._("Pointer speed"))

        if not option:
            card.add(self.special_controls.create_dpi_control(device, lambda: self._update_nav_detail(device)))
            card.body.addStretch()
            return card

        active = self.middleman.get_active_parameter(option)
        number = components.label(str(active.data) if active else "–", "figure", False)
        unit = components.label("DPI", "unit", False)
        unit.setAlignment(Qt.AlignmentFlag.AlignBottom)
        card.add(components.row([number, unit]))

        grid_widget = QWidget()
        grid = QGridLayout(grid_widget)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        buttons = []

        def _apply_stage(param):
            self.dbg.stdout(f"{device.name}: Setting option {option.uid} to {param.data}", self.dbg.action, 1)
            ok = self._attempt(device, lambda: option.apply(param.data))
            if not ok:
                return

            for button, other in zip(buttons, option.parameters):
                button.setChecked(other is param)
            number.setText(str(param.data))
            self._update_nav_detail(device)
            self.show_status(self._("Pointer speed set to [].").replace("[]", param.label))

        for index, param in enumerate(option.parameters):
            button = components.button(str(param.data), checked=bool(param.active), focus_key=f"dpi:{param.data}",
                                       on_click=lambda p=param: _apply_stage(p))
            button.setAccessibleName(param.label)
            buttons.append(button)
            grid.addWidget(button, index // 2, index % 2)

        card.add(grid_widget)
        card.add(components.label(self._("Stages are stored on the mouse."), "small"))
        card.body.addStretch()
        return card

    def _catch_command_error(self, device=None, err=""):
        """
        Shows a error message when a command sent to a device was unsuccessful.

        Returns True if the page now explains the problem, so it should not be
        reloaded.
        """
        backend = device.backend if device else None
        backend_name = backend.name if backend else self._("the backend")
        exception = common.get_exception_as_string(err)

        self.dbg.stdout(exception, self.dbg.error)

        if isinstance(err, PermissionError) and backend and backend.backend_id == "logitech":
            self.appdata.tab_devices.open_permission_error(device)
            return True

        if common.is_exception_fault_by_app(err):
            self.widgets.open_dialog(self.widgets.dialog_error,
                                     self._("Request Failed"),
                                     self._("There's a fault with Polychromatic's integration with [OpenRazer] for this device or option.").replace("[OpenRazer]", backend_name),
                                     self._("To help fix this, please check Polychromatic's issue tracker and create a new issue if a similar one does not exist.").replace("[OpenRazer]", backend_name),
                                     details=exception)
        else:
            self.widgets.open_dialog(self.widgets.dialog_error,
                                     self._("Communication Error"),
                                     self._("An error occurred outside of Polychromatic's control when this command was sent to [OpenRazer].").replace("[OpenRazer]", backend_name),
                                     self._("Try restarting [OpenRazer] and Polychromatic and give it another go. If this error appears again, it might need fixing in [OpenRazer].").replace("[OpenRazer]", backend_name),
                                     details=exception)
        return False

    def open_permission_error(self, device):
        """
        The lighting interface cannot be opened. Explain how to grant access.
        """
        rule = 'KERNEL=="hidraw*", ATTRS{{idVendor}}=="{0}", ATTRS{{idProduct}}=="{1}", TAG+="uaccess"'.format(device.vid.lower(), device.pid.lower())
        command = "echo '{0}' | sudo tee /etc/udev/rules.d/60-polychromatic.rules && sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=hidraw".format(rule)

        layout = self._clear_page()
        card = components.Card(self._("No permission to control the mouse"))
        card.add(components.label(self._("The app cannot open [] for lighting.").replace("[]", device.name), "error"))
        card.add(components.label(self._("Run this command in a terminal, reconnect the mouse, then retry."), "muted"))

        code = components.label(command, "code")
        code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        card.add(code)

        def _copy_command():
            QApplication.clipboard().setText(command)
            self.show_status(self._("Command copied."))

        card.add(components.row([
            components.button(self._("Retry"), "primary", self.reload_device),
            components.button(self._("Copy command"), on_click=_copy_command)
        ]))

        layout.addWidget(card)
        layout.addStretch()
        self.set_cursor_normal()

    def _open_no_backend_found(self, message_id):
        """
        There is nothing to control. Explain why.

        Params:
            message_id      (int)   An ERROR_* integer.
        """
        self.current_device = None
        self.set_title(self._("Devices"))
        layout = self._clear_page()

        title = {
            ERROR_NO_DEVICE: self._("No devices found"),
            ERROR_BACKEND_IMPORT: self._("No backends loaded"),
            ERROR_NO_BACKEND: self._("No backends installed")
        }

        subtitle = {
            ERROR_NO_DEVICE: self._("Connect a supported keyboard or mouse, then refresh."),
            ERROR_BACKEND_IMPORT: self._("Consult the logs and troubleshooter for hints on fixing this problem"),
            ERROR_NO_BACKEND: self._("Install a compatible backend to configure lighting effects")
        }

        help_buttons = [
            {"label": self._("Online Help"), "action": self._open_openrazer_help_unrecognised},
            {"label": self._("Troubleshoot"), "action": self._start_troubleshooter}
        ]

        buttons = {
            ERROR_NO_DEVICE: [
                {"label": self._("Refresh"), "action": self._reload_all},
                {"label": self._("Troubleshoot"), "action": self._start_troubleshooter}
            ],
            ERROR_NO_BACKEND: help_buttons,
            ERROR_BACKEND_IMPORT: help_buttons + [
                {"label": self._("Show Error Details"), "action": self._open_backend_exception}
            ]
        }

        self.widgets.populate_empty_state(layout, title[message_id], subtitle[message_id], buttons[message_id])

    def _start_troubleshooter(self):
        """
        Starts the specified troubleshooter; the troubleshooter for the only
        backend available, or shows a prompt for the user to choose the backend
        to troubleshoot.
        """
        # TODO: Prompt not implemented as only one backend (OpenRazer)
        self.appdata.menubar.openrazer.troubleshoot()

    def _open_backend_exception(self):
        """
        Opens a dialog showing the details of an exception for one of the backends.
        """
        dbg = self.dbg
        _ = self._

        for backend_id in self.middleman.import_errors.keys():
            backend_name = "openrazer"
            exception = self.middleman.import_errors[backend_id].strip()
            dbg.stdout("\n{0}\n------------------------------\n{1}\n".format(backend_name, exception), dbg.error)
            self.widgets.open_dialog(self.widgets.dialog_generic,
                                    _("Backend Error: []").replace("[]", backend_name),
                                    _("An error occurred trying to load []. The error below may provide a clue to what happened.").replace("[]", backend_name),
                                    info_text=_("The last line of the exception was:") + "\n" + exception.split("\n")[-1],
                                    details=exception)

    def _open_openrazer_download_page(self):
        self.appdata.menubar._prompt_on_locale_change(self._("Online Help"))
        webbrowser.open("https://openrazer.github.io/#download")

    def _open_openrazer_help_unrecognised(self):
        self.appdata.menubar._prompt_on_locale_change(self._("Online Help"))
        webbrowser.open("https://docs.polychromatic.app/openrazer/#my-device-is-showing-up-as-unrecognised")

    def _open_openrazer_help_unsupported(self):
        self.appdata.menubar._prompt_on_locale_change(self._("Online Help"))
        webbrowser.open("https://docs.polychromatic.app/openrazer/#my-device-isnt-listed-as-supported-what-do-i-do")

    def open_unknown_device(self, device):
        """
        Show guidance on a device that could be controlled, but isn't possible right now.
        """
        self.current_device = None
        self.selected = ("unknown", device.vid, device.pid)
        self._highlight_nav()
        self.set_title(device.name)
        layout = self._clear_page()

        backend_name = "OpenRazer"

        def _restart_backend():
            # OpenRazer is the only backend
            return self.appdata.menubar.openrazer.restart_daemon()

        troubleshoot = {"label": self._("Troubleshoot"), "action": self._start_troubleshooter}

        if device.supported:
            title = device.name
            version = self.middleman.get_backend("openrazer").version
            if device.supported_after_upgrade:
                desc = self._("Upgrade OpenRazer to use this device.\n\nThis version of OpenRazer (v1.0.0) does not recognise this device.").replace("1.0.0", version)
                buttons = [
                    {"label": self._("Download Instructions"), "action": self._open_openrazer_download_page},
                    troubleshoot
                ]
            else:
                desc = self._("Finish setting up OpenRazer (v1.0.0) to use this device.").replace("1.0.0", version)
                buttons = [
                    {"label": "{0} {1}".format(self._("Restart"), backend_name), "action": _restart_backend},
                    troubleshoot,
                    {"label": self._("Online Help"), "action": self._open_openrazer_help_unrecognised}
                ]
        else:
            title = self._("Unsupported Device") + f": {device.vid}:{device.pid}"
            desc = self._("This device needs support adding in OpenRazer before it can be used in Polychromatic.")
            buttons = [
                troubleshoot,
                {"label": self._("Online Help"), "action": self._open_openrazer_help_unsupported}
            ]

        if self.appdata.flatpak_mode:
            # Troubleshooter not possible. Open OpenRazer wiki and remove our help button
            buttons = [{"label": self._("Troubleshoot"), "action": self._start_troubleshooter}]

        self.widgets.populate_empty_state(layout, title, desc, buttons)

    def open_apply_to_all(self):
        """
        Show options that change the device state for all connected devices.
        """
        self.current_device = None
        self.selected = ("all",)
        self._highlight_nav()
        self.set_cursor_busy()
        self.set_title(self._("All devices"), self._("Changes apply to every connected device that supports them"))
        layout = self._clear_page()

        bulk_options = bulkapply.BulkApplyOptions(self.middleman)
        mix_match_msg = self._("Not available for all connected devices")
        self.btn_grps = {}

        def _apply(option):
            try:
                option.apply()
            except Exception as e:
                self._catch_bulk_error(e)
                return
            self.show_status(self._("[] applied to all devices.").replace("[]", option.label.rstrip("*")))
            for device in self.middleman.get_devices():
                self._update_nav_detail(device)

        def _add_card(title, options, create_button):
            if not options:
                return

            # Keeps one button of the set highlighted
            group = QButtonGroup()
            self.btn_grps[title] = group
            buttons = []
            for index, option in enumerate(options):
                button = create_button(index, option)
                button.clicked.connect(lambda *args, o=option: _apply(o))
                group.addButton(button)
                buttons.append(button)

            card = components.Card(title)
            card.add(components.flow(buttons))
            layout.addWidget(card)
            return card

        def _create_pill(index, option):
            button = components.button(option.label, checked=False)
            if option.label.endswith("*"):
                button.setToolTip(mix_match_msg)
            return button

        def _create_swatch(index, option):
            return components.Swatch(option.value, option.label)

        _add_card(self._("Brightness"), bulk_options.brightness, _create_pill)
        effects_card = _add_card(self._("Effects"), bulk_options.effects, _create_pill)
        if effects_card and bulk_options.mix_match:
            effects_card.add(components.label("* " + mix_match_msg, "small"))
        _add_card(self._("Colours"), bulk_options.colours, _create_swatch)

        layout.addStretch()
        self.set_cursor_normal()

    def _catch_bulk_error(self, err):
        """
        A command for all devices failed. Work out which device to name.
        """
        devices = self.middleman.get_devices()

        if isinstance(err, PermissionError):
            for device in devices:
                if device.backend.backend_id == "logitech":
                    return self._catch_command_error(device, err)

        self._catch_command_error(devices[0] if len(devices) == 1 else None, err)

    def show_device_info(self):
        """
        Opens a dialogue box describing the metadata for the device.
        """
        # Alias
        _ = self._

        # Dialog Controls
        dialog = shared.get_ui_widget(self.appdata, "device-info", QDialog)
        tree = dialog.findChild(QTreeWidget, "DeviceTree")
        btn_close = dialog.findChild(QPushButton, "Close")
        btn_test_matrix = dialog.findChild(QPushButton, "TestMatrix")

        # Dialog Button Icons
        if not self.appdata.system_qt_theme:
            btn_test_matrix.setIcon(self.widgets.get_icon_qt("general", "matrix"))
            btn_close.setIcon(self.widgets.get_icon_qt("general", "close"))

        tree.setColumnWidth(0, 250)
        root = tree.invisibleRootItem()

        # Connect signals
        def _close():
            dialog.accept()

        def _populate_tree():
            self.set_cursor_busy()
            root.takeChildren()

            def mkitem(data, value="", icon=None, disabled=False):
                item = QTreeWidgetItem()
                item.setText(0, data)
                if type(value) in [str, int]:
                    item.setText(1, str(value))
                elif type(value) == bool:
                    if value == True:
                        item.setText(1, _("Yes"))
                        item.setIcon(1, QIcon(common.get_icon("general", "success")))
                    else:
                        item.setText(1, _("No"))
                if disabled:
                    item.setDisabled(True)
                if icon:
                    item.setIcon(1 if value != "" else 0, QIcon(icon))
                return item

            backend = device.backend

            hw = mkitem(_("Hardware"))
            hw.addChild(mkitem(_("Name"), device.name))
            hw.addChild(mkitem(_("Backend"), backend.name, os.path.join(self.paths.data_dir, "img", "logo", backend.logo)))
            if device.vid:
                hw.addChild(mkitem("VID:PID", "{0}:{1}".format(device.vid, device.pid)))
            else:
                hw.addChild(mkitem("VID:PID", None))
            hw.addChild(mkitem(_("Form Factor"), device.form_factor["label"], device.form_factor["icon"]))
            hw.addChild(mkitem(_("Serial"), device.serial))
            if device.firmware_version:
                hw.addChild(mkitem(_("Firmware Version"), device.firmware_version))
            if device.keyboard_layout:
                hw.addChild(mkitem(_("Keyboard Layout"), device.keyboard_layout))
            tree.addTopLevelItem(hw)

            # Software Effects
            cfx = mkitem(_("Custom Effects"))
            fx_supported = True if device.matrix else False
            cfx.addChild(mkitem(_("Supported"), fx_supported, disabled=not fx_supported))
            if device.matrix:
                btn_test_matrix.setDisabled(False)
                dimensions = common.get_plural(device.matrix.rows, _("1 row"), _("2 rows").replace("2", str(device.matrix.rows)))
                dimensions += ", " + common.get_plural(device.matrix.cols, _("1 column"), _("2 columns").replace("2", str(device.matrix.cols)))
                cfx.addChild(mkitem(_("Matrix Dimensions"), dimensions, common.get_icon("general", "matrix")))

                if device.monochromatic:
                    cfx.addChild(mkitem(_("Colour Range"), _("256 colours"), common.get_icon("params", "triple")))
                else:
                    cfx.addChild(mkitem(_("Colour Range"), _("16 million colours"), common.get_icon("tray", "ring")))
            tree.addTopLevelItem(cfx)

            # Battery
            if device.battery:
                battery = mkitem(_("Battery"))
                # TODO: Determine battery icon from a new icon class (reusual)
                if device.battery.is_charging:
                    battery.addChild(mkitem(_("Status"), _("Charging (0%)").replace("0", str(device.battery.percentage))))
                else:
                    battery.addChild(mkitem(_("Status"), _("Discharging (0%)").replace("0", str(device.battery.percentage))))
                battery.addChild(mkitem(_("Type"), _("Removable") if device.battery.is_removable else _("Rechargable")))
                tree.addTopLevelItem(battery)

            # DPI
            if device.dpi:
                dpi = mkitem(_("DPI"))
                dpi.addChild(mkitem(_("Current DPI"), f"({device.dpi.x}, {device.dpi.y})"))
                default_stages = []
                for stage in device.dpi.default_stages:
                    dpi_x, dpi_y = stage
                    default_stages.append(dpi_x if dpi_x == dpi_y else f"({dpi_x},{dpi_y})")
                dpi.addChild(mkitem(_("Default Stages"), ", ".join(map(str, default_stages))))

                if device.dpi.user_stages:
                    stages = [value[0] if value[0] == value[1] else f"({value[0]},{value[1]})" for value in device.dpi.user_stages]
                    dpi.addChild(mkitem(_("Custom Stages"), ", ".join(stages)))
                else:
                    dpi.addChild(mkitem(_("Custom Stages"), self._("(Not set)"), disabled=True))
                dpi.addChild(mkitem(_("Supports Sync?"), device.dpi.can_sync, disabled=not device.dpi.can_sync))
                dpi.addChild(mkitem(_("Minimum"), device.dpi.min))
                dpi.addChild(mkitem(_("Maximum"), device.dpi.max))
                tree.addTopLevelItem(dpi)

            def _get_colour_item(option, colours_required):
                item = mkitem(_("Colours"), str(colours_required))
                for index in range(0, colours_required):
                    colour_hex = option.colours[index]
                    item.addChild(mkitem(_("Input 0").replace("0", str(index + 1)), colour_hex, common.generate_colour_bitmap(self.dbg, colour_hex)))
                return item

            # Zones
            zones = mkitem(_("Zones"))
            exclude_expand = []
            for zone in device.zones:
                zone_item = mkitem(zone.label, "", zone.icon)

                for option in zone.options:
                    option_item = mkitem(option.label, "", option.icon)
                    exclude_expand.append(option_item)

                    option_type = "Unknown"
                    if isinstance(option, Backend.EffectOption):
                        option_type = _("Effect")
                    elif isinstance(option, Backend.ToggleOption):
                        option_type = _("Toggle")
                    elif isinstance(option, Backend.SliderOption):
                        option_type = _("Slider")
                    elif isinstance(option, Backend.MultipleChoiceOption):
                        option_type = _("Dropdown")

                    option_item.addChild(mkitem(_("Option ID"), option.uid))
                    option_item.addChild(mkitem(_("Type"), option_type))
                    option_item.addChild(mkitem(_("Active"), option.active))

                    if option.parameters:
                        param_parent = mkitem(_("Parameters"))
                        for param in option.parameters:
                            param_item = mkitem(param.label, "", param.icon)
                            param_item.addChild(mkitem(_("Parameter ID"), param.data))
                            param_item.addChild(mkitem(_("Active"), param.active))
                            if param.colours_required:
                                param_item.addChild(_get_colour_item(option, param.colours_required))
                            param_parent.addChild(param_item)
                        option_item.addChild(param_parent)

                    if isinstance(option, Backend.SliderOption):
                        option_item.addChild(mkitem(_("Current Value"), f"{str(option.value)} {option.suffix}"))
                        option_item.addChild(mkitem(_("Minimum"), option.min))
                        option_item.addChild(mkitem(_("Maximum"), option.max))
                        option_item.addChild(mkitem(_("Interval"), option.step))

                    if option.colours_required:
                        option_item.addChild(_get_colour_item(option, option.colours_required))

                    zone_item.addChild(option_item)
                    zone_item.setExpanded(False)
                zones.addChild(zone_item)

            tree.addTopLevelItem(zones)
            tree.expandAll()
            for item in exclude_expand:
                item.setExpanded(False)

            dialog.setWindowTitle("{0} - {1}".format(_("Device Information"), device.name))
            self.set_cursor_normal()

        def _test_matrix():
            dialog.accept()
            self._test_device_matrix(device)

        device = self.current_device
        btn_close.clicked.connect(_close)
        btn_test_matrix.clicked.connect(_test_matrix)
        dialog.open()
        _populate_tree()

    def _test_device_matrix(self, device):
        """
        Opens a dialogue box to allow the user to test the individual key
        lighting for their device.
        """
        _ = self._

        # Dialog Controls
        self.dialog: QDialog = shared.get_ui_widget(self.appdata, "inspect-matrix", QDialog)
        table = self.dialog.findChild(QTableWidget, "Matrix")
        btn_close = self.dialog.findChild(QPushButton, "Close")
        cur_pos = self.dialog.findChild(QLabel, "CurrentPosition")

        # Dialog Button Icons
        if not self.appdata.system_qt_theme:
            btn_close.setIcon(self.widgets.get_icon_qt("general", "close"))

        def _close_test():
            self.middleman.replay_active_effect(device)

        # Populate table
        for x in range(0, device.matrix.cols):
            table.insertColumn(x)
            header = QTableWidgetItem()
            header.setText(str(x))
            table.setHorizontalHeaderItem(x, header)

        for y in range(0, device.matrix.rows):
            table.insertRow(y)
            header = QTableWidgetItem()
            header.setText(str(y))
            table.setVerticalHeaderItem(y, header)

        def _set_pos():
            indexes = table.selectedIndexes()
            device.matrix.clear()
            for index in indexes:
                device.matrix.set(index.column(), index.row(), 255, 255, 255)
            if len(indexes) == 0:
                cur_pos.setText("")
            elif len(indexes) == 1:
                x = indexes[0].column()
                y = indexes[0].row()
                cur_pos.setText(_("Coordinate: X,Y").replace("X", str(x)).replace("Y", str(y)))
            elif len(indexes) > 1:
                cur_pos.setText(_("Coordinate: (Multiple)"))
            device.matrix.draw()

        # Connect signals and set focus
        btn_close.clicked.connect(self.dialog.accept)
        table.itemSelectionChanged.connect(_set_pos)
        table.setFocus()
        table.setCurrentCell(0, 0)
        self.dialog.adjustSize()
        self.dialog.resize(QSize(self.dialog.width() + 5, self.dialog.height()))
        self.dialog.setWindowTitle(self._("Inspect Matrix") + " - " + device.name)
        self.dialog.finished.connect(_close_test)
        self.dialog.open()


class SpecialControls(shared.TabData):
    """
    Produces Polychromatic-specific controls for features of this software or
    a fancier interface for hardware settings which would be limited when
    implemented at a backend-level.
    """
    def __init__(self, appdata):
        super().__init__(appdata)

    def create_dpi_control(self, device, on_changed=None):
        """
        Creates a sophicated control for setting the DPI X/Y values.

        If a device has fixed requirements, Backend.DeviceItem.DPI shouldn't be used
        and instead be implemented as an MultipleChoiceOption or SliderOption.
        """
        dpi_widget = shared.get_ui_widget(self.appdata, "dpi-control", QWidget)

        grid = dpi_widget.findChild(QTableWidget, "Grid")
        slider_x = dpi_widget.findChild(QSlider, "DPI_X_Slider")
        value_x = dpi_widget.findChild(QLabel, "DPI_X_Value")
        slider_y = dpi_widget.findChild(QSlider, "DPI_Y_Slider")
        value_y = dpi_widget.findChild(QLabel, "DPI_Y_Value")
        slider_lock = dpi_widget.findChild(QToolButton, "LockXY")

        tokens = self.appdata.theme.tokens

        # Button group must be attached to class otherwise GC will destroy it
        self.stage_buttons_group = QButtonGroup()
        self.stage_buttons_group.setExclusive(False)

        if not self.appdata.system_qt_theme:
            slider_lock.setIcon(self.widgets.get_icon_qt("general", "lock"))
            # Button padding is too large for this small button
            slider_lock.setStyleSheet("QToolButton { padding: 8px; }")
            value_x.setStyleSheet("QLabel { padding: 4px 0; }")
            value_y.setStyleSheet("QLabel { padding: 4px 0; }")

        # Set up slider parameters and initial values
        for slider in [slider_x, slider_y]:
            slider.setMinimum(device.dpi.min)
            slider.setMaximum(device.dpi.max)
            slider.setSingleStep(100)
            slider.setPageStep(200)

        slider_x.setValue(device.dpi.x)
        slider_y.setValue(device.dpi.y)
        value_x.setText(str(device.dpi.x))
        value_y.setText(str(device.dpi.y))

        if int(device.dpi.x) == int(device.dpi.y):
            slider_lock.setChecked(True)

        # Update grid when moving sliders
        grid.setStyleSheet("QTableView {{ background-color: {0}; gridline-color: {1}; }}".format(tokens["sunk"], tokens["ctl"]))
        grid_squares = 100
        grid_min_size = 2
        grid_max_size = 66

        for value in range(0, grid_squares):
            grid.insertRow(0)
            grid.insertColumn(0)

        def _center_grid_view():
            horizontal_scroll_bar = grid.horizontalScrollBar()
            vertical_scroll_bar = grid.verticalScrollBar()

            center_x = (horizontal_scroll_bar.maximum() - horizontal_scroll_bar.minimum()) // 2
            center_y = (vertical_scroll_bar.maximum() - vertical_scroll_bar.minimum()) // 2

            horizontal_scroll_bar.setValue(center_x)
            vertical_scroll_bar.setValue(center_y)

        def _refresh_grid_size():
            dpi_x = slider_x.value()
            dpi_y = slider_y.value()
            base_size = 50_000
            grid_width = min(int(base_size / dpi_x), grid_max_size)
            grid_width = max(grid_min_size, grid_width)
            grid_height = min(int(base_size / dpi_y), grid_max_size)
            grid_height = max(grid_min_size, grid_height)

            for pos in range(0, grid_squares):
                grid.setRowHeight(pos, grid_width)
                grid.setColumnWidth(pos, grid_height)

            _center_grid_view()

        # Update controls/label while sliding
        def _update_stage_controls():
            for button in self.stage_buttons_group.buttons():
                button.setChecked(slider_x.value() == slider_y.value() == button.dpi_value)
            on_changed()

        def _slider_x_moved(value):
            value_x.setText(str(value))
            if slider_lock.isChecked():
                slider_y.setValue(value)
            _update_stage_controls()

        def _slider_y_moved(value):
            value_y.setText(str(value))
            if slider_lock.isChecked():
                slider_x.setValue(value)
            _update_stage_controls()

        slider_x.sliderMoved.connect(_slider_x_moved)
        slider_x.valueChanged.connect(_slider_x_moved)
        slider_y.sliderMoved.connect(_slider_y_moved)
        slider_y.valueChanged.connect(_slider_y_moved)

        # Send request once dropped
        def _slider_dropped():
            self.dbg.stdout(f"{device.name}: Setting DPI to {slider_x.value()}, {slider_y.value()}", self.dbg.action, 1)
            try:
                device.dpi.set(slider_x.value(), slider_y.value())
            except Exception as e:
                DevicesTab._catch_command_error(self, device=device, err=e)

            # Sync state with stages buttons
            for button in self.stage_buttons_group.buttons():
                button.setChecked(slider_x.value() == button.dpi_value[0] and slider_y.value() == button.dpi_value[1])
            on_changed()

        # Some mice have a zero Y axis
        if device.name in ["Razer Basilisk Essential"]:
            slider_y.setHidden(True)
            value_y.setHidden(True)
            slider_lock.setHidden(True)

        # TODO: In future, only update after 'mouse drop' or scroll release.
        # Currently it's difficult under stock QSlider. Dragging with mouse only isn't great.
        slider_x.valueChanged.connect(_slider_dropped)
        slider_y.valueChanged.connect(_slider_dropped)
        slider_x.valueChanged.connect(_refresh_grid_size)
        slider_y.valueChanged.connect(_refresh_grid_size)

        # Prepare 'stage' buttons to quickly set default or user-defined stages
        stage_widget = QWidget()
        stage_widget.setLayout(QHBoxLayout())
        stage_widget.layout().setContentsMargins(0, 0, 0, 0)
        stages = device.dpi.default_stages

        # Use custom stages if the user saved them for this device
        # TODO: Should reuse this code
        dpi_file = os.path.join(self.paths.dpi, device.name + ".list")
        if os.path.exists(dpi_file):
            values = []
            with open(dpi_file, "r") as f:
                for line in f.readlines():
                    try:
                        dpi_x, dpi_y = line.split(",")
                        values.append([int(dpi_x), int(dpi_y)])
                    except ValueError:
                        # TODO: Output to stderr
                        pass
            if values:
                stages = values

        def _set_dpi_by_button(button):
            dpi_x, dpi_y = button.dpi_value
            slider_lock.setChecked(dpi_x == dpi_y)
            slider_x.setValue(dpi_x)
            slider_y.setValue(dpi_y)
            button.setChecked(True)
            on_changed()

        def _edit_dpi_stages():
            self.dpi_editor = DPIStageEditor(self.appdata, device)

        for index, value in enumerate(stages):
            dpi_x, dpi_y = value
            button = QPushButton()
            button.setProperty("role", "pill")
            button.setCheckable(True)
            if device.dpi.x == dpi_x and device.dpi.y == dpi_y:
                button.setChecked(True)
            button.setText(str(dpi_x) if dpi_x == dpi_y else f"{dpi_x},{dpi_y}")
            button.dpi_value = value

            stage_widget.layout().addWidget(button)
            self.stage_buttons_group.addButton(button)

        self.stage_buttons_group.buttonClicked.connect(_set_dpi_by_button)

        edit_btn = QPushButton()
        edit_btn.setProperty("role", "pill")
        edit_btn.setText(self._("Edit"))
        edit_btn.setToolTip(self._("Edit DPI Stages"))
        edit_btn.setIcon(self.widgets.get_icon_qt("general", "edit"))
        edit_btn.clicked.connect(_edit_dpi_stages)
        stage_widget.layout().addWidget(edit_btn)
        stage_widget.layout().addStretch()

        _refresh_grid_size()

        return self.widgets.create_row_widget("", [stage_widget, dpi_widget], vertical=True)

    def create_programmable_keys_control(self, path):
        """
        Returns a widget that informs the user that this software does not
        have a key remapping solution right now.
        """
        def _open_input_remapper():
            subprocess.Popen([path])

        button = QPushButton()
        button.setText(self._("Open Input Remapper"))
        button.setProperty("role", "pill")
        button.clicked.connect(_open_input_remapper)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Preferred)

        return self.widgets.create_row_widget("", [button, spacer])

    def create_openrazer_macro_control(self):
        """
        For OpenRazer keyboards, returns a widget that informs the user how to
        use the macro recording feature provided by openrazer-daemon.
        """
        def _open_macro_dialog():
            self.widgets.open_dialog(self.widgets.dialog_generic,
                self._("About Macro Recording"),
                self._("OpenRazer provides a simple on-the-fly macro recording feature.\n\n" + \
                "1. Press FN+[M] to enter macro mode.\n" + \
                "2. Press the macro key to assign to. Only M1-M5 are supported.\n" + \
                "3. Press the keys in sequence to record.\n" + \
                "4. Press FN+[M] to exit macro mode.\n\n" + \
                "Macros remain in memory until the openrazer-daemon process is stopped. The replay speed will be instantaneous, which can be problematic with some software/games."))

        button = QPushButton()
        button.setText(self._("Usage Instructions"))
        button.setProperty("role", "pill")
        button.clicked.connect(_open_macro_dialog)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Preferred)

        return self.widgets.create_row_widget(self._("Macros"), [button, spacer])


class DPIStageEditor(shared.TabData):
    """
    A dialog to edit the DPI stages and save them for quick access or to sync to the hardware buttons.
    """
    def __init__(self, appdata, device=Backend.DeviceItem):
        super().__init__(appdata)
        self.dialog = shared.get_ui_widget(self.appdata, "custom-dpi", q_toplevel=QDialog)
        self.device = device

        # TODO: Refactor later into new class/object
        self.dpi_file = os.path.join(appdata.paths.dpi, device.name + ".list")
        custom_enabled = os.path.exists(self.dpi_file)

        # Labels
        self.device_name = self.dialog.findChild(QLabel, "DeviceName")
        self.device_range = self.dialog.findChild(QLabel, "DeviceDPIRange")
        self.device_icon = self.dialog.findChild(QLabel, "DeviceIcon")
        self.sync_possible = self.dialog.findChild(QLabel, "SyncPossible")
        self.sync_impossible = self.dialog.findChild(QLabel, "SyncImpossible")

        # Input
        self.stages_enabled = self.dialog.findChild(QCheckBox, "StagesEnabled")
        self.stages_table = self.dialog.findChild(QTableWidget, "StagesTable")

        # Buttons
        self.btn_sync = self.dialog.findChild(QPushButton, "SyncNow")
        self.btn_stage_add = self.dialog.findChild(QPushButton, "StageAdd")
        self.btn_stage_del = self.dialog.findChild(QPushButton, "StageDel")
        self.dialog_buttons = self.dialog.findChild(QDialogButtonBox, "buttonBox")
        self.btn_save = self.dialog_buttons.button(QDialogButtonBox.StandardButton.Save)

        # Set icons for controls
        if not self.appdata.system_qt_theme:
            self.btn_sync.setIcon(self.widgets.get_icon_qt("general", "refresh"))
            self.btn_stage_add.setIcon(self.widgets.get_icon_qt("general", "new"))
            self.btn_stage_del.setIcon(self.widgets.get_icon_qt("general", "minus"))

        # Set up UI
        self.device_name.setText(device.name)
        self.device_range.setText(self.appdata._("Up to 123 DPI").replace("123", str(device.dpi.max)))
        shared.set_pixmap_for_label(self.device_icon, shared.get_real_device_image(device.real_image), 48)
        self.toggle_custom_setting(custom_enabled)
        self.sync_possible.setVisible(device.dpi.can_sync == True)
        self.sync_impossible.setVisible(device.dpi.can_sync == False)
        self.btn_sync.setEnabled(device.dpi.can_sync == True)

        # Set up events
        self.stages_enabled.clicked.connect(self.toggle_custom_setting)
        self.btn_sync.clicked.connect(self.sync_now)
        self.btn_save.clicked.connect(self.save_changes)
        self.btn_stage_add.clicked.connect(self.stage_add)
        self.btn_stage_del.clicked.connect(self.stage_del)

        if os.path.exists(self.dpi_file):
            self.load_from_file()

        self.dialog.open()

    def toggle_custom_setting(self, enabled):
        """
        Update the UI when enabling/disabling custom DPI stages. When disabling, default values will be restored.
        """
        self.stages_enabled.setChecked(enabled)
        for widget in [self.stages_table, self.btn_stage_add, self.btn_stage_del]:
            widget.setEnabled(enabled)

        if not enabled:
            self._update_dpi_table(self.device.dpi.default_stages)

    def _update_dpi_table(self, values=[]):
        """
        Replace the data in the table with the specified values.
        """
        while self.stages_table.columnCount() > 0:
            self.stages_table.removeColumn(0)

        for item in values:
            value_x = item[0]
            value_y = item[1]
            last_column = self.stages_table.columnCount()
            self.stages_table.insertColumn(last_column)

            cell = self.stages_table.item(0, last_column)
            if not cell:
                cell = QTableWidgetItem()
                self.stages_table.setItem(0, last_column, cell)
            if value_x == value_y:
                cell.setText(str(value_x))
            else:
                cell.setText(f"{value_x},{value_y}")

    def load_from_file(self):
        """
        Load saved DPI data from disk.
        """
        # TODO: Should reuse this code
        values = []
        with open(self.dpi_file, "r") as f:
            for line in f.readlines():
                try:
                    dpi_x, dpi_y = line.split(",")
                    values.append([int(dpi_x), int(dpi_y)])
                except ValueError:
                    # TODO: Output to stderr
                    pass
        self._update_dpi_table(values)

    def stage_add(self):
        """
        Add another stage to the end of the list.
        """
        self.stages_table.insertColumn(self.stages_table.columnCount())
        self.stages_table.setCurrentCell(0, self.stages_table.columnCount() - 1)

    def stage_del(self):
        """
        Remove the last stage from the end of the list.
        """
        column = self.stages_table.currentColumn()
        if column == -1:
            self.stages_table.removeColumn(self.stages_table.columnCount() - 1)
        else:
            self.stages_table.removeColumn(self.stages_table.currentColumn())

        self.stages_table.setCurrentCell(0, self.stages_table.currentColumn())

    def parse_dpi(self):
        """
        Return a list of valid DPI values from user input. Unless there is a validation error, which will raise ValueError.

        The list will be in the list format expected by DeviceItem.DPI.sync():
        [ [1800,1800], [6500, 4800], [...] ]
        """
        values = []
        for col in range(0, self.stages_table.columnCount()):
            cell = self.stages_table.item(0, col)
            if not cell:
                continue
            data = cell.text()
            if len(data) == 0:
                continue
            data = data.split(",")
            try:
                if len(data) == 1:
                    values.append([int(data[0]), int(data[0])])
                elif len(data) == 2:
                    values.append([int(data[0]), int(data[1])])
            except ValueError:
                # TODO: Show dialog pop up -or- mark invalid cells before sync clicked?
                # ... setting 'sync_possible' label would be overwritten later after successful sync.
                pass

        return sorted(values, key=lambda item: int(item[0]))

    def sync_now(self):
        """
        Sync the current DPI values displayed to the hardware.
        """
        dpi_stages = self.parse_dpi()

        if not dpi_stages:
            # Restore to defaults
            self.toggle_custom_setting(False)
            dpi_stages = self.parse_dpi()

        self.device.dpi.sync(dpi_stages)
        self.sync_possible.setText(self._("DPI stages were successfully synchronised to the hardware."))

    def save_changes(self):
        """
        Save the custom values, save to disk then close the dialog.
        """
        values = self.parse_dpi()

        if self.stages_enabled.isChecked():
            with open(self.dpi_file, "w") as f:
                for value in self.parse_dpi():
                    dpi_x, dpi_y = value
                    f.write(f"{dpi_x},{dpi_y}\n")

        if not self.stages_enabled.isChecked() and os.path.exists(self.dpi_file) or not values:
            os.remove(self.dpi_file)

        self.appdata.tab_devices.open_device(self.device)

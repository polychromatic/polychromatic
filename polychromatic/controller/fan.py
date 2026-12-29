# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
This module controls the 'Fan' tab of the Controller GUI.

The tab is a client of the privileged Polychromatic Fan daemon
(``polychromatic-fan.service``) over its Unix socket. It presents hardware
status, performance modes, fan policies (manual and battery-level bands),
thermal failsafe state and the Battery Health Optimizer without blocking the
Qt event loop.
"""

import copy
import queue
import threading
import time
from collections import deque

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                             QDialogButtonBox, QFrame, QGroupBox, QHBoxLayout,
                             QLabel, QPushButton, QSizePolicy, QSlider,
                             QSpinBox, QVBoxLayout, QWidget)

from .. import common
from ..fan_control import client as fan_client
from ..fan_control.state import (MAX_CURVE_POINTS, MAX_CURVE_TEMP,
                                 MIN_CURVE_POINTS, MIN_CURVE_TEMP,
                                 normalize_rpm)
from . import shared

# Fixed battery bands required by the fan control feature.
DEFAULT_BAND_RANGES = ((81, 100), (61, 80), (41, 60), (21, 40), (0, 20))
MAX_BATTERY_BANDS = 5
MIN_BHO_PERCENT = 50
MAX_BHO_PERCENT = 80


def _curve_limits(min_rpm, max_rpm):
    try:
        minimum = max(0, int(min_rpm or 0))
        maximum = max(minimum, int(max_rpm or 0))
    except (TypeError, ValueError):
        minimum, maximum = 2200, 5000
    if maximum == 0:
        maximum = 65535
    return minimum, maximum


def default_curve(min_rpm, max_rpm):
    """Return a safe three-point curve for the active model."""
    minimum, maximum = _curve_limits(min_rpm, max_rpm)
    middle = normalize_rpm((minimum + maximum) // 2, minimum, maximum)
    return [
        {"temp_c": 40, "rpm": minimum},
        {"temp_c": 65, "rpm": middle},
        {"temp_c": 85, "rpm": maximum},
    ]


def validate_curve_points(points, min_rpm, max_rpm):
    """Validate and normalize a fan curve, mirroring daemon rules."""
    if not isinstance(points, list):
        raise ValueError("Fan curve points must be a list.")
    if not MIN_CURVE_POINTS <= len(points) <= MAX_CURVE_POINTS:
        raise ValueError(
            "A fan curve needs between {0} and {1} points.".format(
                MIN_CURVE_POINTS, MAX_CURVE_POINTS
            )
        )
    minimum, maximum = _curve_limits(min_rpm, max_rpm)
    normalized = []
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("Each fan curve point must be an object.")
        temp_c = point.get("temp_c")
        rpm = point.get("rpm")
        if type(temp_c) is not int or not MIN_CURVE_TEMP <= temp_c <= MAX_CURVE_TEMP:
            raise ValueError(
                "Temperatures must be whole numbers between {0} and {1} °C.".format(
                    MIN_CURVE_TEMP, MAX_CURVE_TEMP
                )
            )
        if type(rpm) is not int or not 0 <= rpm <= 65535:
            raise ValueError("Fan speeds must be whole numbers between 0 and 65535 RPM.")
        rpm = normalize_rpm(rpm, minimum, maximum)
        if normalized:
            previous = normalized[-1]
            if temp_c <= previous["temp_c"]:
                raise ValueError("Temperatures must be strictly increasing.")
            if rpm < previous["rpm"]:
                raise ValueError(
                    "Fan speed must not decrease as temperature rises."
                )
        normalized.append({"temp_c": temp_c, "rpm": rpm})
    return normalized


def curve_summary(points):
    if not points:
        return "(no points)"
    parts = [
        "{0}°C → {1:,} RPM".format(x.get("temp_c"), int(x.get("rpm", 0)))
        for x in points
    ]
    if len(parts) > 4:
        parts = parts[:2] + ["…"] + parts[-1:]
    return ", ".join(parts)


def describe_fan_policy(fan):
    if not isinstance(fan, dict):
        return "Automatic (EC)"
    mode = fan.get("mode")
    if mode == "manual":
        try:
            rpm = int(fan.get("rpm", 0))
        except (TypeError, ValueError):
            rpm = 0
        return "Manual {0:,} RPM".format(rpm)
    if mode == "curve":
        points = fan.get("points") or []
        if not points:
            return "Temperature curve"
        return "Curve ({0})".format(curve_summary(points))
    return "Automatic (EC)"


class FanWorker(QThread):
    """Background JSON-lines socket client for the fan control daemon."""

    telemetry_received = pyqtSignal(dict)
    status_received = pyqtSignal(dict)
    connection_changed = pyqtSignal(bool, str)
    command_finished = pyqtSignal(str, bool, str)

    RECONNECT_DELAY = 2.0
    READ_TIMEOUT = 0.25

    def __init__(self, socket_path=None, parent=None):
        super().__init__(parent)
        self.socket_path = socket_path or fan_client.DEFAULT_SOCKET
        self._commands = queue.Queue()
        self._stop_event = threading.Event()
        self._reconnect_requested = threading.Event()
        self._client = None
        self._connected = False
        self._wait_before_connect = False

    def submit(self, cmd, fields=None):
        self._commands.put((cmd, fields))

    def request_reconnect(self):
        self._reconnect_requested.set()

    def stop(self):
        self._stop_event.set()
        self._reconnect_requested.set()

    # ---- Worker internals ---------------------------------------------

    def _emit_connection(self, connected, message):
        self.connection_changed.emit(bool(connected), message or "")

    def _fail_pending(self, message):
        while True:
            try:
                cmd, _fields = self._commands.get_nowait()
            except queue.Empty:
                return
            if cmd:
                self.command_finished.emit(cmd, False, message)

    def _disconnect(self, message):
        client = self._client
        self._client = None
        self._connected = False
        if client is not None:
            client.close()
        self._wait_before_connect = True
        self._emit_connection(False, message)
        self._fail_pending(message)

    def _dispatch(self, message):
        if not isinstance(message, dict):
            return
        event = message.get("event")
        data = message.get("data")
        if event == "telemetry" and isinstance(data, dict):
            self.telemetry_received.emit(data)
        elif event == "state_changed" and isinstance(data, dict):
            self.status_received.emit(data)

    def _drain_client_events(self):
        if self._client is None:
            return
        while self._client.events:
            self._dispatch(self._client.events.popleft())

    def _execute(self, cmd, fields):
        if self._client is None:
            self.command_finished.emit(cmd, False, "fan control daemon is disconnected")
            return
        try:
            data = self._client.request(cmd, fields)
        except fan_client.FanDaemonUnavailable as error:
            self._drain_client_events()
            self.command_finished.emit(cmd, False, str(error))
            self._disconnect(str(error))
            return
        except fan_client.FanClientError as error:
            self._drain_client_events()
            self.command_finished.emit(cmd, False, str(error))
            return
        self._drain_client_events()
        if isinstance(data, dict):
            self.status_received.emit(data)
        self.command_finished.emit(cmd, True, "")

    def _connect(self):
        client = fan_client.FanClient(self.socket_path, timeout=1.5)
        try:
            client.connect()
            client.subscribe()
            status = client.get_status()
        except fan_client.FanClientError as error:
            client.close()
            return None, str(error)
        self._client = client
        self._connected = True
        self._wait_before_connect = False
        self._emit_connection(True, "")
        if isinstance(status, dict):
            self.status_received.emit(status)
        self._drain_client_events()
        return client, ""

    def run(self):
        while not self._stop_event.is_set():
            if self._reconnect_requested.is_set():
                self._reconnect_requested.clear()
                if self._client is not None:
                    self._client.close()
                    self._client = None
                    self._connected = False
                self._wait_before_connect = False

            if not self._connected:
                if self._wait_before_connect:
                    deadline = time.monotonic() + self.RECONNECT_DELAY
                    while (
                        not self._stop_event.is_set()
                        and not self._reconnect_requested.is_set()
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._stop_event.wait(min(0.1, remaining))
                    if self._stop_event.is_set():
                        break
                    self._wait_before_connect = False
                client, error = self._connect()
                if client is None:
                    self._emit_connection(False, error)
                    self._wait_before_connect = True
                continue

            try:
                cmd, fields = self._commands.get_nowait()
            except queue.Empty:
                try:
                    message = self._client.read_message(timeout=self.READ_TIMEOUT)
                except fan_client.FanTimeout:
                    continue
                except fan_client.FanClientError as error:
                    self._disconnect(str(error))
                    continue
                self._dispatch(message)
                continue

            if cmd is None:
                continue
            self._execute(cmd, fields)

        if self._client is not None:
            self._client.close()
            self._client = None
        self._connected = False


class CurveEditorDialog(QDialog):
    """Modal editor for a single fan temperature curve."""

    def __init__(self, parent, title, points, min_rpm, max_rpm, widgets):
        super().__init__(parent)
        self.widgets = widgets
        self._ = widgets.appdata._
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(560, 430)
        self._min_rpm, self._max_rpm = _curve_limits(min_rpm, max_rpm)
        self._result = []
        self._rows = []
        self._building = False

        try:
            initial = validate_curve_points(points, self._min_rpm, self._max_rpm)
        except ValueError:
            initial = default_curve(self._min_rpm, self._max_rpm)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        intro = QLabel(self._(
            "Choose 2 to 8 points. Temperatures must be between 30 and 100 °C "
            "and increase from top to bottom. Fan speed must not decrease as "
            "temperature rises."
        ))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.rows_container = QWidget()
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(4)
        layout.addWidget(self.rows_container)

        add_row = QHBoxLayout()
        self.add_button = QPushButton(self._("Add Point"))
        self.add_button.clicked.connect(self._add_point)
        add_row.addWidget(self.add_button)
        add_row.addStretch()
        layout.addLayout(add_row)

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        layout.addStretch()

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel
        )
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(self._("Apply Curve"))
        self.widgets.set_dialog_buttons_icons(self.buttons)
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self._rebuild_rows(initial)

    def _set_error(self, message):
        has_error = bool(message)
        self.error_label.setText(message or "")
        self.error_label.setVisible(has_error)
        self.ok_button.setEnabled(not has_error)

    def _collect_raw(self):
        points = []
        for row in self._rows:
            points.append({
                "temp_c": int(row["temp"].value()),
                "rpm": int(row["rpm"].value()),
            })
        return points

    def _validate(self):
        if self._building:
            return None
        try:
            points = validate_curve_points(
                self._collect_raw(), self._min_rpm, self._max_rpm
            )
        except ValueError as error:
            self._set_error(str(error))
            return None
        self._set_error("")
        return points

    def _rebuild_rows(self, points):
        self._building = True
        for row in self._rows:
            self.rows_layout.removeWidget(row["widget"])
            row["widget"].setParent(None)
            row["widget"].deleteLater()
        self._rows = []

        for index, point in enumerate(points):
            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 2, 0, 2)
            row_layout.setSpacing(8)

            label = QLabel(self._("Point {0}").format(index + 1))
            label.setMinimumWidth(70)
            row_layout.addWidget(label)

            temp_spin = QSpinBox()
            temp_spin.setRange(MIN_CURVE_TEMP, MAX_CURVE_TEMP)
            temp_spin.setSingleStep(1)
            temp_spin.setSuffix(" °C")
            temp_spin.setMinimumWidth(100)
            temp_spin.setValue(
                max(MIN_CURVE_TEMP, min(MAX_CURVE_TEMP, int(point["temp_c"])))
            )
            row_layout.addWidget(temp_spin)

            rpm_spin = QSpinBox()
            rpm_spin.setRange(self._min_rpm, self._max_rpm)
            rpm_spin.setSingleStep(100)
            rpm_spin.setSuffix(" RPM")
            rpm_spin.setMinimumWidth(130)
            rpm_spin.setValue(
                max(self._min_rpm, min(self._max_rpm, int(point["rpm"])))
            )
            row_layout.addWidget(rpm_spin)

            remove_button = QPushButton(self._("Remove"))
            remove_button.setIcon(self.widgets.get_icon_qt("general", "delete"))
            remove_button.clicked.connect(
                lambda _checked=False, idx=index: self._remove_row(idx)
            )
            row_layout.addWidget(remove_button)
            row_layout.addStretch()

            self.rows_layout.addWidget(row_widget)
            row = {
                "widget": row_widget,
                "temp": temp_spin,
                "rpm": rpm_spin,
            }
            self._rows.append(row)
            temp_spin.valueChanged.connect(lambda _value: self._validate())
            rpm_spin.valueChanged.connect(lambda _value: self._validate())

        self._building = False
        self.add_button.setEnabled(len(self._rows) < MAX_CURVE_POINTS)
        self._validate()

    def _add_point(self):
        points = self._validate()
        if points is None:
            self._set_error(self._(
                "Fix the existing curve points before adding another point."
            ))
            return
        if len(points) >= MAX_CURVE_POINTS:
            return
        last = points[-1]
        if last["temp_c"] < MAX_CURVE_TEMP:
            new_temp = min(MAX_CURVE_TEMP, last["temp_c"] + 10)
            new_rpm = normalize_rpm(
                min(self._max_rpm, last["rpm"] + 400),
                self._min_rpm,
                self._max_rpm,
            )
            if new_rpm < last["rpm"]:
                new_rpm = last["rpm"]
            points.append({"temp_c": new_temp, "rpm": new_rpm})
        else:
            best_index = None
            best_gap = 0
            for index in range(len(points) - 1):
                gap = points[index + 1]["temp_c"] - points[index]["temp_c"]
                if gap > best_gap:
                    best_gap = gap
                    best_index = index
            if best_index is None or best_gap < 2:
                self._set_error(self._(
                    "No room remains to add another temperature point."
                ))
                return
            left = points[best_index]
            right = points[best_index + 1]
            midpoint_temp = (left["temp_c"] + right["temp_c"]) // 2
            midpoint_rpm = normalize_rpm(
                (left["rpm"] + right["rpm"]) // 2,
                self._min_rpm,
                self._max_rpm,
            )
            midpoint_rpm = max(left["rpm"], min(right["rpm"], midpoint_rpm))
            points.insert(
                best_index + 1,
                {"temp_c": midpoint_temp, "rpm": midpoint_rpm},
            )
        self._rebuild_rows(points)

    def _remove_row(self, index):
        if len(self._rows) <= MIN_CURVE_POINTS:
            self._set_error(self._(
                "A fan curve needs at least {0} points."
            ).format(MIN_CURVE_POINTS))
            return
        if not 0 <= index < len(self._rows):
            return
        raw = self._collect_raw()
        del raw[index]
        try:
            points = validate_curve_points(raw, self._min_rpm, self._max_rpm)
        except ValueError:
            self._set_error(self._(
                "Fix the remaining curve points before removing this point."
            ))
            return
        self._rebuild_rows(points)

    def _accept(self):
        points = self._validate()
        if points is None:
            return
        self._result = points
        self.accept()

    def points(self):
        return copy.deepcopy(self._result)


class FanTab(shared.TabData):
    """Fan control tab: hardware status, performance, fans and battery health."""

    def __init__(self, appdata):
        super().__init__(appdata)
        self.feature = "fan"
        self.tab_title = self._("Fan")
        self.Contents = self.main_window.findChild(QWidget, "FanContents")

        self._worker = None
        self._connected = False
        self._status = {}
        self._shutting_down = False
        self._updating_controls = False

        self._fan_dirty = False
        self._fan_pending = False
        self._fan_curve_points = []
        self._battery_dirty = False
        self._battery_pending = deque()
        self._bho_dirty = False
        self._bho_pending = False

        self._band_controls = []
        self._build_ui()

        qapp = QApplication.instance()
        if qapp is not None:
            qapp.aboutToQuit.connect(self._shutdown_worker)

    # ---- Construction helpers -----------------------------------------

    def _help_label(self, text):
        label = QLabel(text)
        label.setWordWrap(True)
        label.setContentsMargins(16, 4, 16, 6)
        return label

    def _make_group(self, title):
        group = QGroupBox(title)
        layout = QVBoxLayout(group)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(2)
        return group, layout

    def _make_row(self, label_text, controls, vertical=False):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(16, 4, 16, 4)
        layout.setSpacing(8)
        label = QLabel(label_text)
        label.setMinimumWidth(160)
        label.setMaximumWidth(160)
        label.setAlignment(Qt.AlignmentFlag.AlignTop)
        label.setWordWrap(True)
        layout.addWidget(label)

        if vertical:
            inner = QVBoxLayout()
            inner.setContentsMargins(0, 0, 0, 0)
            inner.setSpacing(4)
            for widget in controls:
                inner.addWidget(widget)
            container = QWidget()
            container.setLayout(inner)
            layout.addWidget(container, 1)
        else:
            for widget in controls:
                layout.addWidget(widget)
            layout.addStretch()
        return row

    def _make_banner(self, object_name, style):
        label = QLabel()
        label.setObjectName(object_name)
        label.setWordWrap(True)
        label.setVisible(False)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if not self.appdata.system_qt_theme:
            label.setStyleSheet(style)
        else:
            font = label.font()
            font.setBold(True)
            label.setFont(font)
        return label

    def _build_ui(self):
        layout = self.Contents.layout()
        shared.clear_layout(layout)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.loading_page = self._build_loading_page()
        self.unavailable_page = self._build_unavailable_page()
        self.content_page = self._build_content_page()
        layout.addWidget(self.loading_page)
        layout.addWidget(self.unavailable_page)
        layout.addWidget(self.content_page)
        self._show_page(self.loading_page)

    def _build_loading_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 30, 30, 30)
        layout.addStretch()
        label = QLabel(self._("Connecting to the Fan Control daemon…"))
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setFont(QFont("Play", 13))
        layout.addWidget(label)
        layout.addStretch()
        return page

    def _build_unavailable_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 30, 40, 30)
        layout.setSpacing(10)
        layout.addStretch()

        icon_label = QLabel()
        icon = self.widgets.get_icon_qt("general", "fan")
        if not icon.isNull():
            icon_label.setPixmap(icon.pixmap(96, 96))
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon_label)

        title = QLabel(self._("Fan Control daemon is not running"))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setFont(QFont("Play", 15))
        layout.addWidget(title)

        subtitle = QLabel(self._(
            "The Polychromatic Fan background service controls Razer Blade "
            "fans, performance modes and battery health. It is not currently "
            "reachable."
        ))
        subtitle.setWordWrap(True)
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(subtitle)

        instructions = QLabel(self._(
            "Enable and start the service:\n"
            "    sudo systemctl enable --now polychromatic-fan.service\n\n"
            "Your user must be a member of the openrazer or polychromatic-fan "
            "group, then sign in again.\n\n"
            "For development without hardware, start it in mock mode:\n"
            "    POLYCHROMATIC_FAN_MOCK=1 polychromatic-fan-daemon"
        ))
        instructions.setWordWrap(True)
        instructions.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        instructions.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(instructions)

        self.unavailable_detail = QLabel()
        self.unavailable_detail.setWordWrap(True)
        self.unavailable_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.unavailable_detail.setVisible(False)
        layout.addWidget(self.unavailable_detail)

        button_row = QHBoxLayout()
        button_row.addStretch()
        self.retry_button = QPushButton(self._("Retry Connection"))
        self.retry_button.setIcon(self.widgets.get_icon_qt("general", "refresh"))
        self.retry_button.clicked.connect(self._retry_connection)
        button_row.addWidget(self.retry_button)
        button_row.addStretch()
        layout.addLayout(button_row)
        layout.addStretch()
        return page

    def _build_content_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(10)

        # -- Live status card
        self.status_card = QFrame()
        self.status_card.setObjectName("FanStatusCard")
        card_layout = QHBoxLayout(self.status_card)
        card_layout.setContentsMargins(16, 12, 16, 12)
        card_layout.setSpacing(14)
        if not self.appdata.system_qt_theme:
            self.status_card.setStyleSheet(
                "#FanStatusCard { background-color: #000; border: 1px solid #2D2D2D; }\n"
                "#FanTitle { color: lime; font-size: 17px; }\n"
                "#FanChip { background-color: #1a1a1a; border: 1px solid #2D2D2D; "
                "padding: 4px 9px; color: #D6D6D6; }\n"
                "#FanActive { color: #bdbdbd; }"
            )

        card_icon = QLabel()
        icon = self.widgets.get_icon_qt("general", "fan")
        if not icon.isNull():
            card_icon.setPixmap(icon.pixmap(64, 64))
        card_icon.setAlignment(Qt.AlignmentFlag.AlignTop)
        card_layout.addWidget(card_icon)

        card_text = QVBoxLayout()
        card_text.setContentsMargins(0, 0, 0, 0)
        card_text.setSpacing(4)
        self.status_title = QLabel(self._("Fan Control"))
        self.status_title.setObjectName("FanTitle")
        if self.appdata.system_qt_theme:
            self.status_title.setFont(QFont("Play", 15, QFont.Weight.Bold))
        card_text.addWidget(self.status_title)

        self.status_subtitle = QLabel()
        self.status_subtitle.setWordWrap(True)
        card_text.addWidget(self.status_subtitle)

        chips = QHBoxLayout()
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(8)
        self.cpu_chip = QLabel(self._("CPU —"))
        self.gpu_chip = QLabel(self._("GPU —"))
        self.fan_chip = QLabel(self._("Fans —"))
        self.power_chip = QLabel(self._("Power —"))
        for chip in (self.cpu_chip, self.gpu_chip, self.fan_chip, self.power_chip):
            chip.setObjectName("FanChip")
            chips.addWidget(chip)
        chips.addStretch()
        card_text.addLayout(chips)

        self.active_policy_label = QLabel(self._("Active fan policy: —"))
        self.active_policy_label.setObjectName("FanActive")
        self.active_policy_label.setWordWrap(True)
        card_text.addWidget(self.active_policy_label)
        card_layout.addLayout(card_text, 1)
        layout.addWidget(self.status_card)

        warning_style = (
            "#FanWarningBanner { background-color: #4a3a00; color: #ffd966; "
            "border: 1px solid #806600; padding: 8px; }"
        )
        error_style = (
            "#FanErrorBanner { background-color: #4a0000; color: #ffb3b3; "
            "border: 1px solid #803333; padding: 8px; }"
        )
        self.override_banner = self._make_banner(
            "FanWarningBanner", warning_style
        )
        self.hardware_banner = self._make_banner(
            "FanWarningBanner", warning_style
        )
        self.error_banner = self._make_banner("FanErrorBanner", error_style)
        layout.addWidget(self.override_banner)
        layout.addWidget(self.hardware_banner)
        layout.addWidget(self.error_banner)

        layout.addWidget(self._build_performance_group())
        layout.addWidget(self._build_fan_group())
        layout.addWidget(self._build_battery_group())
        layout.addWidget(self._build_bho_group())
        layout.addStretch()
        return page

    def _build_performance_group(self):
        group, layout = self._make_group(self._("Performance Mode"))
        self.perf_group = group
        layout.addWidget(self._help_label(self._(
            "Choose the laptop's power profile. Boost levels apply in Custom "
            "mode; Silent pins both CPU and GPU boost to Low. Boost (overclock) "
            "is available on supported CPU configurations only."
        )))

        self.perf_mode_combo = QComboBox()
        for label, value in (
            (self._("Balanced"), "balanced"),
            (self._("Gaming"), "gaming"),
            (self._("Silent"), "silent"),
            (self._("Custom"), "custom"),
        ):
            self.perf_mode_combo.addItem(label, value)

        self.cpu_boost_combo = QComboBox()
        self.gpu_boost_combo = QComboBox()
        self.cpu_boost_combo.setMinimumWidth(140)
        self.gpu_boost_combo.setMinimumWidth(140)

        layout.addWidget(self._make_row(self._("Mode"), [self.perf_mode_combo]))
        layout.addWidget(self._make_row(self._("CPU Boost"), [self.cpu_boost_combo]))
        layout.addWidget(self._make_row(self._("GPU Boost"), [self.gpu_boost_combo]))

        self._perf_note = QLabel()
        self._perf_note.setWordWrap(True)
        self._perf_note.setContentsMargins(16, 0, 16, 4)
        layout.addWidget(self._perf_note)

        self.perf_mode_combo.currentIndexChanged.connect(
            self._on_perf_mode_changed
        )
        self.cpu_boost_combo.currentIndexChanged.connect(
            self._on_cpu_boost_changed
        )
        self.gpu_boost_combo.currentIndexChanged.connect(
            self._on_gpu_boost_changed
        )
        return group

    def _build_fan_group(self):
        group, layout = self._make_group(self._("Fan (Plugged In / Manual)"))
        self.fan_group = group
        layout.addWidget(self._help_label(self._(
            "This fan policy is used on AC power and whenever battery-level "
            "profiles are disabled. Thermal protection always overrides "
            "software fan control."
        )))

        self.fan_mode_combo = QComboBox()
        for label, value in (
            (self._("Automatic (EC)"), "auto"),
            (self._("Manual RPM"), "manual"),
            (self._("Temperature Curve"), "curve"),
        ):
            self.fan_mode_combo.addItem(label, value)

        self.fan_rpm_slider = QSlider(Qt.Orientation.Horizontal)
        self.fan_rpm_slider.setMinimumWidth(180)
        self.fan_rpm_slider.setMaximumWidth(300)
        self.fan_rpm_slider.setSingleStep(100)
        self.fan_rpm_slider.setPageStep(500)
        self.fan_rpm_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.fan_rpm_spin = QSpinBox()
        self.fan_rpm_spin.setSingleStep(100)
        self.fan_rpm_spin.setSuffix(" RPM")
        self.fan_rpm_spin.setMinimumWidth(120)

        self.fan_manual_row = self._make_row(
            self._("Speed"), [self.fan_rpm_slider, self.fan_rpm_spin]
        )
        self.fan_curve_label = QLabel()
        self.fan_curve_label.setWordWrap(True)
        self.fan_curve_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.fan_curve_button = QPushButton(self._("Edit Curve…"))
        self.fan_curve_button.clicked.connect(self._edit_fan_curve)
        self.fan_curve_row = self._make_row(
            self._("Curve"), [self.fan_curve_label, self.fan_curve_button]
        )

        self.fan_apply_button = QPushButton(self._("Apply Fan"))
        self.fan_apply_button.setIcon(self.widgets.get_icon_qt("general", "ok"))
        self.fan_apply_button.clicked.connect(self._apply_fan)

        layout.addWidget(self._make_row(self._("Fan Mode"), [self.fan_mode_combo]))
        layout.addWidget(self.fan_manual_row)
        layout.addWidget(self.fan_curve_row)
        layout.addWidget(self._make_row("", [self.fan_apply_button]))

        self.fan_mode_combo.currentIndexChanged.connect(
            self._on_fan_mode_changed
        )
        self.fan_rpm_slider.valueChanged.connect(self._on_fan_slider_changed)
        self.fan_rpm_spin.valueChanged.connect(self._on_fan_rpm_changed)
        self._update_fan_visibility()
        return group

    def _build_battery_group(self):
        group, layout = self._make_group(self._("Battery-Level Fan Profiles"))
        self.battery_group = group
        layout.addWidget(self._help_label(self._(
            "While running on battery power, use this fan policy for each "
            "fixed battery band. These bands are ignored on AC power. The "
            "thermal failsafe always overrides software fan control."
        )))

        self.battery_enabled_check = QCheckBox(self._(
            "Use battery-level fan profiles while on battery"
        ))
        self.battery_enabled_check.stateChanged.connect(
            self._on_battery_enabled_changed
        )
        enabled_row = self._make_row("", [self.battery_enabled_check])
        layout.addWidget(enabled_row)

        self.battery_current_label = QLabel()
        self.battery_current_label.setWordWrap(True)
        self.battery_current_label.setContentsMargins(32, 0, 16, 6)
        layout.addWidget(self.battery_current_label)

        self.battery_bands_widget = QWidget()
        bands_layout = QVBoxLayout(self.battery_bands_widget)
        bands_layout.setContentsMargins(0, 0, 0, 0)
        bands_layout.setSpacing(2)

        for index, (minimum, maximum) in enumerate(DEFAULT_BAND_RANGES):
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(16, 4, 16, 4)
            row_layout.setSpacing(8)

            range_label = QLabel("{0}–{1}%".format(minimum, maximum))
            range_label.setMinimumWidth(160)
            range_label.setMaximumWidth(160)
            row_layout.addWidget(range_label)

            mode_combo = QComboBox()
            for label, value in (
                (self._("Automatic (EC)"), "auto"),
                (self._("Manual RPM"), "manual"),
                (self._("Temperature Curve"), "curve"),
            ):
                mode_combo.addItem(label, value)
            mode_combo.setMinimumWidth(160)
            row_layout.addWidget(mode_combo)

            rpm_spin = QSpinBox()
            rpm_spin.setSingleStep(100)
            rpm_spin.setSuffix(" RPM")
            rpm_spin.setMinimumWidth(120)
            row_layout.addWidget(rpm_spin)

            curve_label = QLabel()
            curve_label.setWordWrap(True)
            curve_label.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
            )
            row_layout.addWidget(curve_label, 1)

            curve_button = QPushButton(self._("Edit Curve…"))
            row_layout.addWidget(curve_button)

            bands_layout.addWidget(row)

            control = {
                "min_percent": minimum,
                "max_percent": maximum,
                "mode": mode_combo,
                "rpm": rpm_spin,
                "curve_label": curve_label,
                "curve_button": curve_button,
                "curve_points": [],
                "row": row,
            }
            self._band_controls.append(control)

            mode_combo.currentIndexChanged.connect(
                lambda _index, idx=index: self._on_band_mode_changed(idx)
            )
            rpm_spin.valueChanged.connect(
                lambda _value, idx=index: self._on_band_edited(idx)
            )
            curve_button.clicked.connect(
                lambda _checked=False, idx=index: self._edit_band_curve(idx)
            )

        layout.addWidget(self.battery_bands_widget)

        self.battery_save_button = QPushButton(self._("Save Battery Profiles"))
        self.battery_save_button.setIcon(
            self.widgets.get_icon_qt("general", "save")
        )
        self.battery_save_button.clicked.connect(self._save_battery_profiles)
        layout.addWidget(self._make_row("", [self.battery_save_button]))
        return group

    def _build_bho_group(self):
        group, layout = self._make_group(self._("Battery Health Optimizer"))
        self.bho_group = group
        layout.addWidget(self._help_label(self._(
            "Limit charging to preserve battery health on supported Razer "
            "Blade models. The charge limit is configurable between 50% and 80%."
        )))

        self.bho_check = QCheckBox(self._("Enable Battery Health Optimizer"))
        self.bho_threshold_spin = QSpinBox()
        self.bho_threshold_spin.setRange(MIN_BHO_PERCENT, MAX_BHO_PERCENT)
        self.bho_threshold_spin.setSingleStep(5)
        self.bho_threshold_spin.setSuffix(" %")
        self.bho_threshold_spin.setMinimumWidth(110)
        self.bho_apply_button = QPushButton(self._("Apply"))
        self.bho_apply_button.setIcon(self.widgets.get_icon_qt("general", "ok"))
        self.bho_apply_button.clicked.connect(self._apply_bho)

        layout.addWidget(self._make_row("", [self.bho_check]))
        layout.addWidget(self._make_row(
            self._("Charge Limit"), [self.bho_threshold_spin]
        ))
        layout.addWidget(self._make_row("", [self.bho_apply_button]))

        self.bho_check.stateChanged.connect(self._on_bho_edited)
        self.bho_threshold_spin.valueChanged.connect(self._on_bho_edited)
        return group

    # ---- Pages / worker lifecycle --------------------------------------

    def _show_page(self, page):
        for widget in (
            self.loading_page,
            self.unavailable_page,
            self.content_page,
        ):
            widget.setVisible(widget is page)

    def set_tab(self):
        self.set_title(self.tab_title)
        if self._worker is None and not self._shutting_down:
            self._start_worker()
        elif self._connected:
            self._worker.submit("get_status")

    def _start_worker(self):
        self._worker = FanWorker(parent=self.main_window)
        self._worker.telemetry_received.connect(self._on_telemetry)
        self._worker.status_received.connect(self._on_status)
        self._worker.connection_changed.connect(self._on_connection_changed)
        self._worker.command_finished.connect(self._on_command_finished)
        self._worker.start()

    def _shutdown_worker(self):
        self._shutting_down = True
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.stop()
            worker.wait(3000)

    def _retry_connection(self):
        if self._worker is None:
            return
        self._show_page(self.loading_page)
        self._worker.request_reconnect()

    # ---- Worker callbacks ----------------------------------------------

    def _on_connection_changed(self, connected, error):
        if self._shutting_down:
            return
        self._connected = bool(connected)
        if connected:
            if self.content_page.isHidden():
                self._show_page(self.loading_page)
            return
        self.unavailable_detail.setText(
            self._("Details: {0}").format(error) if error else ""
        )
        self.unavailable_detail.setVisible(bool(error))
        self._show_page(self.unavailable_page)

    def _on_status(self, status):
        if self._shutting_down or not isinstance(status, dict):
            return
        # A fresh connection always reloads daemon state and discards stale
        # unsaved drafts.
        force = self.content_page.isHidden()
        if force:
            self._clear_pending_state()
        self._connected = True
        self._apply_full_status(status, force=force)

    def _clear_pending_state(self):
        self._fan_dirty = False
        self._fan_pending = False
        self._battery_dirty = False
        self._battery_pending.clear()
        self._bho_dirty = False
        self._bho_pending = False
        self._clear_error()

    def _on_telemetry(self, telemetry):
        if self._shutting_down or not isinstance(telemetry, dict):
            return
        if not self._status:
            return
        self._status.update(telemetry)
        self._render_live(self._status)

    def _on_command_finished(self, cmd, ok, error):
        if self._shutting_down:
            return
        if cmd == "get_status":
            if not ok:
                self._show_error(error)
            return
        if cmd == "set_fan":
            self._fan_pending = False
            if ok:
                self._fan_dirty = False
                self._clear_error()
                self._load_fan_controls(self._status)
            else:
                self._show_error(error)
                self._update_action_buttons()
        elif cmd == "set_battery_profiles":
            kind = self._battery_pending.popleft() if self._battery_pending else "enabled"
            if ok:
                self._clear_error()
                if kind == "profiles":
                    self._battery_dirty = False
                    self._load_battery_controls(self._status)
                else:
                    self._load_battery_enabled(self._status)
            else:
                self._show_error(error)
                if kind == "enabled":
                    self._load_battery_enabled(self._status)
                self._update_action_buttons()
        elif cmd == "set_bho":
            self._bho_pending = False
            if ok:
                self._bho_dirty = False
                self._clear_error()
                self._load_bho_controls(self._status)
            else:
                self._show_error(error)
                self._update_action_buttons()
        elif cmd == "set_perf_mode":
            if ok:
                self._clear_error()
            else:
                self._show_error(error)
                self._load_perf_controls(self._status)
        else:
            if not ok:
                self._show_error(error)

    # ---- Rendering status ----------------------------------------------

    def _apply_full_status(self, status, force=False):
        if not isinstance(status, dict):
            return
        if force:
            self._fan_dirty = False
            self._battery_dirty = False
            self._bho_dirty = False
        self._status = dict(status)
        self._render_live(self._status)
        self._load_perf_controls(self._status)
        self._load_fan_controls(self._status, force=force)
        self._load_battery_controls(self._status, force=force)
        self._load_bho_controls(self._status, force=force)
        if self._connected:
            self._show_page(self.content_page)

    def _set_banner(self, label, text):
        label.setText(text or "")
        label.setVisible(bool(text))

    def _render_live(self, status):
        device_present = bool(status.get("device_present"))
        model = status.get("model") or self._("Fan Control")
        daemon_version = status.get("daemon_version", "")

        self.status_title.setText(model)
        subtitle_parts = []
        if daemon_version:
            subtitle_parts.append(self._(
                "Polychromatic Fan daemon v{0}"
            ).format(daemon_version))
        if status.get("mock"):
            subtitle_parts.append(self._("Simulated hardware"))
        if device_present and not status.get("verified", True):
            subtitle_parts.append(self._("Unverified device PID — conservative limits"))
        if device_present:
            if status.get("hardware_state_applied", True):
                subtitle_parts.append(self._("Hardware control active"))
            else:
                subtitle_parts.append(self._("Hardware control not active"))
        self.status_subtitle.setText(" · ".join(subtitle_parts))

        cpu = status.get("cpu_temp_c")
        if cpu is None:
            self.cpu_chip.setText(self._("CPU —"))
        else:
            self.cpu_chip.setText("CPU  {0:.1f} °C".format(float(cpu)))

        gpu = status.get("gpu_temp_c")
        if gpu is None:
            self.gpu_chip.setText(self._("GPU —"))
        else:
            suffix = self._(" (asleep)") if status.get("gpu_asleep") else ""
            self.gpu_chip.setText(
                "GPU  {0:.1f} °C{1}".format(float(gpu), suffix)
            )

        rpm_values = status.get("fan_rpm") or []
        if not rpm_values:
            self.fan_chip.setText(self._("Fans —"))
        elif len(rpm_values) == 1:
            self.fan_chip.setText("Fan  {0:,} RPM".format(int(rpm_values[0])))
        else:
            self.fan_chip.setText(
                "Fans  {0:,} / {1:,} RPM".format(
                    int(rpm_values[0]), int(rpm_values[1])
                )
            )

        on_ac = status.get("on_ac")
        percent = status.get("battery_percent")
        battery_status = status.get("battery_status")
        if on_ac is True:
            self.power_chip.setText(self._("AC power"))
        elif on_ac is False:
            text = "Battery {0}%".format(percent) if percent is not None else self._("Battery")
            if battery_status:
                text += " ({0})".format(battery_status)
            self.power_chip.setText(text)
        elif percent is not None:
            self.power_chip.setText("Battery {0}%".format(percent))
        else:
            self.power_chip.setText(self._("Power source unknown"))

        source = status.get("active_fan_source") or {"type": "manual"}
        active_fan = status.get("active_fan") or {"mode": "auto"}
        if isinstance(source, dict) and source.get("type") == "battery_band":
            source_text = self._("Battery {0}–{1}%").format(
                source.get("min_percent"), source.get("max_percent")
            )
        else:
            source_text = self._("Plugged in / default")
        policy_text = "{0}: {1} → {2}".format(
            self._("Active fan policy"), source_text,
            describe_fan_policy(active_fan),
        )
        target = status.get("fan_target_rpm")
        if target is not None:
            policy_text += " · " + self._("target {0:,} RPM").format(int(target))
        self.active_policy_label.setText(policy_text)

        # Thermal protection banner
        if status.get("thermal_override_active"):
            reason = status.get("thermal_override_reason")
            max_rpm = status.get("fan_rpm_max") or 0
            if reason == "sensor_unavailable":
                text = self._(
                    "Thermal protection active: forcing {0:,} RPM until a "
                    "fresh CPU temperature reading is available."
                ).format(int(max_rpm))
            elif reason == "temperature":
                text = self._(
                    "Thermal protection active: CPU/GPU temperature limit "
                    "reached, forcing {0:,} RPM."
                ).format(int(max_rpm))
            else:
                text = self._(
                    "Thermal protection active: forcing {0:,} RPM."
                ).format(int(max_rpm))
            self._set_banner(self.override_banner, text)
        else:
            self._set_banner(self.override_banner, "")

        # Hardware availability / applied warning
        if not device_present:
            self._set_banner(
                self.hardware_banner,
                self._(
                    "No supported Razer Blade laptop detected. The daemon "
                    "retries hardware discovery automatically."
                ),
            )
        elif not status.get("hardware_state_applied", True):
            self._set_banner(
                self.hardware_banner,
                self._(
                    "Hardware control is not active. The daemon is retrying; "
                    "the EC's automatic fan behaviour may be in use."
                ),
            )
        else:
            self._set_banner(self.hardware_banner, "")

        self._render_battery_current(status)

    def _render_battery_current(self, status):
        enabled = status.get("battery_profiles_enabled", True)
        on_ac = status.get("on_ac")
        percent = status.get("battery_percent")
        if not enabled:
            text = self._(
                "Battery-level profiles are disabled; the Plugged-in / Manual "
                "fan setting is used."
            )
        elif on_ac is True:
            text = self._(
                "On AC power: battery-level profiles are paused and the "
                "Plugged-in / Manual fan setting is used."
            )
        elif on_ac is False:
            if percent is None:
                text = self._(
                    "On battery power: waiting for the battery level; using the "
                    "Plugged-in / Manual fan setting."
                )
            else:
                band = None
                for item in status.get("battery_profiles", []):
                    if item.get("min_percent", 0) <= percent <= item.get("max_percent", -1):
                        band = item
                        break
                if band is not None:
                    text = self._(
                        "On battery at {0}%: band {1}–{2}% applies ({3})."
                    ).format(
                        percent, band.get("min_percent"), band.get("max_percent"),
                        describe_fan_policy(band.get("fan")),
                    )
                else:
                    text = self._(
                        "On battery at {0}%: no matching band, using the "
                        "Plugged-in / Manual fan setting."
                    ).format(percent)
        else:
            text = self._(
                "Power source unknown: using the Plugged-in / Manual fan "
                "setting."
            )
        self.battery_current_label.setText(text)

    def _show_error(self, message):
        self._set_banner(
            self.error_banner,
            self._("Could not apply change: {0}").format(message),
        )

    def _clear_error(self):
        self._set_banner(self.error_banner, "")

    # ---- Control loading -----------------------------------------------

    def _default_rpm(self, status):
        minimum, maximum = _curve_limits(
            status.get("fan_rpm_min"), status.get("fan_rpm_max")
        )
        return normalize_rpm((minimum + maximum) // 2, minimum, maximum)

    def _set_combo_data(self, combo, value):
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _configure_rpm_range(self, slider, spin, status):
        minimum, maximum = _curve_limits(
            status.get("fan_rpm_min"), status.get("fan_rpm_max")
        )
        if slider is not None:
            slider.setRange(minimum, maximum)
            slider.setTickInterval(max(100, (maximum - minimum) // 5))
        spin.setRange(minimum, maximum)
        return minimum, maximum

    def _load_perf_controls(self, status):
        if not status:
            return
        device_present = bool(status.get("device_present"))
        has_oc = bool(status.get("has_cpu_boost_oc"))
        perf_mode = status.get("perf_mode", "balanced")
        cpu_boost = status.get("cpu_boost", "medium")
        gpu_boost = status.get("gpu_boost", "medium")

        self._updating_controls = True
        try:
            self.perf_group.setEnabled(device_present)
            self._set_combo_data(self.perf_mode_combo, perf_mode)

            boost_labels = (
                ("low", self._("Low")),
                ("medium", self._("Medium")),
                ("high", self._("High")),
            )
            self.cpu_boost_combo.clear()
            for value, label in boost_labels:
                self.cpu_boost_combo.addItem(label, value)
            if has_oc:
                self.cpu_boost_combo.addItem(self._("Boost (Overclock)"), "boost")
            self.gpu_boost_combo.clear()
            for value, label in boost_labels:
                self.gpu_boost_combo.addItem(label, value)

            if perf_mode == "silent":
                self._set_combo_data(self.cpu_boost_combo, "low")
                self._set_combo_data(self.gpu_boost_combo, "low")
                self.cpu_boost_combo.setEnabled(False)
                self.gpu_boost_combo.setEnabled(False)
                note = self._(
                    "Silent mode pins CPU and GPU boost to Low and uses the "
                    "EC's automatic fan control."
                )
            elif perf_mode == "custom":
                if cpu_boost == "boost" and not has_oc:
                    cpu_boost = "high"
                self._set_combo_data(self.cpu_boost_combo, cpu_boost)
                if gpu_boost == "boost":
                    gpu_boost = "high"
                self._set_combo_data(self.gpu_boost_combo, gpu_boost)
                self.cpu_boost_combo.setEnabled(device_present)
                self.gpu_boost_combo.setEnabled(device_present)
                note = self._(
                    "Custom mode applies the selected CPU and GPU boost levels."
                )
            else:
                if cpu_boost == "boost" and not has_oc:
                    cpu_boost = "high"
                self._set_combo_data(self.cpu_boost_combo, cpu_boost)
                self._set_combo_data(self.gpu_boost_combo, gpu_boost)
                self.cpu_boost_combo.setEnabled(False)
                self.gpu_boost_combo.setEnabled(False)
                note = self._(
                    "Boost levels are applied when Custom mode is selected."
                )
            self._perf_note.setText(note)
        finally:
            self._updating_controls = False

    def _load_fan_controls(self, status, force=False):
        if not status:
            return
        device_present = bool(status.get("device_present"))
        self._updating_controls = True
        try:
            self.fan_group.setEnabled(device_present)
            self._configure_rpm_range(
                self.fan_rpm_slider, self.fan_rpm_spin, status
            )
            if force or not self._fan_dirty:
                fan = status.get("fan") or {"mode": "auto"}
                mode = fan.get("mode", "auto")
                self._set_combo_data(self.fan_mode_combo, mode)
                if mode == "manual":
                    rpm = fan.get("rpm", self._default_rpm(status))
                    self.fan_rpm_spin.setValue(int(rpm))
                    self.fan_rpm_slider.setValue(int(rpm))
                else:
                    default_rpm = self._default_rpm(status)
                    self.fan_rpm_spin.setValue(default_rpm)
                    self.fan_rpm_slider.setValue(default_rpm)
                if mode == "curve":
                    self._fan_curve_points = copy.deepcopy(
                        fan.get("points") or status.get("fan_curve") or []
                    )
                else:
                    saved_curve = status.get("fan_curve") or []
                    if saved_curve:
                        self._fan_curve_points = copy.deepcopy(saved_curve)
                    elif not self._fan_curve_points:
                        self._fan_curve_points = default_curve(
                            status.get("fan_rpm_min"),
                            status.get("fan_rpm_max"),
                        )
                if mode == "curve" and not self._fan_curve_points:
                    self._fan_curve_points = default_curve(
                        status.get("fan_rpm_min"),
                        status.get("fan_rpm_max"),
                    )
            self._render_curve_label(
                self.fan_curve_label, self._fan_curve_points
            )
            self._update_fan_visibility()
        finally:
            self._updating_controls = False
        self._update_action_buttons()

    def _load_battery_enabled(self, status):
        if not status:
            return
        self._updating_controls = True
        try:
            self.battery_enabled_check.setChecked(
                bool(status.get("battery_profiles_enabled", True))
            )
        finally:
            self._updating_controls = False

    def _load_battery_controls(self, status, force=False):
        if not status:
            return
        device_present = bool(status.get("device_present"))
        self._updating_controls = True
        try:
            self.battery_group.setEnabled(device_present)
            if force or "enabled" not in self._battery_pending:
                self.battery_enabled_check.setChecked(
                    bool(status.get("battery_profiles_enabled", True))
                )
            profiles = status.get("battery_profiles") or []
            by_range = {
                (band.get("min_percent"), band.get("max_percent")): band
                for band in profiles
                if isinstance(band, dict)
            }
            for control in self._band_controls:
                self._configure_rpm_range(
                    None, control["rpm"], status
                )
                key = (control["min_percent"], control["max_percent"])
                band = by_range.get(key)
                if force or not self._battery_dirty:
                    if band is None:
                        fan = {"mode": "auto"}
                    else:
                        fan = band.get("fan") or {"mode": "auto"}
                    mode = fan.get("mode", "auto")
                    self._set_combo_data(control["mode"], mode)
                    if mode == "manual":
                        rpm = int(fan.get("rpm", self._default_rpm(status)))
                        control["rpm"].setValue(rpm)
                    else:
                        control["rpm"].setValue(self._default_rpm(status))
                    if mode == "curve":
                        control["curve_points"] = copy.deepcopy(
                            fan.get("points") or []
                        )
                    elif force or not control["curve_points"]:
                        control["curve_points"] = default_curve(
                            status.get("fan_rpm_min"),
                            status.get("fan_rpm_max"),
                        )
                    if mode == "curve" and not control["curve_points"]:
                        control["curve_points"] = default_curve(
                            status.get("fan_rpm_min"),
                            status.get("fan_rpm_max"),
                        )
                self._render_curve_label(
                    control["curve_label"], control["curve_points"]
                )
                self._update_band_visibility(control)
        finally:
            self._updating_controls = False
        self._update_action_buttons()

    def _load_bho_controls(self, status, force=False):
        if not status:
            return
        has_bho = bool(status.get("has_bho"))
        self.bho_group.setVisible(has_bho)
        if not has_bho:
            return
        device_present = bool(status.get("device_present"))
        self._updating_controls = True
        try:
            self.bho_group.setEnabled(device_present)
            if force or not self._bho_dirty:
                self.bho_check.setChecked(bool(status.get("bho_enabled")))
                try:
                    threshold = int(status.get("bho_threshold", 80))
                except (TypeError, ValueError):
                    threshold = 80
                threshold = max(
                    MIN_BHO_PERCENT, min(MAX_BHO_PERCENT, threshold)
                )
                self.bho_threshold_spin.setValue(threshold)
        finally:
            self._updating_controls = False
        self._update_action_buttons()

    def _update_action_buttons(self):
        status = self._status or {}
        device_present = bool(status.get("device_present"))
        self.fan_apply_button.setEnabled(
            device_present and not self._fan_pending
        )
        self.battery_save_button.setEnabled(
            device_present and "profiles" not in self._battery_pending
        )
        self.bho_apply_button.setEnabled(
            device_present and not self._bho_pending
        )

    # ---- Fan controls ---------------------------------------------------

    def _render_curve_label(self, label, points):
        try:
            normalized = validate_curve_points(
                points,
                (self._status or {}).get("fan_rpm_min"),
                (self._status or {}).get("fan_rpm_max"),
            )
            text = curve_summary(normalized)
        except ValueError:
            text = curve_summary(points) if points else self._("No curve points")
        label.setText(text)
        label.setToolTip(text)

    def _update_fan_visibility(self):
        mode = self.fan_mode_combo.currentData()
        self.fan_manual_row.setVisible(mode == "manual")
        self.fan_curve_row.setVisible(mode == "curve")

    def _update_band_visibility(self, control):
        mode = control["mode"].currentData()
        control["rpm"].setVisible(mode == "manual")
        control["curve_label"].setVisible(mode == "curve")
        control["curve_button"].setVisible(mode == "curve")

    def _on_perf_mode_changed(self, _index):
        if self._updating_controls:
            return
        mode = self.perf_mode_combo.currentData()
        if mode not in ("balanced", "gaming", "silent", "custom"):
            return
        self._worker.submit("set_perf_mode", {"perf_mode": mode})
        # Immediately reflect disabled/enabled boost semantics while waiting
        # for the daemon's status response.
        if mode == "silent":
            self.cpu_boost_combo.setEnabled(False)
            self.gpu_boost_combo.setEnabled(False)
        elif mode == "custom":
            self.cpu_boost_combo.setEnabled(True)
            self.gpu_boost_combo.setEnabled(True)

    def _send_custom_boost(self):
        if self._updating_controls:
            return
        mode = self.perf_mode_combo.currentData()
        if mode != "custom":
            return
        cpu_boost = self.cpu_boost_combo.currentData()
        gpu_boost = self.gpu_boost_combo.currentData()
        fields = {"perf_mode": "custom", "gpu_boost": gpu_boost}
        if cpu_boost is not None:
            fields["cpu_boost"] = cpu_boost
        self._worker.submit("set_perf_mode", fields)

    def _on_cpu_boost_changed(self, _index):
        self._send_custom_boost()

    def _on_gpu_boost_changed(self, _index):
        self._send_custom_boost()

    def _on_fan_mode_changed(self, _index):
        if self._updating_controls:
            return
        mode = self.fan_mode_combo.currentData()
        if mode == "curve" and not self._fan_curve_points:
            status = self._status or {}
            self._fan_curve_points = default_curve(
                status.get("fan_rpm_min"), status.get("fan_rpm_max")
            )
        self._fan_dirty = True
        self._render_curve_label(self.fan_curve_label, self._fan_curve_points)
        self._update_fan_visibility()

    def _on_fan_slider_changed(self, value):
        if self._updating_controls:
            return
        self._updating_controls = True
        try:
            self.fan_rpm_spin.setValue(int(value))
        finally:
            self._updating_controls = False
        self._fan_dirty = True

    def _on_fan_rpm_changed(self, value):
        if self._updating_controls:
            return
        self._updating_controls = True
        try:
            self.fan_rpm_slider.setValue(int(value))
        finally:
            self._updating_controls = False
        self._fan_dirty = True

    def _edit_fan_curve(self):
        status = self._status or {}
        dialog = CurveEditorDialog(
            self.main_window,
            self._("Edit Fan Curve"),
            self._fan_curve_points,
            status.get("fan_rpm_min"),
            status.get("fan_rpm_max"),
            self.widgets,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._fan_curve_points = dialog.points()
            self._fan_dirty = True
            self._render_curve_label(
                self.fan_curve_label, self._fan_curve_points
            )
            self._update_fan_visibility()

    def _apply_fan(self):
        if self._worker is None or self._fan_pending:
            return
        status = self._status or {}
        mode = self.fan_mode_combo.currentData()
        try:
            if mode == "auto":
                fan = {"mode": "auto"}
            elif mode == "manual":
                fan = {"mode": "manual", "rpm": int(self.fan_rpm_spin.value())}
            elif mode == "curve":
                fan = {
                    "mode": "curve",
                    "points": validate_curve_points(
                        self._fan_curve_points,
                        status.get("fan_rpm_min"),
                        status.get("fan_rpm_max"),
                    ),
                }
            else:
                return
        except ValueError as error:
            self._show_error(str(error))
            return
        self._fan_pending = True
        self._update_action_buttons()
        self._worker.submit("set_fan", fan)

    # ---- Battery profile controls --------------------------------------

    def _band_control_for(self, index):
        if 0 <= index < len(self._band_controls):
            return self._band_controls[index]
        return None

    def _on_battery_enabled_changed(self, _state):
        if self._updating_controls or self._worker is None:
            return
        enabled = self.battery_enabled_check.isChecked()
        self._battery_pending.append("enabled")
        self._worker.submit("set_battery_profiles", {"enabled": enabled})

    def _default_band_rpm(self, control):
        status = self._status or {}
        minimum, maximum = _curve_limits(
            status.get("fan_rpm_min"), status.get("fan_rpm_max")
        )
        return normalize_rpm(
            (minimum + maximum) // 2, minimum, maximum
        )

    def _on_band_mode_changed(self, index):
        if self._updating_controls:
            return
        control = self._band_control_for(index)
        if control is None:
            return
        mode = control["mode"].currentData()
        status = self._status or {}
        if mode == "curve" and not control["curve_points"]:
            control["curve_points"] = default_curve(
                status.get("fan_rpm_min"), status.get("fan_rpm_max")
            )
        if mode == "manual":
            minimum, maximum = _curve_limits(
                status.get("fan_rpm_min"), status.get("fan_rpm_max")
            )
            if not minimum <= control["rpm"].value() <= maximum:
                control["rpm"].setValue(self._default_band_rpm(control))
        self._render_curve_label(
            control["curve_label"], control["curve_points"]
        )
        self._update_band_visibility(control)
        self._battery_dirty = True

    def _on_band_edited(self, index):
        if self._updating_controls:
            return
        control = self._band_control_for(index)
        if control is not None:
            self._battery_dirty = True

    def _edit_band_curve(self, index):
        if self._updating_controls:
            return
        control = self._band_control_for(index)
        if control is None:
            return
        status = self._status or {}
        if not control["curve_points"]:
            control["curve_points"] = default_curve(
                status.get("fan_rpm_min"), status.get("fan_rpm_max")
            )
        dialog = CurveEditorDialog(
            self.main_window,
            self._("Edit Curve for {0}–{1}%").format(
                control["min_percent"], control["max_percent"]
            ),
            control["curve_points"],
            status.get("fan_rpm_min"),
            status.get("fan_rpm_max"),
            self.widgets,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            control["curve_points"] = dialog.points()
            self._battery_dirty = True
            self._render_curve_label(
                control["curve_label"], control["curve_points"]
            )
            self._update_band_visibility(control)

    def _collect_battery_profiles(self):
        if len(self._band_controls) != MAX_BATTERY_BANDS:
            raise ValueError("Expected five fixed battery bands.")
        status = self._status or {}
        profiles = []
        for control in self._band_controls:
            mode = control["mode"].currentData()
            label = "{0}–{1}%".format(
                control["min_percent"], control["max_percent"]
            )
            if mode == "auto":
                fan = {"mode": "auto"}
            elif mode == "manual":
                fan = {"mode": "manual", "rpm": int(control["rpm"].value())}
            elif mode == "curve":
                try:
                    points = validate_curve_points(
                        control["curve_points"],
                        status.get("fan_rpm_min"),
                        status.get("fan_rpm_max"),
                    )
                except ValueError as error:
                    raise ValueError(
                        "Battery band {0}: {1}".format(label, error)
                    ) from error
                fan = {"mode": "curve", "points": points}
            else:
                raise ValueError("Invalid fan mode for battery band {0}.".format(label))
            profiles.append({
                "min_percent": control["min_percent"],
                "max_percent": control["max_percent"],
                "fan": fan,
            })
        return profiles

    def _save_battery_profiles(self):
        if self._worker is None or "profiles" in self._battery_pending:
            return
        try:
            profiles = self._collect_battery_profiles()
        except ValueError as error:
            self._show_error(str(error))
            return
        self._battery_pending.append("profiles")
        self._update_action_buttons()
        self._worker.submit("set_battery_profiles", {"profiles": profiles})

    # ---- Battery Health Optimizer controls -----------------------------

    def _on_bho_edited(self, _value):
        if self._updating_controls:
            return
        self._bho_dirty = True

    def _apply_bho(self):
        if self._worker is None or self._bho_pending:
            return
        status = self._status or {}
        if not status.get("has_bho"):
            return
        self._bho_pending = True
        self._update_action_buttons()
        self._worker.submit("set_bho", {
            "enabled": bool(self.bho_check.isChecked()),
            "threshold": int(self.bho_threshold_spin.value()),
        })

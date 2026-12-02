# Polychromatic is licensed under the GPLv3.
"""
Widgets that make up the Controller interface. Their appearance is defined in
data/qt/style.qss by the "role" property. Custom painted widgets take their
colours from the application palette, so they follow the theme.
"""

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap
from PyQt6.QtWidgets import (QAbstractButton, QFrame, QHBoxLayout, QLabel,
                             QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from ..qt.flowlayout import FlowLayout


def label(text, role="", wrap=True):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setWordWrap(wrap)
    if role:
        widget.setProperty("role", role)
    return widget


def button(text, role="pill", on_click=None, checked=None, focus_key=""):
    """
    Returns a button. Passing "checked" makes it a toggle showing a selection.

    focus_key identifies the button, so keyboard focus can be returned to it
    after the page is rebuilt.
    """
    widget = QPushButton(text.replace("&", "&&"))
    widget.setAutoDefault(False)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setProperty("role", role)
    if checked is not None:
        widget.setCheckable(True)
        widget.setChecked(checked)
    if focus_key:
        widget.setProperty("focusKey", focus_key)
    if on_click:
        widget.clicked.connect(lambda *args: on_click())
    return widget


def flow(widgets):
    """
    Lays widgets out horizontally, wrapping onto new lines.
    """
    container = QWidget()
    layout = FlowLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    for widget in widgets:
        layout.addWidget(widget)
    return container


def row(widgets, stretch=True):
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    for widget in widgets:
        layout.addWidget(widget)
    if stretch:
        layout.addStretch()
    return container


def dot_icon(colour, border):
    """
    A small circle of colour, to show on a button.
    """
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(border), 2))
    painter.setBrush(QColor(colour))
    painter.drawEllipse(QRectF(2, 2, 28, 28))
    painter.end()

    # A checkable button must show the same colour whether selected or not
    icon = QIcon()
    for state in [QIcon.State.Off, QIcon.State.On]:
        icon.addPixmap(pixmap, QIcon.Mode.Normal, state)
    return icon


class Card(QFrame):
    """
    A rounded surface with an optional heading. Add content to "body".
    """
    def __init__(self, title="", role="card"):
        super().__init__()
        self.setProperty("role", role)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(22, 20, 22, 22)
        self.body.setSpacing(12)
        if title:
            self.body.addWidget(label(title, "heading"))

    def add(self, widget):
        self.body.addWidget(widget)
        return widget


class NavButton(QPushButton):
    """
    A sidebar entry with a name and an optional line of detail.
    """
    TEXT_WIDTH = 190

    def __init__(self, name, detail=""):
        super().__init__()
        self.setProperty("role", "nav")
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(name)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 7, 12, 7)
        layout.setSpacing(1)

        self._name = name
        name_label = label(name, "name", False)
        name_label.setText(self.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, self.TEXT_WIDTH))
        self._detail_label = label(detail, "small", False)

        for widget in [name_label, self._detail_label]:
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            layout.addWidget(widget)

        self.set_detail(detail)

    def set_detail(self, detail):
        self._detail_label.setText(detail)
        self._detail_label.setVisible(bool(detail))
        self.setAccessibleName("{0}, {1}".format(self._name, detail) if detail else self._name)
        self.updateGeometry()

    def sizeHint(self):
        return self.layout().sizeHint().expandedTo(QSize(0, 40))

    def minimumSizeHint(self):
        return self.sizeHint()


class Swatch(QAbstractButton):
    """
    A circular colour choice. The outer ring shows selection and keyboard focus.
    """
    def __init__(self, colour, name, checked=False, on_click=None, focus_key=""):
        super().__init__()
        self.colour = colour
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(34, 34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("{0} ({1})".format(name, colour.upper()))
        self.setAccessibleName(name)
        if focus_key:
            self.setProperty("focusKey", focus_key)
        if on_click:
            self.clicked.connect(lambda *args: on_click())

    def sizeHint(self):
        return QSize(34, 34)

    def paintEvent(self, event):
        palette = self.palette()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        painter.setPen(QPen(palette.color(QPalette.ColorRole.Mid), 1))
        painter.setBrush(QColor(self.colour))
        painter.drawEllipse(QRectF(5, 5, 24, 24))

        ring = None
        if self.hasFocus():
            ring = palette.color(QPalette.ColorRole.WindowText)
        elif self.isChecked():
            ring = palette.color(QPalette.ColorRole.Highlight)

        if ring:
            painter.setPen(QPen(ring, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(1.5, 1.5, 31, 31))

        painter.end()

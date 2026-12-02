# Polychromatic is licensed under the GPLv3.
"""
Widgets that make up the Controller interface. Their appearance is defined in
data/qt/style.qss by the "role" property. Custom painted widgets take their
colours from the application palette, so they follow the theme.
"""

from PyQt6.QtCore import QEasingCurve, QRectF, QSize, Qt, QVariantAnimation
from PyQt6.QtGui import (QColor, QIcon, QPainter, QPainterPath, QPalette, QPen,
                         QPixmap)
from PyQt6.QtWidgets import (QAbstractButton, QFrame, QHBoxLayout, QLabel,
                             QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from ..qt.flowlayout import FlowLayout
from . import motion

# The device bodies in previews stay dark in both themes, so colours stand out
BODY_COLOUR = "#14213A"
DETAIL_COLOUR = "#26375A"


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


class DevicePreview(QWidget):
    """
    A generic drawing of a device, lit with its current colours.
    """
    def __init__(self, form_factor_id, colours, level=1.0, previous=None):
        """
        previous is the (colours, level) shown before, so the preview blends
        from that to the new lighting.
        """
        super().__init__()
        self.form_factor_id = form_factor_id
        self.colours = []
        self.level = 1.0
        self._from = ([], 1.0)
        self._to = ([], 1.0)

        self._animation = QVariantAnimation(self)
        self._animation.setDuration(motion.DURATION)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.valueChanged.connect(self._blend)

        if previous:
            self.set_lighting(*previous, animate=False)
        self.set_lighting(colours, level, animate=bool(previous))
        self.setMinimumSize(220, 190)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAccessibleName("Lighting preview")

    def sizeHint(self):
        return QSize(320, 220)

    def set_lighting(self, colours, level, animate=True):
        """
        colours is a list of one or more "#RRGGBB" strings, level is 0 to 1.
        The change is blended from what is shown now, even part way through
        an earlier change.
        """
        colours = list(colours) or ["#808080"]
        target = ([colours[i % len(colours)] for i in range(3)], max(0.0, min(1.0, level)))

        self._animation.stop()
        if not animate or not motion.is_enabled() or not self.colours:
            self.colours, self.level = target
            self.update()
            return

        self._from = (list(self.colours), self.level)
        self._to = target
        self._animation.start()

    def _blend(self, amount):
        amount = float(amount)
        self.colours = [motion.mix_hex(start, end, amount) for start, end in zip(self._from[0], self._to[0])]
        self.level = motion.mix(self._from[1], self._to[1], amount)
        self.update()

    def _light(self, index):
        colour = QColor(self.colours[index])
        # Stay faintly visible when off, to show where the lights are
        colour.setAlphaF(0.08 if self.level == 0 else 0.35 + 0.65 * self.level)
        return colour

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self.form_factor_id == "keyboard":
            size, draw = (380, 150), self._draw_keyboard
        elif self.form_factor_id == "mouse":
            size, draw = (150, 215), self._draw_mouse
        else:
            size, draw = (200, 200), self._draw_other

        scale = min(self.width() / size[0], self.height() / size[1], 1.2)
        painter.translate((self.width() - size[0] * scale) / 2, (self.height() - size[1] * scale) / 2)
        painter.scale(scale, scale)
        draw(painter)
        painter.end()

    def _outline(self, painter, fill=BODY_COLOUR):
        painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Mid), 1.5))
        painter.setBrush(QColor(fill))

    def _draw_mouse(self, painter):
        self._outline(painter)
        painter.drawRoundedRect(QRectF(15, 5, 120, 205), 60, 60)

        seams = QPainterPath()
        seams.moveTo(75, 6)
        seams.lineTo(75, 82)
        seams.moveTo(16, 88)
        seams.quadTo(75, 76, 134, 88)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(seams)

        self._outline(painter, DETAIL_COLOUR)
        painter.drawRoundedRect(QRectF(69, 30, 12, 30), 6, 6)

        zones = [
            [(29, 150), (31, 178), (52, 192)],
            [(62, 196), (75, 200), (88, 196)],
            [(98, 192), (119, 178), (121, 150)]
        ]
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for index, (start, control, end) in enumerate(zones):
            path = QPainterPath()
            path.moveTo(*start)
            path.quadTo(*control, *end)
            pen = QPen(self._light(index), 7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawPath(path)

    def _draw_keyboard(self, painter):
        self._outline(painter)
        painter.drawRoundedRect(QRectF(1, 1, 378, 148), 18, 18)

        painter.setPen(Qt.PenStyle.NoPen)
        for line, count in enumerate([14, 14, 13, 12, 9]):
            y = 15 + line * 25
            widths = [350 / count] * count
            if line == 4:
                # Bottom row with a space bar
                widths = [32, 32, 32, 142, 22, 22, 22, 22, 24]
            x = 15
            for width in widths:
                painter.setBrush(self._light(min(2, int((x + width / 2) / 127))))
                painter.drawRoundedRect(QRectF(x, y, width - 5, 19), 4, 4)
                x += width

    def _draw_other(self, painter):
        self._outline(painter)
        painter.drawRoundedRect(QRectF(20, 20, 160, 160), 36, 36)
        painter.setPen(QPen(self._light(0), 8))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QRectF(60, 60, 80, 80))

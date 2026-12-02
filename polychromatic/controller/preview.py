# Polychromatic is licensed under the GPLv3.
"""
A drawing of the selected device that shows what its lights are doing: the
effect, colours, direction, speed and brightness chosen in the Controller.
What each light does is worked out in lighting.py, which has no Qt in it.
"""

import math
import time

from PyQt6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation
from PyQt6.QtGui import (QBrush, QColor, QConicalGradient, QLinearGradient,
                         QPainter, QPainterPath, QPalette, QPen)
from PyQt6.QtWidgets import QSizePolicy, QWidget

from . import lighting, motion

# The device bodies stay dark in both themes, so the lights stand out
BODY_COLOUR = "#14213A"
DETAIL_COLOUR = "#26375A"
UNLIT_COLOUR = "#2B3A5C"

FRAME_MS = 33           # About 30 frames a second, only while an effect moves
STOPS = 24              # Colour stops across a lit strip
KEY_UNIT = 21.0         # Size of one standard key
KEY_PADDING = 14.0

MOUSE_SIZE = (160.0, 240.0)


def _glow_amount(colour):
    """
    How much a light spreads, from 0 for a light that is off to 1.
    """
    return max(0.0, (QColor(colour).valueF() - 0.4) / 0.6)


class DevicePreview(QWidget):
    def __init__(self, form_factor_id, zones, previous=None):
        """
        zones is a list of lighting.ZoneLighting, one for each zone that has
        lighting. previous is what was shown before, so a change is blended
        from that.
        """
        super().__init__()
        self.form_factor_id = form_factor_id
        self._zones = []
        self._old = []
        self._amount = 1.0
        self._started = time.monotonic()

        self._animation = QVariantAnimation(self)
        self._animation.setDuration(motion.DURATION)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.valueChanged.connect(self._blend)

        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self.update)

        if previous:
            self.set_lighting(previous, animate=False)
        self.set_lighting(zones, animate=bool(previous))

        self.setMinimumSize(220, 190)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAccessibleName("Lighting preview")

    def sizeHint(self):
        if self.form_factor_id == "keyboard":
            return QSize(420, 190)
        return QSize(320, 240)

    # Lighting

    def set_lighting(self, zones, animate=True):
        """
        Show the lighting of the zones. A change is blended from what is shown
        now, even part way through an earlier change.
        """
        zones = list(zones)
        self._animation.stop()

        if not animate or not motion.is_enabled() or not self._zones:
            self._zones, self._old, self._amount = zones, [], 1.0
        else:
            self._old, self._zones, self._amount = self._zones, zones, 0.0
            self._animation.start()

        self.setAccessibleDescription(self._summary())
        self._sync_timer()
        self.update()

    def lighting(self):
        return list(self._zones)

    def _summary(self):
        if not self._zones:
            return "No lighting"
        return ", ".join(
            "{0}: {1}".format(zone.zone_id, zone.effect) if len(self._zones) > 1 else zone.effect
            for zone in self._zones)

    def _blend(self, amount):
        self._amount = float(amount)
        if self._amount >= 1.0:
            self._old = []
        self.update()

    # Time

    def _moving(self):
        return motion.is_enabled() and any(zone.animated for zone in self._zones + self._old)

    def _sync_timer(self):
        if self.isVisible() and self._moving():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()

    def _seconds(self, zone):
        # With animations off, show a picture that still shows the effect
        if motion.is_enabled():
            return time.monotonic() - self._started
        return lighting.still_time(zone)

    # Colours

    def _find(self, zones, names, fallback_first):
        for name in names:
            for zone in zones:
                if zone.zone_id == name:
                    return zone
        if fallback_first and zones:
            return zones[0]

    def _sample(self, zones, names, fallback_first, x, y, index, count, aspect):
        zone = self._find(zones, names, fallback_first)
        if not zone:
            return UNLIT_COLOUR
        return lighting.lit_colour(zone, self._seconds(zone), UNLIT_COLOUR, x, y, index, count, aspect)

    def _colour(self, names, x, y, index=0, count=1, aspect=1.0, fallback_first=False):
        """
        The colour of the light at x, y (from 0 to 1 across the device) in the
        first zone of "names" the device has.
        """
        new = self._sample(self._zones, names, fallback_first, x, y, index, count, aspect)
        if self._amount >= 1.0 or not self._old:
            return new
        old = self._sample(self._old, names, fallback_first, x, y, index, count, aspect)
        return motion.mix_hex(old, new, self._amount)

    def _zone_now(self, names, fallback_first=False):
        return self._find(self._zones, names, fallback_first) or self._find(self._old, names, fallback_first)

    # Drawing

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self.form_factor_id == "keyboard":
            keys, width, height = lighting.keyboard_layout()
            size = (width * KEY_UNIT + KEY_PADDING * 2, height * KEY_UNIT + KEY_PADDING * 2)
            draw = lambda p: self._draw_keyboard(p, keys, width, height)
        elif self.form_factor_id == "mouse":
            size, draw = MOUSE_SIZE, self._draw_mouse
        else:
            size, draw = (200.0, 200.0), self._draw_other

        scale = min(self.width() / size[0], self.height() / size[1], 1.6)
        painter.translate((self.width() - size[0] * scale) / 2, (self.height() - size[1] * scale) / 2)
        painter.scale(scale, scale)
        draw(painter)
        painter.end()

    def _outline(self, painter, fill=BODY_COLOUR):
        painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Mid), 1.5))
        painter.setBrush(QColor(fill))

    def _strip_brush(self, names, rect, size, glow=False, fallback_first=False):
        """
        A gradient for a light that stretches over "rect", sampled from the
        colours the effect has along it.
        """
        zone = self._zone_now(names, fallback_first)
        width, height = size
        aspect = width / height
        vertical = bool(zone) and zone.axis == "y"

        if zone and zone.effect == "wheel":
            centre = QPointF(width / 2, height / 2)
            gradient = QConicalGradient(centre, 0)
            positions = []
            for step in range(STOPS + 1):
                amount = step / STOPS
                # Qt goes anti-clockwise from 3 o'clock; the effect, clockwise
                angle = (1.0 - amount) * 2 * math.pi
                x = 0.5 + 0.5 * math.cos(angle) / aspect
                y = 0.5 + 0.5 * math.sin(angle)
                positions.append((amount, x, y))
        else:
            if vertical:
                gradient = QLinearGradient(QPointF(rect.center().x(), rect.top()),
                                           QPointF(rect.center().x(), rect.bottom()))
            else:
                gradient = QLinearGradient(QPointF(rect.left(), rect.center().y()),
                                           QPointF(rect.right(), rect.center().y()))
            positions = []
            for step in range(STOPS + 1):
                amount = step / STOPS
                if vertical:
                    x, y = rect.center().x() / width, (rect.top() + amount * rect.height()) / height
                else:
                    x, y = (rect.left() + amount * rect.width()) / width, rect.center().y() / height
                positions.append((amount, x, y))

        for amount, x, y in positions:
            colour = QColor(self._colour(names, x, y, 0, 1, aspect, fallback_first))
            if glow:
                colour.setAlphaF(min(1.0, _glow_amount(colour.name()) * 0.5))
            gradient.setColorAt(amount, colour)
        return QBrush(gradient)

    def _stroke(self, painter, path, names, size, width, fallback_first=False):
        """
        A light drawn as a line, with a soft glow around it.
        """
        rect = path.boundingRect()
        for extra, glow in ((9.0, True), (0.0, False)):
            pen = QPen(self._strip_brush(names, rect, size, glow, fallback_first), width + extra)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

    def _draw_mouse(self, painter):
        size = MOUSE_SIZE
        left_half = [
            ((80, 4), (52, 4), (32, 24), (26, 56)),
            ((26, 56), (22, 92), (14, 128), (20, 160)),
            ((20, 160), (26, 208), (50, 236), (80, 236)),
        ]
        body = QPainterPath()
        body.moveTo(80, 4)
        for _start, first, second, end in left_half:
            body.cubicTo(QPointF(*first), QPointF(*second), QPointF(*end))
        for start, first, second, end in reversed(left_half):
            # The right side mirrors the left, drawn back up to the top
            body.cubicTo(QPointF(160 - second[0], second[1]), QPointF(160 - first[0], first[1]),
                         QPointF(160 - start[0], start[1]))
        body.closeSubpath()

        self._outline(painter)
        painter.drawPath(body)

        # Buttons and their seams
        seams = QPainterPath()
        seams.moveTo(80, 6)
        seams.lineTo(80, 96)
        seams.moveTo(27, 100)
        seams.quadTo(80, 86, 133, 100)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(seams)

        # Scroll wheel
        wheel = QRectF(73, 34, 14, 36)
        if self._zone_now(["scroll"]):
            wheel_path = QPainterPath()
            wheel_path.addRoundedRect(wheel, 7, 7)
            self._fill(painter, wheel_path, ["scroll"], size, 3.0)
        else:
            self._outline(painter, DETAIL_COLOUR)
            painter.drawRoundedRect(wheel, 7, 7)

        # Glow around the lower body, one side or both
        left_rim = QPainterPath()
        left_rim.moveTo(27, 140)
        left_rim.cubicTo(QPointF(28, 196), QPointF(52, 226), QPointF(80, 226))
        right_rim = QPainterPath()
        right_rim.moveTo(80, 226)
        right_rim.cubicTo(QPointF(108, 226), QPointF(132, 196), QPointF(133, 140))
        self._stroke(painter, left_rim, ["left", "main"], size, 6.0)
        self._stroke(painter, right_rim, ["right", "main"], size, 6.0)

        # Logo
        if self._zone_now(["logo", "main"]):
            ring = QPainterPath()
            ring.addEllipse(QPointF(80, 160), 14, 14)
            self._stroke(painter, ring, ["logo", "main"], size, 4.0)

    def _fill(self, painter, path, names, size, spread):
        """
        A light that is a shape rather than a line, with a glow around it.
        """
        rect = path.boundingRect()
        glow_pen = QPen(self._strip_brush(names, rect, size, glow=True), spread * 2)
        glow_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(glow_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._strip_brush(names, rect, size))
        painter.drawPath(path)

    def _draw_keyboard(self, painter, keys, width, height):
        self._outline(painter)
        total_width = width * KEY_UNIT + KEY_PADDING * 2
        total_height = height * KEY_UNIT + KEY_PADDING * 2
        painter.drawRoundedRect(QRectF(1, 1, total_width - 2, total_height - 2), 16, 16)
        aspect = total_width / total_height
        count = len(keys)

        painter.setPen(Qt.PenStyle.NoPen)
        lit = []
        for index, (x, y, key_width, key_height) in enumerate(keys):
            rect = QRectF(KEY_PADDING + x * KEY_UNIT + 1, KEY_PADDING + y * KEY_UNIT + 1,
                          key_width * KEY_UNIT - 2, key_height * KEY_UNIT - 2)
            colour = self._colour(["main"], (x + key_width / 2) / width, (y + 0.5) / height,
                                  index, count, aspect, fallback_first=True)
            lit.append((rect, colour))

        # Glow under the keys first, then the keys over it
        for rect, colour in lit:
            amount = _glow_amount(colour)
            if amount > 0.05:
                spread = QColor(colour)
                spread.setAlphaF(min(1.0, amount * 0.35))
                painter.setBrush(spread)
                painter.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), 6, 6)
        for rect, colour in lit:
            painter.setBrush(QColor(colour))
            painter.drawRoundedRect(rect, 3.5, 3.5)

    def _draw_other(self, painter):
        size = (200.0, 200.0)
        self._outline(painter)
        painter.drawRoundedRect(QRectF(20, 20, 160, 160), 36, 36)
        ring = QPainterPath()
        ring.addEllipse(QRectF(60, 60, 80, 80))
        self._stroke(painter, ring, ["main"], size, 8.0, fallback_first=True)

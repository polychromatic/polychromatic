# Polychromatic is licensed under the GPLv3.
"""
Short, calm animations for the Controller. Everything here can be switched off
in the preferences. Qt is imported inside functions, so the arithmetic can be
tested on systems without PyQt6.
"""

DURATION = 220          # Milliseconds, for colour changes
DURATION_SHORT = 140    # Milliseconds, for pages appearing

_enabled = True


def set_enabled(enabled):
    global _enabled
    _enabled = bool(enabled)


def is_enabled():
    return _enabled


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def mix(start, end, amount):
    """
    Returns the value that is "amount" (0 to 1) of the way from start to end.
    """
    amount = clamp(amount)
    return start + (end - start) * amount


def mix_hex(start, end, amount):
    """
    Blends two "#RRGGBB" colours. Returns exactly "end" when amount is 1.
    """
    channels = []
    for position in (1, 3, 5):
        first = int(start[position:position + 2], 16)
        second = int(end[position:position + 2], 16)
        channels.append(int(round(mix(first, second, amount))))
    return "#{0:02X}{1:02X}{2:02X}".format(*channels)


def fade_in(widget, duration=DURATION_SHORT):
    """
    Fade a widget (and what it holds) in from transparent. The effect is
    removed afterwards, as it makes drawing slower while it is attached.
    """
    if not _enabled or widget is None:
        return

    from PyQt6.QtCore import QAbstractAnimation, QEasingCurve, QPropertyAnimation
    from PyQt6.QtWidgets import QGraphicsOpacityEffect

    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)

    animation = QPropertyAnimation(effect, b"opacity", widget)
    animation.setDuration(duration)
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _finished():
        # Another fade may have replaced this one
        try:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)
        except RuntimeError:
            pass

    animation.finished.connect(_finished)
    animation.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

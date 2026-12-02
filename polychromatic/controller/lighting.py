# Polychromatic is licensed under the GPLv3.
"""
Works out what each light on a device looks like at a moment in time, for the
preview in the Controller. It describes the selected effect, colours, speed
and direction, so the preview shows what the device is doing.

This has no dependency on Qt.
"""

import colorsys
import math

from . import motion

# Seconds for the colours to go all the way round, at normal speed
SPECTRUM_PERIOD = 6.0

# Effects that change over time
ANIMATED = {"spectrum", "wave", "wheel", "breath", "pulsate", "blinking", "reactive",
            "ripple", "starlight", "software"}

# The still picture shown when animations are off, as a time in seconds
STILL_TIME = {"breath": 2.0, "pulsate": 1.25, "reactive": 0.3, "ripple": 0.9, "starlight": 0.6}

WHITE = "#F2F6FF"
OFF = "#000000"


class ZoneLighting(object):
    """
    What one zone of a device is set to.

    effect      Backend effect ID: none, static, on, spectrum, wave, wheel,
                breath, pulsate, blinking, reactive, ripple, starlight, or
                "software" for a software effect.
    colours     "#RRGGBB" strings the effect uses, if any.
    level       Brightness from 0 to 1.
    direction   1 or -1. The way a wave or wheel travels.
    axis        "x" or "y". The way a wave travels.
    speed       Seconds for a reactive light to fade, or 1 to 3 for starlight
                (1 is fast). Otherwise 1.
    variant     single, dual, triple, random or mono, for effects that have them.
    """
    def __init__(self, zone_id="main", effect="static", colours=None, level=1.0,
                 direction=1, axis="x", speed=1, variant=""):
        self.zone_id = zone_id
        self.effect = effect
        self.colours = list(colours or [])
        self.level = motion.clamp(level)
        self.direction = -1 if direction < 0 else 1
        self.axis = axis
        self.speed = speed
        self.variant = variant

    def __eq__(self, other):
        return isinstance(other, ZoneLighting) and self.__dict__ == other.__dict__

    def __repr__(self):
        return "ZoneLighting({0})".format(self.__dict__)

    @property
    def animated(self):
        return self.effect in ANIMATED


def _hue(amount):
    red, green, blue = colorsys.hsv_to_rgb(amount % 1.0, 1.0, 1.0)
    return "#{0:02X}{1:02X}{2:02X}".format(round(red * 255), round(green * 255), round(blue * 255))


def _noise(index, cycle):
    """
    A repeatable value from 0 to 1 for the numbers given, so an effect looks
    the same each time it is drawn.
    """
    value = (index * 374761393 + cycle * 668265263 + 1274126177) & 0xFFFFFFFF
    value = ((value ^ (value >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((value ^ (value >> 16)) & 0xFFFF) / 65535.0


def _spread(colours, position):
    """
    Colours laid out from left to right: one fills the area, three are left,
    centre and right.
    """
    colours = colours or [WHITE]
    return colours[min(len(colours) - 1, int(motion.clamp(position, 0, 0.999) * len(colours)))]


def _cycle(colours, number):
    return (colours or [WHITE])[number % len(colours or [WHITE])]


def colour_at(zone, seconds, x, y, index=0, count=1, aspect=1.0):
    """
    Returns (colour, intensity) for one light of a zone.

    seconds     Time since the preview appeared.
    x, y        Position of the light across the device, from 0 to 1.
    index       Which light this is (keys are numbered), for random effects.
    count       How many lights there are. Few lights act together.
    aspect      Width divided by height of the device.

    The colour is shown at full strength when intensity is 1. Brightness is
    not applied here.
    """
    effect = zone.effect
    colours = zone.colours

    if effect == "none":
        return OFF, 0.0

    if effect in ("static", "on"):
        return _spread(colours, x), 1.0

    if effect == "spectrum":
        return _hue(seconds / SPECTRUM_PERIOD), 1.0

    if effect in ("wave", "software"):
        position = x if zone.axis == "x" else 1.0 - y
        return _hue(position - zone.direction * seconds / SPECTRUM_PERIOD), 1.0

    if effect == "wheel":
        angle = math.atan2(y - 0.5, (x - 0.5) * aspect) / (2 * math.pi)
        return _hue(angle - zone.direction * seconds / SPECTRUM_PERIOD), 1.0

    if effect in ("breath", "pulsate", "blinking"):
        period = {"breath": 4.0, "pulsate": 2.5, "blinking": 1.2}[effect]
        number, fraction = divmod(seconds / period, 1.0)
        number = int(number)

        if effect == "blinking":
            return _cycle(colours, 0), 1.0 if fraction < 0.5 else 0.0

        intensity = 0.5 - 0.5 * math.cos(2 * math.pi * fraction)
        if effect == "pulsate" or zone.variant in ("single", ""):
            colour = _cycle(colours, 0)
        elif zone.variant == "random":
            colour = _hue(_noise(number, 7))
        elif zone.variant == "mono":
            colour = WHITE
        else:
            colour = _cycle(colours, number)
        return colour, intensity

    if effect == "reactive":
        # Keys light when pressed and fade. A mouse reacts all at once.
        fade = max(0.2, float(zone.speed))
        cycle_length = max(2.2, fade + 1.0)
        number, fraction = divmod((seconds + _noise(index, 3) * cycle_length) / cycle_length, 1.0)
        age = fraction * cycle_length
        chance = 1.0 if count <= 6 else 0.12
        if _noise(index, int(number) + 11) > chance:
            return _cycle(colours, 0), 0.0
        return _cycle(colours, 0), motion.clamp(1.0 - age / fade)

    if effect == "ripple":
        cycle_length = 2.4
        number, fraction = divmod(seconds / cycle_length, 1.0)
        age = fraction * cycle_length
        origin_x, origin_y = _noise(int(number), 21), _noise(int(number), 22)
        distance = math.hypot((x - origin_x) * aspect, y - origin_y)
        radius = age * 1.0
        intensity = motion.clamp(1.0 - abs(distance - radius) / 0.35) * motion.clamp(1.0 - age / 1.8)
        colour = _hue(_noise(int(number), 5)) if zone.variant == "random" else _cycle(colours, 0)
        return colour, intensity

    if effect == "starlight":
        length = {1: 1.2, 2: 2.0, 3: 3.0}.get(int(zone.speed), 2.0)
        number, fraction = divmod((seconds + _noise(index, 9) * length) / length, 1.0)
        chance = 0.5 if count <= 6 else 0.18
        if _noise(index, int(number) + 31) > chance:
            return _cycle(colours, 0), 0.0

        if zone.variant == "random":
            colour = _hue(_noise(index, int(number) + 41))
        elif zone.variant == "dual":
            colour = _cycle(colours, int(_noise(index, int(number) + 51) * 2))
        else:
            colour = _cycle(colours, 0)
        return colour, math.sin(math.pi * fraction)

    # An effect this does not know: show its colours as they are
    return _spread(colours, x), 1.0


def lit_colour(zone, seconds, base, x, y, index=0, count=1, aspect=1.0):
    """
    The colour a light appears as when drawn over its unlit "base" colour,
    with the zone's brightness applied.
    """
    colour, intensity = colour_at(zone, seconds, x, y, index, count, aspect)
    return motion.mix_hex(base, colour, intensity * zone.level)


def still_time(zone):
    """
    A time at which the effect shows well in a picture that does not move.
    """
    return STILL_TIME.get(zone.effect, 0.0)


# Keyboard (full width with a navigation block, no number pad)
#
# Each row is a list of key widths. A negative number is a gap that wide.
# Everything is measured in the width of one standard key.
KEYBOARD_ROWS = [
    [1, -1, 1, 1, 1, 1, -0.5, 1, 1, 1, 1, -0.5, 1, 1, 1, 1, -0.25, 1, 1, 1],
    [1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, -0.25, 1, 1, 1],
    [1.5, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1.5, -0.25, 1, 1, 1],
    [1.75, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.25],
    [2.25, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.75, -1.25, 1],
    [1.25, 1.25, 1.25, 6.25, 1.25, 1.25, 1.25, 1.25, -0.25, 1, 1, 1],
]
KEYBOARD_ROW_GAPS = {1: 0.5}     # Extra space above a row (the function row sits apart)


def keyboard_layout():
    """
    Returns (keys, width, height). Each key is (x, y, width, height) in units
    of one standard key, with the first key at 0, 0.
    """
    keys = []
    y = 0.0
    width = 0.0
    for number, row in enumerate(KEYBOARD_ROWS):
        y += KEYBOARD_ROW_GAPS.get(number, 0)
        x = 0.0
        for item in row:
            if item < 0:
                x += -item
            else:
                keys.append((x, y, item, 1.0))
                x += item
        width = max(width, x)
        y += 1.0
    return keys, width, y


# Names of the parameters the backends give, as the preview needs them
BREATH_VARIANTS = ("single", "dual", "triple", "random", "mono")
REACTIVE_SECONDS = 0.5     # Each step of the reactive speed (1 is fast)


def describe(zone_id, effect_uid, parameter=None, colours=None, level=1.0, form_factor="keyboard"):
    """
    Turns what the backend reports for a zone into a ZoneLighting.

    parameter   The "data" of the effect's active parameter, if it has one.
                Waves and wheels: 1 or 2 for a direction. Reactive: 1 (fast)
                to 4. Starlight: "type:speed". Breath and ripple: the type.
    """
    parameter = "" if parameter is None else str(parameter)
    direction = -1 if parameter == "2" else 1
    axis = "y" if (effect_uid == "wave" and form_factor == "mouse") else "x"
    speed = 1
    variant = ""

    if effect_uid == "reactive":
        try:
            speed = max(1, min(4, int(parameter))) * REACTIVE_SECONDS
        except ValueError:
            speed = 2 * REACTIVE_SECONDS
    elif effect_uid == "starlight":
        variant, _, number = parameter.partition(":")
        try:
            speed = max(1, min(3, int(number)))
        except ValueError:
            speed = 2
    elif effect_uid in ("breath", "ripple") and parameter in BREATH_VARIANTS:
        variant = parameter

    return ZoneLighting(zone_id, effect_uid, colours, level, direction, axis, speed, variant)

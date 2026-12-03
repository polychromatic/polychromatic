#!/usr/bin/python3
#
# Polychromatic is licensed under the GPLv3.
#
"""
Generates "Aurora Veil", a sequence effect for the Razer Huntsman Tournament
Edition (6 rows, 18 columns).

Curtains of green, teal and violet light drift across the keys, each with a
bright lower edge that fades upwards. Stars twinkle in the dark gaps, and one
shooting star crosses the keyboard on every loop.

Everything is computed on the real shape of the keys, so the light flows
across wide keys and the gaps between them as it would on the keyboard,
instead of jumping from one matrix cell to the next. Every motion repeats a
whole number of times per loop, so the loop has no visible seam.

    ./scripts/effects/aurora_veil.py [--preview preview.png]

Writes data/effects/aurora-veil.json. The PNG preview needs Pillow.
"""
import argparse
import json
import math
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")

FPS = 24
SECONDS = 10
FRAMES = FPS * SECONDS

NAME = "Aurora Veil"
DEVICE = "Razer Huntsman Tournament Edition"
GRAPHIC = "huntsman_te_en_US.svg"
COLS, ROWS = 18, 6

# Keyboard layout in key widths. Each row lists key widths; negative is a gap.
# Same shape as polychromatic/controller/lighting.py (kept apart so this script
# needs nothing but the standard library).
LAYOUT = [
    [1, -1, 1, 1, 1, 1, -0.5, 1, 1, 1, 1, -0.5, 1, 1, 1, 1, -0.25, 1, 1, 1],
    [1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, -0.25, 1, 1, 1],
    [1.5, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1.5, -0.25, 1, 1, 1],
    [1.75, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.25],
    [2.25, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.75, -1.25, 1],
    [1.25, 1.25, 1.25, 6.25, 1.25, 1.25, 1.25, 1.25, -0.25, 1, 1, 1],
]
ROW_GAPS = {1: 0.5}


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def smooth(value):
    value = clamp(value)
    return value * value * (3 - 2 * value)


def noise(index, salt):
    """
    A repeatable number from 0 to 1 for a key, so the effect is the same each time.
    """
    value = (index * 374761393 + salt * 668265263 + 1274126177) & 0xFFFFFFFF
    value = ((value ^ (value >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((value ^ (value >> 16)) & 0xFFFF) / 65535.0


def get_keys():
    """
    Returns a list of keys: (column, row, centre x, centre y) where the column
    and row are the cell of the key in the device's matrix and the centre is
    where the key physically is, in key widths.
    """
    with open(os.path.join(ROOT, "data", "devicemaps", "huntsman_te_en_US.json")) as f:
        scancodes = json.load(f)
    cells = {}
    for column, row in scancodes.values():
        cells.setdefault(row, set()).add(column)

    keys = []
    y = 0.0
    for number, widths in enumerate(LAYOUT):
        y += ROW_GAPS.get(number, 0)
        x = 0.0
        centres = []
        for width in widths:
            if width < 0:
                x += -width
            else:
                centres.append(x + width / 2)
                x += width
        columns = sorted(cells[number])
        if len(columns) != len(centres):
            sys.exit(f"Row {number}: {len(columns)} matrix cells but {len(centres)} keys")
        for column, centre in zip(columns, centres):
            keys.append((column, number, centre, y + 0.5))
        y += 1.0
    return keys, 18.25, y


def to_hex(red, green, blue):
    return "#{0:02X}{1:02X}{2:02X}".format(*(round(clamp(c) * 255) for c in (red, green, blue)))


def tau(value):
    return 2 * math.pi * value


# Colours of the light, from the dim violet at the top of a curtain to the
# pale green where it is brightest
PALETTE = [
    (0.00, (0.10, 0.00, 0.45)),
    (0.22, (0.55, 0.05, 1.00)),
    (0.48, (0.00, 0.52, 0.95)),
    (0.72, (0.00, 0.95, 0.52)),
    (1.00, (0.20, 1.00, 0.62)),
]


def palette(amount):
    amount = clamp(amount)
    for (low, first), (high, second) in zip(PALETTE, PALETTE[1:]):
        if amount <= high:
            mix = smooth((amount - low) / (high - low))
            return tuple(a + (b - a) * mix for a, b in zip(first, second))
    return PALETTE[-1][1]


def aurora(nx, ny, t):
    """
    The curtains. Returns the colour (red, green, blue) of the light at a
    place on the keyboard (0 to 1 across and down) and a time in the loop (0 to 1).
    """
    # The glowing lower edge of the curtain wanders up and down
    edge = (0.64
            + 0.16 * math.sin(tau(1.3 * nx + t))
            + 0.08 * math.sin(tau(2.9 * nx - 2 * t + 0.3)))

    # Rays: vertical streaks that shimmer along the curtain
    ray_one = 0.5 + 0.5 * math.sin(tau(3.1 * nx + t + 0.55 * math.sin(tau(1.0 * nx - t))))
    ray_two = 0.5 + 0.5 * math.sin(tau(5.7 * nx - 2 * t + 1.7))
    rays = 0.62 * ray_one + 0.38 * ray_two

    # Sharp below the edge, glowing and fading above it
    above = edge - ny
    if above >= 0:
        profile = math.exp(-above / 0.55)
    else:
        profile = math.exp(above / 0.16)
    curtain = profile * (0.30 + 0.70 * rays)

    # Where in the palette: colour bands drift across the keyboard, and the
    # light turns from green at the edge towards violet higher up
    drift = (0.5 + 0.5 * math.sin(tau(0.9 * nx + 0.45 * ny - t + 0.35 * math.sin(tau(1.7 * nx + t)))))
    drift2 = (0.5 + 0.5 * math.sin(tau(2.3 * nx - 0.8 * ny + 2 * t + 0.6)))
    height = 1 - clamp(above / 0.75)
    colour = palette(0.26 * drift + 0.14 * drift2 + 0.52 * height ** 1.1 + 0.10 * curtain)

    # A soft glow everywhere, with the curtain on top of it
    brightness = clamp(0.26 + 0.74 * curtain) ** 1.35
    colour = tuple(c * brightness for c in colour)

    # The brightest part of the curtain turns pale, towards white
    whiten = clamp((curtain - 0.72) / 0.28) * 0.45 * brightness
    return tuple(c + (1.0 - c) * whiten for c in colour), brightness


def stars(index, t, darkness):
    """
    Twinkles in the places the curtains leave dark.
    """
    if noise(index, 1) > 0.42:
        return 0.0
    cycles = 1 + int(noise(index, 2) * 3)
    pulse = max(0.0, math.sin(tau(cycles * t + noise(index, 3)))) ** 22
    return pulse * (0.35 + 0.65 * noise(index, 4)) * darkness ** 1.5


def shooting_star(x, y, t, width, height):
    """
    A streak that crosses the keyboard once per loop.
    """
    start, end = 0.56, 0.74
    if not start <= t <= end:
        return 0.0
    progress = (t - start) / (end - start)
    head = (-2.0 + progress * (width + 6.0), 0.3 + progress * (height - 0.9))

    # Along and across the path
    dx, dy = (width + 6.0), (height - 0.9)
    length = math.hypot(dx, dy)
    ux, uy = dx / length, dy / length
    relative = ((x - head[0]) * ux + (y - head[1]) * uy)
    across = abs((x - head[0]) * -uy + (y - head[1]) * ux)
    if relative > 0.4 or across > 0.85:
        return 0.0
    trail = math.exp(relative / 3.2) if relative <= 0 else 1.0
    fade = math.sin(math.pi * progress) ** 0.6
    return trail * (1 - across / 0.85) ** 1.4 * fade


def render(keys, width, height, frame):
    t = frame / FRAMES
    swell = 0.88 + 0.12 * math.sin(tau(t))
    result = {}

    for index, (column, row, x, y) in enumerate(keys):
        nx, ny = x / width, y / height
        (red, green, blue), brightness = aurora(nx, ny, t)
        red, green, blue = red * swell, green * swell, blue * swell

        # Stars add pale blue light where the curtains are dim
        star = stars(index, t, 1 - clamp(brightness * 1.6)) * 0.8
        red, green, blue = red + star * 0.55, green + star * 0.75, blue + star

        # The shooting star adds on top of everything
        streak = shooting_star(x, y, t, width, height)
        red, green, blue = red + streak * 0.85, green + streak * 0.97, blue + streak

        # Keep colours that are close to white from clipping to flat white
        peak = max(red, green, blue, 1.0)
        result.setdefault(str(column), {})[str(row)] = to_hex(red / peak, green / peak, blue / peak)

    return result


def build():
    keys, width, height = get_keys()
    return {
        "name": NAME,
        "type": 3,
        "author": "",
        "icon": "img/general/effects.svg",
        "summary": "Curtains of green and violet light drift across the keys, with twinkling stars and a shooting star on every loop.",
        "map_device": DEVICE,
        "map_device_icon": "keyboard",
        "map_graphic": GRAPHIC,
        "map_cols": COLS,
        "map_rows": ROWS,
        "save_format": 8,
        "revision": 1,
        "fps": FPS,
        "loop": True,
        "frames": [render(keys, width, height, frame) for frame in range(FRAMES)]
    }


def preview(path, frames=12):
    from PIL import Image, ImageDraw
    keys, width, height = get_keys()
    unit, pad = 22, 10
    sheet_columns = 3
    cell_w, cell_h = int(width * unit) + pad * 2, int(height * unit) + pad * 2
    rows = math.ceil(frames / sheet_columns)
    image = Image.new("RGB", (cell_w * sheet_columns, cell_h * rows), (12, 16, 28))
    draw = ImageDraw.Draw(image)

    for number in range(frames):
        frame = render(keys, width, height, number * FRAMES // frames)
        left = (number % sheet_columns) * cell_w + pad
        top = (number // sheet_columns) * cell_h + pad
        for column, row, x, y in keys:
            colour = frame[str(column)][str(row)]
            rgb = tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))
            half = unit * 0.43
            cx, cy = left + x * unit, top + y * unit
            draw.rounded_rectangle((cx - half, cy - half, cx + half, cy + half), 4, fill=rgb)
    image.save(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", help="Also write a contact sheet of frames, as PNG")
    parser.add_argument("--output", default=os.path.join(ROOT, "data", "effects", "aurora-veil.json"))
    args = parser.parse_args()

    data = build()
    with open(args.output, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"Wrote {args.output}: {len(data['frames'])} frames, {os.path.getsize(args.output) // 1024} KiB")

    if args.preview:
        preview(args.preview)
        print("Wrote", args.preview)


if __name__ == "__main__":
    main()

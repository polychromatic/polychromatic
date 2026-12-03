#!/usr/bin/python3
#
# Polychromatic is licensed under the GPLv3.
#
"""
Generates "Spirals", a sequence effect for the Razer Huntsman Tournament
Edition (6 rows, 18 columns), inspired by the "PKLD Custom Spirals" profile
on the Razer Chroma Gallery.

A colour wheel is wrapped into a two-armed spiral around the middle of the
keyboard and turns steadily. The spiral is computed on the real position of
every key, so wide keys and gaps take their true place in it. The hue shifts
by a whole number of turns per loop, so the loop has no visible seam.

    ./scripts/effects/spiral.py [--preview preview.png]

Writes data/effects/spirals.json. The PNG preview needs Pillow.
"""
import argparse
import json
import math
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")

FPS = 24
SECONDS = 6
FRAMES = FPS * SECONDS

NAME = "Spirals"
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


ARMS = 1          # Arms of the spiral
TIGHTNESS = 0.045 # Hue turns per key width moving outwards; lower is more open
STRETCH = 2.6     # Makes the keyboard's six rows count for more, so the spiral looks round
TURNS = 2         # Turns of the colour wheel per loop


def hsv(hue, saturation, value):
    hue = (hue % 1.0) * 6
    sector = int(hue)
    fraction = hue - sector
    p = value * (1 - saturation)
    q = value * (1 - saturation * fraction)
    u = value * (1 - saturation * (1 - fraction))
    return [(value, u, p), (q, value, p), (p, value, u), (p, q, value), (u, p, value), (value, p, q)][sector % 6]


def render(keys, width, height, frame):
    t = frame / FRAMES
    centre_x, centre_y = width / 2, height / 2
    result = {}

    for column, row, x, y in keys:
        dx, dy = x - centre_x, (y - centre_y) * STRETCH
        angle = math.atan2(dy, dx) / tau(1)
        hue = ARMS * angle + math.hypot(dx, dy) * TIGHTNESS - TURNS * t
        red, green, blue = hsv(hue, 1.0, 1.0)
        result.setdefault(str(column), {})[str(row)] = to_hex(red, green, blue)

    return result


def build():
    keys, width, height = get_keys()
    return {
        "name": NAME,
        "type": 3,
        "author": "",
        "icon": "img/general/effects.svg",
        "summary": "A colour wheel wrapped into a two-armed spiral that turns around the middle of the keyboard.",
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
    parser.add_argument("--output", default=os.path.join(ROOT, "data", "effects", "spirals.json"))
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

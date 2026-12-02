"""
Tests for the Controller's themes, stylesheet and interface files.

These do not require PyQt6.
"""
import glob
import importlib.util
import os
import re
import unittest
import xml.etree.ElementTree as ElementTree

ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
DATA = os.path.join(ROOT, "data")


def _load_theme_module():
    """
    Loaded by path, as importing the controller package requires PyQt6.
    """
    path = os.path.join(ROOT, "polychromatic", "controller", "theme.py")
    spec = importlib.util.spec_from_file_location("controller_theme", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


theme = _load_theme_module()


def _load_motion_module():
    path = os.path.join(ROOT, "polychromatic", "controller", "motion.py")
    spec = importlib.util.spec_from_file_location("controller_motion", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


motion = _load_motion_module()


def _load_lighting_module():
    # The controller package needs Qt to import. Its pure modules do not, so
    # stand in a package of the same name that only knows where they are.
    import sys
    import types
    name = "controller_pure"
    package = sys.modules.get(name)
    if package is None:
        package = types.ModuleType(name)
        package.__path__ = [os.path.join(ROOT, "polychromatic", "controller")]
        sys.modules[name] = package
    return importlib.import_module(name + ".lighting")


lighting = _load_lighting_module()


def _read(*parts):
    with open(os.path.join(*parts), "r", encoding="utf-8") as f:
        return f.read()


def _controller_sources():
    paths = glob.glob(os.path.join(ROOT, "polychromatic", "controller", "*.py"))
    paths.append(os.path.join(ROOT, "polychromatic-controller"))
    return {path: _read(path) for path in paths}


def _contrast(first, second):
    """
    Contrast ratio as defined by WCAG 2.
    """
    def _luminance(colour):
        total = 0
        for weight, position in [(0.2126, 1), (0.7152, 3), (0.0722, 5)]:
            channel = int(colour[position:position + 2], 16) / 255
            channel = channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            total += weight * channel
        return total

    lighter, darker = sorted([_luminance(first), _luminance(second)], reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class ThemeTest(unittest.TestCase):
    def test_modes_define_the_same_tokens(self):
        self.assertEqual(set(theme.TOKENS["light"]), set(theme.TOKENS["dark"]))

    def test_preference_resolves_to_mode(self):
        self.assertEqual(theme.resolve_mode("light", True), "light")
        self.assertEqual(theme.resolve_mode("dark", False), "dark")
        self.assertEqual(theme.resolve_mode("system", True), "dark")
        self.assertEqual(theme.resolve_mode("system", False), "light")
        self.assertEqual(theme.resolve_mode("nonsense", False), "light")

    def test_stylesheet_renders(self):
        template = _read(DATA, "qt", "style.qss")
        self.assertEqual(template.count("{"), template.count("}"))

        for mode in ["light", "dark"]:
            stylesheet = theme.render_stylesheet(template, mode, DATA)
            self.assertNotIn("[data]", stylesheet)
            self.assertIsNone(re.search(r"@[a-z_0-9]+@", stylesheet))

            for path in re.findall(r"url\(([^)]+)\)", stylesheet):
                self.assertTrue(os.path.exists(path.strip("\"'")), path)

    def test_unknown_token_is_an_error(self):
        with self.assertRaises(KeyError):
            theme.render_stylesheet("a { color: @missing@; }", "light", DATA)

    def test_fonts_are_bundled(self):
        for filename in theme.BUNDLED_FONTS:
            self.assertTrue(os.path.exists(os.path.join(DATA, "qt", "fonts", filename)), filename)

    def test_text_contrast(self):
        pairs = [("text", background) for background in ["ground", "surface", "side", "sunk", "tint", "hover", "haze"]]
        pairs += [("text2", background) for background in ["ground", "surface", "side", "sunk", "tint", "hover", "haze"]]
        pairs += [("on", "accent"), ("on", "accent_hover"), ("danger", "danger_bg")]

        for mode, tokens in theme.TOKENS.items():
            for foreground, background in pairs:
                ratio = _contrast(tokens[foreground], tokens[background])
                with self.subTest(mode=mode, pair=(foreground, background), ratio=round(ratio, 2)):
                    self.assertGreaterEqual(ratio, 4.5)

    def test_control_and_focus_contrast(self):
        for mode, tokens in theme.TOKENS.items():
            for foreground in ["ctl", "accent"]:
                for background in ["ground", "surface", "side"]:
                    ratio = _contrast(tokens[foreground], tokens[background])
                    with self.subTest(mode=mode, pair=(foreground, background), ratio=round(ratio, 2)):
                        self.assertGreaterEqual(ratio, 3)


class InterfaceFilesTest(unittest.TestCase):
    def setUp(self):
        self.ui_files = glob.glob(os.path.join(DATA, "qt", "*.ui"))

    def _names(self, path):
        return {element.get("name") for element in ElementTree.parse(path).iter() if element.get("name")}

    def test_widgets_used_by_the_controller_exist(self):
        names = set()
        for path in self.ui_files:
            names |= self._names(path)

        patterns = [
            r"findChild\(\s*\w+\s*,\s*\"(\w+)\"\s*\)",
            r"\[\"\w+\", \"\w+\", Q\w+, \"(\w+)\""
        ]
        for path, source in _controller_sources().items():
            for pattern in patterns:
                for name in re.findall(pattern, source):
                    self.assertIn(name, names, f"{name} used in {os.path.basename(path)}")

    def test_main_window_actions_exist(self):
        names = self._names(os.path.join(DATA, "qt", "main.ui"))
        pattern = r"(?:_bind_item|_set_icon|_enable_action)\(\"(\w+)\"|findChild\(QAction, \"(action\w+)\"\)"

        for filename in ["polychromatic-controller", os.path.join("polychromatic", "controller", "menubar.py")]:
            for groups in re.findall(pattern, _read(ROOT, filename)):
                name = groups[0] or groups[1]
                self.assertIn(name, names, f"{name} used in {filename}")

    def test_roles_are_styled(self):
        stylesheet = _read(DATA, "qt", "style.qss")
        roles = set()

        for source in _controller_sources().values():
            roles |= set(re.findall(r"setProperty\(\"role\", \"(\w+)\"\)", source))
            roles |= set(re.findall(r"set_role\(\w+, \"(\w+)\"\)", source))
            roles |= set(re.findall(r"components\.label\(.*?, \"(\w+)\"(?:, (?:True|False))?\)", source))

        for path in self.ui_files:
            for element in ElementTree.parse(path).iter("property"):
                if element.get("name") == "role":
                    roles.add(element.find("string").text)

        for role in roles:
            self.assertIn(f"[role=\"{role}\"]", stylesheet, role)


class ShapeTest(unittest.TestCase):
    """
    Mechanical checks that keep the interface consistent.
    """
    # Small parts, controls, cards, pills (half of their height), and the
    # sizes of handles and scroll bars
    RADII = {0, 3, 4, 7, 8, 10, 12, 15, 16, 18, 20}

    def setUp(self):
        self.stylesheet = _read(DATA, "qt", "style.qss")

    def test_corner_radii_follow_the_scale(self):
        radii = {int(value) for value in re.findall(r"border-radius:\s*(\d+)", self.stylesheet)}
        self.assertEqual(radii - self.RADII, set())

    def test_only_the_hero_has_a_gradient(self):
        self.assertEqual(len(re.findall(r"gradient\(", self.stylesheet)), 1)
        self.assertIn("gradient", re.search(r"QFrame\[role=\"hero\"\]\s*\{[^}]*\}", self.stylesheet).group(0))

    def test_no_emoji_in_the_interface_code(self):
        for path, source in _controller_sources().items():
            for character in set(source):
                self.assertFalse(0x1F000 <= ord(character) <= 0x1FAFF or 0x2600 <= ord(character) <= 0x27BF, f"{character} in {os.path.basename(path)}")


class MotionTest(unittest.TestCase):
    def test_mix_stays_between_the_values(self):
        self.assertEqual(motion.mix(10, 20, 0), 10)
        self.assertEqual(motion.mix(10, 20, 1), 20)
        self.assertEqual(motion.mix(10, 20, 0.5), 15)
        self.assertEqual(motion.mix(10, 20, 3), 20)
        self.assertEqual(motion.mix(10, 20, -1), 10)

    def test_colours_blend_and_end_exactly(self):
        self.assertEqual(motion.mix_hex("#000000", "#FFFFFF", 0), "#000000")
        self.assertEqual(motion.mix_hex("#102030", "#A0B0C0", 1), "#A0B0C0")
        self.assertEqual(motion.mix_hex("#000000", "#FEFEFE", 0.5), "#7F7F7F")
        self.assertEqual(motion.mix_hex("#FF0000", "#FF0000", 0.3), "#FF0000")

    def test_animations_can_be_switched_off(self):
        motion.set_enabled(False)
        try:
            self.assertFalse(motion.is_enabled())
            # Does nothing, without needing Qt
            motion.fade_in(object())
        finally:
            motion.set_enabled(True)
        self.assertTrue(motion.is_enabled())

    def test_durations_are_short(self):
        self.assertLessEqual(motion.DURATION, 300)
        self.assertLessEqual(motion.DURATION_SHORT, motion.DURATION)

    def test_preference_exists(self):
        names = set()
        for element in ElementTree.parse(os.path.join(DATA, "qt", "preferences.ui")).iter():
            names.add(element.get("name"))
        self.assertIn("Animations", names)


class LightingTest(unittest.TestCase):
    def zone(self, effect, **kwargs):
        return lighting.ZoneLighting("main", effect, **kwargs)

    def test_off_is_dark(self):
        self.assertEqual(lighting.colour_at(self.zone("none"), 1, 0.5, 0.5)[1], 0)

    def test_static_shows_the_chosen_colour_everywhere(self):
        zone = self.zone("static", colours=["#123456"])
        for x in (0, 0.5, 1):
            self.assertEqual(lighting.colour_at(zone, 9, x, 0.5), ("#123456", 1.0))

    def test_three_colours_are_left_centre_right(self):
        zone = self.zone("static", colours=["#FF0000", "#00FF00", "#0000FF"])
        self.assertEqual(lighting.colour_at(zone, 0, 0.0, 0.5)[0], "#FF0000")
        self.assertEqual(lighting.colour_at(zone, 0, 0.5, 0.5)[0], "#00FF00")
        self.assertEqual(lighting.colour_at(zone, 0, 1.0, 0.5)[0], "#0000FF")

    def test_spectrum_changes_over_time_but_not_across_the_device(self):
        zone = self.zone("spectrum")
        self.assertEqual(lighting.colour_at(zone, 1, 0, 0)[0], lighting.colour_at(zone, 1, 1, 1)[0])
        self.assertNotEqual(lighting.colour_at(zone, 0, 0, 0)[0], lighting.colour_at(zone, 2, 0, 0)[0])

    def test_spectrum_repeats_after_one_period(self):
        zone = self.zone("spectrum")
        self.assertEqual(lighting.colour_at(zone, 0, 0, 0)[0],
                         lighting.colour_at(zone, lighting.SPECTRUM_PERIOD, 0, 0)[0])

    def test_wave_varies_across_the_device(self):
        zone = self.zone("wave")
        self.assertNotEqual(lighting.colour_at(zone, 0, 0.1, 0.5)[0], lighting.colour_at(zone, 0, 0.6, 0.5)[0])

    def test_wave_direction_reverses_the_travel(self):
        # A feature of the wave at x=0.2 moves to larger x going right
        # and smaller x going left.
        period = lighting.SPECTRUM_PERIOD
        right = self.zone("wave", direction=1)
        left = self.zone("wave", direction=-1)
        start = lighting.colour_at(right, 0, 0.2, 0.5)[0]
        self.assertEqual(lighting.colour_at(right, period * 0.1, 0.3, 0.5)[0], start)
        self.assertEqual(lighting.colour_at(left, period * 0.1, 0.1, 0.5)[0],
                         lighting.colour_at(left, 0, 0.2, 0.5)[0])

    def test_vertical_wave_ignores_x(self):
        zone = self.zone("wave", axis="y")
        self.assertEqual(lighting.colour_at(zone, 0, 0.1, 0.4)[0], lighting.colour_at(zone, 0, 0.9, 0.4)[0])
        self.assertNotEqual(lighting.colour_at(zone, 0, 0.5, 0.1)[0], lighting.colour_at(zone, 0, 0.5, 0.7)[0])

    def test_wheel_depends_on_the_angle(self):
        zone = self.zone("wheel")
        self.assertNotEqual(lighting.colour_at(zone, 0, 1.0, 0.5)[0], lighting.colour_at(zone, 0, 0.0, 0.5)[0])
        self.assertEqual(lighting.colour_at(zone, 0, 1.0, 0.5)[0], lighting.colour_at(zone, 0, 0.9, 0.5)[0])

    def test_breathing_goes_dark_and_comes_back(self):
        zone = self.zone("breath", colours=["#336699"], variant="single")
        self.assertAlmostEqual(lighting.colour_at(zone, 0, 0, 0)[1], 0, places=6)
        self.assertAlmostEqual(lighting.colour_at(zone, 2.0, 0, 0)[1], 1, places=6)
        self.assertEqual(lighting.colour_at(zone, 2.0, 0, 0)[0], "#336699")

    def test_two_colour_breathing_alternates(self):
        zone = self.zone("breath", colours=["#FF0000", "#0000FF"], variant="dual")
        first = lighting.colour_at(zone, 2.0, 0, 0)[0]
        second = lighting.colour_at(zone, 6.0, 0, 0)[0]
        self.assertEqual({first, second}, {"#FF0000", "#0000FF"})

    def test_blinking_is_on_then_off(self):
        zone = self.zone("blinking", colours=["#FFFFFF"])
        self.assertEqual(lighting.colour_at(zone, 0.1, 0, 0)[1], 1.0)
        self.assertEqual(lighting.colour_at(zone, 0.9, 0, 0)[1], 0.0)

    def test_reactive_fades_faster_when_fast(self):
        fast = self.zone("reactive", colours=["#FF00FF"], speed=0.5)
        slow = self.zone("reactive", colours=["#FF00FF"], speed=2)
        count = 3
        for seconds in [step / 10 for step in range(0, 60)]:
            for zone in (fast, slow):
                intensity = lighting.colour_at(zone, seconds, 0.5, 0.5, 0, count)[1]
                self.assertTrue(0 <= intensity <= 1)
        # Over the same moments the slower fade has more light on average
        def average(zone):
            values = [lighting.colour_at(zone, step / 10, 0.5, 0.5, 0, count)[1] for step in range(0, 200)]
            return sum(values) / len(values)
        self.assertGreater(average(slow), average(fast))

    def test_everything_stays_in_range(self):
        for effect in ("static", "on", "spectrum", "wave", "wheel", "breath", "pulsate", "blinking",
                       "reactive", "ripple", "starlight", "software", "none", "unknown"):
            zone = self.zone(effect, colours=["#FF0000", "#00FF00"], variant="random", speed=2)
            for step in range(0, 80):
                colour, intensity = lighting.colour_at(zone, step * 0.37, (step % 7) / 6, (step % 5) / 4, step, 87, 3.0)
                self.assertRegex(colour, r"^#[0-9A-F]{6}$")
                self.assertTrue(0 <= intensity <= 1, (effect, intensity))

    def test_same_time_gives_the_same_picture(self):
        zone = self.zone("starlight", colours=["#FFFFFF"], variant="random", speed=2)
        first = [lighting.colour_at(zone, 4.2, 0, 0, i, 87) for i in range(87)]
        second = [lighting.colour_at(zone, 4.2, 0, 0, i, 87) for i in range(87)]
        self.assertEqual(first, second)

    def test_brightness_scales_the_colour(self):
        dim = self.zone("static", colours=["#FFFFFF"], level=0.25)
        full = self.zone("static", colours=["#FFFFFF"], level=1)
        off = self.zone("static", colours=["#FFFFFF"], level=0)
        self.assertEqual(lighting.lit_colour(full, 0, "#000000", 0, 0), "#FFFFFF")
        self.assertEqual(lighting.lit_colour(off, 0, "#000000", 0, 0), "#000000")
        self.assertEqual(lighting.lit_colour(dim, 0, "#000000", 0, 0), "#404040")

    def test_still_picture_of_animated_effects_is_lit(self):
        for effect in ("breath", "pulsate", "reactive", "ripple", "starlight"):
            zone = self.zone(effect, colours=["#FF0000"], variant="single", speed=2)
            lit = max(lighting.colour_at(zone, lighting.still_time(zone), (i % 9) / 8, (i % 5) / 4, i, 87, 3.0)[1]
                      for i in range(87))
            self.assertGreater(lit, 0.2, effect)

    def test_keyboard_layout_is_full_size(self):
        keys, width, height = lighting.keyboard_layout()
        self.assertEqual(len(keys), 87)
        self.assertEqual(width, 18.25)
        for x, y, w, h in keys:
            self.assertGreaterEqual(x, 0)
            self.assertLessEqual(x + w, width + 1e-9)
        # No two keys overlap
        for first in range(len(keys)):
            for second in range(first + 1, len(keys)):
                a, b = keys[first], keys[second]
                if a[1] == b[1]:
                    self.assertTrue(a[0] + a[2] <= b[0] + 1e-9 or b[0] + b[2] <= a[0] + 1e-9)

    def test_arrow_keys_sit_under_the_navigation_block(self):
        keys, width, height = lighting.keyboard_layout()
        last_row = max(key[1] for key in keys)
        arrows = [key for key in keys if key[1] == last_row and key[0] >= 15]
        self.assertEqual([key[0] for key in arrows], [15.25, 16.25, 17.25])
        up = [key for key in keys if key[1] == last_row - 1 and key[0] >= 15]
        self.assertEqual([key[0] for key in up], [16.25])

    def test_wave_parameters_become_direction_and_axis(self):
        up = lighting.describe("main", "wave", 1, form_factor="mouse")
        down = lighting.describe("main", "wave", 2, form_factor="mouse")
        right = lighting.describe("main", "wave", "1", form_factor="keyboard")
        self.assertEqual((up.axis, up.direction), ("y", 1))
        self.assertEqual((down.axis, down.direction), ("y", -1))
        self.assertEqual((right.axis, right.direction), ("x", 1))

    def test_effect_parameters_become_speed_and_variant(self):
        self.assertEqual(lighting.describe("main", "reactive", 1).speed, 0.5)
        self.assertEqual(lighting.describe("main", "reactive", 4).speed, 2.0)
        star = lighting.describe("main", "starlight", "dual:1")
        self.assertEqual((star.variant, star.speed), ("dual", 1))
        self.assertEqual(lighting.describe("main", "breath", "random").variant, "random")
        self.assertEqual(lighting.describe("main", "breath", None).variant, "")
        self.assertEqual(lighting.describe("main", "starlight", "junk").speed, 2)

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

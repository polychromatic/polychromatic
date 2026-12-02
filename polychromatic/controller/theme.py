# Polychromatic is licensed under the GPLv3.
"""
Light and dark themes for the Controller.

Both themes share one stylesheet template (data/qt/style.qss) containing
@name@ tokens. Qt is imported inside functions, so the colour logic can be
tested on systems without PyQt6.
"""

import os
import re

MODE_SYSTEM = "system"
MODE_LIGHT = "light"
MODE_DARK = "dark"
PREFERENCES = [MODE_SYSTEM, MODE_LIGHT, MODE_DARK]

TOKENS = {
    MODE_LIGHT: {
        "ground": "#F2F4F8",
        "surface": "#FFFFFF",
        "side": "#E8EDF5",
        "sunk": "#EEF2F7",
        "text": "#0B2136",
        "text2": "#46586F",
        "faint": "#8A98AC",         # Disabled text only
        "accent": "#14659F",
        "accent_hover": "#115787",
        "on": "#FFFFFF",
        "tint": "#DCEBF8",
        "hover": "#E3EAF3",
        "ctl": "#6B7D96",
        "line": "#E2E6EC",
        "danger": "#A32D17",
        "danger_bg": "#FBEAE6",
        "haze": "#CFE4F8",
    },
    MODE_DARK: {
        "ground": "#0A1224",
        "surface": "#111C33",
        "side": "#08101F",
        "sunk": "#17243F",
        "text": "#EEF3FA",
        "text2": "#A9B8D0",
        "faint": "#5E6F90",
        "accent": "#72B8F7",
        "accent_hover": "#8EC7F9",
        "on": "#06142A",
        "tint": "#183761",
        "hover": "#1D2D4E",
        "ctl": "#6C80A6",
        "line": "#263045",
        "danger": "#FFA896",
        "danger_bg": "#3A1C22",
        "haze": "#17406F",
    }
}

FONT_FAMILIES = ["Inter", "Ubuntu", "Cantarell", "Noto Sans"]
BUNDLED_FONTS = ["Inter-Light.otf", "Inter-Regular.otf", "Inter-Medium.otf", "Inter-SemiBold.otf"]


def resolve_mode(preference, system_is_dark):
    """
    Return "light" or "dark" for a stored preference.
    """
    if preference in [MODE_LIGHT, MODE_DARK]:
        return preference
    return MODE_DARK if system_is_dark else MODE_LIGHT


def render_stylesheet(template, mode, data_dir):
    """
    Substitute the tokens in the stylesheet template. Unknown tokens raise
    KeyError, so mistakes are not silently shipped to Qt.
    """
    values = dict(TOKENS[mode], mode=mode)
    stylesheet = template.replace("[data]", data_dir)
    return re.sub(r"@([a-z_0-9]+)@", lambda match: values[match.group(1)], stylesheet)


class ThemeManager(object):
    """
    Applies the theme to the whole application and keeps it up to date.
    """
    def __init__(self, appdata, qapp):
        from PyQt6.QtGui import QFontDatabase, QPalette

        self.appdata = appdata
        self.qapp = qapp
        self.listeners = []
        self.mode = MODE_DARK

        # Remember the desktop's own colours before they are replaced
        window = qapp.palette().color(QPalette.ColorRole.Window)
        self._initial_system_dark = window.lightness() < 128

        for filename in BUNDLED_FONTS:
            QFontDatabase.addApplicationFont(os.path.join(appdata.paths.data_dir, "qt", "fonts", filename))

        qapp.setStyle("Fusion")

        # Follow the desktop while running (Qt 6.5 and later)
        hints = qapp.styleHints()
        if hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(self._system_changed)

    @property
    def preference(self):
        value = self.appdata.preferences["controller"].get("theme", MODE_SYSTEM)
        return value if value in PREFERENCES else MODE_SYSTEM

    @property
    def tokens(self):
        return TOKENS[self.mode]

    def system_is_dark(self):
        from PyQt6.QtCore import Qt

        hints = self.qapp.styleHints()
        if hasattr(hints, "colorScheme"):
            scheme = hints.colorScheme()
            if scheme == Qt.ColorScheme.Dark:
                return True
            if scheme == Qt.ColorScheme.Light:
                return False
        return self._initial_system_dark

    def _system_changed(self, *args):
        if self.preference == MODE_SYSTEM:
            self.apply()

    def apply(self):
        """
        Apply the preferred theme, then tell listeners to redraw anything
        that holds its own colours, such as icons.
        """
        from PyQt6.QtGui import QFont

        from . import motion
        motion.set_enabled(self.appdata.preferences["controller"].get("animations", True))

        self.mode = resolve_mode(self.preference, self.system_is_dark())
        tokens = self.tokens

        # Colours used to recolour the SVG icons
        self.appdata.normal_colour = tokens["text2"]
        self.appdata.disabled_colour = tokens["faint"]
        self.appdata.active_colour = tokens["accent"]
        self.appdata.selected_colour = tokens["text"]
        self.appdata.secondary_colour_active = tokens["ctl"]
        self.appdata.secondary_colour_inactive = tokens["ctl"]

        font = QFont()
        font.setFamilies(FONT_FAMILIES)
        font.setPointSizeF(10.5)
        self.qapp.setFont(font)
        self.qapp.setPalette(self._build_palette())

        with open(os.path.join(self.appdata.paths.data_dir, "qt", "style.qss"), "r") as f:
            template = f.read()
        self.qapp.setStyleSheet(render_stylesheet(template, self.mode, self.appdata.paths.data_dir))

        for listener in self.listeners:
            listener()

    def set_preference(self, preference):
        """
        Save and apply a new theme preference.
        """
        from .. import preferences

        data = preferences.load_file(self.appdata.paths.preferences)
        data["controller"]["theme"] = preference
        preferences.save_file(self.appdata.paths.preferences, data)
        self.appdata.preferences["controller"]["theme"] = preference
        self.apply()

    def toggle(self):
        self.set_preference(MODE_LIGHT if self.mode == MODE_DARK else MODE_DARK)

    def _build_palette(self):
        from PyQt6.QtGui import QColor, QPalette

        tokens = self.tokens
        palette = QPalette()
        roles = {
            "Window": "ground",
            "WindowText": "text",
            "Base": "surface",
            "AlternateBase": "sunk",
            "ToolTipBase": "surface",
            "ToolTipText": "text",
            "PlaceholderText": "text2",
            "Text": "text",
            "Button": "surface",
            "ButtonText": "text",
            "BrightText": "danger",
            "Link": "accent",
            "LinkVisited": "accent",
            "Highlight": "accent",
            "HighlightedText": "on",
            "Mid": "ctl",
        }
        for role, token in roles.items():
            palette.setColor(getattr(QPalette.ColorRole, role), QColor(tokens[token]))

        for role in ["WindowText", "Text", "ButtonText"]:
            palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(tokens["faint"]))

        return palette

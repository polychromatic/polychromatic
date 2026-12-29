# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Battery-level fan control, Razer performance modes and battery health
optimizer support for Polychromatic.

The package is shared between the privileged ``polychromatic-fan-daemon`` and
the Controller GUI's Fan tab. Only the daemon accesses privileged hardware;
the GUI and other clients communicate over a Unix socket.
"""

__version__ = "0.9.8"

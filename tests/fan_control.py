# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Mock-only tests for the fan control daemon/core/GUI plumbing.

No test in this module opens real hardware: all hardware backends are
simulated or scripted, and all sockets/state files live in temporary
directories.
"""

import copy
import grp
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from dataclasses import replace
from pathlib import Path
from unittest import mock

from polychromatic.fan_control import client as fan_client
from polychromatic.fan_control import daemon as fan_daemon
from polychromatic.fan_control import hardware as fan_hardware
from polychromatic.fan_control import models, power, protocol, sensors, state

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DAEMON_SCRIPT = os.path.join(ROOT, "polychromatic-fan-daemon")


def _ok_response(request: protocol.Report, *, args=None, data_size=None) -> bytes:
    response = protocol.Report(
        request.command_class,
        request.command_id,
        request.args[:request.data_size] if args is None else args,
        status=protocol.Status.SUCCESS,
        transaction_id=request.transaction_id,
        data_size=request.data_size if data_size is None else data_size,
    )
    return response.to_feature_report()


class TestProtocol(unittest.TestCase):
    def test_feature_report_layout_and_checksum(self):
        report = protocol.set_power_mode(protocol.Zone.FAN1, 4, True)
        buf = report.to_feature_report()
        self.assertEqual(len(buf), protocol.REPORT_LEN)
        self.assertEqual(buf[0], 0x00)
        self.assertEqual(buf[1], protocol.Status.NEW)
        self.assertEqual(buf[2], 0x1F)
        self.assertEqual(buf[3:6], b"\x00\x00\x00")
        self.assertEqual(buf[6], 4)
        self.assertEqual(buf[7], 0x0D)
        self.assertEqual(buf[8], 0x02)
        self.assertEqual(buf[9:13], bytes((0, 1, 4, 1)))
        self.assertEqual(buf[89], protocol.checksum(buf))
        self.assertEqual(buf[90], 0x00)
        expected_crc = 0
        for byte in buf[3:89]:
            expected_crc ^= byte
        self.assertEqual(buf[89], expected_crc)

    def test_command_vectors(self):
        cases = [
            (protocol.set_power_mode(2, 0, False), 0x0D, 0x02, bytes((0, 2, 0, 0))),
            (protocol.set_fan_rpm(1, 44), 0x0D, 0x01, bytes((0, 1, 44))),
            (protocol.get_fan_setpoint(2), 0x0D, 0x81, bytes((0, 2, 0))),
            (protocol.get_fan_actual_rpm(1), 0x0D, 0x88, bytes((0, 1, 0))),
            (protocol.set_cpu_boost(3), 0x0D, 0x07, bytes((0, 1, 3))),
            (protocol.set_gpu_boost(2), 0x0D, 0x07, bytes((0, 2, 2))),
            (protocol.set_bho(True, 80), 0x07, 0x12, bytes((0x80 | 80,))),
            (protocol.set_bho(False, 50), 0x07, 0x12, bytes((50,))),
            (protocol.get_bho(), 0x07, 0x92, bytes((0,))),
        ]
        for report, command_class, command_id, args in cases:
            buf = report.to_feature_report()
            self.assertEqual((report.command_class, report.command_id), (command_class, command_id))
            self.assertEqual(report.data_size, len(args))
            self.assertEqual(buf[9:9 + len(args)], args)
        parsed = protocol.from_feature_report(protocol.set_bho(True, 80).to_feature_report())
        self.assertEqual(parsed.args[0], 0xD0)
        self.assertEqual(parsed.status, protocol.Status.NEW)

    def test_rejects_argument_overflow(self):
        with self.assertRaises(ValueError):
            protocol.Report(0x0D, 0x01, bytes(81))

    def test_response_validation_errors(self):
        request = protocol.set_fan_rpm(1, 44)
        good = bytearray(_ok_response(request))

        mutations = []
        mutations.append(("length", good[:90]))
        bad = bytearray(good)
        bad[0] = 1
        mutations.append(("report id", bad))
        bad = bytearray(good)
        bad[3:5] = b"\x00\x01"
        mutations.append(("multi-packet", bad))
        bad = bytearray(good)
        bad[5] = 1
        mutations.append(("protocol", bad))
        bad = bytearray(good)
        bad[6] = 81
        mutations.append(("data size", bad))
        bad = bytearray(good)
        bad[89] ^= 0x01
        mutations.append(("CRC", bad))

        for label, wrong in mutations:
            with self.assertRaises(protocol.ReportError, msg=label) as caught:
                protocol.from_feature_report(bytes(wrong))
            if label != "data size":
                # checksum covers bytes 3..88, so some mutations also fail CRC;
                # all are rejected either way.
                self.assertIsInstance(caught.exception, protocol.ReportError)

        # Several fields are covered by the checksum; recompute it so the
        # response-level checks are exercised directly.
        def resign(buf):
            buf = bytearray(buf)
            buf[89] = protocol.checksum(buf)
            return bytes(buf)

        wrong_transaction = bytearray(good)
        wrong_transaction[2] = 0x1E
        for label, wrong in [
            ("transaction id", resign(wrong_transaction)),
        ]:
            with self.assertRaises(protocol.ReportError, msg=label):
                protocol.response_from_feature_report(request, wrong)

        wrong_command = bytearray(good)
        wrong_command[8] = 0x02
        wrong_size = bytearray(good)
        wrong_size[6] = 4
        wrong_size[9 + 3] = 0
        for label, wrong in [
            ("command", resign(wrong_command)),
            ("response data size", resign(wrong_size)),
        ]:
            with self.assertRaises(protocol.ReportError, msg=label):
                protocol.response_from_feature_report(request, wrong)

        # Responses are matched on command class/id, transaction id and data
        # size; the EC echoes command arguments back to the caller.
        response = protocol.response_from_feature_report(
            request, _ok_response(protocol.set_fan_rpm(1, 45))
        )
        self.assertEqual(response.status, protocol.Status.SUCCESS)
        self.assertEqual(response.args[2], 45)

        response = protocol.response_from_feature_report(request, _ok_response(request))
        self.assertEqual(response.status, protocol.Status.SUCCESS)
        self.assertEqual(response.args[2], 44)

    def test_command_retry_rules(self):
        request = protocol.set_fan_rpm(1, 30)
        responses = deque([
            _ok_response_replace(request, protocol.Status.BUSY),
            _ok_response(request),
        ])
        calls = []
        waits = []

        def exchange():
            calls.append(1)
            return responses.popleft()

        result = protocol.command_with_retry(request, exchange, wait=waits.append)
        self.assertEqual(result.status, protocol.Status.SUCCESS)
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [0.02])

        # Busy twice is the last attempt; no final wait.
        calls = []
        waits = []

        def always_busy():
            calls.append(1)
            return _ok_response_replace(request, protocol.Status.BUSY)

        with self.assertRaises(RuntimeError) as caught:
            protocol.command_with_retry(request, always_busy, wait=waits.append)
        self.assertIn("busy after 2 attempts", str(caught.exception))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(waits), 1)

        # Non-busy EC statuses and transport errors are not retried.
        for replay in [
            lambda: _ok_response_replace(request, protocol.Status.NOT_SUPPORTED),
            lambda: _ok_response_replace(request, protocol.Status.FAILURE),
            lambda: _ok_response_replace(request, protocol.Status.TIMEOUT),
            lambda: (_ for _ in ()).throw(OSError("device removed")),
        ]:
            calls = []
            waits = []

            def once(replay=replay):
                calls.append(1)
                return replay() if not isinstance(replay, type(lambda: 0)) or True else None

            # Wrap explicitly to count one exchange.
            def exchange_once(replay=replay, counter=calls):
                counter.append(1)
                return replay()

            with self.assertRaises((RuntimeError, OSError)):
                protocol.command_with_retry(request, exchange_once, wait=waits.append)
            self.assertEqual(len(calls), 1)
            self.assertEqual(waits, [])

        # Malformed responses get exactly one retry.
        good = _ok_response(request)
        corrupt = bytearray(good)
        corrupt[89] ^= 1
        calls = []
        waits = []

        def malformed_then_good():
            calls.append(1)
            return bytes(corrupt) if len(calls) == 1 else good

        result = protocol.command_with_retry(request, malformed_then_good, wait=waits.append)
        self.assertEqual(result.status, protocol.Status.SUCCESS)
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [0.02])

        calls = []
        waits = []

        def always_malformed():
            calls.append(1)
            return bytes(corrupt)

        with self.assertRaises(protocol.ReportError) as caught:
            protocol.command_with_retry(request, always_malformed, wait=waits.append)
        self.assertIn("invalid EC response", str(caught.exception))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(waits), 1)

        result = protocol.command_with_retry(
            request, lambda: good, wait=lambda _delay: self.fail("unexpected retry")
        )
        self.assertEqual(result.status, protocol.Status.SUCCESS)

    def test_custom_frame_commands_get_five_attempts(self):
        frame = protocol.Report(
            0x03, 0x0B, bytes((0x01, 0x00, 0x00)), transaction_id=0xFF
        )
        calls = []
        waits = []

        def busy_four_times():
            calls.append(1)
            status = protocol.Status.BUSY if len(calls) < 5 else protocol.Status.SUCCESS
            return _ok_response_replace(frame, status)

        result = protocol.command_with_retry(frame, busy_four_times, wait=waits.append)
        self.assertEqual(result.status, protocol.Status.SUCCESS)
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(waits), 4)

        calls = []
        waits = []

        def always_busy():
            calls.append(1)
            return _ok_response_replace(frame, protocol.Status.BUSY)

        with self.assertRaises(RuntimeError) as caught:
            protocol.command_with_retry(frame, always_busy, wait=waits.append)
        self.assertIn("busy after 5 attempts", str(caught.exception))
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(waits), 4)

        # 0x0A activation with args [0x05, 0x00] is also a custom-frame command.
        activation = protocol.Report(
            0x03, 0x0A, bytes((0x05, 0x00)), transaction_id=0xFF
        )
        calls = []
        with self.assertRaises(RuntimeError):
            protocol.command_with_retry(
                activation,
                lambda: (calls.append(1), _ok_response_replace(activation, protocol.Status.BUSY))[1],
                wait=lambda _delay: None,
            )
        self.assertEqual(len(calls), 5)


def _ok_response_replace(request, status):
    response = protocol.Report(
        request.command_class,
        request.command_id,
        request.args[:request.data_size],
        status=status,
        transaction_id=request.transaction_id,
        data_size=request.data_size,
    )
    return response.to_feature_report()


class TestModels(unittest.TestCase):
    def test_known_models_and_fallback(self):
        self.assertTrue(models.MODELS)
        self.assertIsNone(models.by_pid(0x0083), "Razer mice must not be laptops")
        self.assertIsNone(models.by_pid(0x0000))
        blade = models.by_pid(0x028B)
        self.assertIsNotNone(blade)
        self.assertEqual(blade.name, "Razer Blade 17 2022")
        self.assertEqual((blade.fan_rpm_min, blade.fan_rpm_max), (3500, 5000))
        self.assertFalse(blade.has_bho)
        self.assertTrue(blade.has_cpu_boost_oc)
        self.assertEqual(models.FALLBACK.pid, 0x0000)
        self.assertEqual((models.FALLBACK.fan_rpm_min, models.FALLBACK.fan_rpm_max), (2200, 5000))
        self.assertEqual(len({model.pid for model in models.MODELS}), len(models.MODELS))
        self.assertGreaterEqual(len(models.MODELS), 40)


class TestState(unittest.TestCase):
    def setUp(self):
        self.info = models.ModelInfo(
            name="test laptop",
            device_present=True,
            verified=True,
            mock=True,
            fan_rpm_min=2200,
            fan_rpm_max=5000,
            has_cpu_boost_oc=True,
            has_bho=True,
            has_logo=True,
        )
        self.no_oc_info = replace(self.info, has_cpu_boost_oc=False)
        self.no_device_info = models.ModelInfo(
            name="No Razer device found (retrying)",
            device_present=False,
            verified=False,
            mock=False,
            fan_rpm_min=0,
            fan_rpm_max=0,
            has_cpu_boost_oc=False,
            has_bho=False,
            has_logo=False,
        )

    def test_normalize_rpm(self):
        self.assertEqual(state.normalize_rpm(1000, 2200, 5000), 2200)
        self.assertEqual(state.normalize_rpm(9000, 2200, 5000), 5000)
        self.assertEqual(state.normalize_rpm(3333, 2200, 5000), 3300)
        self.assertEqual(state.normalize_rpm(3350, 2200, 5000), 3400)
        self.assertEqual(state.normalize_rpm(2249, 2200, 5000), 2200)
        self.assertEqual(state.normalize_rpm(2250, 2200, 5000), 2300)
        self.assertEqual(state.normalize_rpm(4950, 2200, 5000), 5000)

    def test_normalize_fan_modes_and_errors(self):
        self.assertEqual(state.normalize_fan({"mode": "auto"}, self.info), {"mode": "auto"})
        self.assertEqual(
            state.normalize_fan({"mode": "manual", "rpm": 3333}, self.info),
            {"mode": "manual", "rpm": 3300},
        )
        curve = state.normalize_fan({
            "mode": "curve",
            "points": [
                {"temp_c": 40, "rpm": 2200},
                {"temp_c": 90, "rpm": 5000},
            ],
        }, self.info)
        self.assertEqual(curve["mode"], "curve")
        self.assertEqual(len(curve["points"]), 2)

        invalid = [
            {"mode": "warp"},
            {"mode": "manual"},
            {"mode": "manual", "rpm": True},
            {"mode": "manual", "rpm": -1},
            {"mode": "manual", "rpm": 70000},
            {"mode": "curve"},
            {"mode": "curve", "points": [{"temp_c": 40, "rpm": 2200}]},
            {"mode": "curve", "points": [
                {"temp_c": 40 + i, "rpm": 2200 + i * 10} for i in range(9)
            ]},
            {"mode": "curve", "points": [
                {"temp_c": 29, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
            ]},
            {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 2200}, {"temp_c": 101, "rpm": 5000}
            ]},
            {"mode": "curve", "points": [
                {"temp_c": 50, "rpm": 2200}, {"temp_c": 50, "rpm": 3000}
            ]},
            {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 3000}, {"temp_c": 50, "rpm": 2900}
            ]},
            {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 2200}, {"temp_c": 50, "rpm": 70000}
            ]},
        ]
        for fan in invalid:
            with self.assertRaises(ValueError, msg=repr(fan)):
                state.normalize_fan(fan, self.info)

        with self.assertRaises(ValueError):
            state.normalize_fan({"mode": "manual", "rpm": 3000}, self.no_device_info)
        self.assertEqual(
            state.normalize_fan({"mode": "auto"}, self.no_device_info),
            {"mode": "auto"},
        )

    def test_battery_profile_validation_and_sorting(self):
        defaults = state.default_battery_profiles()
        self.assertEqual(len(defaults), 5)
        self.assertEqual(
            [(band["min_percent"], band["max_percent"]) for band in defaults],
            [(81, 100), (61, 80), (41, 60), (21, 40), (0, 20)],
        )
        validated = state.validate_battery_profiles(defaults, self.info)
        self.assertEqual(validated, defaults)

        # Bands may be submitted in any order; the daemon normalizes high->low.
        reversed_bands = list(reversed(defaults))
        self.assertEqual(
            state.validate_battery_profiles(reversed_bands, self.info),
            defaults,
        )

        # Single band and ten-band boundaries are accepted.
        one = state.validate_battery_profiles([
            {"min_percent": 0, "max_percent": 100, "fan": {"mode": "auto"}}
        ], self.info)
        self.assertEqual(len(one), 1)
        ten = [
            {"min_percent": i * 10, "max_percent": i * 10 + 9,
             "fan": {"mode": "auto"}}
            for i in range(10)
        ]
        ten[-1]["max_percent"] = 100
        self.assertEqual(len(state.validate_battery_profiles(ten, self.info)), 10)

        invalid_sets = [
            [],
            [{"min_percent": 0, "max_percent": 99, "fan": {"mode": "auto"}}],
            [{"min_percent": 1, "max_percent": 100, "fan": {"mode": "auto"}}],
            [
                {"min_percent": 0, "max_percent": 49, "fan": {"mode": "auto"}},
                {"min_percent": 51, "max_percent": 100, "fan": {"mode": "auto"}},
            ],
            [
                {"min_percent": 0, "max_percent": 50, "fan": {"mode": "auto"}},
                {"min_percent": 50, "max_percent": 100, "fan": {"mode": "auto"}},
            ],
            [{"min_percent": 80, "max_percent": 20, "fan": {"mode": "auto"}}],
            [{"min_percent": 0, "max_percent": 100, "fan": {"mode": "manual"}}],
            [{"min_percent": 0, "max_percent": 100, "fan": {"mode": "curve"}}],
            [
                {"min_percent": 0, "max_percent": 100, "fan": {"mode": "auto"}}
                for _ in range(11)
            ],
        ]
        for profiles in invalid_sets:
            with self.assertRaises(ValueError, msg=repr(profiles)):
                state.validate_battery_profiles(profiles, self.info)

        # Software fan modes in bands require a detected Razer device.
        for fan_mode in (
            {"mode": "manual", "rpm": 3000},
            {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
            ]},
        ):
            profiles = [{"min_percent": 0, "max_percent": 100, "fan": fan_mode}]
            with self.assertRaises(ValueError, msg=repr(fan_mode)):
                state.validate_battery_profiles(profiles, self.no_device_info)
        # Auto-only bands remain valid without a device.
        self.assertEqual(
            len(state.validate_battery_profiles(
                [{"min_percent": 0, "max_percent": 100, "fan": {"mode": "auto"}}],
                self.no_device_info,
            )),
            1,
        )

    def test_effective_fan_power_rules(self):
        profiles = [
            {"min_percent": 81, "max_percent": 100, "fan": {"mode": "auto"}},
            {"min_percent": 61, "max_percent": 80,
             "fan": {"mode": "manual", "rpm": 3000}},
            {"min_percent": 41, "max_percent": 60,
             "fan": {"mode": "curve", "points": [
                 {"temp_c": 40, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
             ]}},
            {"min_percent": 21, "max_percent": 40,
             "fan": {"mode": "manual", "rpm": 4000}},
            {"min_percent": 0, "max_percent": 20,
             "fan": {"mode": "manual", "rpm": 5000}},
        ]
        data = state.default_state()
        data["fan"] = {"mode": "manual", "rpm": 4500}
        data["battery_profiles"] = profiles

        for percent, expected_mode in [(100, "auto"), (81, "auto"), (80, "manual"),
                                       (70, "manual"), (61, "manual"), (60, "curve"),
                                       (41, "curve"), (40, "manual"), (21, "manual"),
                                       (20, "manual"), (0, "manual")]:
            fan, source = state.effective_fan(data, False, percent)
            self.assertEqual(fan["mode"], expected_mode, percent)
            self.assertEqual(source["type"], "battery_band")
            self.assertEqual(source["percent"], percent)

        fan, source = state.effective_fan(data, False, 70)
        self.assertEqual(fan["rpm"], 3000)
        self.assertEqual((source["min_percent"], source["max_percent"]), (61, 80))
        # Returned policies are copies, not aliases into state.
        fan["rpm"] = 1
        self.assertEqual(data["battery_profiles"][1]["fan"]["rpm"], 3000)

        for on_ac, percent in [(True, 70), (None, 70), (False, None)]:
            fan, source = state.effective_fan(data, on_ac, percent)
            self.assertEqual(fan, {"mode": "manual", "rpm": 4500})
            self.assertEqual(source, {"type": "manual"})

        data["battery_profiles_enabled"] = False
        fan, source = state.effective_fan(data, False, 70)
        self.assertEqual(fan, {"mode": "manual", "rpm": 4500})
        self.assertEqual(source, {"type": "manual"})

    def test_sanitize_state_drops_unknown_and_fixes_invalid(self):
        clean, changed = state.sanitize_state({}, self.info)
        self.assertTrue(changed)
        self.assertEqual(clean, state.default_state())

        raw = state.default_state()
        raw["unknown_field"] = 1
        raw["perf_mode"] = "warp"
        raw["cpu_boost"] = "boost"
        raw["gpu_boost"] = "boost"
        raw["bho_enabled"] = True
        raw["bho_threshold"] = 99
        raw["fan"] = {"mode": "manual", "rpm": 99999}
        raw["fan_curve"] = [{"temp_c": 50, "rpm": 2500}]
        raw["battery_profiles"] = [
            {"min_percent": 0, "max_percent": 100,
             "fan": {"mode": "curve", "points": [
                 {"temp_c": 40, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
             ]}}
        ]
        clean, changed = state.sanitize_state(raw, self.info)
        self.assertTrue(changed)
        self.assertNotIn("unknown_field", clean)
        self.assertEqual(clean["perf_mode"], "balanced")
        self.assertEqual(clean["cpu_boost"], "boost")  # device supports OC
        self.assertEqual(clean["gpu_boost"], "high")
        self.assertEqual(clean["bho_threshold"], 80)
        # 99999 is outside the wire type (u16), so the invalid policy falls
        # back to Auto.
        self.assertEqual(clean["fan"], {"mode": "auto"})
        self.assertEqual(clean["fan_curve"], [])  # invalid one-point curve dropped
        self.assertEqual(len(clean["battery_profiles"]), 1)
        self.assertEqual(clean["battery_profiles"][0]["fan"]["points"][1]["rpm"], 5000)

        # Valid wire-range RPM values are clamped/rounded to the model limits.
        raw = state.default_state()
        raw["fan"] = {"mode": "manual", "rpm": 9999}
        clean, changed = state.sanitize_state(raw, self.info)
        self.assertEqual(clean["fan"], {"mode": "manual", "rpm": 5000})

        raw["cpu_boost"] = "boost"
        clean, _ = state.sanitize_state(raw, self.no_oc_info)
        self.assertEqual(clean["cpu_boost"], "high")

        no_bho_info = replace(self.info, has_bho=False)
        raw = state.default_state()
        raw["bho_enabled"] = True
        raw["bho_threshold"] = 10
        clean, _ = state.sanitize_state(raw, no_bho_info)
        self.assertFalse(clean["bho_enabled"])
        self.assertEqual(clean["bho_threshold"], 50)

        # Saved curve survives even while Auto/Manual is the active policy.
        raw = state.default_state()
        raw["fan"] = {"mode": "manual", "rpm": 3000}
        raw["fan_curve"] = [
            {"temp_c": 45, "rpm": 2400}, {"temp_c": 85, "rpm": 4800}
        ]
        clean, _ = state.sanitize_state(raw, self.info)
        self.assertEqual(clean["fan"]["mode"], "manual")
        self.assertEqual(len(clean["fan_curve"]), 2)
        self.assertEqual(clean["fan_curve"][1]["rpm"], 4800)

        # Curve policy keeps fan_curve in sync.
        raw = state.default_state()
        raw["fan"] = {"mode": "curve", "points": [
            {"temp_c": 40, "rpm": 2200}, {"temp_c": 80, "rpm": 4600}
        ]}
        clean, _ = state.sanitize_state(raw, self.info)
        self.assertEqual(clean["fan_curve"], clean["fan"]["points"])

    def test_curve_interpolation_vectors(self):
        points = [
            {"temp_c": 40, "rpm": 2200},
            {"temp_c": 70, "rpm": 3400},
            {"temp_c": 90, "rpm": 5000},
        ]
        self.assertEqual(state.curve_target(points, 30.0), 2200)
        self.assertEqual(state.curve_target(points, 40.0), 2200)
        self.assertEqual(state.curve_target(points, 55.0), 2800)
        self.assertEqual(state.curve_target(points, 70.0), 3400)
        self.assertEqual(state.curve_target(points, 80.0), 4200)
        self.assertEqual(state.curve_target(points, 90.0), 5000)
        self.assertEqual(state.curve_target(points, 100.0), 5000)

    def test_state_file_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sub", "state.json")
            data = state.default_state()
            data["fan"] = {"mode": "manual", "rpm": 3300}
            state.save_state(path, data)
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(state.load_state(path), data)
            self.assertEqual(state.load_state(os.path.join(directory, "missing.json")), state.default_state())
            with open(path, "w") as handle:
                handle.write("{not json")
            self.assertEqual(state.load_state(path), state.default_state())
            with open(path, "w") as handle:
                handle.write("[1, 2]")
            self.assertEqual(state.load_state(path), state.default_state())


class TestPowerAndSensors(unittest.TestCase):
    def test_power_supply_detection(self):
        with tempfile.TemporaryDirectory() as root:
            def add(name, kind, **fields):
                directory = Path(root) / name
                directory.mkdir()
                (directory / "type").write_text(kind + "\n")
                for key, value in fields.items():
                    (directory / key).write_text(str(value) + "\n")

            add("BAT0", "Battery", capacity=70, status="Discharging")
            self.assertEqual(power.on_ac_at(root), None)
            self.assertEqual(power.battery_at(root),
                             {"battery_percent": 70, "battery_status": "Discharging"})
            add("AC0", "Mains", online=0)
            self.assertFalse(power.on_ac_at(root))
            add("AC1", "USB_C", online=1)
            self.assertTrue(power.on_ac_at(root))
            add("USB_DCP", "USB_DCP", online=0)
            self.assertTrue(power.on_ac_at(root))

            snapshot = power.read_power(root)
            self.assertEqual(snapshot["on_ac"], True)
            self.assertEqual(snapshot["battery_percent"], 70)

        with tempfile.TemporaryDirectory() as root:
            battery = Path(root) / "BAT0"
            battery.mkdir()
            (battery / "type").write_text("Battery\n")
            (battery / "energy_now").write_text("30000000\n")
            (battery / "energy_full").write_text("60000000\n")
            (battery / "status").write_text("Charging\n")
            self.assertEqual(power.battery_at(root),
                             {"battery_percent": 50, "battery_status": "Charging"})
            self.assertEqual(power.parse_capacity("101"), None)
            self.assertEqual(power.parse_capacity("-1"), None)
            self.assertEqual(power.parse_capacity("abc"), None)
            self.assertEqual(power.parse_online("1"), True)
            self.assertEqual(power.parse_online("0"), False)
            self.assertEqual(power.parse_online("?"), None)

        self.assertEqual(power.on_ac_at("/nonexistent/power_supply"), None)

    def test_sensor_parsing_and_runtime_pm(self):
        self.assertEqual(sensors.parse_cpu_temp("65000\n"), 65.0)
        self.assertIsNone(sensors.parse_cpu_temp("0\n"))
        self.assertIsNone(sensors.parse_cpu_temp("200000\n"))
        self.assertIsNone(sensors.parse_cpu_temp("nan"))
        self.assertIsNone(sensors.parse_cpu_temp("nope"))
        self.assertEqual(sensors.parse_sysfs_int(" 12\n"), 12)
        self.assertIsNone(sensors.parse_sysfs_int("x"))

        with tempfile.TemporaryDirectory() as pm_dir:
            snapshot = sensors.RuntimePmSnapshot.read(pm_dir)
            self.assertTrue(snapshot.should_query_gpu())
            self.assertFalse(snapshot.gpu_asleep())
            (Path(pm_dir) / "control").write_text("auto\n")
            (Path(pm_dir) / "runtime_status").write_text("suspended\n")
            (Path(pm_dir) / "runtime_usage").write_text("0\n")
            snapshot = sensors.RuntimePmSnapshot.read(pm_dir)
            self.assertFalse(snapshot.should_query_gpu())
            self.assertTrue(snapshot.gpu_asleep())
            (Path(pm_dir) / "runtime_status").write_text("active\n")
            (Path(pm_dir) / "runtime_usage").write_text("1\n")
            snapshot = sensors.RuntimePmSnapshot.read(pm_dir)
            self.assertTrue(snapshot.should_query_gpu())
            self.assertFalse(snapshot.gpu_asleep())
            (Path(pm_dir) / "control").write_text("on\n")
            (Path(pm_dir) / "runtime_usage").write_text("0\n")
            self.assertTrue(sensors.RuntimePmSnapshot.read(pm_dir).should_query_gpu())

    def test_cpu_and_gpu_sensor_discovery(self):
        class FakeNvml:
            def __init__(self):
                self.calls = 0
                self.temp = 60.0

            def read(self):
                self.calls += 1
                return self.temp

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            hwmon = root / "hwmon"
            hwmon.mkdir()
            core = hwmon / "hwmon0"
            core.mkdir()
            (core / "name").write_text("coretemp\n")
            (core / "temp1_label").write_text("Core 0\n")
            (core / "temp1_input").write_text("50000\n")
            (core / "temp2_label").write_text("Package id 0\n")
            (core / "temp2_input").write_text("65000\n")
            amd = hwmon / "hwmon1"
            amd.mkdir()
            (amd / "name").write_text("k10temp\n")
            (amd / "temp1_label").write_text("Tctl\n")
            (amd / "temp1_input").write_text("70000\n")
            pci = root / "pci"
            nvidia = pci / "0000:01:00.0"
            (nvidia / "power").mkdir(parents=True)
            (nvidia / "vendor").write_text("0x10de\n")
            (nvidia / "class").write_text("0x030000\n")
            (nvidia / "power" / "control").write_text("auto\n")
            (nvidia / "power" / "runtime_status").write_text("suspended\n")
            (nvidia / "power" / "runtime_usage").write_text("0\n")

            nvml = FakeNvml()
            reader = sensors.Sensors(
                hwmon_root=str(hwmon),
                pci_devices_root=str(pci),
                nvml=nvml,
            )
            # coretemp package label is preferred over per-core sensors.
            self.assertEqual(reader.cpu_temp_file, core / "temp2_input")
            self.assertEqual(reader.cpu_temperature(), 65.0)
            readings = reader.read()
            self.assertEqual(readings.gpu_temp_c, None)
            self.assertTrue(readings.gpu_asleep)
            self.assertEqual(nvml.calls, 0, "suspended GPU must not be queried")

            (nvidia / "power" / "runtime_status").write_text("active\n")
            (nvidia / "power" / "runtime_usage").write_text("1\n")
            readings = reader.read()
            self.assertEqual(readings.gpu_temp_c, 60.0)
            self.assertFalse(readings.gpu_asleep)
            self.assertEqual(nvml.calls, 1)

            # Drop package sensor input -> failure counted; after 5 failures
            # the source is rediscovered and another hwmon can take over.
            (core / "temp2_input").unlink()
            for _ in range(4):
                self.assertIsNone(reader.cpu_temperature())
            reader.cpu_temperature()
            self.assertEqual(reader.cpu_temp_file, amd / "temp1_input")
            self.assertEqual(reader.cpu_temperature(), 70.0)

        # No hwmon / PCI directories still yields a functional reader.
        reader = sensors.Sensors(
            hwmon_root="/nonexistent/hwmon",
            pci_devices_root="/nonexistent/pci",
            nvml=FakeNvml(),
        )
        self.assertIsNone(reader.cpu_temp_file)
        self.assertEqual(reader.read().gpu_temp_c, 60.0)


class TestHardwareBackend(unittest.TestCase):
    class FakeSensors:
        def __init__(self):
            self.readings = sensors.Readings(cpu_temp_c=55.0, gpu_temp_c=48.0, gpu_asleep=False)

        def read(self):
            return self.readings

        def close(self):
            pass

    class FakeHidDevice:
        def __init__(self, *, rpm=None, fail_transport=False, busy_first=False):
            self.sent = []
            self.rpm = rpm or {1: 2300, 2: 2280}
            self.fail_transport = fail_transport
            self.busy_first = busy_first
            self.closed = False
            self._busy_sent = 0

        def send_feature_report(self, buf):
            if self.fail_transport:
                raise OSError("device removed")
            self.sent.append(bytes(buf))

        def get_feature_report(self):
            request = protocol.from_feature_report(self.sent[-1])
            if request.command_class == 0x0D and request.command_id in (0x81, 0x88):
                zone = request.args[1]
                if request.command_id == 0x81:
                    # 0x81 is the EC fan setpoint register, not the measured
                    # speed. Make it deliberately different to catch misuse.
                    rpm = 5000
                else:
                    rpm = self.rpm.get(zone, 0)
                response_args = bytes((0, zone, rpm // 100))
                response = protocol.Report(
                    request.command_class,
                    request.command_id,
                    response_args,
                    status=protocol.Status.SUCCESS,
                    transaction_id=request.transaction_id,
                    data_size=request.data_size,
                )
                return response.to_feature_report()
            if self.busy_first and self._busy_sent == 0:
                self._busy_sent += 1
                return _ok_response_replace(request, protocol.Status.BUSY)
            return _ok_response(request)

        def close(self):
            self.closed = True

    @staticmethod
    def make_sysfs(root: Path, entries, root_dev: Path):
        sysfs = root / "sys" / "class" / "hidraw"
        sysfs.mkdir(parents=True)
        root_dev.mkdir(parents=True, exist_ok=True)
        for entry in entries:
            node, pid, interface, descriptor, name = entry[:5]
            vendor = entry[5] if len(entry) > 5 else 0x1532
            interface_dir = root / "devices" / f"3-7:1.{interface}"
            hid_dir = interface_dir / f"0003:{vendor:04X}:{pid:04X}.0001"
            hid_dir.mkdir(parents=True, exist_ok=True)
            (interface_dir / "bInterfaceNumber").write_text(f"{interface:02x}\n")
            (hid_dir / "uevent").write_text(
                f"DRIVER=hid-generic\nHID_ID=0003:{vendor:08X}:{pid:08X}\nHID_NAME={name}\n"
            )
            (hid_dir / "report_descriptor").write_bytes(descriptor)
            link = sysfs / node
            link.mkdir()
            (link / "device").symlink_to(hid_dir)
        return sysfs

    def test_pid_approval_and_laptop_selection(self):
        self.assertEqual(fan_hardware.parse_approved_pid("02b8"), 0x02B8)
        self.assertEqual(fan_hardware.parse_approved_pid("0X9999"), 0x9999)
        for bad in ["", "true", "0000", "12345", "0x", "zzzz", "-1"]:
            with self.assertRaises(ValueError, msg=bad):
                fan_hardware.parse_approved_pid(bad)

        choose = fan_hardware.choose_laptop
        self.assertEqual(choose([(0x0084, 0x0001), (0x02B8, 0xFF00)]), 1)
        self.assertEqual(choose([(0x02B8, 0x0000)]), 0)
        self.assertEqual(choose([(0x0084, 0x0001), (0x9999, 0xFF00)]), None)
        self.assertEqual(choose([(0x0084, 0x0001), (0x9999, 0xFF00), (0xAAAA, 0xFF00)], 0x9999), 1)
        self.assertEqual(choose([(0x9999, 0xFF00), (0x02B8, 0x0000)], 0x9999), 1)
        self.assertEqual(choose([(0x9999, 0x0001)], 0x9999), None)
        self.assertEqual(choose([(0x0084, 0x0001), (0x0067, 0x0001)]), None)

    def test_report_descriptor_usage_page(self):
        self.assertEqual(fan_hardware.parse_report_usage_page(b"\x05\x01\x09\x02"), 1)
        self.assertEqual(
            fan_hardware.parse_report_usage_page(b"\x06\x00\xff\x09\x01"),
            0xFF00,
        )
        self.assertEqual(fan_hardware.parse_report_usage_page(b""), 0)
        # Long item is skipped safely.
        self.assertEqual(
            fan_hardware.parse_report_usage_page(b"\xfe\x01\x00\xaa\x05\x01"),
            1,
        )

    def test_discovery_and_model_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = [
                ("hidraw0", 0x0083, 0, b"\x05\x01", "Razer Basilisk"),
                ("hidraw1", 0x028B, 1, b"\x05\x01", "Razer Blade 17 2022"),
                ("hidraw2", 0x028B, 0, b"\x05\x01", "Razer Blade 17 2022"),
                ("hidraw3", 0x9999, 0, b"\x06\x00\xff", "Unknown Razer Laptop"),
                ("hidraw4", 0x1234, 0, b"\x05\x01", "Not Razer", 0x046D),
            ]
            self.make_sysfs(root, entries, root / "dev")
            found = fan_hardware._discover_candidates(
                sysfs_root=str(root / "sys" / "class" / "hidraw"),
                dev_root=str(root / "dev"),
            )
            self.assertEqual([item["path"] for item in found], [
                str(root / "dev" / "hidraw0"),
                str(root / "dev" / "hidraw2"),
                str(root / "dev" / "hidraw3"),
            ])
            self.assertEqual(found[1]["pid"], 0x028B)
            self.assertEqual(found[2]["usage_page"], 0xFF00)

            created = []

            def opener(path):
                device = self.FakeHidDevice()
                created.append((path, device))
                return device

            ec = fan_hardware._open_razer_ec(
                sysfs_root=str(root / "sys" / "class" / "hidraw"),
                dev_root=str(root / "dev"),
                approved_pid=None,
                opener=opener,
            )
            self.assertTrue(ec.verified)
            self.assertEqual(ec.model.pid, 0x028B)
            self.assertEqual(ec.name, "Razer Blade 17 2022")
            self.assertTrue(created[-1][0].endswith("hidraw2"))

            # Remove the known laptop node so the unknown one is next.
            (root / "sys" / "class" / "hidraw" / "hidraw2" / "device").unlink()
            (root / "sys" / "class" / "hidraw" / "hidraw2").rmdir()
            with self.assertRaises(fan_hardware.HardwareError) as caught:
                fan_hardware._open_razer_ec(
                    sysfs_root=str(root / "sys" / "class" / "hidraw"),
                    dev_root=str(root / "dev"),
                    approved_pid=None,
                    opener=opener,
                )
            self.assertIn("unrecognized Razer EC interface", str(caught.exception))
            self.assertIn(fan_hardware.UNVERIFIED_PID_ENV, str(caught.exception))

            ec = fan_hardware._open_razer_ec(
                sysfs_root=str(root / "sys" / "class" / "hidraw"),
                dev_root=str(root / "dev"),
                approved_pid=0x9999,
                opener=opener,
            )
            self.assertFalse(ec.verified)
            self.assertEqual(ec.model.pid, 0)
            self.assertIn("unverified", ec.name)

        # Only a Razer mouse -> no laptop, never open it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_sysfs(root, [("hidraw0", 0x0083, 0, b"\x05\x01", "Mouse")], root / "dev")
            with self.assertRaises(fan_hardware.HardwareError) as caught:
                fan_hardware._open_razer_ec(
                    sysfs_root=str(root / "sys" / "class" / "hidraw"),
                    dev_root=str(root / "dev"),
                    opener=lambda path: self.FakeHidDevice(),
                )
            self.assertIn("mouse or keyboard", str(caught.exception))

    def test_apply_state_command_order_and_boost_rules(self):
        model = models.LaptopModel(0x0000, "test", 2200, 5000, True, True, True)
        sent = []

        def send(report):
            if report.command_id == 0x01 and report.command_class == 0x0D:
                # set_fan_rpm must only ever use whole 100-RPM units.
                self.assertLessEqual(report.args[2], 50)
            sent.append((report.command_class, report.command_id, report.args[:report.data_size]))

        state_manual = {
            "perf_mode": "custom",
            "cpu_boost": "boost",
            "gpu_boost": "boost",
            "fan": {"mode": "manual", "rpm": 3000},
            "bho_enabled": True,
            "bho_threshold": 75,
        }
        fan_hardware.apply_state_once(state_manual, model, send)
        self.assertEqual(sent, [
            (0x0D, 0x02, bytes((0, 1, 4, 1))),
            (0x0D, 0x01, bytes((0, 1, 50))),
            (0x0D, 0x02, bytes((0, 2, 4, 1))),
            (0x0D, 0x01, bytes((0, 2, 50))),
            (0x0D, 0x07, bytes((0, 1, 3))),
            (0x0D, 0x07, bytes((0, 2, 2))),  # GPU boost capped to High
            (0x07, 0x12, bytes((0x80 | 75,))),
        ])

        # Non-OC model caps CPU Boost to High and models without BHO skip it.
        capped_model = models.LaptopModel(0x0000, "test", 2200, 5000, False, False, False)
        sent.clear()
        fan_hardware.apply_state_once(state_manual, capped_model, send)
        self.assertNotIn((0x07, 0x12, bytes((0x80 | 75,))), sent)
        self.assertEqual(sent[-2:], [
            (0x0D, 0x07, bytes((0, 1, 2))),
            (0x0D, 0x07, bytes((0, 2, 2))),
        ])

        # Silent rides on EC Custom mode with both boosts pinned Low.
        sent.clear()
        fan_hardware.apply_state_once({
            "perf_mode": "silent",
            "cpu_boost": "boost",
            "gpu_boost": "boost",
            "fan": {"mode": "auto"},
        }, capped_model, send)
        self.assertEqual(sent, [
            (0x0D, 0x02, bytes((0, 1, 4, 0))),
            (0x0D, 0x02, bytes((0, 2, 4, 0))),
            (0x0D, 0x07, bytes((0, 1, 0))),
            (0x0D, 0x07, bytes((0, 2, 0))),
        ])

        # Balanced and gaming do not touch boost registers and Auto omits RPM.
        # The Battery Health Optimizer is independent of the performance mode.
        for mode, ec_mode in [("balanced", 0), ("gaming", 1)]:
            sent.clear()
            fan_hardware.apply_state_once({
                "perf_mode": mode,
                "cpu_boost": "boost",
                "gpu_boost": "boost",
                "fan": {"mode": "auto"},
                "bho_enabled": False,
                "bho_threshold": 80,
            }, model, send)
            self.assertEqual(sent, [
                (0x0D, 0x02, bytes((0, 1, ec_mode, 0))),
                (0x0D, 0x02, bytes((0, 2, ec_mode, 0))),
                (0x07, 0x12, bytes((80,))),
            ])

    def test_every_apply_failure_boundary_restores_both_fans_to_auto(self):
        state_manual = {
            "perf_mode": "custom",
            "cpu_boost": "high",
            "gpu_boost": "high",
            "fan": {"mode": "manual", "rpm": 3000},
            "bho_enabled": True,
            "bho_threshold": 80,
        }
        model = models.LaptopModel(0x0000, "failure", 2200, 5000, True, True, True)
        forward = []
        fan_hardware.apply_state_once(state_manual, model, lambda report: forward.append(report))
        self.assertTrue(forward)
        for fail_at in range(len(forward)):
            seen = []
            count = [0]

            def send(report):
                seen.append(report)
                if count[0] == fail_at:
                    count[0] += 1
                    raise fan_hardware.HardwareError(f"injected failure {fail_at}")
                count[0] += 1

            with self.assertRaises(fan_hardware.HardwareError) as caught:
                fan_hardware.apply_state_with_recovery(state_manual, model, send)
            self.assertIn("restored EC automatic fan control", str(caught.exception))
            restore_reports = seen[-2:]
            self.assertEqual(len(restore_reports), 2)
            for report, zone in zip(restore_reports, protocol.ZONES):
                self.assertEqual((report.command_class, report.command_id), (0x0D, 0x02))
                self.assertEqual(report.args[1], zone)
                self.assertEqual(report.args[2], 4)
                self.assertEqual(report.args[3], 0, "manual flag must be cleared")

    def test_restore_auto_continues_after_first_zone_fails(self):
        seen = []

        def send(report):
            seen.append(report)
            if report.args[1] == 1:
                raise fan_hardware.HardwareError("zone 1 write failed")

        with self.assertRaises(fan_hardware.HardwareError) as caught:
            fan_hardware.restore_auto_commands("balanced", send)
        self.assertEqual([report.args[1] for report in seen], [1, 2])
        self.assertIn("zone 0x01", str(caught.exception))

    def test_razer_hardware_backend_sampling_and_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_sysfs(root, [
                ("hidraw0", 0x028B, 0, b"\x05\x01", "Razer Blade 17 2022")
            ], root / "dev")
            device = self.FakeHidDevice(rpm={1: 3500, 2: 3600}, busy_first=True)
            fake_sensors = self.FakeSensors()
            hardware = fan_hardware.RazerHardware(
                sensors_reader=fake_sensors,
                sysfs_root=str(root / "sys" / "class" / "hidraw"),
                dev_root=str(root / "dev"),
                opener=lambda path: device,
                clock=lambda: 100.0,
            )
            info = hardware.info()
            self.assertTrue(info.device_present)
            self.assertTrue(info.verified)
            self.assertEqual(info.fan_rpm_min, 3500)
            self.assertFalse(info.has_bho)
            self.assertEqual(info.name, "Razer Blade 17 2022")

            hardware.apply({
                "perf_mode": "balanced",
                "cpu_boost": "medium",
                "gpu_boost": "medium",
                "fan": {"mode": "manual", "rpm": 4000},
                "bho_enabled": False,
                "bho_threshold": 80,
            })
            # The busy response was retried and the apply proceeded.
            requests = [protocol.from_feature_report(buf) for buf in device.sent]
            self.assertEqual([(r.command_class, r.command_id) for r in requests], [
                (0x0D, 0x02),  # first power mode got BUSY...
                (0x0D, 0x02),  # ...and was retried once
                (0x0D, 0x01),
                (0x0D, 0x02), (0x0D, 0x01),
            ])
            self.assertEqual(requests[-1].args[:3], bytes((0, 2, 50)))

            hardware.set_fan_target(4000)
            hardware.restore_auto_fan("balanced")
            requests = [protocol.from_feature_report(buf) for buf in device.sent]
            self.assertEqual(requests[-2].args[:4], bytes((0, 1, 0, 0)))
            self.assertEqual(requests[-1].args[:4], bytes((0, 2, 0, 0)))

            device.sent.clear()
            sample = hardware.sample()
            self.assertEqual(sample.cpu_temp_c, 55.0)
            self.assertEqual(sample.gpu_temp_c, 48.0)
            self.assertEqual(sample.fan_rpm, [3500, 3600])
            sample_requests = [
                protocol.from_feature_report(buf) for buf in device.sent
            ]
            self.assertEqual(
                [(r.command_class, r.command_id) for r in sample_requests],
                [(0x0D, 0x88), (0x0D, 0x88)],
                "sampling must query actual RPM (0x0D88), not setpoint (0x0D81)",
            )

            # Lone-zero glitches are dropped; a stopped pair needs two reads.
            device.rpm = {1: 0, 2: 3550}
            self.assertEqual(hardware.sample().fan_rpm, [3500, 3600])
            device.rpm = {1: 0, 2: 0}
            self.assertEqual(hardware.sample().fan_rpm, [3500, 3600])
            self.assertEqual(hardware.sample().fan_rpm, [0, 0])
            device.rpm = {1: 3800, 2: 3900}
            self.assertEqual(hardware.sample().fan_rpm, [3800, 3900])

            device.fail_transport = True
            with self.assertRaises(fan_hardware.HardwareError):
                hardware.set_fan_target(3800)
            self.assertFalse(hardware.info().device_present)
            # Recovery waits for the bounded retry interval.
            self.assertFalse(hardware.reconnect())
            hardware.close()


class ScriptedHardware:
    def __init__(
        self,
        *,
        info=None,
        sample=None,
    ):
        self._info = info or models.ModelInfo(
            "scripted laptop",
            True,
            True,
            True,
            2200,
            5000,
            True,
            True,
            True,
        )
        self.sample_data = sample or fan_hardware.Sample(
            cpu_temp_c=55.0,
            gpu_temp_c=48.0,
            gpu_asleep=False,
            cpu_power_w=20.0,
            gpu_power_w=10.0,
            fan_rpm=[2400, 2380],
        )
        self.applies = []
        self.targets = []
        self.restores = []
        self.apply_results = deque()
        self.target_results = deque()
        self.restore_results = deque()
        self.applied_spec = None
        self.fan_target = None
        self.sample_calls = 0
        self.reconnect_result = False
        self.closed = False

    def info(self):
        return self._info

    def reconnect(self):
        result = self.reconnect_result
        self.reconnect_result = False
        return result

    def apply(self, spec):
        self.applies.append(copy.deepcopy(spec))
        if self.apply_results:
            result = self.apply_results.popleft()
            if result is not None:
                raise fan_hardware.HardwareError(result)
        self.applied_spec = copy.deepcopy(spec)

    def set_fan_target(self, rpm):
        self.targets.append(rpm)
        if self.target_results:
            result = self.target_results.popleft()
            if result is not None:
                raise fan_hardware.HardwareError(result)
        self.fan_target = rpm

    def restore_auto_fan(self, perf_mode):
        self.restores.append(perf_mode)
        if self.restore_results:
            result = self.restore_results.popleft()
            if result is not None:
                raise fan_hardware.HardwareError(result)
        self.applied_spec = None
        self.fan_target = None

    def sample(self):
        self.sample_calls += 1
        return copy.deepcopy(self.sample_data)

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.clock = FakeClock()
        self.hw = ScriptedHardware()

    def make_core(self, hw=None, raw=None, power=None):
        hw = self.hw if hw is None else hw
        core = fan_control_core = None
        from polychromatic.fan_control.core import Core

        core = Core(
            hw,
            {} if raw is None else raw,
            self.state_path,
            power=power,
            clock=self.clock,
        )
        return core

    def test_startup_software_mode_starts_at_max_then_lowers(self):
        core = self.make_core(raw={"fan": {"mode": "manual", "rpm": 3000}})
        core.reapply()
        self.assertEqual(self.hw.applies[-1]["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(core.fan_target_rpm, 5000)
        self.assertTrue(core.thermal_override_active)
        self.assertEqual(core.thermal_override_reason, "sensor_unavailable")
        self.assertFalse(core.thermal_sensor_ok())

        sample = core.sample(power={"on_ac": True, "battery_percent": 70}, now=self.clock.now)
        self.assertEqual(sample.hw.cpu_temp_c, 55.0)
        self.assertEqual(sample.fan_target_rpm, 3000)
        self.assertEqual(self.hw.fan_target, 3000)
        self.assertFalse(sample.thermal_override_active)
        self.assertTrue(sample.thermal_sensor_ok)

    def test_curve_uses_hottest_sensor_and_interpolates(self):
        from polychromatic.fan_control.core import Core

        raw = {
            "fan": {
                "mode": "curve",
                "points": [
                    {"temp_c": 40, "rpm": 2200},
                    {"temp_c": 70, "rpm": 3400},
                    {"temp_c": 90, "rpm": 5000},
                ],
            }
        }
        self.hw.sample_data.gpu_temp_c = 80.0
        self.hw.sample_data.cpu_temp_c = 55.0
        core = Core(self.hw, raw, self.state_path, power={"on_ac": True}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        self.assertEqual(core.last_gpu_temp_c, 80.0)
        self.assertEqual(core.fan_target_rpm, 4200)

        # If GPU telemetry is unavailable, CPU still drives the curve.
        self.hw.sample_data.gpu_temp_c = None
        self.hw.sample_data.cpu_temp_c = 55.0
        core.sample(power={"on_ac": True}, now=self.clock.now + 1)
        self.assertEqual(core.fan_target_rpm, 2800)

    def test_thermal_override_thresholds_and_failsafe(self):
        from polychromatic.fan_control import core as core_module
        from polychromatic.fan_control.core import Core

        self.assertFalse(core_module.thermal_override_next(False, 94.9, 86.9))
        self.assertTrue(core_module.thermal_override_next(False, 95.0, None))
        self.assertTrue(core_module.thermal_override_next(False, None, 87.0))
        self.assertTrue(core_module.thermal_override_next(True, 88.0, 70.0))
        self.assertFalse(core_module.thermal_override_next(True, 87.9, 81.9))
        self.assertTrue(core_module.thermal_override_next(True, None, None))
        self.assertEqual(core_module.hottest_temp(None, None), None)
        self.assertEqual(core_module.hottest_temp(40.0, 50.0), 50.0)

        core = Core(
            self.hw,
            {"fan": {"mode": "manual", "rpm": 2200}},
            self.state_path,
            power={"on_ac": True},
            clock=self.clock,
        )
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        self.assertEqual(self.hw.fan_target, 2200)

        # Hot CPU forces max fan even for a low manual target.
        self.hw.sample_data.cpu_temp_c = 95.0
        sample = core.sample(power={"on_ac": True}, now=self.clock.now + 1)
        self.assertTrue(sample.thermal_override_active)
        self.assertEqual(sample.thermal_override_reason, "temperature")
        self.assertEqual(sample.fan_target_rpm, 5000)
        self.assertEqual(self.hw.fan_target, 5000)

        # Hysteresis: 90 C keeps the override active.
        self.hw.sample_data.cpu_temp_c = 90.0
        core.sample(power={"on_ac": True}, now=self.clock.now + 2)
        self.assertTrue(core.thermal_override_active)
        self.assertEqual(core.fan_target_rpm, 5000)

        # Below 88 C releases and returns to the requested target.
        self.hw.sample_data.cpu_temp_c = 87.9
        core.sample(power={"on_ac": True}, now=self.clock.now + 3)
        self.assertFalse(core.thermal_override_active)
        self.assertEqual(core.fan_target_rpm, 2200)

        # GPU-only threshold (87 C on, 82 C off).
        self.hw.sample_data.cpu_temp_c = 60.0
        self.hw.sample_data.gpu_temp_c = 87.0
        core.sample(power={"on_ac": True}, now=self.clock.now + 4)
        self.assertTrue(core.thermal_override_active)
        self.assertEqual(core.thermal_override_reason, "temperature")
        self.assertEqual(core.fan_target_rpm, 5000)
        self.hw.sample_data.gpu_temp_c = 82.0
        core.sample(power={"on_ac": True}, now=self.clock.now + 5)
        self.assertTrue(core.thermal_override_active)
        self.hw.sample_data.gpu_temp_c = 81.9
        core.sample(power={"on_ac": True}, now=self.clock.now + 6)
        self.assertFalse(core.thermal_override_active)
        self.assertEqual(core.fan_target_rpm, 2200)

        # Missing CPU readings: tolerated for two ticks, forced max on the third.
        self.hw.sample_data.cpu_temp_c = None
        for offset in range(2):
            sample = core.sample(power={"on_ac": True}, now=self.clock.now + 10 + offset)
            self.assertTrue(sample.thermal_sensor_ok)
            self.assertFalse(sample.thermal_override_active)
        sample = core.sample(power={"on_ac": True}, now=self.clock.now + 12)
        self.assertFalse(sample.thermal_sensor_ok)
        self.assertTrue(sample.thermal_override_active)
        self.assertEqual(sample.thermal_override_reason, "sensor_unavailable")
        self.assertEqual(sample.fan_target_rpm, 5000)
        self.assertEqual(self.hw.fan_target, 5000)

        # Curve with no temperature available fails safe at maximum.
        other = ScriptedHardware(sample=fan_hardware.Sample())
        core2 = Core(
            other,
            {"fan": {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
            ]}},
            os.path.join(self.tmp.name, "state2.json"),
            power={"on_ac": True},
            clock=self.clock,
        )
        core2.reapply()
        sample = core2.sample(power={"on_ac": True}, now=self.clock.now)
        self.assertTrue(sample.thermal_override_active)
        self.assertEqual(sample.fan_target_rpm, 5000)

    def test_auto_policy_clears_target_and_reapply_resets_guard(self):
        from polychromatic.fan_control.core import Core

        core = Core(self.hw, {"fan": {"mode": "auto"}}, self.state_path,
                    power={"on_ac": True}, clock=self.clock)
        core.reapply()
        self.assertEqual(self.hw.applies[-1]["fan"], {"mode": "auto"})
        self.assertIsNone(core.fan_target_rpm)
        self.assertEqual(self.hw.targets, [])

        core2 = Core(ScriptedHardware(), {"fan": {"mode": "manual", "rpm": 3000}},
                     os.path.join(self.tmp.name, "s2.json"),
                     power={"on_ac": True}, clock=self.clock)
        core2.reapply()
        hw2 = core2.hw
        self.assertEqual(hw2.fan_target, None)
        core2.sample(power={"on_ac": True}, now=self.clock.now)
        self.assertEqual(hw2.fan_target, 3000)
        # reapply resets the startup guard; the next sample may lower again.
        core2.reapply(now=self.clock.now)
        self.assertEqual(core2.fan_target_rpm, 5000)
        self.assertTrue(core2.thermal_override_active)
        self.assertEqual(core2.thermal_override_reason, "sensor_unavailable")
        core2.sample(power={"on_ac": True}, now=self.clock.now + 1)
        self.assertEqual(core2.fan_target_rpm, 3000)

    def test_battery_band_transitions_drive_hardware_policy(self):
        from polychromatic.fan_control.core import Core

        profiles = [
            {"min_percent": 81, "max_percent": 100, "fan": {"mode": "auto"}},
            {"min_percent": 61, "max_percent": 80,
             "fan": {"mode": "manual", "rpm": 3000}},
            {"min_percent": 41, "max_percent": 60, "fan": {"mode": "curve", "points": [
                {"temp_c": 40, "rpm": 2200}, {"temp_c": 80, "rpm": 4200}
            ]}},
            {"min_percent": 21, "max_percent": 40,
             "fan": {"mode": "manual", "rpm": 4000}},
            {"min_percent": 0, "max_percent": 20,
             "fan": {"mode": "manual", "rpm": 5000}},
        ]
        raw = {"fan": {"mode": "manual", "rpm": 4500},
               "battery_profiles": profiles,
               "battery_profiles_enabled": True}
        core = Core(self.hw, raw, self.state_path,
                    power={"on_ac": True, "battery_percent": 70}, clock=self.clock)
        core.reapply()
        # On AC the manual "plugged in" policy is used.
        self.assertEqual(core.applied_spec["fan"], {"mode": "manual", "rpm": 4500})
        self.assertEqual(core.active_fan_source, {"type": "manual"})

        # Move to battery at 70% -> band 61-80 manual 3000.
        sample = core.sample(
            power={"on_ac": False, "battery_percent": 70, "battery_status": "Discharging"},
            now=self.clock.now,
        )
        self.assertEqual(core.state["fan"], {"mode": "manual", "rpm": 4500})
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 3000})
        self.assertEqual(core.active_fan_source, {
            "type": "battery_band", "min_percent": 61, "max_percent": 80, "percent": 70,
        })
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(self.hw.fan_target, 3000)
        self.assertTrue(sample.status_changed)

        # Battery percent changes within the same band: no reapply, no blip.
        applies_before = len(self.hw.applies)
        core.sample(
            power={"on_ac": False, "battery_percent": 65, "battery_status": "Discharging"},
            now=self.clock.now + 1,
        )
        self.assertEqual(len(self.hw.applies), applies_before)
        self.assertEqual(self.hw.fan_target, 3000)

        # 85% band is Auto: hardware leaves software fan control.
        core.sample(
            power={"on_ac": False, "battery_percent": 85, "battery_status": "Discharging"},
            now=self.clock.now + 2,
        )
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "auto"})
        self.assertEqual(core.active_fan, {"mode": "auto"})
        self.assertIsNone(core.fan_target_rpm)
        self.assertEqual(core.active_fan_source["min_percent"], 81)

        # 50% band is a curve; hottest sensor (GPU 48, CPU 55) drives target.
        core.sample(
            power={"on_ac": False, "battery_percent": 50, "battery_status": "Discharging"},
            now=self.clock.now + 3,
        )
        self.assertEqual(core.active_fan["mode"], "curve")
        self.assertEqual(core.applied_spec["fan"], core.active_fan)
        # 55 C between 40 (2200) and 80 (4200): 2200 + 2000 * 15/40 = 2950.
        self.assertEqual(core.fan_target_rpm, 3000)  # rounded to nearest 100

        # Back on AC restores the manual policy.
        core.sample(
            power={"on_ac": True, "battery_percent": 50},
            now=self.clock.now + 4,
        )
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 4500})
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 4500})
        self.assertEqual(self.hw.fan_target, 4500)

        # Disabling profiles makes battery use the manual policy too.
        core.handle_set({
            "cmd": "set_battery_profiles",
            "api_version": 2,
            "enabled": False,
        })
        core.sample(
            power={"on_ac": False, "battery_percent": 70},
            now=self.clock.now + 5,
        )
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 4500})
        self.assertEqual(core.active_fan_source, {"type": "manual"})

        # Unknown AC state or unreadable battery percentage also falls back.
        for power in [
            {"on_ac": None, "battery_percent": 70},
            {"on_ac": False, "battery_percent": None},
        ]:
            core.sample(power=power, now=self.clock.now + 6)
            self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 4500})
            self.assertEqual(core.active_fan_source, {"type": "manual"})

    def test_battery_band_transition_failure_rolls_back_and_retries(self):
        from polychromatic.fan_control.core import Core

        raw = {
            "fan": {"mode": "manual", "rpm": 4500},
            "battery_profiles_enabled": True,
            "battery_profiles": [
                {"min_percent": 0, "max_percent": 100,
                 "fan": {"mode": "manual", "rpm": 3000}},
            ],
        }
        core = Core(self.hw, raw, self.state_path,
                    power={"on_ac": True, "battery_percent": 70}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True, "battery_percent": 70}, now=self.clock.now)
        self.assertEqual(self.hw.fan_target, 4500)
        self.hw.applies.clear()
        # First apply of the battery policy fails, rollback succeeds.
        self.hw.apply_results.append("injected battery transition failure")
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 1)
        self.assertEqual(len(self.hw.applies), 2)
        self.assertEqual(self.hw.applies[0]["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(self.hw.applies[1]["fan"], {"mode": "manual", "rpm": 4500})
        # The rolled back manual state is controlled at its safe startup target.
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 4500})
        self.assertEqual(self.hw.restores, [])
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 3000})

        # Not retried before the 5 second backoff expires.
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 2)
        self.assertEqual(len(self.hw.applies), 2)
        # Retried once due.
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 6.5)
        self.assertEqual(len(self.hw.applies), 3)
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(self.hw.fan_target, 3000)

    def test_power_transition_failure_with_failed_rollback_falls_back_to_auto(self):
        from polychromatic.fan_control.core import Core

        raw = {
            "fan": {"mode": "manual", "rpm": 4500},
            "battery_profiles_enabled": True,
            "battery_profiles": [
                {"min_percent": 0, "max_percent": 100,
                 "fan": {"mode": "manual", "rpm": 3000}},
            ],
        }
        core = Core(self.hw, raw, self.state_path,
                    power={"on_ac": True, "battery_percent": 70}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True, "battery_percent": 70}, now=self.clock.now)
        self.hw.apply_results.extend(["apply failed", "rollback failed"])
        self.hw.restore_results.append(None)
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 1)
        self.assertEqual(self.hw.restores, ["balanced"])
        self.assertFalse(core.hardware_state_applied)
        self.assertIsNone(core.fan_target_rpm)
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 3000})

        # Hardware retry after 5 seconds reapplies the full desired state.
        self.hw.applies.clear()
        self.hw.targets.clear()
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 6.5)
        self.assertEqual(len(self.hw.applies), 1)
        self.assertTrue(core.hardware_state_applied)
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(self.hw.fan_target, 3000)

    def test_commit_apply_failure_restores_previous_state(self):
        from polychromatic.fan_control.core import Core

        core = Core(self.hw, {}, self.state_path, power={"on_ac": True}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        saved_before = state.load_state(self.state_path)
        self.hw.apply_results.append("injected write failure")
        with self.assertRaises(fan_hardware.HardwareError) as caught:
            core.handle_set({
                "cmd": "set_fan",
                "api_version": 2,
                "mode": "manual",
                "rpm": 3000,
            })
        self.assertIn("previous hardware state restored", str(caught.exception))
        self.assertEqual(self.hw.applies[-2]["fan"], {"mode": "manual", "rpm": 3000})
        self.assertEqual(self.hw.applies[-1]["fan"], {"mode": "auto"})
        self.assertEqual(core.state["fan"], {"mode": "auto"})
        self.assertEqual(state.load_state(self.state_path), saved_before)
        self.assertTrue(core.hardware_state_applied)
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "auto"})

    def test_commit_apply_failure_with_failed_rollback_restores_auto(self):
        from polychromatic.fan_control.core import Core

        core = Core(self.hw, {"fan": {"mode": "manual", "rpm": 3000}},
                    self.state_path, power={"on_ac": True}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        self.hw.apply_results.extend(["apply failed", "rollback failed"])
        self.hw.restore_results.append("auto restore failed")
        with self.assertRaises(fan_hardware.HardwareError) as caught:
            core.handle_set({
                "cmd": "set_perf_mode",
                "api_version": 2,
                "perf_mode": "gaming",
            })
        message = str(caught.exception)
        self.assertIn("restoring the previous state failed", message)
        self.assertIn("EC automatic fan recovery also failed", message)
        self.assertEqual(self.hw.restores, ["balanced"])
        self.assertFalse(core.hardware_state_applied)
        self.assertIsNone(core.fan_target_rpm)
        self.assertEqual(core.state["perf_mode"], "balanced")

    def test_commit_save_failure_restores_previous_hardware_state(self):
        from polychromatic.fan_control.core import Core

        # Replace the state path with a directory so atomic replace fails.
        state_dir = os.path.join(self.tmp.name, "state_is_directory")
        os.makedirs(state_dir)
        hw = self.hw
        core = Core(hw, {}, state_dir, power={"on_ac": True}, clock=self.clock)
        # Initial sanitize save failed (logged), then apply the default manually.
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        hw.applies.clear()
        with self.assertRaises(fan_hardware.HardwareError) as caught:
            core.handle_set({
                "cmd": "set_fan",
                "api_version": 2,
                "mode": "manual",
                "rpm": 3400,
            })
        self.assertIn("failed to persist state", str(caught.exception))
        self.assertIn("previous hardware state restored", str(caught.exception))
        self.assertEqual(hw.applies[0]["fan"], {"mode": "manual", "rpm": 3400})
        self.assertEqual(hw.applies[1]["fan"], {"mode": "auto"})
        self.assertEqual(core.state["fan"], {"mode": "auto"})
        self.assertEqual(hw.applied_spec["fan"], {"mode": "auto"})
        self.assertTrue(core.hardware_state_applied)

    def test_set_fan_target_failure_reapplies_state_and_resets_guard(self):
        from polychromatic.fan_control.core import Core

        core = Core(self.hw, {"fan": {"mode": "manual", "rpm": 3000}},
                    self.state_path, power={"on_ac": True}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)
        self.assertEqual(self.hw.fan_target, 3000)
        applies_before = len(self.hw.applies)
        # The state commit applies the new spec (starting at max), then the
        # target-only write to 4000 fails. Recovery reapplies the complete
        # current state and resets the max-RPM sensor-unavailable guard.
        self.hw.target_results.append("target write failed")
        core.handle_set({
            "cmd": "set_fan", "api_version": 2, "mode": "manual", "rpm": 4000,
        })
        self.assertEqual(len(self.hw.applies), applies_before + 2)
        self.assertEqual(self.hw.targets[-1], 4000)
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 4000})
        self.assertEqual(core.state["fan"], {"mode": "manual", "rpm": 4000})
        self.assertTrue(core.hardware_state_applied)
        self.assertEqual(core.fan_target_rpm, 5000)
        self.assertTrue(core.thermal_override_active)
        self.assertEqual(core.thermal_override_reason, "sensor_unavailable")

        # Once a fresh cool CPU reading arrives, the guard releases and the
        # requested 4000 RPM target is applied again.
        sample = core.sample(power={"on_ac": True}, now=self.clock.now + 1)
        self.assertEqual(sample.fan_target_rpm, 4000)
        self.assertEqual(self.hw.fan_target, 4000)
        self.assertFalse(sample.thermal_override_active)
        self.assertIsNone(sample.thermal_override_reason)

    def test_handle_set_validation_and_battery_profiles(self):
        from polychromatic.fan_control.core import Core

        core = Core(self.hw, {}, self.state_path, power={"on_ac": True}, clock=self.clock)
        core.reapply()
        core.sample(power={"on_ac": True}, now=self.clock.now)

        def set_cmd(**fields):
            fields["api_version"] = 2
            return core.handle_set(fields)

        with self.assertRaises(ValueError):
            set_cmd(cmd="set_perf_mode", perf_mode="warp")
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_perf_mode", perf_mode="custom", gpu_boost="boost")
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_perf_mode", perf_mode="custom", cpu_boost="warp")
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_fan", mode="manual")
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_fan", mode="curve", points=[])
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_bho", enabled="yes", threshold=70)
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_bho", enabled=True, threshold=True)
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_bho", enabled=True, threshold=256)
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_battery_profiles")
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_battery_profiles", enabled=1)
        with self.assertRaises(ValueError):
            set_cmd(cmd="set_battery_profiles", profiles=[])
        with self.assertRaises(ValueError):
            set_cmd(cmd="not_a_command")

        self.assertTrue(set_cmd(cmd="set_perf_mode", perf_mode="custom",
                                cpu_boost="boost", gpu_boost="high"))
        self.assertEqual(core.state["perf_mode"], "custom")
        self.assertEqual(core.state["cpu_boost"], "boost")
        self.assertEqual(core.state["gpu_boost"], "high")
        self.assertEqual(core.applied_spec["perf_mode"], "custom")
        self.assertEqual(core.applied_spec["cpu_boost"], "boost")

        self.assertTrue(set_cmd(cmd="set_perf_mode", perf_mode="silent"))
        self.assertEqual(core.applied_spec["perf_mode"], "silent")

        self.assertTrue(set_cmd(cmd="set_fan", mode="manual", rpm=3333))
        self.assertEqual(core.state["fan"], {"mode": "manual", "rpm": 3300})
        self.assertEqual(core.state["fan_curve"], [])
        self.assertTrue(set_cmd(cmd="set_fan", mode="curve", points=[
            {"temp_c": 40, "rpm": 2100}, {"temp_c": 90, "rpm": 5100}
        ]))
        self.assertEqual(core.state["fan"]["points"], [
            {"temp_c": 40, "rpm": 2200}, {"temp_c": 90, "rpm": 5000}
        ])
        self.assertEqual(core.state["fan_curve"], core.state["fan"]["points"])

        # BHO is supported on this model and clamps the threshold.
        self.assertTrue(set_cmd(cmd="set_bho", enabled=True, threshold=99))
        self.assertTrue(core.state["bho_enabled"])
        self.assertEqual(core.state["bho_threshold"], 80)
        self.assertTrue(set_cmd(cmd="set_bho", enabled=False, threshold=10))
        self.assertEqual(core.state["bho_threshold"], 50)

        # No BHO on this model is rejected before touching hardware.
        no_bho_hw = ScriptedHardware(info=replace(self.hw.info(), has_bho=False))
        core2 = Core(no_bho_hw, {}, os.path.join(self.tmp.name, "s_nobho.json"),
                     power={"on_ac": True}, clock=self.clock)
        core2.reapply()
        with self.assertRaises(ValueError) as caught:
            core2.handle_set({"cmd": "set_bho", "api_version": 2,
                              "enabled": True, "threshold": 70})
        self.assertIn("not supported", str(caught.exception))
        self.assertEqual(no_bho_hw.applies[-1].get("bho_enabled"), False)

        # Battery profiles are validated, sorted and persisted.
        profiles = [
            {"min_percent": 61, "max_percent": 80,
             "fan": {"mode": "manual", "rpm": 3000}},
            {"min_percent": 81, "max_percent": 100, "fan": {"mode": "auto"}},
            {"min_percent": 41, "max_percent": 60, "fan": {"mode": "auto"}},
            {"min_percent": 21, "max_percent": 40, "fan": {"mode": "auto"}},
            {"min_percent": 0, "max_percent": 20, "fan": {"mode": "auto"}},
        ]
        self.assertTrue(set_cmd(cmd="set_battery_profiles", enabled=True, profiles=profiles))
        self.assertTrue(core.state["battery_profiles_enabled"])
        self.assertEqual(
            [band["min_percent"] for band in core.state["battery_profiles"]],
            [81, 61, 41, 21, 0],
        )
        self.assertEqual(
            core.state["battery_profiles"][1]["fan"],
            {"mode": "manual", "rpm": 3000},
        )

        # Editing the battery profile while on battery applies the active band.
        core.sample(power={"on_ac": False, "battery_percent": 70}, now=self.clock.now + 1)
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 3000})
        updated = copy.deepcopy(profiles)
        updated[0]["fan"] = {"mode": "manual", "rpm": 3600}
        self.assertTrue(set_cmd(cmd="set_battery_profiles", enabled=True, profiles=updated))
        self.assertEqual(core.active_fan, {"mode": "manual", "rpm": 3600})
        self.assertEqual(self.hw.applied_spec["fan"], {"mode": "manual", "rpm": 3600})
        self.assertEqual(self.hw.fan_target, 3600)

        status = core.status()
        self.assertEqual(status["api_version"], 2)
        self.assertEqual(status["daemon_version"], "0.9.8")
        self.assertEqual(status["active_fan"], {"mode": "manual", "rpm": 3600})
        self.assertEqual(status["on_ac"], False)
        self.assertEqual(status["battery_percent"], 70)
        self.assertTrue(status["battery_profiles_enabled"])
        self.assertEqual(len(status["battery_profiles"]), 5)


class TestSocketServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.socket_path = os.path.join(self.tmp.name, "fan.sock")
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.clock = FakeClock()
        self.power = {"on_ac": True, "battery_percent": 70, "battery_status": "Not charging"}

    def start_server(self, *, hardware=None, state_raw=None, tick_interval=0.05):
        from polychromatic.fan_control.core import Core

        hardware = hardware or ScriptedHardware()
        core = Core(
            hardware,
            {} if state_raw is None else state_raw,
            self.state_path,
            power=self.power,
            clock=self.clock,
        )
        core.reapply()
        listener, guard = fan_daemon.bind_unix_socket(
            self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
        )
        server = fan_daemon.FanServer(
            core,
            listener,
            power_reader=lambda: dict(self.power),
            tick_interval=tick_interval,
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(self._stop_server, server, thread, listener, guard)
        # Wait for socket to accept.
        deadline = time.monotonic() + 2.0
        while True:
            try:
                client = fan_client.FanClient(self.socket_path, timeout=1.0)
                client.connect()
                client.close()
                break
            except fan_client.FanClientError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)
        return server, core, hardware

    def _stop_server(self, server, thread, listener, guard):
        server.stop()
        thread.join(timeout=2.0)
        try:
            listener.close()
        except OSError:
            pass
        guard.close()

    def test_socket_binding_permissions_and_guards(self):
        mode = 0o770
        os.umask(0o022)
        listener, guard = fan_daemon.bind_unix_socket(
            self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
        )
        try:
            info = os.lstat(self.socket_path)
            self.assertTrue(stat.S_ISSOCK(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o660)
            self.assertEqual(info.st_gid, os.getgid())
            # A second daemon cannot bind over a live listener.
            with self.assertRaises(fan_daemon.StartupError) as caught:
                fan_daemon.bind_unix_socket(
                    self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
                )
            self.assertIn("listening", str(caught.exception))
        finally:
            listener.close()
            guard.close()
        self.assertFalse(os.path.exists(self.socket_path))

        # Stale socket inode is replaced after a refused connection proves it
        # has no listener.
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.socket_path)
        stale.close()
        self.assertTrue(os.path.exists(self.socket_path))
        listener, guard = fan_daemon.bind_unix_socket(
            self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
        )
        listener.close()
        guard.close()

        # A non-socket path is never replaced.
        with open(self.socket_path, "w") as handle:
            handle.write("precious")
        with self.assertRaises(fan_daemon.StartupError) as caught:
            fan_daemon.bind_unix_socket(
                self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
            )
        self.assertIn("refusing to replace non-socket", str(caught.exception))
        with open(self.socket_path) as handle:
            self.assertEqual(handle.read(), "precious")

        # The guard only unlinks the exact inode it bound.
        os.unlink(self.socket_path)
        listener, guard = fan_daemon.bind_unix_socket(
            self.socket_path, group_name=grp.getgrgid(os.getgid()).gr_name
        )
        listener.close()
        os.unlink(self.socket_path)
        with open(self.socket_path, "w") as handle:
            handle.write("replacement")
        guard.close()
        self.assertTrue(os.path.exists(self.socket_path))

    def test_instance_lock_prevents_second_daemon(self):
        lock_path = os.path.join(self.tmp.name, "daemon.lock")
        first = fan_daemon.InstanceLock.acquire(lock_path)
        try:
            with self.assertRaises(fan_daemon.StartupError) as caught:
                fan_daemon.InstanceLock.acquire(lock_path)
            self.assertIn("another", str(caught.exception))
        finally:
            first.close()
        second = fan_daemon.InstanceLock.acquire(lock_path)
        second.close()

    def test_client_requests_events_and_state_changes(self):
        server, core, hardware = self.start_server()
        client = fan_client.FanClient(self.socket_path, timeout=2.0)
        with client:
            self.assertEqual(client.ping(), "pong")
            status = client.get_status()
            self.assertEqual(status["model"], "scripted laptop")
            self.assertTrue(status["mock"])
            self.assertEqual(status["active_fan_source"], {"type": "manual"})
            self.assertTrue(status["device_present"])

            self.assertEqual(client.subscribe(), "subscribed")
            message = client.read_message(timeout=2.0)
            self.assertEqual(message.get("event"), "telemetry")
            telemetry = message["data"]
            for key in ("cpu_temp_c", "gpu_temp_c", "gpu_asleep", "on_ac",
                        "battery_percent", "fan_rpm", "fan_target_rpm",
                        "thermal_override_active", "thermal_sensor_ok",
                        "thermal_override_reason", "active_fan",
                        "active_fan_source", "ts_ms"):
                self.assertIn(key, telemetry)
            self.assertEqual(telemetry["fan_rpm"], [2400, 2380])
            self.assertTrue(telemetry["on_ac"])
            self.assertEqual(telemetry["battery_percent"], 70)

            status = client.set_fan({"mode": "manual", "rpm": 3333})
            self.assertEqual(status["fan"], {"mode": "manual", "rpm": 3300})
            self.assertEqual(status["active_fan"], {"mode": "manual", "rpm": 3300})
            self.assertEqual(status["active_fan_source"], {"type": "manual"})
            self.assertEqual(state.load_state(self.state_path)["fan"],
                             {"mode": "manual", "rpm": 3300})

            # Subscriber receives the state_changed broadcast (and telemetry
            # ticks continue afterwards).
            saw_state_changed = False
            saw_telemetry = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not (saw_state_changed and saw_telemetry):
                message = client.read_message(timeout=1.0)
                if message.get("event") == "state_changed":
                    self.assertEqual(message["data"]["fan"], {"mode": "manual", "rpm": 3300})
                    saw_state_changed = True
                elif message.get("event") == "telemetry":
                    saw_telemetry = True
            self.assertTrue(saw_state_changed)
            self.assertTrue(saw_telemetry)

            # Battery band selection over the live socket.
            profiles = [
                {"min_percent": 81, "max_percent": 100, "fan": {"mode": "auto"}},
                {"min_percent": 61, "max_percent": 80,
                 "fan": {"mode": "manual", "rpm": 3000}},
                {"min_percent": 41, "max_percent": 60, "fan": {"mode": "manual", "rpm": 3500}},
                {"min_percent": 21, "max_percent": 40, "fan": {"mode": "auto"}},
                {"min_percent": 0, "max_percent": 20, "fan": {"mode": "auto"}},
            ]
            status = client.set_battery_profiles(enabled=True, profiles=profiles)
            self.assertEqual(len(status["battery_profiles"]), 5)
            self.assertEqual(status["active_fan"], {"mode": "manual", "rpm": 3300})

            self.power.update({"on_ac": False, "battery_percent": 55,
                               "battery_status": "Discharging"})
            deadline = time.monotonic() + 2.0
            active = None
            while time.monotonic() < deadline:
                message = client.read_message(timeout=1.0)
                if message.get("event") == "telemetry":
                    if message["data"]["active_fan"] == {"mode": "manual", "rpm": 3500}:
                        active = message["data"]
                        break
            self.assertIsNotNone(active)
            self.assertFalse(active["on_ac"])
            self.assertEqual(active["battery_percent"], 55)
            self.assertEqual(active["active_fan_source"],
                             {"type": "battery_band", "min_percent": 41,
                              "max_percent": 60, "percent": 55})
            self.assertEqual(active["fan_target_rpm"], 3500)
            self.assertEqual(hardware.applied_spec["fan"], {"mode": "manual", "rpm": 3500})

            # set_bho on this ScriptedHardware (has_bho True) works.
            status = client.set_bho(True, 72)
            self.assertTrue(status["bho_enabled"])
            self.assertEqual(status["bho_threshold"], 72)

    def test_subscriber_events_do_not_block_other_clients(self):
        server, core, hardware = self.start_server(tick_interval=0.02)
        first = fan_client.FanClient(self.socket_path, timeout=2.0).connect()
        second = fan_client.FanClient(self.socket_path, timeout=2.0).connect()
        try:
            first.subscribe()
            second.subscribe()
            self.assertEqual(second.ping(), "pong")
            second.set_perf_mode("gaming")
            for client in (first, second):
                saw = False
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    message = client.read_message(timeout=0.5)
                    if message.get("event") == "state_changed":
                        self.assertEqual(message["data"]["perf_mode"], "gaming")
                        saw = True
                        break
                self.assertTrue(saw)
        finally:
            first.close()
            second.close()

    def test_raw_protocol_errors_and_security_limits(self):
        server, core, hardware = self.start_server(tick_interval=0.05)
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(2.0)
        raw.connect(self.socket_path)

        def send_line(data: bytes):
            raw.sendall(data)

        def read_json():
            data = b""
            while b"\n" not in data:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\n", 1)[0]
            return json.loads(line.decode("utf-8")) if line else None

        send_line(b"not json\n")
        response = read_json()
        self.assertFalse(response["ok"])
        self.assertEqual(response["id"], 0)
        self.assertIn("bad request", response["error"])

        send_line(b'{"id":5,"cmd":"ping"}\n')
        response = read_json()
        self.assertEqual(response, {"id": 5, "ok": True, "data": "pong"})

        send_line(b'{"id":6,"cmd":"ping","api_version":1}\n')
        self.assertEqual(read_json()["data"], "pong")

        # Missing/invalid api_version rejects mutating commands only.
        send_line(b'{"id":7,"cmd":"set_perf_mode","perf_mode":"gaming"}\n')
        response = read_json()
        self.assertFalse(response["ok"])
        self.assertIn("incompatible", response["error"])
        self.assertEqual(core.state["perf_mode"], "balanced")

        send_line(b'{"id":8,"api_version":1,"cmd":"set_fan","mode":"auto"}\n')
        response = read_json()
        self.assertFalse(response["ok"])
        self.assertIn("incompatible", response["error"])

        # A float that compares equal in Python is still not a valid integer.
        send_line(b'{"id":15,"api_version":2.0,"cmd":"set_fan","mode":"auto"}\n')
        response = read_json()
        self.assertFalse(response["ok"])
        self.assertIn("incompatible", response["error"])

        send_line(b'{"id":9,"api_version":2,"cmd":"set_fan","mode":"manual","rpm":9999}\n')
        response = read_json()
        self.assertTrue(response["ok"])
        self.assertEqual(response["data"]["fan"]["rpm"], 5000)

        # Values outside the wire types (u16 RPM, u8 threshold) are rejected.
        send_line(b'{"id":14,"api_version":2,"cmd":"set_fan","mode":"manual","rpm":99999}\n')
        response = read_json()
        self.assertFalse(response["ok"])
        self.assertIn("65535", response["error"])

        send_line(b'{"id":10,"api_version":2,"cmd":"set_bho","enabled":true,"threshold":70}\n')
        self.assertTrue(read_json()["ok"])

        # Unknown command, invalid id, non-object JSON, invalid UTF-8.
        send_line(b'{"id":11,"cmd":"launch_missiles"}\n')
        self.assertIn("unknown command", read_json()["error"])

        send_line(b'{"id":-1,"cmd":"ping"}\n')
        self.assertFalse(read_json()["ok"])

        send_line(b'{"id":12,"cmd":"ping"}\r\n')
        self.assertTrue(read_json()["ok"])

        send_line(b"[1,2,3]\n")
        self.assertFalse(read_json()["ok"])

        send_line(b'{"id":13,"cmd":"\xff"}\n')
        response = read_json()
        self.assertIn("invalid UTF-8", response["error"])
        self.assertEqual(raw.recv(1024), b"")  # connection closed after protocol error
        raw.close()

        # Oversized request line is rejected and connection closed.
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(2.0)
        raw.connect(self.socket_path)
        raw.sendall(b'{"id":1,"cmd":"ping","x":"' + b"a" * (fan_daemon.MAX_REQUEST_BYTES + 10))
        data = b""
        while True:
            chunk = raw.recv(4096)
            if not chunk:
                break
            data += chunk
            if b"\n" in data:
                break
        response = json.loads(data.split(b"\n", 1)[0])
        self.assertFalse(response["ok"])
        self.assertIn("too large", response["error"])
        raw.close()

    def test_idle_partial_and_write_timeouts(self):
        with mock.patch.object(fan_daemon, "UNSUBSCRIBED_IDLE_TIMEOUT", 0.15), \
             mock.patch.object(fan_daemon, "PARTIAL_REQUEST_TIMEOUT", 0.15):
            server, core, hardware = self.start_server(tick_interval=0.05)

            # Idle unsubscribed connection is closed with an error.
            idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            idle.settimeout(2.0)
            idle.connect(self.socket_path)
            data = b""
            while b"\n" not in data:
                chunk = idle.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b"idle connection timed out", data)
            self.assertEqual(idle.recv(1024), b"")
            idle.close()

            # Partial request times out.
            partial = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            partial.settimeout(2.0)
            partial.connect(self.socket_path)
            partial.sendall(b'{"id":1,')
            data = b""
            while b"\n" not in data:
                chunk = partial.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b"incomplete request timed out", data)
            self.assertEqual(partial.recv(1024), b"")
            partial.close()

            # Subscribed idle connections do not expire on the idle timeout.
            subscribed = fan_client.FanClient(self.socket_path, timeout=1.0).connect()
            subscribed.subscribe()
            time.sleep(0.3)
            self.assertEqual(subscribed.ping(), "pong")
            subscribed.close()

    def test_maximum_connection_limit(self):
        with mock.patch.object(fan_daemon, "MAX_CLIENT_CONNECTIONS", 2):
            server, core, hardware = self.start_server(tick_interval=0.05)
            first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            first.connect(self.socket_path)
            second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            second.connect(self.socket_path)
            third = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            third.settimeout(1.0)
            third.connect(self.socket_path)
            # The third client is accepted and immediately closed.
            self.assertEqual(third.recv(1024), b"")
            third.close()
            # Existing clients remain usable.
            client = fan_client.FanClient(self.socket_path, timeout=1.0)
            # Server is at its limit until one closes; pings on existing are fine.
            first.sendall(b'{"id":1,"cmd":"ping"}\n')
            self.assertIn(b"pong", first.recv(4096))
            first.close()
            second.close()
            time.sleep(0.05)
            self.assertEqual(client.connect().ping(), "pong")
            client.close()

    def test_daemon_cli_subprocess_mock_lifecycle(self):
        socket_path = os.path.join(self.tmp.name, "daemon.sock")
        state_path = os.path.join(self.tmp.name, "daemon-state.json")
        channel = os.path.join(self.tmp.name, "daemon.log")
        group_name = grp.getgrgid(os.getgid()).gr_name
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT
        log_handle = open(channel, "w")
        process = subprocess.Popen(
            [
                sys.executable,
                DAEMON_SCRIPT,
                "--mock",
                "--socket", socket_path,
                "--state", state_path,
                "--group", group_name,
            ],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
        )
        client = fan_client.FanClient(socket_path, timeout=1.0)
        try:
            deadline = time.monotonic() + 5.0
            while True:
                try:
                    client.connect()
                    break
                except fan_client.FanClientError:
                    if time.monotonic() > deadline:
                        log_handle.flush()
                        with open(channel) as handle:
                            self.fail("daemon did not start: " + handle.read())
                    time.sleep(0.05)
            status = client.get_status()
            self.assertTrue(status["mock"])
            self.assertEqual(status["model"], "Razer Blade 18 (simulated)")
            status = client.set_fan({"mode": "manual", "rpm": 3000})
            self.assertEqual(status["fan"], {"mode": "manual", "rpm": 3000})
            self.assertTrue(os.path.exists(state_path))
            self.assertEqual(
                stat.S_IMODE(os.stat(socket_path).st_mode), 0o660
            )
            self.assertEqual(
                stat.S_IMODE(os.stat(state_path).st_mode), 0o600
            )
            client.subscribe()
            telemetry = client.read_message(timeout=3.0)
            while telemetry.get("event") == "state_changed":
                telemetry = client.read_message(timeout=3.0)
            self.assertEqual(telemetry.get("event"), "telemetry")
        finally:
            client.close()
            process.terminate()
            try:
                code = process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                self.fail("daemon did not exit on SIGTERM")
            finally:
                log_handle.close()
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(socket_path))
        with open(channel) as handle:
            log = handle.read()
        self.assertIn("shutdown: restored EC automatic fan control", log)
        # State survived daemon exit.
        self.assertEqual(state.load_state(state_path)["fan"],
                         {"mode": "manual", "rpm": 3000})

        # --mock --restore-auto works without a socket and exits 0.
        result = subprocess.run(
            [sys.executable, DAEMON_SCRIPT, "--mock", "--restore-auto",
             "--socket", socket_path, "--state", state_path],
            env={**env, "PYTHONPATH": ROOT},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("restored EC automatic fan control", result.stderr)


class TestClient(unittest.TestCase):
    def test_unavailable_daemon_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = os.path.join(directory, "missing.sock")
            with self.assertRaises(fan_client.FanDaemonUnavailable) as caught:
                fan_client.FanClient(missing, timeout=0.2).connect()
            self.assertIn("not running", str(caught.exception).lower())

            # A socket path that exists but rejects connections.
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale_path = os.path.join(directory, "stale.sock")
            stale.bind(stale_path)
            stale.close()
            with self.assertRaises(fan_client.FanDaemonUnavailable) as caught:
                fan_client.FanClient(stale_path, timeout=0.2).connect()
            self.assertIn("not running", str(caught.exception).lower())

    def test_message_encoding_and_parsing(self):
        line = fan_client.encode_request(3, "set_fan", {"mode": "manual", "rpm": 4400})
        payload = json.loads(line)
        self.assertEqual(payload, {
            "id": 3, "cmd": "set_fan", "api_version": 2,
            "mode": "manual", "rpm": 4400,
        })
        with self.assertRaises(ValueError):
            fan_client.encode_request(1, "ping", {"id": 2})

        self.assertEqual(fan_client.parse_message(b'{"id":1,"ok":true}')["ok"], True)
        with self.assertRaises(fan_client.FanClientError):
            fan_client.parse_message(b"not json")
        with self.assertRaises(fan_client.FanClientError):
            fan_client.parse_message(b"[1,2]")
        with self.assertRaises(fan_client.FanClientError):
            fan_client.parse_message(b"\xff")

    def test_request_error_and_event_queueing(self):
        # A tiny fake daemon over a real Unix socket sends an event before a
        # response and then an error response.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "fake.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            seen = []

            def serve():
                conn, _addr = listener.accept()
                with conn:
                    buffer = b""

                    def read_line():
                        nonlocal buffer
                        while b"\n" not in buffer:
                            chunk = conn.recv(4096)
                            if not chunk:
                                return None
                            buffer += chunk
                        line, buffer = buffer.split(b"\n", 1)
                        return line

                    line = read_line()
                    if line is None:
                        return
                    request = json.loads(line)
                    seen.append(request)
                    event = {"event": "telemetry", "data": {"ts_ms": 1}}
                    response = {"id": request["id"], "ok": True, "data": status}
                    conn.sendall(
                        (json.dumps(event) + "\n" + json.dumps(response) + "\n").encode()
                    )
                    line = read_line()
                    if line is None:
                        return
                    request = json.loads(line)
                    seen.append(request)
                    error = {"id": request["id"], "ok": False, "error": "nope"}
                    conn.sendall((json.dumps(error) + "\n").encode())

            status = {"model": "fake"}
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                client = fan_client.FanClient(path, timeout=2.0).connect()
                data = client.request("get_status")
                self.assertEqual(data, status)
                self.assertEqual(len(client.events), 1)
                self.assertEqual(client.events[0]["event"], "telemetry")
                with self.assertRaises(fan_client.FanClientError) as caught:
                    client.request("set_fan", {"mode": "warp"})
                self.assertEqual(str(caught.exception), "nope")
                client.close()
            finally:
                listener.close()
            self.assertEqual(seen[0]["cmd"], "get_status")
            self.assertEqual(seen[0]["api_version"], 2)
            self.assertEqual(seen[1]["cmd"], "set_fan")

    def test_read_timeout_uses_fan_timeout_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "quiet.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            accepted = []

            def serve():
                conn, _addr = listener.accept()
                accepted.append(conn)

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                client = fan_client.FanClient(path, timeout=1.0).connect()
                try:
                    with self.assertRaises(fan_client.FanTimeout):
                        client.read_message(timeout=0.05)
                finally:
                    client.close()
            finally:
                listener.close()
                for conn in accepted:
                    conn.close()


class TestFanGuiHelpers(unittest.TestCase):
    def test_default_curve_and_validation(self):
        from polychromatic.controller import fan as fan_gui

        curve = fan_gui.default_curve(2200, 5000)
        self.assertEqual(len(curve), 3)
        normalized = fan_gui.validate_curve_points(curve, 2200, 5000)
        self.assertEqual(normalized, curve)
        self.assertEqual(curve[0]["rpm"], 2200)
        self.assertEqual(curve[-1]["rpm"], 5000)

        # RPM is clamped and rounded to 100 like the daemon does.
        normalized = fan_gui.validate_curve_points(
            [
                {"temp_c": 40, "rpm": 1000},
                {"temp_c": 80, "rpm": 9999},
            ],
            2200,
            5000,
        )
        self.assertEqual(normalized, [
            {"temp_c": 40, "rpm": 2200},
            {"temp_c": 80, "rpm": 5000},
        ])

        invalid = [
            [{"temp_c": 40, "rpm": 2200}],
            [{"temp_c": 40, "rpm": 2200}, {"temp_c": 40, "rpm": 3000}],
            [{"temp_c": 50, "rpm": 3000}, {"temp_c": 40, "rpm": 3000}],
            [{"temp_c": 40, "rpm": 4000}, {"temp_c": 80, "rpm": 3000}],
            [{"temp_c": 29, "rpm": 2200}, {"temp_c": 80, "rpm": 3000}],
            [{"temp_c": 40, "rpm": 2200}, {"temp_c": 101, "rpm": 3000}],
            [{"temp_c": 40, "rpm": 65536}, {"temp_c": 80, "rpm": 5000}],
            [
                {"temp_c": 30 + index, "rpm": 3000}
                for index in range(9)
            ],
        ]
        for points in invalid:
            with self.assertRaises(ValueError, msg=repr(points)):
                fan_gui.validate_curve_points(points, 2200, 5000)

    def test_descriptions_and_band_ranges(self):
        from polychromatic.controller import fan as fan_gui

        self.assertEqual(fan_gui.DEFAULT_BAND_RANGES, (
            (81, 100), (61, 80), (41, 60), (21, 40), (0, 20)
        ))
        self.assertEqual(
            fan_gui.describe_fan_policy({"mode": "auto"}),
            "Automatic (EC)",
        )
        self.assertEqual(
            fan_gui.describe_fan_policy({"mode": "manual", "rpm": 3200}),
            "Manual 3,200 RPM",
        )
        self.assertEqual(
            fan_gui.describe_fan_policy({
                "mode": "curve",
                "points": [
                    {"temp_c": 40, "rpm": 2200},
                    {"temp_c": 80, "rpm": 5000},
                ],
            }),
            "Curve (40°C → 2,200 RPM, 80°C → 5,000 RPM)",
        )
        long_curve = [
            {"temp_c": 30 + index * 5, "rpm": 2200 + index * 100}
            for index in range(6)
        ]
        self.assertIn("…", fan_gui.curve_summary(long_curve))


if __name__ == "__main__":
    unittest.main()

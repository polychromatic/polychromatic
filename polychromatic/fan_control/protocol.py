# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Razer embedded controller (EC) HID feature report protocol.

A command is a 90-byte report sent as a HID feature report with a leading
report number (0x00), making 91 bytes on the wire:

    [0]     report number (0x00)
    [1]     status (0x00 for a new command, 0x02 success, ...)
    [2]     transaction id (0x1F for EC commands)
    [3..4]  remaining packets (always 0)
    [5]     protocol type (always 0)
    [6]     data size (number of used argument bytes)
    [7]     command class
    [8]     command id (get variants set the high bit)
    [9..88] arguments (80 bytes)
    [89]    XOR checksum of bytes 3..88
    [90]    reserved (0)

The packet layout and EC command numbers implement the behaviour documented
by the vFang project (https://github.com/bladeandsoulx/vfang-razer-linux).
"""

import time

RAZER_VID = 0x1532
REPORT_LEN = 91
ARGS_LEN = 80
TRANSACTION_ID = 0x1F
FRAME_TRANSACTION_ID = 0xFF


class Status:
    NEW = 0x00
    BUSY = 0x01
    SUCCESS = 0x02
    FAILURE = 0x03
    TIMEOUT = 0x04
    NOT_SUPPORTED = 0x05


class Zone:
    FAN1 = 0x01
    FAN2 = 0x02


ZONES = (Zone.FAN1, Zone.FAN2)


class ReportError(ValueError):
    """A HID feature report failed wire-format or response validation."""


class Report:
    """One EC command or response."""

    def __init__(self, command_class: int, command_id: int, args: bytes = b"",
                 *, status: int = Status.NEW, transaction_id: int = TRANSACTION_ID,
                 data_size: int | None = None):
        args = bytes(args)
        if len(args) > ARGS_LEN:
            raise ValueError(
                f"argument length {len(args)} exceeds {ARGS_LEN} bytes"
            )
        if data_size is None:
            data_size = len(args)
        if not 0 <= data_size <= ARGS_LEN:
            raise ValueError(f"data size {data_size} exceeds {ARGS_LEN}")
        self.status = status
        self.transaction_id = transaction_id
        self.data_size = data_size
        self.command_class = command_class
        self.command_id = command_id
        self.args = args.ljust(ARGS_LEN, b"\x00")

    def to_feature_report(self) -> bytes:
        buf = bytearray(REPORT_LEN)
        buf[0] = 0x00
        buf[1] = self.status
        buf[2] = self.transaction_id
        # buf[3..4] remaining packets and buf[5] protocol type stay zero.
        buf[6] = self.data_size
        buf[7] = self.command_class
        buf[8] = self.command_id
        buf[9:9 + ARGS_LEN] = self.args
        buf[89] = checksum(buf)
        return bytes(buf)

    def answers(self, request: "Report") -> bool:
        return (self.command_class == request.command_class
                and self.command_id == request.command_id)

    def __repr__(self) -> str:
        return (
            f"Report(class={self.command_class:#04x}, id={self.command_id:#04x}, "
            f"status={self.status:#04x}, data_size={self.data_size}, "
            f"txid={self.transaction_id:#04x})"
        )


def checksum(buf) -> int:
    """XOR of wire bytes 3 through 88 (status and transaction id excluded)."""
    value = 0
    for byte in buf[3:89]:
        value ^= byte
    return value


def from_feature_report(buf: bytes) -> Report:
    """Parse and validate one complete response buffer."""
    if len(buf) != REPORT_LEN:
        raise ReportError(
            f"feature report length {len(buf)}, expected {REPORT_LEN}"
        )
    if buf[0] != 0:
        raise ReportError(
            f"feature report id {buf[0]:#04x}, expected 0x00"
        )
    remaining = int.from_bytes(buf[3:5], "big")
    if remaining != 0:
        raise ReportError(
            f"multi-packet response is unsupported ({remaining} remaining)"
        )
    if buf[5] != 0:
        raise ReportError(
            f"feature report protocol {buf[5]:#04x}, expected 0x00"
        )
    if buf[6] > ARGS_LEN:
        raise ReportError(
            f"feature report data size {buf[6]} exceeds {ARGS_LEN}"
        )
    expected_crc = checksum(buf)
    if buf[89] != expected_crc:
        raise ReportError(
            f"feature report CRC {buf[89]:#04x}, expected {expected_crc:#04x}"
        )
    return Report(
        buf[7],
        buf[8],
        bytes(buf[9:9 + ARGS_LEN]),
        status=buf[1],
        transaction_id=buf[2],
        data_size=buf[6],
    )


def response_from_feature_report(request: Report, buf: bytes) -> Report:
    """Parse a response and prove it answers ``request``."""
    response = from_feature_report(buf)
    if response.transaction_id != request.transaction_id:
        raise ReportError(
            f"response transaction id {response.transaction_id:#04x}, "
            f"expected {request.transaction_id:#04x}"
        )
    if not response.answers(request):
        raise ReportError(
            f"response command {response.command_class:#04x}/"
            f"{response.command_id:#04x}, expected "
            f"{request.command_class:#04x}/{request.command_id:#04x}"
        )
    if response.data_size != request.data_size:
        raise ReportError(
            f"response data size {response.data_size}, "
            f"expected {request.data_size}"
        )
    return response


def _is_custom_frame(request: Report) -> bool:
    return (
        request.transaction_id == FRAME_TRANSACTION_ID
        and request.command_class == 0x03
        and (
            request.command_id == 0x0B
            or (
                request.command_id == 0x0A
                and request.args[:2] == bytes((0x05, 0x00))
            )
        )
    )


def command_with_retry(request: Report, exchange, wait=time.sleep) -> Report:
    """
    Send one command and validate the EC response.

    ``exchange()`` performs a single send/receive cycle and returns the raw
    response bytes. It should raise on transport failure. Busy responses and
    (once) malformed responses are retried; transport errors, unsupported
    commands, failures and timeouts return immediately.

    Custom-frame lighting commands (not used by the fan feature, retained for
    protocol parity) get five attempts; all other commands get two.
    """
    attempts = 5 if _is_custom_frame(request) else 2
    last_error = None
    for attempt in range(attempts):
        response_bytes = exchange()
        try:
            parsed = response_from_feature_report(request, response_bytes)
        except ReportError as error:
            last_error = error
            if attempt == 0:
                wait(0.02)
                continue
            raise ReportError(
                f"invalid EC response for {request.command_class:#04x}/"
                f"{request.command_id:#04x}: {error}"
            ) from error
        if parsed.status == Status.SUCCESS:
            return parsed
        if parsed.status == Status.BUSY:
            if attempt + 1 < attempts:
                wait(0.02)
                continue
            raise RuntimeError(
                f"EC remained busy after {attempts} attempts for command "
                f"{request.command_class:#04x}/{request.command_id:#04x}"
            )
        if parsed.status == Status.NOT_SUPPORTED:
            raise RuntimeError(
                f"EC rejected command {request.command_class:#04x}/"
                f"{request.command_id:#04x} as unsupported"
            )
        raise RuntimeError(
            f"EC status {parsed.status:#04x} for command "
            f"{request.command_class:#04x}/{request.command_id:#04x}"
        )
    if last_error is not None:
        raise ReportError(str(last_error))
    raise RuntimeError("command retry loop ended unexpectedly")


# ---- EC commands (class 0x0d: performance and thermals) --------------------

def set_power_mode(zone: int, mode: int, manual_fan: bool) -> Report:
    """mode: 0 balanced, 1 gaming, 4 custom/silent."""
    return Report(
        0x0D,
        0x02,
        bytes((0x00, zone, mode, 1 if manual_fan else 0)),
    )


def get_power_mode(zone: int) -> Report:
    return Report(0x0D, 0x82, bytes((0x00, zone, 0x00, 0x00)))


def set_fan_rpm(zone: int, rpm_div_100: int) -> Report:
    """Set a fan target in units of 100 RPM (e.g. 44 = 4400 RPM)."""
    return Report(0x0D, 0x01, bytes((0x00, zone, rpm_div_100 & 0xFF)))


def get_fan_setpoint(zone: int) -> Report:
    """Read the EC's fan target/setpoint register, not the measured speed."""
    return Report(0x0D, 0x81, bytes((0x00, zone, 0x00)))


def get_fan_actual_rpm(zone: int) -> Report:
    """Read the fan's actual measured speed (RPM / 100 in response args[2])."""
    return Report(0x0D, 0x88, bytes((0x00, zone, 0x00)))


def set_cpu_boost(boost: int) -> Report:
    return Report(0x0D, 0x07, bytes((0x00, 0x01, boost & 0xFF)))


def get_cpu_boost() -> Report:
    return Report(0x0D, 0x87, bytes((0x00, 0x01, 0x00)))


def set_gpu_boost(boost: int) -> Report:
    return Report(0x0D, 0x07, bytes((0x00, 0x02, boost & 0xFF)))


def get_gpu_boost() -> Report:
    return Report(0x0D, 0x87, bytes((0x00, 0x02, 0x00)))


# ---- EC commands (class 0x07: battery) -------------------------------------

def set_bho(enabled: bool, threshold: int) -> Report:
    """Battery Health Optimizer; top bit enables, low seven bits are the cap."""
    value = ((1 if enabled else 0) << 7) | (threshold & 0x7F)
    return Report(0x07, 0x12, bytes((value,)))


def get_bho() -> Report:
    return Report(0x07, 0x92, bytes((0x00,)))

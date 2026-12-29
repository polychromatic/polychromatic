# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Client library for the Polychromatic Fan Control daemon's JSON-lines Unix
socket API. Used by the Controller Fan tab and by tests/scripts.
"""

import json
import os
import select
import socket
import time
from collections import deque
from typing import Optional

from .core import API_VERSION

DEFAULT_SOCKET = os.environ.get(
    "POLYCHROMATIC_FAN_SOCKET", "/run/polychromatic-fan.sock"
)
DEFAULT_TIMEOUT = 2.0
MAX_MESSAGE_BYTES = 1024 * 1024


class FanClientError(Exception):
    """The daemon rejected a request or the connection failed."""


class FanDaemonUnavailable(FanClientError):
    """The daemon socket could not be reached."""


class FanTimeout(FanClientError):
    """The daemon did not respond before the deadline."""


def encode_request(request_id: int, cmd: str, fields: Optional[dict] = None) -> bytes:
    payload = {"id": request_id, "cmd": cmd, "api_version": API_VERSION}
    if fields:
        for key, value in fields.items():
            if key in payload:
                raise ValueError(f"field {key!r} conflicts with request envelope")
            payload[key] = value
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def parse_message(line: bytes) -> dict:
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as error:
        raise FanClientError("daemon sent invalid UTF-8") from error
    try:
        message = json.loads(text)
    except ValueError as error:
        raise FanClientError(f"daemon sent invalid JSON: {error}") from error
    if not isinstance(message, dict):
        raise FanClientError("daemon sent a non-object message")
    return message


class FanClient:
    """Blocking Unix-socket client with an internal line buffer."""

    def __init__(self, socket_path: str = DEFAULT_SOCKET, timeout: float = DEFAULT_TIMEOUT):
        self.socket_path = socket_path
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self._buffer = bytearray()
        self._next_id = 1
        self.events = deque(maxlen=100)

    # ---- Connection ----------------------------------------------------

    def connect(self, timeout: Optional[float] = None) -> "FanClient":
        if self.sock is not None:
            return self
        timeout = self.timeout if timeout is None else timeout
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(self.socket_path)
        except FileNotFoundError as error:
            sock.close()
            raise FanDaemonUnavailable(
                "fan control daemon is not running (socket not found: "
                f"{self.socket_path})"
            ) from error
        except PermissionError as error:
            sock.close()
            raise FanDaemonUnavailable(
                "permission denied connecting to the fan control daemon; add "
                "your user to the 'openrazer' or 'polychromatic-fan' group and "
                "log in again"
            ) from error
        except ConnectionRefusedError as error:
            sock.close()
            raise FanDaemonUnavailable(
                f"fan control daemon is not running ({self.socket_path})"
            ) from error
        except OSError as error:
            sock.close()
            raise FanDaemonUnavailable(
                f"cannot connect to fan control daemon at {self.socket_path}: {error}"
            ) from error
        self.sock = sock
        self._buffer.clear()
        return self

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._buffer.clear()

    def __enter__(self) -> "FanClient":
        return self.connect()

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _require_socket(self) -> socket.socket:
        if self.sock is None:
            raise FanClientError("client is not connected")
        return self.sock

    # ---- Low-level I/O -------------------------------------------------

    def _send_all(self, data: bytes, timeout: float) -> None:
        sock = self._require_socket()
        view = memoryview(data)
        deadline = time.monotonic() + timeout
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FanClientError("timed out sending request to the daemon")
            try:
                _readable, writable, _exceptional = select.select(
                    [], [sock], [], remaining
                )
            except (OSError, ValueError) as error:
                raise FanDaemonUnavailable(f"daemon connection closed: {error}") from error
            if not writable:
                continue
            try:
                sent = sock.send(view)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as error:
                raise FanDaemonUnavailable(f"daemon connection closed: {error}") from error
            if sent <= 0:
                raise FanDaemonUnavailable("daemon connection closed")
            view = view[sent:]

    def _recv_more(self, deadline: Optional[float]) -> None:
        sock = self._require_socket()
        while True:
            if deadline is None:
                timeout = None
            else:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise FanTimeout("timed out waiting for the daemon")
            try:
                ready, _writable, _exceptional = select.select(
                    [sock], [], [], timeout
                )
            except (OSError, ValueError) as error:
                raise FanDaemonUnavailable(f"daemon connection closed: {error}") from error
            if not ready:
                raise FanTimeout("timed out waiting for the daemon")
            try:
                chunk = sock.recv(4096)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as error:
                raise FanDaemonUnavailable(f"daemon connection closed: {error}") from error
            if not chunk:
                raise FanClientError("daemon closed the connection")
            self._buffer.extend(chunk)
            if len(self._buffer) > MAX_MESSAGE_BYTES:
                raise FanClientError("daemon message is too large")
            return

    def read_message(self, timeout: Optional[float] = None) -> dict:
        """Read one JSON object; ``timeout=None`` waits indefinitely."""
        sock = self._require_socket()
        # Switch the socket to non-blocking for all client I/O.
        try:
            sock.setblocking(False)
        except OSError:
            pass
        if timeout is None:
            deadline = None
        else:
            deadline = time.monotonic() + timeout
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[:newline])
                del self._buffer[:newline + 1]
                if not line.strip():
                    continue
                return parse_message(line)
            self._recv_more(deadline)

    # ---- Request helpers -----------------------------------------------

    def send_request(
        self,
        cmd: str,
        fields: Optional[dict] = None,
        *,
        request_id: Optional[int] = None,
    ) -> int:
        if request_id is None:
            request_id = self._next_id
            self._next_id += 1
        self._send_all(
            encode_request(request_id, cmd, fields),
            self.timeout,
        )
        return request_id

    def request(self, cmd: str, fields: Optional[dict] = None, timeout: Optional[float] = None):
        """Send one request and return its ``data`` payload or raise."""
        request_id = self.send_request(cmd, fields)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FanTimeout("timed out waiting for the daemon response")
            message = self.read_message(remaining)
            if "event" in message:
                self.events.append(message)
                continue
            if message.get("id") != request_id:
                raise FanClientError(
                    f"unexpected response id {message.get('id')!r}, expected {request_id}"
                )
            if message.get("ok") is True:
                return message.get("data")
            raise FanClientError(str(message.get("error", "request failed")))

    # ---- Convenience API -----------------------------------------------

    def ping(self) -> str:
        return self.request("ping")

    def get_status(self, timeout: Optional[float] = None) -> dict:
        data = self.request("get_status", timeout=timeout)
        if not isinstance(data, dict):
            raise FanClientError("daemon returned an invalid status payload")
        return data

    def subscribe(self):
        return self.request("subscribe")

    def set_perf_mode(
        self,
        perf_mode: str,
        *,
        cpu_boost: Optional[str] = None,
        gpu_boost: Optional[str] = None,
    ) -> dict:
        fields = {"perf_mode": perf_mode}
        if cpu_boost is not None:
            fields["cpu_boost"] = cpu_boost
        if gpu_boost is not None:
            fields["gpu_boost"] = gpu_boost
        return self.request("set_perf_mode", fields)

    def set_fan(self, fan: dict) -> dict:
        return self.request("set_fan", dict(fan))

    def set_battery_profiles(
        self,
        *,
        enabled: Optional[bool] = None,
        profiles: Optional[list] = None,
    ) -> dict:
        fields = {}
        if enabled is not None:
            fields["enabled"] = enabled
        if profiles is not None:
            fields["profiles"] = profiles
        return self.request("set_battery_profiles", fields)

    def set_bho(self, enabled: bool, threshold: int) -> dict:
        return self.request(
            "set_bho", {"enabled": enabled, "threshold": threshold}
        )

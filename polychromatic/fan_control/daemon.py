# Polychromatic is licensed under the GPLv3.
# Copyright (C) 2026 OpenCode
"""
Privileged fan control daemon: JSON-lines Unix socket server, 1 Hz telemetry
loop and lifecycle management (single instance lock, safe socket binding,
restore automatic fan control on shutdown).
"""

import argparse
import errno
import fcntl
import grp
import json
import logging
import os
import selectors
import signal
import socket
import stat
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import __version__
from .core import API_VERSION, Core, ControlledSample
from .hardware import HardwareError, MockHardware, RazerHardware
from .power import read_power
from .state import PERF_MODES, load_state

logger = logging.getLogger("polychromatic.fan")

DEFAULT_SOCKET = os.environ.get(
    "POLYCHROMATIC_FAN_SOCKET", "/run/polychromatic-fan.sock"
)
DEFAULT_LOCK = "/run/polychromatic-fan.lock"
DEFAULT_STATE = os.environ.get(
    "POLYCHROMATIC_FAN_STATE", "/var/lib/polychromatic-fan/state.json"
)
SOCKET_GROUP_CANDIDATES = ("openrazer", "polychromatic-fan")
MAX_CLIENT_CONNECTIONS = 32
MAX_REQUEST_BYTES = 64 * 1024
MAX_PENDING_OUTPUT = 256 * 1024
PARTIAL_REQUEST_TIMEOUT = 15.0
UNSUBSCRIBED_IDLE_TIMEOUT = 30.0
SOCKET_WRITE_TIMEOUT = 10.0
TELEMETRY_INTERVAL = 1.0
WALL_CLOCK_JUMP_SECONDS = 20.0

MUTATING_COMMANDS = frozenset({
    "set_perf_mode",
    "set_fan",
    "set_battery_profiles",
    "set_bho",
})


class StartupError(Exception):
    """The daemon could not safely claim its socket or hardware lock."""


class InstanceLock:
    """Advisory exclusive lock held for the lifetime of the daemon."""

    def __init__(self, fd: int, path: str):
        self.fd = fd
        self.path = path

    @classmethod
    def acquire(cls, path: str) -> "InstanceLock":
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(path, flags, 0o600)
        except OSError as error:
            raise StartupError(f"open instance lock {path}: {error}") from error
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise StartupError(
                    f"instance lock {path} is not a regular file"
                )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    raise StartupError(
                        f"another polychromatic-fan-daemon instance holds {path}"
                    ) from error
                raise StartupError(
                    f"lock {path}: {error}"
                ) from error
        except Exception:
            os.close(fd)
            raise
        return cls(fd, path)

    def close(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class UnixSocketGuard:
    """Remove only the exact socket inode this process bound."""

    def __init__(self, path: str):
        self.path = path
        info = os.lstat(path)
        self.device = info.st_dev
        self.inode = info.st_ino

    def close(self) -> None:
        if not self.path:
            return
        try:
            info = os.lstat(self.path)
        except OSError:
            self.path = ""
            return
        if (
            stat.S_ISSOCK(info.st_mode)
            and info.st_dev == self.device
            and info.st_ino == self.inode
        ):
            try:
                os.unlink(self.path)
            except OSError:
                pass
        self.path = ""


def resolve_socket_gid(group_name: Optional[str] = None) -> Optional[int]:
    candidates = (group_name,) if group_name else SOCKET_GROUP_CANDIDATES
    for name in candidates:
        try:
            return grp.getgrnam(name).gr_gid
        except KeyError:
            continue
    if group_name:
        raise StartupError(f"group {group_name!r} does not exist")
    return None


def bind_unix_socket(path: str, group_name: Optional[str] = None):
    """
    Bind a Unix socket without deleting a live listener or a non-socket path.

    A refused connection proves a leftover socket inode is stale; only then is
    it replaced. The socket is chmod 0660 and owned by the selected access
    group (OpenRazer's group, or the dedicated Polychromatic Fan group).
    """
    gid = resolve_socket_gid(group_name)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    guard = None
    try:
        try:
            listener.bind(path)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise StartupError(f"bind {path}: {error}") from error
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            try:
                try:
                    probe.connect(path)
                except ConnectionRefusedError:
                    pass
                except FileNotFoundError:
                    pass
                except OSError as probe_error:
                    raise StartupError(
                        f"cannot prove existing socket {path} is stale: "
                        f"{probe_error}"
                    ) from probe_error
                else:
                    raise StartupError(
                        "another polychromatic-fan-daemon instance is "
                        f"listening on {path}"
                    )
            finally:
                probe.close()
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                pass
            except OSError as error:
                raise StartupError(f"inspect existing socket {path}: {error}") from error
            else:
                if not stat.S_ISSOCK(info.st_mode):
                    raise StartupError(
                        f"refusing to replace non-socket path {path}"
                    )
                try:
                    os.unlink(path)
                except OSError as unlink_error:
                    raise StartupError(
                        f"remove stale socket {path}: {unlink_error}"
                    ) from unlink_error
            try:
                listener.bind(path)
            except OSError as retry_error:
                raise StartupError(
                    f"bind {path} after removing stale socket: {retry_error}"
                ) from retry_error

        guard = UnixSocketGuard(path)
        listener.listen(16)
        listener.setblocking(False)
        try:
            os.chmod(path, 0o660)
        except OSError as error:
            logger.warning("chmod %s: %s", path, error)
        if gid is not None:
            try:
                os.chown(path, -1, gid)
            except OSError as error:
                logger.warning("chgrp socket %s: %s", path, error)
        else:
            logger.warning(
                "neither 'openrazer' nor 'polychromatic-fan' group found; "
                "only root can talk to the socket"
            )
        return listener, guard
    except Exception:
        if guard is not None:
            guard.close()
        try:
            listener.close()
        except OSError:
            pass
        raise


def _json_line(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _round_or_none(value, digits=1):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


@dataclass
class Connection:
    sock: socket.socket
    input_buffer: bytearray = field(default_factory=bytearray)
    output_buffer: bytearray = field(default_factory=bytearray)
    subscribed: bool = False
    partial_deadline: Optional[float] = None
    idle_deadline: Optional[float] = None
    write_deadline: Optional[float] = None
    close_after_write: bool = False
    registered: bool = False
    read_enabled: bool = True


class FanServer:
    """Single-threaded selectors event loop."""

    def __init__(
        self,
        core: Core,
        listener: socket.socket,
        *,
        power_reader: Callable[[], dict] = read_power,
        tick_interval: float = TELEMETRY_INTERVAL,
        now_fn: Callable[[], float] = time.monotonic,
        wall_fn: Callable[[], float] = time.time,
    ):
        self.core = core
        self.listener = listener
        self.power_reader = power_reader
        self.tick_interval = tick_interval
        self.now_fn = now_fn
        self.wall_fn = wall_fn
        self.selector = selectors.DefaultSelector()
        self.connections: dict[socket.socket, Connection] = {}
        self.subscribers: set[socket.socket] = set()
        self.running = False
        self.next_tick: Optional[float] = None
        self.last_wall = wall_fn()
        self.listener.setblocking(False)
        self.selector.register(self.listener, selectors.EVENT_READ, None)

    # ---- Lifecycle -----------------------------------------------------

    def stop(self) -> None:
        self.running = False

    def run(self) -> None:
        self.running = True
        self.next_tick = self.now_fn()
        try:
            while self.running:
                now = self.now_fn()
                timeout = self._select_timeout(now)
                try:
                    events = self.selector.select(timeout)
                except OSError:
                    if not self.running:
                        break
                    continue
                now = self.now_fn()
                for key, mask in events:
                    if key.fileobj is self.listener:
                        self._accept(now)
                        continue
                    conn = key.data
                    if conn is None:
                        continue
                    if mask & selectors.EVENT_READ:
                        self._read(conn, now)
                    if mask & selectors.EVENT_WRITE and conn.sock in self.connections:
                        self._write(conn, now)
                    if conn.sock in self.connections:
                        self._update_interest(conn)
                self._check_deadlines(now)
                if self.running and self.next_tick is not None and now >= self.next_tick:
                    self._tick(now)
                    self.next_tick = self.now_fn() + self.tick_interval
        finally:
            self._close_all()

    def _close_all(self) -> None:
        for conn in list(self.connections.values()):
            self._unregister(conn)
            try:
                conn.sock.close()
            except OSError:
                pass
        self.connections.clear()
        self.subscribers.clear()
        try:
            self.selector.unregister(self.listener)
        except Exception:
            pass
        self.selector.close()

    # ---- Selector / interest -------------------------------------------

    def _accept(self, now: float) -> None:
        while True:
            try:
                sock, _addr = self.listener.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            try:
                sock.setblocking(False)
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            if len(self.connections) >= MAX_CLIENT_CONNECTIONS:
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            conn = Connection(sock=sock, idle_deadline=now + UNSUBSCRIBED_IDLE_TIMEOUT)
            self.connections[sock] = conn
            self.selector.register(sock, selectors.EVENT_READ, conn)
            conn.registered = True
            conn.read_enabled = True

    def _update_interest(self, conn: Connection) -> None:
        if conn.sock not in self.connections:
            return
        if conn.close_after_write and not conn.output_buffer:
            self._close_conn(conn)
            return
        want_read = (
            not conn.close_after_write
            and conn.read_enabled
            and len(conn.output_buffer) < MAX_PENDING_OUTPUT
        )
        want_write = bool(conn.output_buffer)
        if not want_read and not want_write:
            # Nothing to wait for and output is stalled; close stalled readers.
            self._close_conn(conn)
            return
        events = 0
        if want_read:
            events |= selectors.EVENT_READ
        if want_write:
            events |= selectors.EVENT_WRITE
        if not conn.registered:
            self.selector.register(conn.sock, events, conn)
            conn.registered = True
        else:
            try:
                key = self.selector.get_key(conn.sock)
                if key.events != events:
                    self.selector.modify(conn.sock, events, conn)
            except KeyError:
                self.selector.register(conn.sock, events, conn)
                conn.registered = True

    def _unregister(self, conn: Connection) -> None:
        self.subscribers.discard(conn.sock)
        if conn.registered:
            try:
                self.selector.unregister(conn.sock)
            except Exception:
                pass
            conn.registered = False

    def _close_conn(self, conn: Connection) -> None:
        self._unregister(conn)
        self.connections.pop(conn.sock, None)
        try:
            conn.sock.close()
        except OSError:
            pass

    def _queue_bytes(self, conn: Connection, data: bytes, now: float) -> None:
        conn.output_buffer.extend(data)
        if conn.write_deadline is None:
            conn.write_deadline = now + SOCKET_WRITE_TIMEOUT
        if len(conn.output_buffer) > MAX_PENDING_OUTPUT * 2:
            # A client that refuses to read must not grow our memory forever.
            self._close_conn(conn)

    def _queue_json(self, conn: Connection, payload: dict, now: float) -> None:
        self._queue_bytes(conn, _json_line(payload), now)

    def _response(self, request_id, ok: bool, *, data=None, error=None) -> dict:
        payload = {"id": request_id if type(request_id) is int else 0, "ok": ok}
        if ok:
            payload["data"] = data
        else:
            payload["error"] = error or "unknown error"
        return payload

    def _broadcast(self, payload: dict, now: float) -> None:
        line = _json_line(payload)
        for sock in list(self.subscribers):
            conn = self.connections.get(sock)
            if conn is None:
                self.subscribers.discard(sock)
                continue
            if conn.close_after_write:
                continue
            if len(conn.output_buffer) + len(line) > MAX_PENDING_OUTPUT:
                logger.debug(
                    "closing subscriber whose socket stopped accepting writes"
                )
                self._close_conn(conn)
                continue
            conn.output_buffer.extend(line)
            if conn.write_deadline is None:
                conn.write_deadline = now + SOCKET_WRITE_TIMEOUT
            self._update_interest(conn)

    # ---- Read/write ----------------------------------------------------

    def _read(self, conn: Connection, now: float) -> None:
        if conn.sock not in self.connections:
            return
        try:
            data = conn.sock.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            self._close_conn(conn)
            return
        if not data:
            self._close_conn(conn)
            return
        conn.input_buffer.extend(data)
        self._process_input(conn, now)

    def _process_input(self, conn: Connection, now: float) -> None:
        while conn.sock in self.connections and not conn.close_after_write:
            if len(conn.output_buffer) >= MAX_PENDING_OUTPUT:
                break
            newline = conn.input_buffer.find(b"\n")
            if newline < 0:
                if len(conn.input_buffer) > MAX_REQUEST_BYTES:
                    self._fail_and_close(
                        conn,
                        now,
                        0,
                        f"request too large (maximum {MAX_REQUEST_BYTES} bytes)",
                    )
                break
            if newline > MAX_REQUEST_BYTES:
                self._fail_and_close(
                    conn,
                    now,
                    0,
                    f"request too large (maximum {MAX_REQUEST_BYTES} bytes)",
                )
                break
            line = bytes(conn.input_buffer[:newline])
            del conn.input_buffer[:newline + 1]
            self._handle_line(conn, line, now)
        if conn.sock not in self.connections:
            return
        if conn.close_after_write:
            conn.partial_deadline = None
            return
        if conn.input_buffer:
            if conn.partial_deadline is None:
                conn.partial_deadline = now + PARTIAL_REQUEST_TIMEOUT
        else:
            conn.partial_deadline = None
            if not conn.subscribed:
                conn.idle_deadline = now + UNSUBSCRIBED_IDLE_TIMEOUT
        self._update_interest(conn)

    def _fail_and_close(self, conn: Connection, now: float, request_id, message: str) -> None:
        self._queue_json(
            conn,
            self._response(request_id, False, error=message),
            now,
        )
        conn.close_after_write = True
        conn.input_buffer.clear()
        self._update_interest(conn)

    def _handle_line(self, conn: Connection, line: bytes, now: float) -> None:
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            return
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            self._fail_and_close(conn, now, 0, "bad request: invalid UTF-8")
            return
        try:
            request = json.loads(text)
        except ValueError as error:
            self._queue_json(
                conn,
                self._response(0, False, error=f"bad request: {error}"),
                now,
            )
            return
        if not isinstance(request, dict):
            self._queue_json(
                conn,
                self._response(0, False, error="bad request: request must be a JSON object"),
                now,
            )
            return
        request_id = request.get("id")
        if type(request_id) is not int or request_id < 0:
            self._queue_json(
                conn,
                self._response(0, False, error="bad request: id must be a non-negative integer"),
                now,
            )
            return
        command = request.get("cmd")
        if not isinstance(command, str):
            self._queue_json(
                conn,
                self._response(request_id, False, error="bad request: cmd must be a string"),
                now,
            )
            return

        if command == "subscribe":
            if not conn.subscribed:
                conn.subscribed = True
                conn.idle_deadline = None
                self.subscribers.add(conn.sock)
            self._queue_json(conn, self._response(request_id, True, data="subscribed"), now)
            return

        if command == "ping":
            self._queue_json(conn, self._response(request_id, True, data="pong"), now)
            return

        if command == "get_status":
            self._queue_json(
                conn, self._response(request_id, True, data=self.core.status()), now
            )
            return

        if command not in MUTATING_COMMANDS:
            self._queue_json(
                conn,
                self._response(request_id, False, error=f"bad request: unknown command {command!r}"),
                now,
            )
            return

        api_version = request.get("api_version", 0)
        if type(api_version) is not int or api_version != API_VERSION:
            self._queue_json(
                conn,
                self._response(
                    request_id,
                    False,
                    error=(
                        "incompatible Polychromatic Fan API: client "
                        f"{api_version}, daemon {API_VERSION}; update both "
                        "packages"
                    ),
                ),
                now,
            )
            return

        try:
            changed = self.core.handle_set(request)
        except (ValueError, HardwareError) as error:
            self._queue_json(
                conn,
                self._response(request_id, False, error=str(error)),
                now,
            )
            return
        except Exception:
            logger.exception("unhandled error applying command %s", command)
            self._queue_json(
                conn,
                self._response(request_id, False, error="internal error while applying command"),
                now,
            )
            return
        status = self.core.status()
        self._queue_json(conn, self._response(request_id, True, data=status), now)
        if changed:
            self._broadcast({"event": "state_changed", "data": status}, now)

    def _write(self, conn: Connection, now: float) -> None:
        if conn.sock not in self.connections:
            return
        if not conn.output_buffer:
            if conn.close_after_write:
                self._close_conn(conn)
            return
        try:
            sent = conn.sock.send(conn.output_buffer)
        except BlockingIOError:
            return
        except OSError:
            self._close_conn(conn)
            return
        if sent <= 0:
            self._close_conn(conn)
            return
        del conn.output_buffer[:sent]
        if conn.output_buffer:
            return
        conn.write_deadline = None
        if conn.close_after_write:
            self._close_conn(conn)
            return
        # Resume processing buffered requests once backpressure clears.
        if conn.input_buffer:
            self._process_input(conn, now)
        elif not conn.subscribed:
            conn.idle_deadline = now + UNSUBSCRIBED_IDLE_TIMEOUT

    # ---- Deadlines and telemetry tick ----------------------------------

    def _select_timeout(self, now: float) -> Optional[float]:
        deadlines = []
        if self.next_tick is not None:
            deadlines.append(self.next_tick)
            for conn in self.connections.values():
                for deadline in (
                    conn.partial_deadline,
                    conn.write_deadline,
                    None if conn.subscribed else conn.idle_deadline,
                ):
                    if deadline is not None:
                        deadlines.append(deadline)
        if not deadlines:
            return 0.25
        return max(0.0, min(deadlines) - now)

    def _check_deadlines(self, now: float) -> None:
        for conn in list(self.connections.values()):
            if conn.sock not in self.connections:
                continue
            if conn.write_deadline is not None and now >= conn.write_deadline:
                logger.debug("closing client whose socket stopped accepting writes")
                self._close_conn(conn)
                continue
            if (
                conn.input_buffer
                and conn.partial_deadline is not None
                and now >= conn.partial_deadline
            ):
                self._fail_and_close(conn, now, 0, "incomplete request timed out")
                continue
            if (
                not conn.subscribed
                and not conn.input_buffer
                and conn.idle_deadline is not None
                and now >= conn.idle_deadline
            ):
                self._fail_and_close(conn, now, 0, "idle connection timed out")

    def _tick(self, now: float) -> None:
        wall = self.wall_fn()
        jumped = abs(wall - self.last_wall) > WALL_CLOCK_JUMP_SECONDS
        self.last_wall = wall
        try:
            power = self.power_reader()
        except Exception as error:
            logger.debug("reading power source failed: %s", error)
            power = {"on_ac": None, "battery_percent": None, "battery_status": None}
        if jumped:
            logger.info("wall clock jump detected (resume from suspend); reapplying state")
            self.core.reapply(now)
        sample = self.core.sample(power, now)
        telemetry = self._build_telemetry(sample, wall, power)
        self._broadcast({"event": "telemetry", "data": telemetry}, now)
        if sample.status_changed:
            self._broadcast({"event": "state_changed", "data": self.core.status()}, now)

    def _build_telemetry(self, sample: ControlledSample, wall: float, power: dict) -> dict:
        hw = sample.hw
        return {
            "cpu_temp_c": _round_or_none(hw.cpu_temp_c),
            "gpu_temp_c": _round_or_none(hw.gpu_temp_c),
            "gpu_asleep": bool(hw.gpu_asleep),
            "cpu_power_w": _round_or_none(hw.cpu_power_w),
            "gpu_power_w": _round_or_none(hw.gpu_power_w),
            "on_ac": self.core.power.get("on_ac"),
            "battery_percent": self.core.power.get("battery_percent"),
            "battery_status": self.core.power.get("battery_status"),
            "fan_rpm": [int(value) for value in hw.fan_rpm],
            "fan_target_rpm": sample.fan_target_rpm,
            "thermal_override_active": bool(sample.thermal_override_active),
            "thermal_sensor_ok": bool(sample.thermal_sensor_ok),
            "thermal_override_reason": sample.thermal_override_reason,
            "active_fan": self.core.active_fan,
            "active_fan_source": self.core.active_fan_source,
            "hardware_state_applied": self.core.hardware_state_applied,
            "ts_ms": int(wall * 1000),
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polychromatic-fan-daemon",
        description=(
            "Polychromatic Fan Control daemon — fan, performance and battery "
            "control for Razer Blade laptops"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=os.environ.get("POLYCHROMATIC_FAN_MOCK") == "1",
        help="simulate hardware (also POLYCHROMATIC_FAN_MOCK=1)",
    )
    parser.add_argument(
        "--restore-auto",
        action="store_true",
        help="restore EC automatic fan control and exit",
    )
    parser.add_argument(
        "--socket",
        default=DEFAULT_SOCKET,
        help=f"Unix socket path (default {DEFAULT_SOCKET})",
    )
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        help=f"state file (default {DEFAULT_STATE})",
    )
    parser.add_argument(
        "--group",
        default=None,
        help=(
            "group allowed to use the socket (default: openrazer, falling "
            "back to polychromatic-fan)"
        ),
    )
    return parser


def parse_args_from(argv) -> argparse.Namespace:
    return build_arg_parser().parse_args(argv)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _restore_perf_mode(state_path: str) -> str:
    raw = load_state(state_path)
    mode = raw.get("perf_mode") if isinstance(raw, dict) else None
    return mode if mode in PERF_MODES else "balanced"


def instance_lock_path(args: argparse.Namespace) -> str:
    """
    Real hardware uses a fixed system-wide lock so two instances can never
    drive the same EC, even with different socket paths. Mock instances only
    need to be unique per socket.
    """
    if args.mock:
        return args.socket + ".lock"
    return DEFAULT_LOCK


def run_restore_auto(args: argparse.Namespace) -> int:
    lock = None
    if not args.mock:
        try:
            lock = InstanceLock.acquire(instance_lock_path(args))
        except StartupError as error:
            logger.info(
                "not restoring EC automatic fan control: %s", error
            )
            return 0
    perf_mode = _restore_perf_mode(args.state)
    hw = None
    try:
        hw = MockHardware() if args.mock else RazerHardware()
        hw.restore_auto_fan(perf_mode)
        logger.info("restored EC automatic fan control")
    except Exception as error:
        logger.warning("could not restore EC automatic fan control: %s", error)
    finally:
        if hw is not None:
            try:
                hw.close()
            except Exception:
                pass
        if lock is not None:
            lock.close()
    # ExecStopPost must not turn an otherwise clean service stop into a failed
    # unit when hardware is absent or temporarily unavailable.
    return 0


def run_daemon(args: argparse.Namespace) -> int:
    lock = InstanceLock.acquire(instance_lock_path(args))
    listener = None
    guard = None
    core = None
    hw = None
    server = None
    try:
        listener, guard = bind_unix_socket(args.socket, args.group)
        raw_state = load_state(args.state)
        hw = MockHardware() if args.mock else RazerHardware()
        core = Core(hw, raw_state, args.state, power=read_power())
        core.reapply()
        model = core.status()["model"]
        logger.info("polychromatic-fan-daemon %s — %s", __version__, model)
        logger.info("listening on %s", args.socket)
        server = FanServer(core, listener)

        def _request_stop(_signum, _frame):
            if server is not None:
                server.stop()

        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
        server.run()
        logger.info("shutdown: restoring EC automatic fan control")
        try:
            core.restore_auto_fan()
            logger.info("shutdown: restored EC automatic fan control")
        except Exception as error:
            logger.error(
                "shutdown: could not restore EC automatic fan control: %s",
                error,
            )
        return 0
    finally:
        if server is not None:
            try:
                server._close_all()
            except Exception:
                pass
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if guard is not None:
            guard.close()
        if hw is not None:
            try:
                hw.close()
            except Exception:
                pass
        lock.close()


def main(argv=None) -> int:
    configure_logging()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.restore_auto:
            return run_restore_auto(args)
        return run_daemon(args)
    except StartupError as error:
        logger.error("cannot start polychromatic-fan-daemon: %s", error)
        return 1


if __name__ == "__main__":
    sys.exit(main())

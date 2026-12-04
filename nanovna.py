"""Serial access to a NanoVNA-H4 running DiSlord firmware. No GUI code here."""

import fcntl
import os
import termios
import time
from contextlib import contextmanager
from dataclasses import dataclass

import serial
from serial.tools import list_ports

USB_ID = (0x0483, 0x5740)  # STM32 virtual COM port used by the NanoVNA
PROMPT = b"ch> "
WIDTH, HEIGHT = 480, 320
FRAME_BYTES = WIDTH * HEIGHT * 2


class NanoVNAError(serial.SerialException):
    pass


@dataclass
class Sweep:
    start: int
    stop: int
    points: int
    freqs: list  # Hz
    s11: list    # complex
    s21: list    # complex


def port_users(port):
    """Other processes (of any program) that have the port open, as 'name (pid)'."""
    real = os.path.realpath(port)
    users = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
            if any(os.readlink(f"/proc/{pid}/fd/{fd}") == real for fd in fds):
                with open(f"/proc/{pid}/comm") as f:
                    users.append(f"{f.read().strip()} ({pid})")
        except OSError:
            continue  # gone, or another user's process
    return users


def find_port():
    for port in list_ports.comports():
        if (port.vid, port.pid) == USB_ID:
            return port.device
    return None


class NanoVNA:
    def __init__(self, port, timeout=2):
        self.port = port
        # Two programs on one serial port get each other's replies, so refuse
        # to share it: check for current users, then lock it against new ones
        users = port_users(port)
        if users:
            raise NanoVNAError(f"{port} is in use by {', '.join(users)}")
        self.ser = serial.Serial(port, 115200, timeout=timeout, write_timeout=2, exclusive=True)
        try:
            fcntl.ioctl(self.ser.fileno(), termios.TIOCEXCL)  # also blocks minicom etc.
        except OSError:
            pass
        # Flush any half-typed command left in the device's shell
        self.ser.write(b"\r")
        time.sleep(0.2)

    def close(self):
        # Discard anything unsent: if the device is busy it may never read it,
        # and closing would otherwise wait up to 30 s for it to drain
        try:
            self.ser.reset_output_buffer()
        except (serial.SerialException, OSError):
            pass
        self.ser.close()

    def cancel(self):
        """Abort a read in progress, from another thread."""
        self.ser.cancel_read()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def _timeout(self, seconds):
        old = self.ser.timeout
        if seconds is not None:
            self.ser.timeout = seconds
        try:
            yield
        finally:
            self.ser.timeout = old

    def _send(self, line):
        """Send a shell command and consume its echo."""
        self.ser.reset_input_buffer()
        self.ser.write(line.encode() + b"\r")
        echo = line.encode() + b"\r\n"
        if not self.ser.read_until(echo).endswith(echo):
            raise NanoVNAError("no response from device")

    def _prompt(self):
        reply = self.ser.read_until(PROMPT)
        if not reply.endswith(PROMPT):
            raise NanoVNAError("device did not return a prompt")
        return reply[:-len(PROMPT)]

    def command(self, line, timeout=None):
        """Run a command and return its non-empty output lines."""
        with self._timeout(timeout):
            self._send(line)
            reply = self._prompt()
        return [l.strip() for l in reply.decode(errors="replace").split("\r\n") if l.strip()]

    def capture(self):
        """Screen contents as big-endian RGB565 bytes, WIDTH x HEIGHT."""
        self._send("capture")
        data = self.ser.read(FRAME_BYTES)
        if len(data) != FRAME_BYTES:
            raise NanoVNAError(f"short frame ({len(data)} bytes)")
        self._prompt()
        return data

    def tap(self, x, y):
        self.command(f"touch {x} {y}")
        time.sleep(0.1)  # give the firmware time to register the press
        self.command(f"release {x} {y}")
        time.sleep(0.1)  # and to redraw

    def sweep_settings(self):
        """(start Hz, stop Hz, points) of the device's current sweep."""
        start, stop, points = self.command("sweep")[0].split()[:3]
        return int(start), int(stop), int(points)

    def scan(self, start, stop, points):
        """Run one complete sweep and return it.

        Note: this also sets the device's stored sweep to these values. The
        firmware pauses its own sweep for a scan, so it is resumed afterwards.
        """
        # A narrow IF bandwidth can take a long time per point
        lines = self.command(f"scan {start} {stop} {points} 7", timeout=max(10, points * 0.25))
        self.command("resume")
        if len(lines) != points:
            raise NanoVNAError(f"scan returned {len(lines)} of {points} points")
        freqs, s11, s21 = [], [], []
        for line in lines:
            f, a, b, c, d = line.split()
            freqs.append(int(f))
            s11.append(complex(float(a), float(b)))
            s21.append(complex(float(c), float(d)))
        return Sweep(start, stop, points, freqs, s11, s21)

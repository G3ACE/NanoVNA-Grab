"""Serial access to a NanoVNA-H4 running DiSlord firmware. No GUI code here."""

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass

import serial
from serial.tools import list_ports

try:  # Unix only; Windows already gives one program sole use of a COM port
    import fcntl
    import termios
except ImportError:
    fcntl = termios = None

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
    """Other processes (of any program) that have the port open, as 'name (pid)'.
    Only Linux can tell (from /proc); elsewhere this returns an empty list."""
    if not os.path.isdir("/proc"):
        return []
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
        if fcntl:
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

    def read_sweep(self, settings=None):
        """The device's latest measurements, read while it keeps sweeping.

        Unlike scan(), this sends nothing that re-applies the sweep settings:
        on DiSlord 1.2.14 every `scan`, `sweep` or `resume` can move each
        marker down a point (seen at 7.0-7.2 MHz). The price is that a read
        may combine points from two consecutive sweeps, as the device's own
        screen does.
        """
        start, stop, points = settings or self.sweep_settings()
        if getattr(self, "_freqs_for", None) != (start, stop, points):
            self._freqs = [int(l) for l in self.command("frequencies")]
            self._freqs_for = (start, stop, points)
        s11 = [complex(*map(float, l.split()[:2])) for l in self.command("data 0")]
        s21 = [complex(*map(float, l.split()[:2])) for l in self.command("data 1")]
        if not len(self._freqs) == len(s11) == len(s21) == points:
            self._freqs_for = None
            raise NanoVNAError(f"sweep data is {len(s11)} points, expected {points}")
        return Sweep(start, stop, points, list(self._freqs), s11, s21)

    def scan(self, start, stop, points, timeout=None):
        """Run one complete sweep and return it.

        Note: this also sets the device's stored sweep to these values. The
        firmware pauses its own sweep for a scan, so it is resumed afterwards.
        """
        # A narrow IF bandwidth can take a long time per point
        if timeout is None:
            timeout = max(10, points * 0.25)
        lines = self.command(f"scan {start} {stop} {points} 7", timeout=timeout)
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


class MarkerKeeper:
    """Puts the device's own markers back after a sweep change has moved them.

    When the sweep range changes, the firmware moves markers it can no longer
    show (to the nearest end, on DiSlord 1.2.14). This remembers the frequency
    each marker was set to, and when the sweep covers that frequency again,
    moves the marker back. A marker moved on the touchscreen while the sweep
    stays the same is taken as the new setting.

    Setting a marker also makes it the active one, and the firmware cannot
    report which marker was active, so after a restore the last marker put
    back is the active one.
    """

    def __init__(self):
        self.wanted = {}   # marker number -> frequency (Hz) it was set to
        self.last = {}     # marker number -> point index at the last check
        self.sweep = None  # (start, stop, points) at the last check

    @staticmethod
    def index_of(f, sweep):
        """Nearest sweep point to f, or None if f is outside the sweep."""
        start, stop, points = sweep
        if points < 2 or stop <= start:
            return 0 if f == start else None
        step = (stop - start) / (points - 1)
        if not start - step / 2 <= f <= stop + step / 2:
            return None
        return min(points - 1, max(0, round((f - start) / step)))

    def check(self, vna, sweep):
        """Compare the device's markers with the wanted ones and restore any
        a sweep change has moved. Returns the marker numbers put back."""
        current = self.read(vna)
        sweep_changed = self.sweep is not None and sweep != self.sweep
        restored = []
        for n, (i, f) in sorted(current.items()):
            want = self.wanted.get(n)
            if want is None:
                self.wanted[n] = f                  # newly seen marker
            elif sweep_changed:
                target = self.index_of(want, sweep)
                if target is not None and i != target:
                    vna.command(f"marker {n} {target}")
                    current[n] = (target, f)
                    restored.append(n)
            elif i != self.last.get(n):
                self.wanted[n] = f                  # moved on the touchscreen

        # Markers switched off on the device are forgotten
        self.wanted = {n: f for n, f in self.wanted.items() if n in current}
        self.last = {n: i for n, (i, _) in current.items()}
        self.sweep = sweep
        return restored

    @staticmethod
    def read(vna):
        """{marker number: (point index, frequency)} for the markers switched on."""
        current = {}
        for line in vna.command("marker"):  # e.g. "1 9 28000000"
            parts = line.split()
            if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                current[int(parts[0])] = (int(parts[1]), int(parts[2]))
        return current

    def adopt(self, vna, sweep, wanted):
        """Take `wanted` as the markers' settings, just after setting them directly."""
        current = self.read(vna)
        self.wanted = {n: f for n, f in wanted.items() if n in current}
        self.last = {n: i for n, (i, _) in current.items()}
        self.sweep = sweep

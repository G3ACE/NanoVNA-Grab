#!/usr/bin/env python3
"""NanoVNA Viewer: live sweep display with marker readouts on every trace."""

import argparse
import cmath
import json
import math
import os
import queue
import re
from datetime import datetime
import signal
import sys
import time
from dataclasses import asdict, dataclass, field

import serial
from pathlib import Path

from PyQt6.QtCore import (
    QEvent, QFileSystemWatcher, QObject, QPointF, QRectF, QSettings, QStandardPaths, Qt, QThread, QTimer,
    QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QColor, QDesktopServices, QFont, QFontDatabase, QFontMetrics, QKeySequence, QPainter, QPainterPath, QPen,
    QPolygonF, QShortcut,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QColorDialog, QComboBox,
    QDoubleSpinBox, QGridLayout, QHBoxLayout, QLineEdit, QHeaderView, QLabel, QMainWindow, QPushButton,
    QFileDialog, QMenu, QMessageBox, QSizePolicy, QSpinBox, QSplitter, QTableWidget,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

import nanovna
from nanovna import MarkerKeeper, NanoVNA, find_port

H_DIVS, V_DIVS = 10, 8  # graticule, as on the NanoVNA-H4
# Trace colours as on the device, then extras
COLOURS = ["#ffff00", "#00ffff", "#00ff00", "#ff00ff",
           "#ff8000", "#8080ff", "#ff4040", "#ffffff"]
GRID = QColor(110, 110, 110)


# ---- Formats -------------------------------------------------------------

Z0 = 50  # ohms, the reference impedance


def impedance(g):
    """Impedance from a reflection coefficient."""
    return Z0 * (1 + g) / (1 - g) if g != 1 else complex(math.inf, 0)


def logmag(g, f):
    a = abs(g)
    return 20 * math.log10(a) if a > 0 else -math.inf


def return_loss(g, f):
    return -logmag(g, f)


def phase(g, f):
    return math.degrees(cmath.phase(g))


def swr(g, f):
    a = abs(g)
    return (1 + a) / (1 - a) if a < 1 else math.inf


def series_l(g, f):
    """Inductance in nH that has the reactance measured; negative when capacitive."""
    return impedance(g).imag / (2 * math.pi * f) * 1e9


def series_c(g, f):
    """Capacitance in pF that has the reactance measured; negative when inductive."""
    x = impedance(g).imag
    return -1 / (2 * math.pi * f * x) * 1e12 if x else math.inf


def group_delay(data, freqs):
    """-dφ/dω in ns, from the phase change between each point's neighbours."""
    n, out = len(data), []
    for i in range(n):
        a, b = max(0, i - 1), min(n - 1, i + 1)
        if a == b or freqs[a] == freqs[b] or data[a] == 0 or data[b] == 0:
            out.append(0.0)
            continue
        dphi = cmath.phase(data[b] / data[a])  # the ratio keeps it within ±π
        out.append(-dphi / (2 * math.pi * (freqs[b] - freqs[a])) * 1e9)
    return out


@dataclass(frozen=True)
class Format:
    calc: object       # (complex S parameter, frequency Hz) -> float
    unit: str
    ref_value: float   # value at the reference line
    scale: float       # default units per division
    ref_pos: float     # default reference line, divisions from the bottom
    decimals: int      # default decimal places for readouts
    sources: tuple     # S parameters it makes sense for
    title: str         # what it is, for tooltips
    series: object = None  # (data, freqs) -> list, for formats that need neighbours
    chart: bool = False    # drawn on the Smith/polar chart; values are complex


BOTH = ("S11", "S21")
FORMATS = {
    "LOGMAG": Format(logmag, "dB", 0, 10, 7, 1, BOTH, "Log magnitude"),
    "RL": Format(return_loss, "dB", 0, 5, 0, 1, ("S11",), "Return loss: how far below the signal the reflection is"),
    "SWR": Format(swr, "", 1, 0.25, 0, 2, ("S11",), "Standing wave ratio"),
    "PHASE": Format(phase, "°", 0, 45, 4, 1, BOTH, "Phase angle"),
    "DELAY": Format(None, "ns", 0, 10, 4, 2, BOTH, "Group delay", group_delay),
    "R": Format(lambda g, f: impedance(g).real, "Ω", 0, 25, 0, 1, ("S11",), "Resistance"),
    "X": Format(lambda g, f: impedance(g).imag, "Ω", 0, 25, 4, 1, ("S11",),
                "Reactance: positive is inductive, negative capacitive"),
    "|Z|": Format(lambda g, f: abs(impedance(g)), "Ω", 0, 25, 0, 1, ("S11",), "Impedance magnitude"),
    "Ls": Format(series_l, "nH", 0, 100, 4, 1, ("S11",),
                 "Equivalent series inductance; negative means the load is capacitive"),
    "Cs": Format(series_c, "pF", 0, 100, 4, 1, ("S11",),
                 "Equivalent series capacitance; negative means the load is inductive"),
    "LINEAR": Format(lambda g, f: abs(g), "", 0, 0.125, 0, 3, BOTH, "Linear magnitude"),
    "REAL": Format(lambda g, f: g.real, "", 0, 0.25, 4, 3, BOTH, "Real part"),
    "IMAG": Format(lambda g, f: g.imag, "", 0, 0.25, 4, 3, BOTH, "Imaginary part"),
    "SMITH": Format(lambda g, f: g, "Ω", 0, 1, 0, 1, ("S11",),
                    "Smith chart; readings are impedance R + jX", chart=True),
    "POLAR": Format(lambda g, f: g, "", 0, 1, 0, 3, BOTH,
                    "Polar chart; readings are magnitude and angle. /div sets the radius of "
                    "the outer circle", chart=True),
}

# Decimal places shown for each format; the user can change these
decimals = {name: f.decimals for name, f in FORMATS.items()}


def r_jx(z, d, signed=False):
    """'60.4 - j15.7 Ω' for an impedance."""
    if math.isinf(z.real) or math.isinf(z.imag):
        return "∞"
    return f"{z.real:{'+' if signed else ''}.{d}f} {'+' if z.imag >= 0 else '-'} j{abs(z.imag):.{d}f} Ω"


def format_value(fmt, v, signed=False, dp=None):
    """v as text, to dp decimal places (the format's default if None)."""
    d = decimals[fmt] if dp is None else dp
    if isinstance(v, complex):  # a Smith or polar chart point
        if fmt == "SMITH":
            return r_jx(impedance(v), d)
        return f"{abs(v):.{d}f} ∠ {math.degrees(cmath.phase(v)):.1f}°"
    if math.isnan(v):
        return "—"
    if math.isinf(v):
        return "∞" if v > 0 else "-∞"
    unit = FORMATS[fmt].unit
    return f"{v:{'+' if signed else ''}.{d}f}" + (f" {unit}" if unit else "")


def difference(fmt, v, ref):
    """v - ref for a delta marker; phase differences wrap to ±180°."""
    if math.isinf(v) or math.isinf(ref):
        return math.nan
    d = v - ref
    return (d + 180) % 360 - 180 if fmt == "PHASE" else d


def delta_text(fmt, v, ref, dp=None):
    """A delta marker's reading: its value relative to the reference marker's."""
    if isinstance(v, complex):
        d = decimals[fmt] if dp is None else dp
        if fmt == "SMITH":
            z, zr = impedance(v), impedance(ref)
            return "Δ " + r_jx(z - zr, d, signed=True) if math.isfinite(abs(z - zr)) else "Δ —"
        if ref == 0:
            return "Δ —"
        r = v / ref  # polar: the ratio, as a magnitude and an angle
        return f"Δ ×{abs(r):.{d}f} ∠ {math.degrees(cmath.phase(r)):+.1f}°"
    return "Δ " + format_value(fmt, difference(fmt, v, ref), True, dp)


def is_chart(trace):
    return FORMATS[trace.fmt].chart


@dataclass
class Marker:
    freq: float               # Hz it was set to; it sits on the nearest sweep point
    ref: int | None = None    # index of the marker it is relative to (a delta marker)
    track: str | None = None  # "min" or "max": follows that of a trace on every sweep
    track_trace: int = 0      # index of the trace it follows
    before_track: float | None = None  # where it was when the search started


@dataclass
class Trace:
    source: str = "S11"
    fmt: str = "LOGMAG"
    scale: float = 10
    ref_pos: float = 7
    enabled: bool = True
    colour: str = COLOURS[0]
    axis: bool = False   # show its scale on the left or right of the plot
    decimals: int | None = None  # decimal places for its readings; None: the format's
    memory: str | None = None    # id of the stored sweep it shows; None: the live sweep
    name: str = ""               # "T1"; a memory trace's is fixed when stored, e.g. "T1a"
    values_on: bool = False      # show its marker values on the plot or chart
    comment: str = ""            # the user's note on it

    def dp(self):
        return decimals[self.fmt] if self.decimals is None else self.decimals

    def values(self, sweep):
        data = sweep.s11 if self.source == "S11" else sweep.s21
        f = FORMATS[self.fmt]
        if f.series:
            return f.series(data, sweep.freqs)
        return [f.calc(g, fr) for g, fr in zip(data, sweep.freqs)]

    def label(self):
        f = FORMATS[self.fmt]
        if self.fmt == "SMITH":
            return f"{self.source} SMITH"
        if self.fmt == "POLAR":
            return f"{self.source} POLAR {self.scale:g} full scale"
        return f"{self.source} {self.fmt} {self.scale:g}{f.unit}/"


# ---- Frequencies ----------------------------------------------------------

def group_decimals(s):
    """'7.07415' -> '7.074 15': decimals in threes, as the device shows them."""
    whole, _, frac = s.partition(".")
    return whole + ("." + " ".join(frac[i:i + 3] for i in range(0, len(frac), 3)) if frac else "")


def fmt_freq(hz):
    """A frequency setting, exactly, without trailing zeros: 7100000 -> '7.1 MHz',
    7074150 -> '7.074 15 MHz'."""
    return group_decimals(f"{hz / 1e6:.6f}".rstrip("0").rstrip(".")) + " MHz"


def fmt_measured(hz, step):
    """A sweep point's frequency, to the resolution of the point spacing `step`
    (Hz): 28 MHz on 10-210 MHz (2 MHz steps), 7.086 MHz on 40 m (2 kHz steps).
    The device sets frequencies in 1 Hz steps, but readings are only as fine as
    the spacing between points, and its reference is good to about 2 ppm anyway."""
    d = 6 if step <= 0 else min(6, max(0, math.ceil(-math.log10(step / 1e6) - 1e-9)))
    return group_decimals(f"{hz / 1e6:.{d}f}") + " MHz"


def parse_freq(text):
    """Frequency in Hz from '7.1M', '7.1 MHz', '144k', '14.2e6', '1G' or '7.1'.

    A plain number below 100 000 is taken as MHz; a larger one, or one
    followed by 'Hz', as Hz.
    """
    t = text.strip().lower().replace(" ", "").replace("_", "")
    explicit_hz = t.endswith("hz")
    t = t.removesuffix("hz")
    mult = {"k": 1e3, "m": 1e6, "g": 1e9}
    if t and t[-1] in mult:
        return round(float(t[:-1]) * mult[t[-1]])
    v = float(t)
    if not math.isfinite(v):
        raise ValueError(text)
    return round(v if explicit_hz or abs(v) >= 1e5 else v * 1e6)


def nearest_index(freqs, f):
    return min(range(len(freqs)), key=lambda i: abs(freqs[i] - f))


def point_near(freqs, f):
    """Index of the point nearest f, or None if f is more than half a step
    outside freqs."""
    half = (freqs[-1] - freqs[0]) / (len(freqs) - 1) / 2 if len(freqs) > 1 else 0
    return nearest_index(freqs, f) if freqs[0] - half <= f <= freqs[-1] + half else None


# ---- Device thread ---------------------------------------------------------

class SweepThread(QThread):
    """Owns the serial port and runs one scan after another."""

    sweep = pyqtSignal(object)
    status = pyqtSignal(str)
    message = pyqtSignal(str)              # reply to a command, usually an error
    bandwidth = pyqtSignal(int)            # IF bandwidth in Hz
    settings = pyqtSignal(tuple)           # (start, stop, points) just after commands ran
    device_markers = pyqtSignal(dict)      # device marker number -> frequency it is set to
    device_setup = pyqtSignal(list, list)  # `trace` and `marker` output on connect

    def __init__(self, port=None):
        super().__init__()
        self.port = port
        self.paused = False
        self.running = True
        self.vna = None
        self.requests = queue.Queue()
        self.ifbw = 4000          # Hz, last read from the device
        self.keeper = None        # MarkerKeeper for the device's own markers

    def send(self, command):
        """Queue a device command; it runs before the next scan."""
        self.requests.put(command)

    def run_requests(self, vna):
        """Run queued commands; returns True if there were any."""
        commands = []
        while not self.requests.empty():
            commands.append(self.requests.get())
        # While a slider is dragged, sweep changes pile up: only the newest matters
        is_sweep = [isinstance(c, str) and c.startswith("sweep ") for c in commands]
        newest = max((k for k, flag in enumerate(is_sweep) if flag), default=None)
        commands = [c for k, c in enumerate(commands) if not is_sweep[k] or k == newest]
        ran = bool(commands)
        for command in commands:
            if callable(command):
                command(vna)
                continue
            reply = vna.command(command)
            if command.startswith("bandwidth"):
                self.read_bandwidth(vna)  # it replies with the new setting
            elif reply:
                self.message.emit(f"{command}: {' '.join(reply)}")
        return ran

    def recall(self, slot):
        """Queue loading a saved calibration slot: its calibration, sweep and markers."""
        def run(vna):
            vna.command(f"recall {slot}")
            sweep = vna.sweep_settings()
            self.settings.emit(sweep)
            self.read_bandwidth(vna)
            # The slot's markers are the ones wanted now, not the ones before it
            current = MarkerKeeper.read(vna)
            self.keeper.adopt(vna, sweep, {n: f for n, (_, f) in current.items()})
            self.device_markers.emit(dict(self.keeper.wanted))
            self.message.emit(f"Recalled calibration slot {slot}")
        self.requests.put(run)

    def save_slot(self, slot):
        def run(vna):
            reply = vna.command(f"save {slot}")
            self.message.emit(f"save {slot}: {' '.join(reply)}" if reply else
                              f"Saved the calibration and settings to slot {slot}")
        self.requests.put(run)

    def restore(self, state):
        """Queue a return to a saved state: bandwidth, sweep and device markers."""
        def run(vna):
            # Report the new range first, so what follows is saved against it
            sweep = (state["start"], state["stop"], state["points"])
            vna.command("sweep {} {} {}".format(*sweep))
            self.settings.emit(sweep)
            if state.get("ifbw"):
                vna.command(f"bandwidth {state['ifbw']} Hz")
                self.read_bandwidth(vna)
            wanted = {int(n): f for n, f in state.get("markers", {}).items()}
            if wanted:  # none saved means not known, so leave the device's alone
                on = set(MarkerKeeper.read(vna))
                for n in sorted(on - set(wanted)):
                    vna.command(f"marker {n} off")
                for n, f in sorted(wanted.items()):
                    i = MarkerKeeper.index_of(f, sweep)
                    vna.command(f"marker {n} {i}" if i is not None else f"marker {n} on")
                self.keeper.adopt(vna, sweep, wanted)
            else:
                self.keeper.check(vna, sweep)
            self.device_markers.emit(dict(self.keeper.wanted))
        self.requests.put(run)

    def check_markers(self, vna, sweep):
        before = dict(self.keeper.wanted)
        self.keeper.check(vna, sweep)
        if self.keeper.wanted != before or self.keeper.sweep is None:
            self.device_markers.emit(dict(self.keeper.wanted))

    def read_bandwidth(self, vna):
        # e.g. "bandwidth 0 (4000Hz)"
        m = re.search(r"\((\d+)\s*Hz\)", " ".join(vna.command("bandwidth")))
        if m:
            self.ifbw = int(m.group(1)) or 1
            self.bandwidth.emit(self.ifbw)

    def stop(self):
        # Let the command in progress finish: aborting one part way can leave
        # the device stuck sending, until it is switched off and on again
        self.running = False
        if self.wait(3000):
            return True
        vna = self.vna
        if vna:
            vna.cancel()
        # A device that has stopped responding can hold the port's close for
        # 30 s in the kernel; don't keep the window open for that
        return self.wait(2000)

    def run(self):
        while self.running:
            port = self.port or find_port()
            if port is None:
                self.status.emit("Waiting for NanoVNA...")
                self.msleep(1000)
                continue
            try:
                with NanoVNA(port) as vna:
                    self.vna = vna
                    self.status.emit(f"Connected to {port}")
                    self.device_setup.emit(vna.command("trace"), vna.command("marker"))
                    checked = 0
                    self.keeper = MarkerKeeper()
                    settings = vna.sweep_settings()
                    self.settings.emit(settings)  # first, so the markers have a range to belong to
                    self.keeper.check(vna, settings)
                    self.device_markers.emit(dict(self.keeper.wanted))
                    while self.running:
                        ran = self.run_requests(vna)
                        # Pick up touchscreen changes to bandwidth and markers,
                        # and put back markers a sweep change has moved
                        if ran or time.monotonic() - checked > 2:
                            settings = vna.sweep_settings()
                            if ran:  # report the range first: what follows belongs to it
                                self.settings.emit(settings)
                            self.read_bandwidth(vna)
                            self.check_markers(vna, settings)
                            checked = time.monotonic()
                        if self.paused:
                            self.msleep(50)
                            continue
                        settings = vna.sweep_settings()
                        if settings != self.keeper.sweep:  # changed on the touchscreen
                            self.check_markers(vna, settings)
                        self.sweep.emit(vna.read_sweep(settings))
                        # The device sweeps about 5 times a second at 4000 Hz;
                        # reading faster would only repeat the same data
                        self.msleep(150)
            except (serial.SerialException, OSError, ValueError) as e:
                if self.running:
                    self.status.emit(f"{port}: {e}")
                    self.msleep(1000)
            finally:
                self.vna = None


# ---- Plot ----------------------------------------------------------------------

class Plot(QWidget):
    """Rectangular plot in the style of the NanoVNA screen."""

    marker_dragged = pyqtSignal(float)   # frequency under the mouse
    marker_selected = pyqtSignal(int)    # marker clicked; -1 to select none
    marker_step = pyqtSignal(int)        # -1 / +1 from the arrow keys

    def __init__(self):
        super().__init__()
        self.sweep = None
        self.traces = []
        self.values = []      # per trace, matching self.traces
        self.markers = []     # sweep point index of each marker; None if out of range
        self.selected = -1
        self.show_lines = False   # a line through every marker, its frequency along the top
        self.font_ = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.font_.setPointSize(9)
        self.setMinimumSize(480, 320)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.flag_hits = []   # (rectangle, marker) of each flag drawn, for clicks
        self.dragging = False
        self.setToolTip("Click a marker's label above the plot, or its triangle, to select it; "
                        "drag, or use the arrow keys, to move it.\n"
                        "Click outside the grid, or press Escape, to select none.")

    def set_data(self, sweep, traces, values, markers, selected, refs=None, freqs=None):
        self.sweep, self.traces, self.values = sweep, traces, values
        # Per trace: its own frequencies if it shows a stored sweep, else None
        self.freqs = freqs or [None] * len(traces)
        self.markers, self.selected = markers, selected
        self.refs = refs or [None] * len(markers)  # per marker: index of its reference
        self.update()

    LABEL_ROWS = 3  # rows of marker frequencies above the grid, at most

    def area(self):
        """The grid. Above it: the legend (more rows only if it must wrap), and
        one row kept for marker frequencies whether marker lines are on or not,
        so turning them on and off doesn't change the grid's size. Labels that
        need more rows hang just inside the top of the grid."""
        fm = QFontMetrics(self.font_)
        line = fm.height()
        left, width = 56, self.width() - 112
        top = 6 + self.legend_rows(fm) * line + 4 + line + 3
        bottom = self.height() - 14 - 4 * line
        return QRectF(left, top, width, max(20, bottom - top))

    def legend_entries(self):
        return [(t, f"{t.name} {t.label()}") for t in self.traces
                if t.enabled and not is_chart(t)]

    def legend_rows(self, fm):
        rows, x = 1, 4
        for _, text in self.legend_entries():
            w = fm.horizontalAdvance(text) + 16
            if x + w > self.width() and x > 4:
                rows, x = rows + 1, 4
            x += w
        return rows

    def label_layout(self, fm, left, width):
        """Marker labels for the top scale, "M1 28.000": (x of the label's left,
        row 0 nearest the grid and up to 2 above it, text, selected, marker),
        left to right."""
        if self.sweep is None or not self.markers:
            return []
        freqs = self.sweep.freqs
        n = len(freqs)
        step = (freqs[-1] - freqs[0]) / (n - 1) if n > 1 else 0
        texts = []
        for m, i in enumerate(self.markers):
            if i is None:
                continue
            x = left + width * (i / (n - 1) if n > 1 else 0.5)
            text = f"M{m + 1} " + fmt_measured(freqs[i], step).removesuffix(" MHz").replace(" ", "")
            texts.append((x, text, m == self.selected, m))
        bold = QFont(self.font_)
        bold.setBold(True)
        bold_fm = QFontMetrics(bold)  # the selected marker's label is drawn bold
        placed, row_end = [], [-math.inf] * self.LABEL_ROWS
        for x, text, selected, m in sorted(texts):
            w = (bold_fm if selected else fm).horizontalAdvance(text)
            lx = max(left - 20, min(x - w / 2, left + width + 40 - w))
            # The lowest row with room; if none has, the one ending furthest left
            row = next((r for r in range(self.LABEL_ROWS) if lx > row_end[r] + 6),
                       min(range(self.LABEL_ROWS), key=lambda r: row_end[r]))
            row_end[row] = lx + w
            placed.append((lx, row, text, selected, m))
        return placed

    def x_of(self, i, area):
        n = len(self.sweep.freqs)
        return area.left() + area.width() * (i / (n - 1) if n > 1 else 0.5)

    @staticmethod
    def y_of(trace, v, area):
        f = FORMATS[trace.fmt]
        if math.isinf(v):
            div = 1e3 if v > 0 else -1e3
        else:
            div = trace.ref_pos + (v - f.ref_value) / trace.scale
        div = max(-1.0, min(V_DIVS + 1.0, div))  # keep off-scale points near the edge
        return area.bottom() - area.height() * div / V_DIVS

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(self.font_)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        area = self.area()
        line = p.fontMetrics().height()

        grid = QPen(GRID, 1, Qt.PenStyle.DotLine)
        p.setPen(grid)
        for i in range(H_DIVS + 1):
            x = area.left() + area.width() * i / H_DIVS
            p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
        for i in range(V_DIVS + 1):
            y = area.top() + area.height() * i / V_DIVS
            p.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))

        if self.sweep is None:
            p.setPen(Qt.GlobalColor.gray)
            p.drawText(area, Qt.AlignmentFlag.AlignCenter, "No data")
            return

        shown = [(t, v, fr) for t, v, fr in zip(self.traces, self.values, self.freqs)
                 if t.enabled and not is_chart(t)]
        visible = [(t, v) for t, v, fr in shown if fr is None]  # live traces: these get markers

        # Legend across the top, wrapping onto more rows if it must
        x, y = 4, 4
        for t, text in self.legend_entries():
            w = p.fontMetrics().horizontalAdvance(text) + 16
            if x + w > self.width() and x > 4:
                x, y = 4, y + line
            p.setPen(QColor(t.colour))
            p.drawText(QPointF(x, y + p.fontMetrics().ascent()), text)
            x += w

        # Scales: the first trace ticked for an axis on the left, the second on the right
        axes = [t for t, _, _ in shown if t.axis][:2]
        for side, t in zip((-1, 1), axes):
            f = FORMATS[t.fmt]
            p.setPen(QColor(t.colour))
            p.setBrush(QColor(t.colour))
            edge = area.left() if side < 0 else area.right()
            for i in range(V_DIVS + 1):
                v = f.ref_value + (i - t.ref_pos) * t.scale
                yy = area.bottom() - area.height() * i / V_DIVS
                if side < 0:
                    box, align = QRectF(0, yy - line / 2, edge - 9, line), Qt.AlignmentFlag.AlignRight
                else:
                    box, align = QRectF(edge + 9, yy - line / 2, 100, line), Qt.AlignmentFlag.AlignLeft
                p.drawText(box, align | Qt.AlignmentFlag.AlignVCenter, f"{v:g}")
            # Arrow marking the reference line, pointing into the plot
            yr = area.bottom() - area.height() * t.ref_pos / V_DIVS
            if 0 <= t.ref_pos <= V_DIVS:
                tip, back = edge + side, edge + 7 * side
                p.drawPolygon(QPolygonF([QPointF(tip, yr), QPointF(back, yr - 4),
                                         QPointF(back, yr + 4)]))

        # Frequency of each vertical grid line, in MHz
        s = self.sweep
        fm = p.fontMetrics()
        lo, hi = s.freqs[0], s.freqs[-1]
        labels = [f"{(lo + (hi - lo) * i / H_DIVS) / 1e6:.6f}".rstrip("0").rstrip(".")
                  for i in range(H_DIVS + 1)]
        # Skip labels if they would overlap in a narrow window
        spacing = area.width() / H_DIVS
        widest = max(fm.horizontalAdvance(t) for t in labels) + 6
        every = next(n for n in (1, 2, 5, 10) if spacing * n >= widest)
        p.setPen(QColor(200, 200, 200))
        # Half a line down, clear of the bottom value on each vertical scale
        y = area.bottom() + line / 2 + fm.ascent() + 2
        for i in range(0, H_DIVS + 1, every):
            x = area.left() + spacing * i
            p.drawText(QPointF(x - fm.horizontalAdvance(labels[i]) / 2, y), labels[i])
        p.drawText(QPointF(area.right() + fm.horizontalAdvance(labels[-1]) / 2 + 6, y), "MHz")

        # Sweep range below that
        p.setPen(Qt.GlobalColor.white)
        y = area.bottom() + 2.5 * line + 8
        p.drawText(QPointF(area.left(), y), f"START {fmt_freq(s.start)}")
        stop = f"STOP {fmt_freq(s.stop)}"
        p.drawText(QPointF(area.right() - p.fontMetrics().horizontalAdvance(stop), y), stop)
        mid = f"{s.points}p"
        p.drawText(QPointF(area.center().x() - p.fontMetrics().horizontalAdvance(mid) / 2, y), mid)

        # Marker lines: every marker's if turned on, else just the selected one's
        if self.show_lines:
            self.draw_marker_lines(p, area, labels=False)
        elif 0 <= self.selected < len(self.markers) and self.markers[self.selected] is not None:
            x = self.x_of(self.markers[self.selected], area)
            p.setPen(QPen(QColor(200, 200, 200), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))

        # Traces
        p.save()
        p.setClipRect(area.adjusted(-1, -1, 1, 1))
        f0, f1 = self.sweep.freqs[0], self.sweep.freqs[-1]
        for t, values, fr in shown:
            if fr is None:
                xs = [self.x_of(i, area) for i in range(len(values))]
            else:  # a memory: placed by frequency, so another range lines up
                xs = [area.left() + area.width() * ((f - f0) / (f1 - f0) if f1 > f0 else 0.5)
                      for f in fr]
            poly = QPolygonF([QPointF(x, self.y_of(t, v, area)) for x, v in zip(xs, values)])
            p.setPen(QPen(QColor(t.colour), 1.5 if fr is None else 1))  # memories a little thinner
            p.drawPolyline(poly)
        p.restore()

        # A small triangle on every visible trace at each marker, pointing at
        # the point; the selected marker's outlined in white. The marker's
        # number is in its label above the plot.
        self.flag_hits = []
        for t, values in visible:
            colour = QColor(t.colour)
            for m, i in enumerate(self.markers):
                if i is None:
                    continue
                x, yv = self.x_of(i, area), self.y_of(t, values[i], area)
                p.setPen(QPen(Qt.GlobalColor.white, 1.5) if m == self.selected else Qt.PenStyle.NoPen)
                p.setBrush(colour)
                p.drawPolygon(QPolygonF([QPointF(x - 5, yv - 10), QPointF(x + 5, yv - 10),
                                         QPointF(x, yv - 1)]))
                self.flag_hits.append((QRectF(x - 7, yv - 12, 14, 14), m))

        if any(t.values_on for t, _, _ in shown):
            self.draw_values(p, shown, area)
        # Last, so nothing at the top of the grid can cover them
        self.draw_marker_lines(p, area, labels=True)

    def draw_marker_lines(self, p, area, labels):
        """A dashed line through each marker, the selected one bolder (labels
        False); or each marker's number and frequency above the grid, as a
        second frequency scale (labels True)."""
        fm = p.fontMetrics()
        if not labels:
            # The selected marker last, so its line is on top
            order = sorted((m for m, i in enumerate(self.markers) if i is not None),
                           key=lambda m: (m == self.selected, self.markers[m]))
            for m in order:
                x = self.x_of(self.markers[m], area)
                if m == self.selected:
                    p.setPen(QPen(Qt.GlobalColor.white, 2, Qt.PenStyle.DashLine))
                else:
                    p.setPen(QPen(QColor(200, 200, 200), 1, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            return
        # Row 0 sits above the grid; any further rows just inside its top edge
        row_y = [area.top() - 3 - fm.descent()] + \
                [area.top() + 3 + fm.ascent() + (k - 1) * fm.height() for k in range(1, self.LABEL_ROWS)]
        self.label_hits = []
        for left, row, text, selected, m in self.label_layout(fm, area.left(), area.width()):
            font = p.font()
            font.setBold(selected)
            p.setFont(font)
            w = p.fontMetrics().horizontalAdvance(text)
            box = QRectF(left - 2, row_y[row] - fm.ascent(), w + 4, fm.height())
            self.label_hits.append((box, m))  # click a label to select its marker
            p.fillRect(box, Qt.GlobalColor.black)
            p.setPen(Qt.GlobalColor.white if selected else QColor(170, 170, 170))
            p.drawText(QPointF(left, row_y[row]), text)
        font = p.font()
        font.setBold(False)
        p.setFont(font)
        p.setPen(QColor(170, 170, 170))
        p.drawText(QPointF(4, row_y[0]), "MHz")  # left of the labels, which stop 20 px short of the grid

    def x_at(self, f, area):
        f0, f1 = self.sweep.freqs[0], self.sweep.freqs[-1]
        return area.left() + area.width() * ((f - f0) / (f1 - f0) if f1 > f0 else 0.5)

    def draw_values(self, p, shown, area):
        """Label the markers of each trace with Values ticked: above the flag,
        or below the marker point if that would overlap a label or flag already
        there. Memory traces have no flags, so their readings get a dot."""
        fm = p.fontMetrics()
        flags = {}  # (trace, marker) -> flag rectangle, for every live trace
        for k, (t, values, fr) in enumerate(shown):
            if fr is None:
                for m, i in enumerate(self.markers):
                    if i is not None:
                        x, yv = self.x_of(i, area), self.y_of(t, values[i], area)
                        flags[k, m] = QRectF(x - 5, yv - 10, 10, 9)  # the marker's triangle
        anchors, points = [], []
        for k, (t, values, fr) in enumerate(shown):
            if not t.values_on:
                continue
            for m, i in enumerate(self.markers):
                if i is None:
                    continue
                r = self.refs[m] if m < len(self.refs) else None
                ri = self.markers[r] if r is not None and r < len(self.markers) else None
                if fr is None:
                    j, rj = i, ri
                    x, yv = self.x_of(i, area), self.y_of(t, values[i], area)
                    anchor = flags[k, m]
                else:  # a memory: its point nearest the marker
                    j = point_near(fr, self.sweep.freqs[i])
                    if j is None:
                        continue
                    rj = point_near(fr, self.sweep.freqs[ri]) if ri is not None else None
                    x, yv = self.x_at(fr[j], area), self.y_of(t, values[j], area)
                    anchor = QRectF(x - 3, yv - 3, 6, 6)
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor(t.colour))
                    p.drawEllipse(anchor)
                if r is not None:  # a delta marker: show the difference
                    text = delta_text(t.fmt, values[j], values[rj], t.dp()) if rj is not None else "Δ —"
                else:
                    text = format_value(t.fmt, values[j], dp=t.dp())
                anchors.append(anchor)
                points.append((t, text, x, yv))

        # Labels stay within the grid, clear of the legend and frequency scale
        bounds = QRectF(area.left(), area.top() - 6, area.width(), area.height() + 12)
        taken = list(flags.values()) + [a for a in anchors if a not in flags.values()]
        for (t, text, x, yv), own_flag in zip(points, anchors):
            w, h = fm.horizontalAdvance(text) + 6, fm.height()
            left = max(area.left(), min(x - w / 2, area.right() - w))  # clear of the scales
            # Above the flag, else below the marker; if both are taken, try
            # one and then two lines further out
            spots = []
            for n in range(3):
                spots.append(QRectF(left, own_flag.top() - (n + 1) * h - 1, w, h))
                spots.append(QRectF(left, yv + 4 + n * h, w, h))
            inside = [r for r in spots if bounds.contains(r)] or spots
            others = [r for r in taken if r is not own_flag]
            box = next((r for r in inside if not any(r.intersects(o) for o in others)), inside[0])
            taken.append(box)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(Qt.GlobalColor.black)  # solid, so lines behind cannot break up digits
            p.drawRect(box)
            p.setPen(QColor(t.colour))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    def freq_at(self, x):
        area = self.area()
        frac = min(1.0, max(0.0, (x - area.left()) / area.width()))
        s = self.sweep
        return s.freqs[0] + frac * (s.freqs[-1] - s.freqs[0])

    def mousePressEvent(self, event):
        self.dragging = False
        if not self.sweep or event.button() != Qt.MouseButton.LeftButton:
            return
        pos, area = event.position(), self.area()
        for rect, m in getattr(self, "label_hits", []):
            if rect.contains(pos):  # a marker's label above the plot
                self.marker_selected.emit(m)
                self.dragging = True
                return
        if not area.adjusted(-3, -3, 3, 3).contains(pos):
            self.marker_selected.emit(-1)  # outside the grid: select none
            return
        for rect, m in reversed(self.flag_hits):  # topmost first
            if rect.contains(pos):
                self.marker_selected.emit(m)
                self.dragging = True
                return
        if 0 <= self.selected < len(self.markers):
            self.dragging = True
            self.marker_dragged.emit(self.freq_at(pos.x()))
            return
        # None selected: pick the marker whose line is nearest, if close
        near = [(abs(self.x_of(i, area) - pos.x()), m) for m, i in enumerate(self.markers) if i is not None]
        if near and min(near)[0] <= 15:
            self.marker_selected.emit(min(near)[1])
            self.dragging = True

    def mouseMoveEvent(self, event):
        if self.dragging and event.buttons() & Qt.MouseButton.LeftButton and \
                0 <= self.selected < len(self.markers):
            self.marker_dragged.emit(self.freq_at(event.position().x()))

    def mouseReleaseEvent(self, event):
        self.dragging = False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Left:
            self.marker_step.emit(-1)
        elif event.key() == Qt.Key.Key_Right:
            self.marker_step.emit(1)
        elif event.key() == Qt.Key.Key_Escape:
            self.marker_selected.emit(-1)
        else:
            super().keyPressEvent(event)


class ChartPlot(QWidget):
    """Smith and polar chart for traces in those formats. Both plot the
    reflection (or transmission) coefficient on the unit circle; a polar
    trace is scaled so its 'full scale' lands on the outer circle."""

    marker_dragged = pyqtSignal(float)
    marker_selected = pyqtSignal(int)

    SMITH_R = (0.2, 0.5, 1, 2, 5)  # normalised resistance and reactance circles
    SMITH_X = (0.2, 0.5, 1, 2, 5)

    def __init__(self):
        super().__init__()
        self.sweep = None
        self.traces, self.values, self.markers, self.refs = [], [], [], []
        self.selected = -1
        self.freqs = []
        self.flag_hits = []
        self.dragging = False
        self.font_ = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.font_.setPointSize(9)
        self.setMinimumSize(320, 320)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("Click a marker's flag to select it; drag to move it along the trace.\n"
                        "Click outside the chart, or press Escape, to select none.")

    def set_data(self, sweep, traces, values, markers, selected, refs, freqs=None):
        self.sweep, self.traces, self.values = sweep, traces, values
        self.markers, self.selected, self.refs = markers, selected, refs
        self.freqs = freqs or [None] * len(traces)  # per trace: a memory's own frequencies
        self.update()

    def charted(self):
        return [(n, t, v) for n, (t, v) in enumerate(zip(self.traces, self.values))
                if t.enabled and is_chart(t)]

    def frame(self):
        """Centre and radius of the outer circle."""
        line = QFontMetrics(self.font_).height()
        top = 6 + 2 * line
        r = max(20, min(self.width() - 2 * 44, self.height() - top - 30) / 2)
        return QPointF(self.width() / 2, top + 6 + r), r

    @staticmethod
    def scale_of(t):
        return 1 if t.fmt == "SMITH" else (t.scale or 1)

    def to_xy(self, g, scale, c, r):
        return QPointF(c.x() + r * g.real / scale, c.y() - r * g.imag / scale)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(self.font_)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        fm = p.fontMetrics()
        c, r = self.frame()
        charted = self.charted()
        smith = any(t.fmt == "SMITH" for _, t, _ in charted)
        polar = [t for _, t, _ in charted if t.fmt == "POLAR"]

        # Legend
        x, y = 4, 4
        for n, t, _ in charted:
            text = f"{t.name} {t.label()}"
            w = fm.horizontalAdvance(text) + 16
            if x + w > self.width():
                x, y = 4, y + fm.height()
            p.setPen(QColor(t.colour))
            p.drawText(QPointF(x, y + fm.ascent()), text)
            x += w

        # Grid
        outer = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
        grid = QPen(GRID, 1, Qt.PenStyle.DotLine)
        p.setPen(grid)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if smith:
            clip = QPainterPath()
            clip.addEllipse(outer)
            p.save()
            p.setClipPath(clip)
            for rn in self.SMITH_R:  # constant resistance: centre rn/(1+rn), radius 1/(1+rn)
                rad = r / (1 + rn)
                p.drawEllipse(QPointF(c.x() + r * rn / (1 + rn), c.y()), rad, rad)
            for xn in self.SMITH_X:  # constant reactance: centre (1, ±1/xn), radius 1/xn
                rad = r / xn
                for sign in (1, -1):
                    p.drawEllipse(QPointF(c.x() + r, c.y() - sign * r / xn), rad, rad)
            p.restore()
            p.drawLine(QPointF(c.x() - r, c.y()), QPointF(c.x() + r, c.y()))
            # Labels in ohms: resistance along the real axis, reactance round the edge
            p.setPen(QColor(150, 150, 150))
            for rn in self.SMITH_R:
                gx = (rn - 1) / (rn + 1)
                label = f"{rn * Z0:g}"
                p.drawText(QPointF(c.x() + r * gx + 2, c.y() - 3), label)
            for xn in self.SMITH_X:
                for sign in (1, -1):
                    g = (1j * sign * xn - 1) / (1j * sign * xn + 1)
                    pt = QPointF(c.x() + r * g.real * 1.08, c.y() - r * g.imag * 1.08)
                    label = f"{'+' if sign > 0 else '-'}j{xn * Z0:g}"
                    w = fm.horizontalAdvance(label)
                    p.drawText(QPointF(pt.x() - w / 2, pt.y() + fm.ascent() / 2), label)
        if polar or not smith:
            p.setPen(grid)
            for k in (0.25, 0.5, 0.75):
                p.drawEllipse(c, r * k, r * k)
            for a in range(0, 180, 30):
                rad = math.radians(a)
                d = QPointF(r * math.cos(rad), -r * math.sin(rad))
                p.drawLine(c - d, c + d)
            if polar and not smith:
                p.setPen(QColor(polar[0].colour))
                for k in (0.25, 0.5, 0.75, 1):
                    p.drawText(QPointF(c.x() + r * k + 2, c.y() - 3), f"{polar[0].scale * k:g}")
        p.setPen(QPen(QColor(160, 160, 160), 1))
        p.drawEllipse(outer)

        if self.sweep is None or not charted:
            p.setPen(Qt.GlobalColor.gray)
            p.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter,
                       "No data" if charted else "Choose SMITH or POLAR for a trace")
            return

        # Traces
        for _, t, values in charted:
            sc = self.scale_of(t)
            p.setPen(QPen(QColor(t.colour), 1 if t.memory else 1.5))  # memories a little thinner
            p.drawPolyline(QPolygonF([self.to_xy(g, sc, c, r) for g in values]))

        # Marker flags, and their readings if asked for
        self.flag_hits = []
        readings = []
        for n, t, values in charted:
            if t.memory:  # no flags, to keep the chart clear; a dot for each reading
                if t.values_on:
                    readings += self.memory_readings(p, t, values, self.freqs[n], c, r)
                continue
            sc = self.scale_of(t)
            colour = QColor(t.colour)
            for m, i in enumerate(self.markers):
                if i is None:
                    continue
                pt = self.to_xy(values[i], sc, c, r)
                box = QRectF(pt.x() - 6, pt.y() - 18, 12, 13)
                self.flag_hits.append((box.adjusted(-2, -2, 2, 6), m))
                p.setPen(QPen(Qt.GlobalColor.white if m == self.selected else colour, 1))
                p.setBrush(Qt.GlobalColor.black)
                p.drawRect(box)
                p.drawLine(QPointF(pt.x(), box.bottom()), pt)
                p.setPen(colour)
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, str(m + 1))
                if t.values_on:
                    ref = self.refs[m] if m < len(self.refs) else None
                    ri = self.markers[ref] if ref is not None and ref < len(self.markers) else None
                    if ref is None:
                        text = format_value(t.fmt, values[i], dp=t.dp())
                    else:
                        text = delta_text(t.fmt, values[i], values[ri], t.dp()) if ri is not None else "Δ —"
                    readings.append((text, colour, box, pt))
        if not readings:
            return
        # Place each reading beside its flag where it overlaps nothing placed so far:
        # right, left, below, above, then the same a line further out
        taken = [rect for rect, _ in self.flag_hits]
        bounds = QRectF(self.rect())
        h = fm.height()
        for text, colour, box, pt in readings:
            w = fm.horizontalAdvance(text) + 6
            spots = []
            for k in range(3):
                spots += [QRectF(box.right() + 3, box.top() + k * h, w, h),
                          QRectF(box.left() - 3 - w, box.top() + k * h, w, h),
                          QRectF(pt.x() - w / 2, pt.y() + 3 + k * h, w, h),
                          QRectF(pt.x() - w / 2, box.top() - (k + 1) * h - 1, w, h)]
            inside = [q for q in spots if bounds.contains(q)] or spots
            own = box.adjusted(-2, -2, 2, 6)
            label = next((q for q in inside if not any(q.intersects(o) for o in taken if o != own)), inside[0])
            taken.append(label)
            p.fillRect(label, Qt.GlobalColor.black)
            p.setPen(colour)
            p.drawText(label, Qt.AlignmentFlag.AlignCenter, text)

    def memory_readings(self, p, t, values, fr, c, r):
        """Dots on a memory trace at each marker's frequency, and their labels."""
        out = []
        sc, colour = self.scale_of(t), QColor(t.colour)
        for m, i in enumerate(self.markers):
            j = point_near(fr, self.sweep.freqs[i]) if i is not None and fr else None
            if j is None:
                continue
            pt = self.to_xy(values[j], sc, c, r)
            dot = QRectF(pt.x() - 3, pt.y() - 3, 6, 6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(colour)
            p.drawEllipse(dot)
            ref = self.refs[m] if m < len(self.refs) else None
            ri = self.markers[ref] if ref is not None and ref < len(self.markers) else None
            rj = point_near(fr, self.sweep.freqs[ri]) if ri is not None else None
            if ref is None:
                text = format_value(t.fmt, values[j], dp=t.dp())
            else:
                text = delta_text(t.fmt, values[j], values[rj], t.dp()) if rj is not None else "Δ —"
            out.append((text, colour, dot, pt))
        return out

    def nearest_point(self, pos):
        """(distance in pixels, sweep index) of the chart point nearest pos."""
        c, r = self.frame()
        best = (math.inf, None)
        for _, t, values in self.charted():
            sc = self.scale_of(t)
            for i, g in enumerate(values):
                q = self.to_xy(g, sc, c, r)
                d = math.hypot(q.x() - pos.x(), q.y() - pos.y())
                if d < best[0]:
                    best = (d, i)
        return best

    def mousePressEvent(self, event):
        self.dragging = False
        if not self.sweep or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        c, r = self.frame()
        if math.hypot(pos.x() - c.x(), pos.y() - c.y()) > r * 1.1:
            self.marker_selected.emit(-1)  # outside the chart: select none
            return
        for rect, m in reversed(self.flag_hits):
            if rect.contains(pos):
                self.marker_selected.emit(m)
                self.dragging = True
                return
        d, i = self.nearest_point(pos)
        if i is None:
            return
        if 0 <= self.selected < len(self.markers):
            self.dragging = True
            self.marker_dragged.emit(self.sweep.freqs[i])
            return
        # None selected: pick a marker whose point is close
        near = [(abs(mi - i), m) for m, mi in enumerate(self.markers) if mi is not None]
        if near and d <= 15 and min(near)[0] <= 1:
            self.marker_selected.emit(min(near)[1])
            self.dragging = True

    def mouseMoveEvent(self, event):
        if self.dragging and event.buttons() & Qt.MouseButton.LeftButton and \
                0 <= self.selected < len(self.markers):
            d, i = self.nearest_point(event.position())
            if i is not None:
                self.marker_dragged.emit(self.sweep.freqs[i])

    def mouseReleaseEvent(self, event):
        self.dragging = False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.marker_selected.emit(-1)
        else:
            super().keyPressEvent(event)


def discard(widget):
    """Remove a widget now: deleteLater() alone leaves it on screen until the
    event loop gets round to it."""
    widget.hide()
    widget.deleteLater()


# ---- Trace list -----------------------------------------------------------

class TraceRow(QObject):
    """A trace's controls, one widget per column of the main grid."""

    HEADINGS = ["Trace", "Source", "Format", "/div", "Ref line", "Axis", "Values", "Decimals"]
    changed = pyqtSignal()
    removed = pyqtSignal(object)

    def __init__(self, trace):
        super().__init__()
        self.trace = trace
        # The colour swatch also shows and hides the trace: filled when shown
        self.colour = QPushButton()
        self.colour.setCheckable(True)
        self.colour.setChecked(trace.enabled)
        self.colour.setFixedSize(22, 22)
        self.colour.setToolTip("Click to show or hide this trace; right-click to change its colour "
                               "or remove it")
        self.number = QLabel()
        self.source = QComboBox()
        self.source.addItems(["S11", "S21"])
        self.fmt = QComboBox()
        self.fmt.addItems(FORMATS)
        for i, f in enumerate(FORMATS.values()):
            self.fmt.setItemData(i, f.title, Qt.ItemDataRole.ToolTipRole)
        self.scale = QDoubleSpinBox(decimals=3, minimum=0.001, maximum=1000)
        self.scale.setToolTip("Units per division")
        self.ref = QDoubleSpinBox(decimals=1, minimum=-20, maximum=20, singleStep=1)
        self.axis = QCheckBox()
        self.axis.setChecked(trace.axis)
        self.axis.setToolTip("Show this trace's scale beside the plot (two at most)")
        self.comment = QLineEdit(trace.comment)
        self.comment.setPlaceholderText("comment")
        self.comment.setToolTip("A note on this trace; kept with it, and in snapshots' CSV")
        self.comment.textChanged.connect(lambda text: setattr(self.trace, "comment", text))
        self.comment.editingFinished.connect(self.changed)  # saved when you finish typing
        self.values_on = QCheckBox()
        self.values_on.setChecked(trace.values_on)
        self.values_on.setToolTip("Show this trace's marker values on the plot or chart")
        self.places = QSpinBox(minimum=0, maximum=6)
        self.places.setToolTip("Decimal places for this trace's readings")

        # The first cell: swatch and number. Right-click it for colour and remove
        self.head = QWidget()
        lay = QHBoxLayout(self.head)
        lay.setContentsMargins(4, 0, 4, 0)
        lay.addWidget(self.colour)
        lay.addWidget(self.number)
        for w in (self.head, self.colour):
            w.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            w.customContextMenuRequested.connect(lambda pos, w=w: self.row_menu(w.mapToGlobal(pos)))
        self.cells = [self.head, self.source, self.fmt, self.scale, self.ref,
                      self.centred(self.axis), self.centred(self.values_on), self.places]

        self.load()
        self.colour.toggled.connect(self.edit)
        self.source.currentTextChanged.connect(self.edit)
        self.fmt.currentTextChanged.connect(self.format_changed)
        self.scale.valueChanged.connect(self.edit)
        self.ref.valueChanged.connect(self.edit)
        self.axis.toggled.connect(self.edit)
        self.places.valueChanged.connect(self.edit)
        self.values_on.toggled.connect(self.edit)

    @staticmethod
    def centred(widget):
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(widget, 0, Qt.AlignmentFlag.AlignCenter)
        return box

    def height(self):
        return max(w.sizeHint().height() for w in self.cells)

    def compact(self, h):
        """Make the row's boxes h pixels tall, for a denser grid."""
        for w in (self.source, self.fmt, self.scale, self.ref, self.places, self.comment):
            w.setFixedHeight(h)
        self.colour.setFixedSize(h - 6, h - 6)

    def load(self):
        t = self.trace
        for w, v in ((self.source, t.source), (self.fmt, t.fmt)):
            w.blockSignals(True)
            w.setCurrentText(v)
            w.blockSignals(False)
        for w, v in ((self.scale, t.scale), (self.ref, t.ref_pos), (self.places, t.dp())):
            w.blockSignals(True)
            w.setValue(v)
            w.blockSignals(False)
        f = FORMATS[t.fmt]
        ref = f"{f.ref_value:g} {f.unit}".strip() if f.unit else f"{t.fmt} {f.ref_value:g}"
        self.ref.setToolTip(f"Grid line where {ref} sits: 0 is the bottom line, "
                            f"{V_DIVS} the top. Moves the trace up or down.")
        allowed = FORMATS[t.fmt].sources
        self.source.setEnabled(len(allowed) > 1)
        self.scale.setEnabled(t.fmt != "SMITH")
        self.scale.setToolTip("Radius of the outer circle" if t.fmt == "POLAR" else "Units per division")
        self.ref.setEnabled(not f.chart)
        if f.chart:
            self.axis.setChecked(False)
            self.axis.setEnabled(False)
        self.paint_swatch()

    def paint_swatch(self):
        t = self.trace
        if t.enabled:
            style = f"background: {t.colour}; border: 1px solid gray;"
        else:  # hidden: just an outline in its colour
            style = f"background: transparent; border: 2px solid {t.colour};"
        self.colour.setStyleSheet(f"QPushButton {{ {style} border-radius: 3px; }}")
        self.number.setEnabled(t.enabled)

    def format_changed(self, fmt):
        f = FORMATS[fmt]
        self.trace.fmt, self.trace.scale, self.trace.ref_pos = fmt, f.scale, f.ref_pos
        self.trace.decimals = None  # the new format's default
        if self.trace.source not in f.sources:
            self.trace.source = f.sources[0]
        self.load()
        self.changed.emit()

    def edit(self):
        t = self.trace
        t.enabled = self.colour.isChecked()
        t.source = self.source.currentText()
        t.scale = self.scale.value()
        t.ref_pos = self.ref.value()
        t.axis = self.axis.isChecked()
        t.decimals = self.places.value()
        t.values_on = self.values_on.isChecked()
        self.paint_swatch()
        self.changed.emit()

    def row_menu(self, global_pos):
        menu = QMenu(self.head)
        menu.addAction("Colour…").triggered.connect(self.pick_colour)
        shown = menu.addAction("Shown")
        shown.setCheckable(True)
        shown.setChecked(self.trace.enabled)
        shown.toggled.connect(self.colour.setChecked)
        menu.addSeparator()
        menu.addAction("Remove trace").triggered.connect(lambda: self.removed.emit(self))
        menu.exec(global_pos)

    def pick_colour(self):
        c = QColorDialog.getColor(QColor(self.trace.colour), self.head, "Trace colour")
        if c.isValid():
            self.trace.colour = c.name()
            self.load()
            self.changed.emit()


class TracePanel(QObject):
    """The list of traces, and a row of controls for each. The rows are
    placed by the main window's grid, which may delete them when it is
    rebuilt, so make_rows() makes a fresh set each time."""

    changed = pyqtSignal()       # a trace's settings changed
    rows_changed = pyqtSignal()  # a trace was added or removed

    def __init__(self):
        super().__init__()
        self._traces = []
        self.rows = []

    @property
    def traces(self):
        return list(self._traces)

    def set_traces(self, traces):
        self._traces = list(traces)
        self.name_traces()
        self.rows_changed.emit()
        self.changed.emit()

    def make_rows(self):
        self.rows = []
        for t in self._traces:
            row = TraceRow(t)
            row.changed.connect(self.limit_axes)
            row.changed.connect(self.changed)
            row.removed.connect(self.remove)
            self.rows.append(row)
        self.renumber()
        return self.rows

    def add(self):
        used = {t.colour for t in self._traces}
        colour = next((c for c in COLOURS if c not in used), COLOURS[0])
        # Ordinary traces go above the memory traces
        at = next((k for k, t in enumerate(self._traces) if t.memory), len(self._traces))
        self._traces.insert(at, Trace(colour=colour))
        self.name_traces()
        self.rows_changed.emit()
        self.changed.emit()

    def add_memories(self, traces):
        self._traces.extend(traces)
        self.rows_changed.emit()
        self.changed.emit()

    def name_traces(self):
        """Ordinary traces are T1, T2… in order; memory traces keep the name
        they were given when stored."""
        n = 0
        for t in self._traces:
            if not t.memory:
                n += 1
                t.name = f"T{n}"

    def remove(self, row):
        self._traces.remove(row.trace)
        self.name_traces()
        self.rows_changed.emit()
        self.changed.emit()

    def renumber(self):
        self.name_traces()
        for r in self.rows:
            r.number.setText(r.trace.name)
        self.limit_axes()

    def limit_axes(self):
        """At most two traces can show a scale; give the first trace one if none do."""
        rect = [r for r in self.rows if not is_chart(r.trace)]
        for r in self.rows:
            if is_chart(r.trace):
                r.trace.axis = False
        if rect and not any(r.trace.axis for r in rect):
            rect[0].trace.axis = True
            rect[0].axis.setChecked(True)
        full = sum(r.trace.axis for r in rect) >= 2
        for r in rect:
            r.axis.setEnabled(r.trace.axis or not full)


# ---- Sweep controls -----------------------------------------------------------

POINTS = [11, 51, 101, 201, 401]
AVERAGES = [1, 2, 4, 8, 16]
CAL_SLOTS = 7  # the H4 keeps calibration and settings in slots 0 to 6
# Frequencies the H4 on DiSlord 1.2.14 accepts (it is specified for 10 kHz to
# 1.5 GHz). Outside these the firmware changes the value: a start or stop of 0
# means "leave it unchanged", anything below 1.6 kHz becomes 1.6 kHz, anything
# above 2 GHz becomes 2 GHz, and above 4.29 GHz the number wraps round.
FREQ_MIN = 1_600
FREQ_MAX = 2_000_000_000
IF_BANDWIDTHS = [4000, 2000, 1000, 333, 100, 30, 10]  # Hz, as the H4 offers them

# IARU Region 1 amateur bands. Written to bands.json on first use, where they can be edited.
DEFAULT_BANDS = [
    ("160m", "1.81", "2.0"), ("80m", "3.5", "3.8"), ("60m", "5.2585", "5.4065"),
    ("40m", "7.0", "7.2"), ("30m", "10.1", "10.15"), ("20m", "14.0", "14.35"),
    ("17m", "18.068", "18.168"), ("15m", "21.0", "21.45"), ("12m", "24.89", "24.99"),
    ("10m", "28.0", "29.7"), ("6m", "50.0", "52.0"), ("4m", "70.0", "70.5"),
    ("2m", "144.0", "146.0"), ("70cm", "430.0", "440.0"),
]


def bands_file():
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericConfigLocation)
    return Path(base or Path.home() / ".config") / "NanoVNA-Grab" / "bands.json"


def load_bands(path):
    """[(name, start Hz, stop Hz)] from the bands file, creating it if missing."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"_help": "Frequencies are in MHz unless given a unit, e.g. \"144M\" or \"500k\".",
             "bands": [{"name": n, "start": a, "stop": b} for n, a, b in DEFAULT_BANDS]},
            indent=2) + "\n")
    data = json.loads(path.read_text())
    bands = []
    for b in data["bands"]:
        start, stop = parse_freq(str(b["start"])), parse_freq(str(b["stop"]))
        if start >= stop:
            raise ValueError(f"{b['name']}: start is not below stop")
        bands.append((str(b["name"]), start, stop))
    return bands


class FreqEdit(QLineEdit):
    """A frequency box. Enter or leaving the box applies it; Escape cancels."""

    entered = pyqtSignal(object)  # Hz; object, as a Qt int is 32 bits and 3 GHz overflows it
    invalid = pyqtSignal(str)

    def __init__(self, tooltip):
        super().__init__()
        self.value = None
        self.setToolTip(tooltip + ". Type e.g. 7.1, 7.1M, 7100k or 7100000 Hz.\n"
                        "A plain number below 100000 is MHz. Escape cancels.")
        self.setMinimumWidth(105)  # fits "1234.567 MHz"
        self.editingFinished.connect(self.apply)

    def set_value(self, hz, text=None):
        """Show hz, as `text` if given (for example to a sweep's resolution)."""
        self.value = hz
        self.shown = text or fmt_freq(hz)
        if not self.isModified():  # don't overwrite what is being typed
            self.setText(self.shown)

    def apply(self):
        if not self.isModified():
            return
        text = self.text()
        try:
            hz = parse_freq(text)
        except ValueError:
            self.revert()
            self.invalid.emit(f"Not a frequency: {text}")
            return
        self.setText(fmt_freq(hz))  # also clears the modified flag
        self.entered.emit(hz)

    def revert(self):
        self.setModified(False)
        if self.value is not None:
            self.setText(getattr(self, "shown", None) or fmt_freq(self.value))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.revert()
            self.clearFocus()
        else:
            super().keyPressEvent(event)


def nice_step(x):
    """The 1, 2 or 5 times a power of ten nearest above x."""
    if x <= 0:
        return 1
    p = 10 ** math.floor(math.log10(x))
    return next(m * p for m in (1, 2, 5, 10) if m * p >= x)


class RangeSlider(QWidget):
    """A bar with three handles: the middle one moves the sweep's centre, and
    either edge, pulled away from the centre, widens the span on both sides."""

    moved = pyqtSignal(object, object)     # start, stop: while dragging, a few times a second
    released = pyqtSignal(object, object)  # start, stop: when the drag ends
    drag_started = pyqtSignal()

    MARGIN = 10   # pixels at each end, so the edge handles can reach the ends

    def __init__(self):
        super().__init__()
        self.lo, self.hi = 0, 1             # the bar's range, Hz
        self.start, self.stop = 0, 1        # the sweep, Hz
        self.drag = None                    # "centre", "edge" or None
        self.grab = 0                       # centre drag: pointer offset from the centre
        self.sent = None
        self.throttle = QTimer(self, interval=200)
        self.throttle.timeout.connect(self.send_moved)
        self.setMinimumHeight(40)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip("Drag the middle handle to move the sweep; drag either edge to "
                        "change its width.\nClick the bar to centre the sweep there.")

    def set_range(self, lo, hi):
        self.lo, self.hi = lo, max(hi, lo + 1)
        self.update()

    def set_sweep(self, start, stop):
        if self.drag is None:  # don't fight the hand that is dragging
            self.start, self.stop = start, stop
            self.update()

    # geometry
    def track(self):
        return QRectF(self.MARGIN, 4, self.width() - 2 * self.MARGIN, 12)

    def x_of(self, f):
        t = self.track()
        return t.left() + t.width() * (f - self.lo) / (self.hi - self.lo)

    def f_at(self, x):
        t = self.track()
        return self.lo + (x - t.left()) / t.width() * (self.hi - self.lo)

    def step(self):
        return nice_step((self.hi - self.lo) / 1000)

    def snap(self, f):
        st = self.step()
        return round(f / st) * st

    def handles(self):
        """x of the left edge, centre and right edge handles. A narrow sweep
        keeps its edge handles clear of the centre one, so they can be grabbed."""
        x0, x1 = self.x_of(self.start), self.x_of(self.stop)
        xc = (x0 + x1) / 2
        return min(x0, xc - 11), xc, max(x1, xc + 11)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pal = self.palette()
        t = self.track()
        enabled = self.isEnabled()
        p.setPen(QPen(pal.mid().color()))
        p.setBrush(pal.base())
        p.drawRoundedRect(t, 4, 4)

        # Ticks and labels at round frequencies
        font = p.font()
        font.setPointSizeF(font.pointSizeF() * 0.8)
        p.setFont(font)
        fm = p.fontMetrics()
        span = self.hi - self.lo
        tick = nice_step(span / max(2, t.width() / 90))
        f = math.ceil(self.lo / tick) * tick
        p.setPen(pal.text().color() if enabled else pal.mid().color())
        while f <= self.hi:
            x = self.x_of(f)
            p.drawLine(QPointF(x, t.bottom()), QPointF(x, t.bottom() + 3))
            label = f"{f / 1e6:.6f}".rstrip("0").rstrip(".")
            w = fm.horizontalAdvance(label)
            p.drawText(QPointF(min(max(x - w / 2, 0), self.width() - w), t.bottom() + 4 + fm.ascent()), label)
            f += tick
        if not enabled:
            return

        # The sweep, and its three handles
        x0, x1 = self.x_of(self.start), self.x_of(self.stop)
        blue = QColor("#3d7edb")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(61, 126, 219, 110))
        p.drawRect(QRectF(x0, t.top(), max(1, x1 - x0), t.height()))
        x0, xc, x1 = self.handles()
        p.setPen(QPen(blue.darker(130), 1))
        p.setBrush(blue)
        for x in (x0, x1):
            p.drawRoundedRect(QRectF(x - 3, t.top() - 3, 6, t.height() + 6), 2, 2)
        p.setBrush(Qt.GlobalColor.white)
        p.drawRoundedRect(QRectF(xc - 6, t.top() - 3, 12, t.height() + 6), 3, 3)

    def hit(self, x):
        x0, xc, x1 = self.handles()
        if abs(x - xc) <= 6:
            return "centre"
        if min(abs(x - x0), abs(x - x1)) <= 7:
            return "edge"
        return "centre" if x0 < x < x1 else None

    def mousePressEvent(self, event):
        if not self.isEnabled() or event.button() != Qt.MouseButton.LeftButton:
            return
        x = event.position().x()
        centre = (self.start + self.stop) / 2
        self.drag = self.hit(x) or "centre"
        if self.hit(x) is None:
            self.grab = 0
            self.move_centre(self.f_at(x))  # click on the bar: centre the sweep there
        else:
            self.grab = self.f_at(x) - centre
        self.sent = None
        self.drag_started.emit()
        self.throttle.start()

    def mouseMoveEvent(self, event):
        x = event.position().x()
        if self.drag is None:
            hit = self.hit(x)
            self.setCursor(Qt.CursorShape.SizeHorCursor if hit == "edge" else
                           Qt.CursorShape.OpenHandCursor if hit == "centre" else
                           Qt.CursorShape.ArrowCursor)
            return
        f = self.f_at(x)
        if self.drag == "centre":
            self.move_centre(f - self.grab)
        else:
            centre = (self.start + self.stop) / 2
            room = min(centre - self.lo, self.hi - centre)
            half = min(room, max(self.step(), self.snap(abs(f - centre))))
            self.start, self.stop = round(centre - half), round(centre + half)
        self.update()

    def move_centre(self, c):
        half = (self.stop - self.start) / 2
        c = min(max(self.snap(c), self.lo + half), self.hi - half)
        self.start, self.stop = round(c - half), round(c + half)
        self.update()

    def send_moved(self):
        if (self.start, self.stop) != self.sent:
            self.sent = (self.start, self.stop)
            self.moved.emit(self.start, self.stop)

    def mouseReleaseEvent(self, event):
        if self.drag is None:
            return
        self.throttle.stop()
        self.drag = None
        self.released.emit(self.start, self.stop)


class MarkerFreqEdit(FreqEdit):
    """A marker's frequency box in the grid: only as wide as its text, so the
    marker's column is sized by whatever is widest in it."""

    def __init__(self, tooltip):
        super().__init__(tooltip)
        self.setMinimumWidth(0)
        self.textChanged.connect(self.updateGeometry)

    def set_value(self, hz, text=None):
        # In MHz without the unit, which the row's label gives; a plain number
        # typed back in is read as MHz too
        super().set_value(hz, (text or fmt_freq(hz)).removesuffix(" MHz"))

    def sizeHint(self):
        hint = super().sizeHint()
        text = self.text() or "000.000"
        hint.setWidth(self.fontMetrics().horizontalAdvance(text) + 14)  # frame and padding
        return hint

    def minimumSizeHint(self):
        return self.sizeHint()


class SweepControls(QWidget):
    """Start/stop, centre/span, points, IF bandwidth and band buttons."""

    command = pyqtSignal(str)  # device command to send
    message = pyqtSignal(str)
    back = pyqtSignal()
    drag_started = pyqtSignal()
    drag_finished = pyqtSignal()
    recall = pyqtSignal(int)     # calibration slot
    save_slot = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        # The sweep shown, and the base for the next edit: the device's, or
        # the one just asked for if the device has not confirmed it yet
        self.sweep = None
        self.pending = False
        self.before_band = None  # range to go back to when a band is clicked again
        self.start = FreqEdit("Sweep start")
        self.stop = FreqEdit("Sweep stop")
        self.center = FreqEdit("Sweep centre")
        self.span = FreqEdit("Sweep width")
        self.points = QComboBox()
        self.points.addItems([str(n) for n in POINTS])
        self.points.setToolTip("Points per sweep. More points give finer detail but sweep slower")
        self.ifbw = QComboBox()
        self.ifbw.addItems([f"{hz} Hz" for hz in IF_BANDWIDTHS])
        self.ifbw.setToolTip("IF bandwidth. Narrower is less noisy but sweeps slower")

        for box in (self.start, self.stop, self.center, self.span):
            box.invalid.connect(self.message)
        self.start.entered.connect(self.start_entered)
        self.stop.entered.connect(self.stop_entered)
        self.center.entered.connect(lambda f: self.set_range(f - self.width_() / 2, f + self.width_() / 2))
        self.span.entered.connect(lambda f: self.set_range(self.centre_() - f / 2, self.centre_() + f / 2))
        self.points.activated.connect(self.points_chosen)
        self.ifbw.activated.connect(
            lambda i: self.command.emit(f"bandwidth {IF_BANDWIDTHS[i]} Hz"))

        self.band_row = QHBoxLayout()
        self.band_buttons = []
        self.watcher = QFileSystemWatcher()
        self.watcher.fileChanged.connect(self.reload_bands)

        grid = QGridLayout(self)
        grid.setContentsMargins(4, 4, 4, 0)
        self.back_button = QPushButton("◀ Back")
        self.back_button.setToolTip("Go back to the previous settings: range, points, "
                                    "IF bandwidth and the NanoVNA's markers")
        self.back_button.clicked.connect(self.back)
        row = QHBoxLayout()
        row.addWidget(self.back_button)
        row.addSpacing(8)
        for label, w in (("Start", self.start), ("Stop", self.stop), ("Centre", self.center),
                         ("Span", self.span), ("Points", self.points), ("IF bandwidth", self.ifbw)):
            row.addWidget(QLabel(label))
            row.addWidget(w)
            row.addSpacing(8)
        row.addStretch(1)
        self.top_row = row  # the main window adds Pause at the right-hand end
        grid.addLayout(row, 0, 0)
        bands = QHBoxLayout()
        bands.addWidget(QLabel("Bands"))
        bands.addLayout(self.band_row)
        bands.addStretch(1)
        self.average = QComboBox()
        self.average.addItems([str(n) for n in AVERAGES])
        self.average.setToolTip("Average this many sweeps (done in this app). Steadier "
                                "readings, but slower to follow changes")
        bands.addWidget(QLabel("Average"))
        bands.addWidget(self.average)
        grid.addLayout(bands, 1, 0)

        # Slider bar, between inputs that set the bar's own range
        settings = QSettings("NanoVNA-Grab", "NanoVNA-Viewer")
        bar = json.loads(settings.value("bar_range", "null"))
        self.bar_from = FreqEdit("Left end of the slider bar")
        self.bar_to = FreqEdit("Right end of the slider bar")
        for box in (self.bar_from, self.bar_to):
            box.setMinimumWidth(110)
            box.invalid.connect(self.message)
        self.slider = RangeSlider()
        if bar:
            self.slider.set_range(max(FREQ_MIN, bar[0]), min(FREQ_MAX, bar[1]))
        self.bar_from.entered.connect(lambda f: self.set_bar(f, self.slider.hi))
        self.bar_to.entered.connect(lambda f: self.set_bar(self.slider.lo, f))
        self.slider.moved.connect(self.set_range)
        self.slider.released.connect(self.slider_released)
        self.slider.drag_started.connect(self.drag_started)
        slider_row = QHBoxLayout()
        slider_row.addWidget(QLabel("Range"))
        slider_row.addWidget(self.bar_from)
        slider_row.addWidget(self.slider, 1)
        slider_row.addWidget(self.bar_to)
        grid.addLayout(slider_row, 2, 0)
        self.bar_known = bool(bar)
        self.show_bar()

        self.setEnabled(False)  # until the device reports its sweep
        self.reload_bands()

    def width_(self):
        return self.sweep[1] - self.sweep[0]

    def set_bar(self, lo, hi, quiet=False):
        """Set the slider bar's range, widened if needed to hold the sweep."""
        if self.sweep:
            lo, hi = min(lo, self.sweep[0]), max(hi, self.sweep[1])
        lo, hi = max(FREQ_MIN, lo), min(FREQ_MAX, hi)
        if hi <= lo:
            if not quiet:
                self.message.emit("The slider's right end must be above its left end")
            self.show_bar()
            return
        self.slider.set_range(round(lo), round(hi))
        self.bar_known = True
        QSettings("NanoVNA-Grab", "NanoVNA-Viewer").setValue(
            "bar_range", json.dumps([self.slider.lo, self.slider.hi]))
        self.show_bar()

    def show_bar(self):
        self.bar_from.set_value(self.slider.lo)
        self.bar_to.set_value(self.slider.hi)

    def slider_released(self, start, stop):
        self.set_range(start, stop)
        self.drag_finished.emit()

    def centre_(self):
        return (self.sweep[0] + self.sweep[1]) / 2

    def start_entered(self, f):
        start, stop, _ = self.sweep
        if f >= stop:  # moving past the stop: keep the width, so 14 after 7-7.2 MHz works
            stop = min(FREQ_MAX, f + (stop - start))
        self.set_range(f, stop)

    def stop_entered(self, f):
        start, stop, _ = self.sweep
        if f <= start:
            start = max(FREQ_MIN, f - (stop - start))
        self.set_range(start, f)

    def set_range(self, start, stop, points=None):
        start, stop = round(start), round(stop)
        if start < FREQ_MIN:
            start = FREQ_MIN  # as low as the device goes
            self.message.emit(f"Start limited to the lowest frequency, {fmt_freq(FREQ_MIN)}")
        if stop > FREQ_MAX:
            stop = FREQ_MAX
            self.message.emit(f"Stop limited to the highest frequency, {fmt_freq(FREQ_MAX)}")
        if stop < FREQ_MIN:
            self.message.emit(f"Stop must be at least {fmt_freq(FREQ_MIN)}")
        elif start > stop:
            self.message.emit("Span cannot be negative")
        else:
            points = points or self.sweep[2]
            self.pending = True
            self.command.emit(f"sweep {start} {stop} {points}")
            self.display(start, stop, points)
            return
        self.display(*self.sweep)  # put back what was there

    def points_chosen(self, i):
        self.set_range(self.sweep[0], self.sweep[1], POINTS[i])

    def show_sweep(self, start, stop, points):
        """The sweep a scan used. Ignored while a change is on its way."""
        if not self.pending:
            self.display(start, stop, points)

    def confirm(self, sweep):
        """The device's settings, read just after it ran our commands."""
        self.pending = False
        self.display(*sweep)

    def display(self, start, stop, points):
        self.sweep = (start, stop, points)
        self.setEnabled(True)
        self.start.set_value(start)
        self.stop.set_value(stop)
        self.center.set_value(round((start + stop) / 2))
        self.span.set_value(stop - start)
        if str(points) in [self.points.itemText(i) for i in range(self.points.count())]:
            self.points.setCurrentText(str(points))
        for button, (_, a, b) in zip(self.band_buttons, self.bands):
            button.setChecked((a, b) == (start, stop))
        # The slider bar keeps its range, widening only if the sweep leaves it;
        # the first time, it starts at three times the sweep's width
        if not self.bar_known:
            width = max(stop - start, 1)
            self.set_bar(start - width, stop + width, quiet=True)
        elif start < self.slider.lo or stop > self.slider.hi:
            self.set_bar(self.slider.lo, self.slider.hi, quiet=True)
        self.slider.set_sweep(start, stop)

    def band_clicked(self, a, b):
        current = self.sweep[:2]
        if current == (a, b):
            # Clicked the band already shown: go back to the range before it
            if self.before_band:
                self.set_range(*self.before_band)
            else:
                self.display(*self.sweep)  # nothing to go back to; stay selected
            return
        self.before_band = current
        self.set_range(a, b)

    def show_bandwidth(self, hz):
        if hz in IF_BANDWIDTHS:
            self.ifbw.setCurrentIndex(IF_BANDWIDTHS.index(hz))
        else:
            self.ifbw.setEditText(f"{hz} Hz")

    def reload_bands(self):
        path = bands_file()
        try:
            self.bands = load_bands(path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            self.message.emit(f"Could not read {path}: {e}")
            if not hasattr(self, "bands"):
                self.bands = [(n, parse_freq(a), parse_freq(b)) for n, a, b in DEFAULT_BANDS]
            else:
                return
        finally:
            # Editors often save by replacing the file, which ends the watch
            if path.exists() and str(path) not in self.watcher.files():
                self.watcher.addPath(str(path))
        for b in self.band_buttons:
            discard(b)
        self.band_buttons = []
        for name, a, b in self.bands:
            button = QPushButton(name)
            button.setCheckable(True)
            button.setToolTip(f"{fmt_freq(a)} to {fmt_freq(b)}.\n"
                              "Click again to go back to the range you had before.")
            button.setStyleSheet("QPushButton { padding: 2px 6px; }"
                                 "QPushButton:checked { background: #3d7edb; color: white;"
                                 " border: 1px solid #2a5fa8; border-radius: 3px; }")
            button.clicked.connect(lambda _, a=a, b=b: self.band_clicked(a, b))
            self.band_row.addWidget(button)
            self.band_buttons.append(button)
        if self.sweep:
            self.display(*self.sweep)

    def edit_bands(self):
        path = bands_file()
        if not path.exists():
            self.reload_bands()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.message.emit(f"Could not open an editor; the file is {path}")


# ---- Main window -------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, port=None):
        super().__init__()
        self.setWindowTitle("NanoVNA Viewer")
        self.settings = QSettings("NanoVNA-Grab", "NanoVNA-Viewer")
        self.sweep = None
        self.updating = False
        self.has_delta = False       # marker table layout, set by rebuild_table
        self.first_trace_row = 1
        self.freq_edits = []
        self.sweep_times = []
        # Settings visited, oldest first, one per range; the last is the current one
        self.history = json.loads(self.settings.value("history", "[]"))
        self.state = None
        # While the slider is dragged (and briefly after), each new range
        # replaces the drag's entry rather than adding one
        self.hold_until = 0
        self.drag_entry = None
        self.restoring = None  # range of a history entry being gone back to

        self.memories = self.load_memories()  # id -> stored Sweep, for memory traces

        # Targets the markers were set to; each snaps to the nearest sweep point
        self.markers = self.load_markers(json.loads(self.settings.value("markers", "[]")))
        saved_traces = self.settings.value("traces")
        self.have_setup = saved_traces is not None

        self.plot = Plot()
        self.plot.marker_dragged.connect(self.drag_marker)
        self.plot.marker_selected.connect(self.select_marker)
        self.chart = ChartPlot()
        self.chart.marker_dragged.connect(self.drag_marker)
        self.chart.marker_selected.connect(self.select_marker)
        self.plots = QSplitter(Qt.Orientation.Horizontal)
        self.plots.addWidget(self.plot)
        self.plots.addWidget(self.chart)
        self.plots.setStretchFactor(0, 3)
        self.plots.setStretchFactor(1, 2)
        self.plot.marker_step.connect(self.step_marker)

        self.traces = TracePanel()
        self.traces.changed.connect(self.traces_changed)
        # Queued: a row's own Remove button starts this, and the rebuild deletes the row
        self.traces.rows_changed.connect(self.rebuild_table, Qt.ConnectionType.QueuedConnection)

        self.pause = QPushButton("Pause")
        self.pause.setCheckable(True)
        self.pause.setToolTip("Stop updating the display")
        self.pause.toggled.connect(self.set_paused)
        self.show_lines = QCheckBox("Marker lines")
        self.show_lines.setToolTip("A line through every marker, with its frequency along the top; "
                                   "the selected marker's is bolder")
        self.show_lines.toggled.connect(self.set_show_lines)

        # One grid: a row per trace (its settings, then its reading at each
        # marker), under a row of marker frequencies; a column per marker
        self.table = QTableWidget(0, self.TRACE_COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectColumns)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().sectionClicked.connect(lambda c: self.select_marker(c - self.TRACE_COLS))
        self.table.itemSelectionChanged.connect(self.selection_changed)
        add_trace = QPushButton("Add trace")
        add_trace.clicked.connect(self.traces.add)
        store = QPushButton("Store memory")
        store.setToolTip("Keep a copy of the shown traces as memory traces (T1a, T2a…) to compare "
                         "against (Ctrl+M)")
        store.clicked.connect(self.store_memory)
        add = QPushButton("Add marker")
        add.clicked.connect(self.add_marker)
        remove = QPushButton("Remove marker")
        remove.setToolTip("Remove the selected marker")
        remove.clicked.connect(lambda: self.remove_marker())

        self.load_decimals()
        title = QHBoxLayout()
        title.addWidget(QLabel("<b>Traces and markers</b>"))
        title.addWidget(add_trace)
        title.addWidget(store)
        title.addSpacing(12)
        title.addWidget(add)
        title.addWidget(remove)
        title.addWidget(self.show_lines)
        title.addStretch(1)  # the snapshot label and button are added at the right
        self.title_row = title
        bottom = QWidget()
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(4, 0, 4, 0)
        bottom_layout.addLayout(title)
        bottom_layout.addWidget(self.table)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.plots)
        self.splitter.addWidget(bottom)
        self.splitter.setStretchFactor(0, 3)

        self.controls = SweepControls()
        self.controls.message.connect(lambda m: self.statusBar().showMessage(m, 5000))
        self.snap_label = QLineEdit(self.settings.value("snap_label", ""))
        self.snap_label.setPlaceholderText("snapshot label")
        self.snap_label.setToolTip("Start of the snapshot file names")
        self.snap_label.setMinimumWidth(100)
        self.snap_label.setMaximumWidth(160)
        self.snap_label.returnPressed.connect(self.snapshot)
        snap = QPushButton("Snapshot")
        snap.setToolTip("Save a picture of the plot and one of the whole window (PNG), the marker "
                        "readings (CSV) and, if chosen in the File menu, the whole sweep as "
                        "Touchstone .s2p (Ctrl+S)")
        snap.clicked.connect(self.snapshot)
        self.title_row.addWidget(self.snap_label)
        self.title_row.addWidget(snap)
        self.controls.top_row.addWidget(self.pause)

        self.averaging = []  # recent raw sweeps with the current settings, for averaging
        self.controls.average.setCurrentText(str(self.settings.value("average", 1, type=int)))
        self.controls.average.currentTextChanged.connect(self.set_average)
        self.controls.recall.connect(self.recall_slot)
        self.controls.save_slot.connect(self.save_slot)
        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.addWidget(self.controls)
        central_layout.addWidget(self.splitter, 1)
        self.setCentralWidget(central)

        self.rate = QLabel()
        self.connection = QLabel()
        self.statusBar().addPermanentWidget(self.rate)
        self.statusBar().addPermanentWidget(self.connection)

        if saved_traces is not None:
            known = Trace.__dataclass_fields__
            loaded = []
            for d in json.loads(saved_traces):
                t = Trace(**{k: v for k, v in d.items() if k in known})
                if "values_on" not in d:  # saved before per-trace Values: use the old tick boxes
                    key = "show_chart_values" if FORMATS[t.fmt].chart else "show_values"
                    t.values_on = self.settings.value(key, False, type=bool)
                loaded.append(t)
            # A memory trace whose stored sweep has gone is dropped
            self.traces.set_traces([t for t in loaded if not t.memory or t.memory in self.memories])
        else:
            self.traces.set_traces([Trace("S11", "LOGMAG", colour=COLOURS[0]),
                                    Trace("S21", "LOGMAG", colour=COLOURS[1]),
                                    Trace("S11", "SWR", 0.25, 0, colour=COLOURS[2])])
        if self.settings.value("geometry"):
            self.restoreGeometry(self.settings.value("geometry"))
        else:
            self.resize(1100, 750)
        for key, splitter in (("splitter", self.splitter), ("plots", self.plots)):
            if self.settings.value(key):
                splitter.restoreState(self.settings.value(key))
        self.show_lines.setChecked(self.settings.value("show_lines", False, type=bool))
        self.rebuild_table()

        self.device = SweepThread(port)
        self.device.sweep.connect(self.on_sweep)
        self.device.status.connect(self.connection.setText)
        self.device.message.connect(lambda m: self.statusBar().showMessage(m, 5000))
        self.device.bandwidth.connect(self.controls.show_bandwidth)
        self.device.settings.connect(self.controls.confirm)
        self.device.settings.connect(lambda sw: self.note_state(sweep=sw))
        self.device.bandwidth.connect(lambda hz: self.note_state(ifbw=hz))
        self.device.device_markers.connect(lambda m: self.note_state(markers=m))
        self.controls.back.connect(lambda: self.go_to(len(self.history) - 2))
        self.controls.drag_started.connect(self.hold_history)
        self.controls.drag_finished.connect(lambda: setattr(self, "hold_until", time.monotonic() + 3))
        self.build_menus()
        self.update_back()
        self.controls.command.connect(self.device.send)
        self.device.device_setup.connect(self.on_device_setup)
        self.device.start()

    # -- Device

    def on_device_setup(self, trace_lines, marker_lines):
        """On the first run, copy the device's traces and markers."""
        if self.have_setup:
            return
        self.have_setup = True
        traces = []
        for line in trace_lines:  # e.g. "0 LOGMAG S21 10.000000000 7.000000000"
            parts = line.split()
            if len(parts) >= 5 and parts[1] in FORMATS and parts[2] in FORMATS[parts[1]].sources:
                n = int(parts[0])
                traces.append(Trace(parts[2], parts[1], float(parts[3]), float(parts[4]),
                                    colour=COLOURS[n % len(COLOURS)]))
        if traces:
            self.traces.set_traces(traces)
        if not self.markers:
            self.markers = [Marker(float(l.split()[2])) for l in marker_lines if len(l.split()) == 3]
            self.rebuild_table()
        self.save_state()

    def on_sweep(self, raw):
        if self.pause.isChecked():
            return
        # Average the last N sweeps with these settings; a read that repeats
        # the last one (the device has not finished a new sweep) adds nothing
        key = (raw.start, raw.stop, raw.points)
        if self.averaging and (self.averaging[-1].start, self.averaging[-1].stop,
                               self.averaging[-1].points) != key:
            self.averaging = []
        if self.averaging and raw.s11 == self.averaging[-1].s11 and raw.s21 == self.averaging[-1].s21:
            return
        n = int(self.controls.average.currentText())
        self.averaging = (self.averaging + [raw])[-n:]
        sweep = self.average_of(self.averaging)
        self.sweep = sweep
        now = time.monotonic()
        self.sweep_times = [t for t in self.sweep_times if now - t < 5] + [now]
        rate = ""
        if len(self.sweep_times) > 1:
            rate = f" · {(len(self.sweep_times) - 1) / (now - self.sweep_times[0]):.1f} sweeps/s"
        self.rate.setText(f"{sweep.points} points{rate}")
        self.controls.show_sweep(sweep.start, sweep.stop, sweep.points)
        self.note_state(sweep=(sweep.start, sweep.stop, sweep.points))
        self.refresh()

    @staticmethod
    def average_of(sweeps):
        """The vector (complex) average of sweeps with the same settings."""
        if len(sweeps) == 1:
            return sweeps[0]
        k = len(sweeps)
        s11 = [sum(vals) / k for vals in zip(*(s.s11 for s in sweeps))]
        s21 = [sum(vals) / k for vals in zip(*(s.s21 for s in sweeps))]
        last = sweeps[-1]
        return nanovna.Sweep(last.start, last.stop, last.points, last.freqs, s11, s21)

    def set_average(self, text):
        self.settings.setValue("average", int(text))
        self.averaging = self.averaging[-int(text):]

    # -- Memory traces

    @staticmethod
    def memory_file():
        return bands_file().parent / "memories.json"

    def load_memories(self):
        try:
            data = json.loads(self.memory_file().read_text())
        except (OSError, ValueError):
            return {}
        memories = {}
        for key, m in data.items():
            try:
                memories[key] = nanovna.Sweep(m["start"], m["stop"], m["points"], m["freqs"],
                                              [complex(*g) for g in m["s11"]],
                                              [complex(*g) for g in m["s21"]])
            except (KeyError, TypeError, ValueError):
                continue  # skip one that is damaged
        return memories

    def save_memories(self):
        data = {key: {"start": m.start, "stop": m.stop, "points": m.points, "freqs": m.freqs,
                      "s11": [[g.real, g.imag] for g in m.s11],
                      "s21": [[g.real, g.imag] for g in m.s21]}
                for key, m in self.memories.items()}
        try:
            path = self.memory_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data))
        except OSError as e:
            self.statusBar().showMessage(f"Could not save the memory traces: {e}", 6000)

    @staticmethod
    def memory_id(n):
        """a, b, … z, aa, ab, …"""
        letters = ""
        n += 1
        while n:
            n, r = divmod(n - 1, 26)
            letters = chr(ord("a") + r) + letters
        return letters

    # (saturation, brightness) for snapshots a, b, c, then round again, so
    # memories of the same trace can be told apart
    MEMORY_SHADES = [(0.42, 0.85), (0.3, 0.62), (0.16, 1.0)]

    @classmethod
    def paler(cls, colour, n=0):
        """A less saturated shade of colour, for the n-th snapshot's memory trace."""
        c = QColor(colour)
        h, s, v, _ = c.getHsv()
        sat, val = cls.MEMORY_SHADES[n % len(cls.MEMORY_SHADES)]
        return QColor.fromHsv(max(h, 0), int(s * sat), min(255, int(v * val))).name()

    def store_memory(self):
        """Copy the shown traces as memory traces of the current (averaged) sweep."""
        if self.sweep is None:
            self.statusBar().showMessage("No sweep to store yet", 3000)
            return
        live = [t for t in self.traces.traces if t.enabled and not t.memory]
        if not live:
            self.statusBar().showMessage("No traces are shown to store", 3000)
            return
        n = next(n for n in range(10000) if self.memory_id(n) not in self.memories)
        key = self.memory_id(n)
        self.memories[key] = self.sweep
        self.save_memories()
        now = datetime.now()
        self.traces.add_memories([
            Trace(t.source, t.fmt, t.scale, t.ref_pos, True, self.paler(t.colour, n), False,
                  t.decimals, memory=key, name=t.name + key,
                  comment=f"stored {now.day} {now:%b %H:%M}") for t in live])
        self.statusBar().showMessage(
            f"Stored {', '.join(t.name + key for t in live)}; right-click one to remove it", 5000)

    def prune_memories(self):
        """Forget stored sweeps no memory trace uses any more."""
        used = {t.memory for t in self.traces.traces if t.memory}
        gone = [key for key in self.memories if key not in used]
        for key in gone:
            del self.memories[key]
        if gone:
            self.save_memories()

    def sweep_for(self, t):
        return self.memories.get(t.memory, self.sweep) if t.memory else self.sweep

    def reading_index(self, t, i, f):
        """Which point of trace t's data to read for a marker: on the live sweep
        that is the marker's point i; on a memory, the memory's point nearest the
        marker's frequency (where it sits on the live sweep, else where it was set)."""
        if not t.memory:
            return i
        at = self.sweep.freqs[i] if i is not None else f
        return point_near(self.sweep_for(t).freqs, at)

    # -- Calibration

    def recall_slot(self, slot):
        if QMessageBox.question(
                self, "Recall calibration",
                f"Load calibration slot {slot} on the NanoVNA?\n\nThis replaces its current "
                "calibration, sweep and markers; a calibration that was never saved is lost.") \
                == QMessageBox.StandardButton.Yes:
            self.averaging = []
            self.device.recall(slot)

    def save_slot(self, slot):
        if QMessageBox.question(
                self, "Save calibration",
                f"Save the NanoVNA's current calibration and settings to slot {slot}?\n\n"
                f"Whatever slot {slot} held is overwritten.") == QMessageBox.StandardButton.Yes:
            self.device.save_slot(slot)

    # -- Snapshots

    def snapshot_folder(self):
        pictures = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        return Path(self.settings.value("snap_folder", str(Path(pictures or Path.home()) / "NanoVNA")))

    def update_folder_action(self):
        self.snap_folder_action.setText(f"Snapshot folder: {self.snapshot_folder()}…")

    def choose_snapshot_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Snapshot folder", str(self.snapshot_folder()))
        if folder:
            self.settings.setValue("snap_folder", folder)
            self.update_folder_action()

    def display_image(self):
        """The charts and the traces and markers grid, as on screen."""
        return self.splitter.grab().toImage()

    def plot_image(self):
        """Just the charts: the rectangular plot, and the Smith/polar chart if shown."""
        return self.plots.grab().toImage()

    def window_image(self):
        """The whole window inside its frame: menus, controls, charts, grid and
        status bar."""
        return self.grab().toImage()

    def copy_display(self):
        QApplication.clipboard().setImage(self.display_image())
        self.statusBar().showMessage("Copied the display to the clipboard", 3000)

    def copy_window(self):
        QApplication.clipboard().setImage(self.window_image())
        self.statusBar().showMessage("Copied the whole window to the clipboard", 3000)

    def snapshot(self):
        if self.sweep is None:
            self.statusBar().showMessage("Nothing to save yet", 3000)
            return
        self.settings.setValue("snap_label", self.snap_label.text())
        label = re.sub(r"[^\w.+-]+", "_", self.snap_label.text()).strip("._") or "nanovna"
        folder = self.snapshot_folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.statusBar().showMessage(f"Cannot create {folder}: {e}")
            return
        stem, n = f"{label}_{datetime.now():%Y%m%d_%H%M%S}", 1
        while any((folder / f"{stem}{ext}").exists()
                  for ext in ("_plot.png", "_window.png", ".csv", ".s2p")):
            n += 1
            stem = f"{label}_{datetime.now():%Y%m%d_%H%M%S}_{n}"
        saved = []
        try:
            # Taken first, before the status bar changes to say what was saved
            if self.plot_image().save(str(folder / f"{stem}_plot.png"), "PNG"):
                saved.append("_plot.png")
            if self.window_image().save(str(folder / f"{stem}_window.png"), "PNG"):
                saved.append("_window.png")
            (folder / f"{stem}.csv").write_text(self.markers_csv(), encoding="utf-8")
            saved.append(".csv")
            if self.snap_s2p.isChecked():
                (folder / f"{stem}.s2p").write_text(self.touchstone(), encoding="utf-8")
                saved.append(".s2p")
        except OSError as e:
            self.statusBar().showMessage(f"Could not save in {folder}: {e}")
            return
        self.statusBar().showMessage(f"Saved {stem} ({', '.join(saved)}) in {folder}", 6000)

    def markers_csv(self):
        """One row per marker: its frequency, then each shown trace's reading as a
        plain number (Smith as R and X, polar as magnitude and angle)."""
        import csv
        import io
        traces = [(n, t) for n, t in enumerate(self.traces.traces) if t.enabled]
        values = {n: t.values(self.sweep_for(t)) for n, t in traces}
        indices = self.marker_indices()
        header = ["marker", "frequency_hz", "relative_to"]
        for n, t in traces:
            name = f"{t.name} {t.source} {t.fmt}"
            if t.fmt == "SMITH":
                header += [f"{name} R (ohm)", f"{name} X (ohm)"]
            elif t.fmt == "POLAR":
                header += [f"{name} magnitude", f"{name} angle (deg)"]
            else:
                unit = FORMATS[t.fmt].unit
                header.append(f"{name} ({unit})" if unit else name)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow([f"# NanoVNA viewer snapshot {datetime.now():%Y-%m-%d %H:%M:%S}, "
                    f"{self.sweep.start}-{self.sweep.stop} Hz, {self.sweep.points} points, "
                    f"average {len(self.averaging) or 1}"])
        for n, t in traces:
            if t.comment:
                w.writerow([f"# {t.name}: {t.comment}"])
        w.writerow(header)
        for k, m in enumerate(self.markers):
            i = indices[k]
            row = [f"M{k + 1}", self.sweep.freqs[i] if i is not None else "",
                   f"M{m.ref + 1}" if m.ref is not None else ""]
            for n, t in traces:
                j = self.reading_index(t, i, m.freq)
                v = values[n][j] if j is not None else None
                if t.fmt == "SMITH":
                    z = impedance(v) if v is not None else None
                    row += [f"{z.real:.6g}", f"{z.imag:.6g}"] if z is not None else ["", ""]
                elif t.fmt == "POLAR":
                    row += [f"{abs(v):.6g}", f"{math.degrees(cmath.phase(v)):.6g}"] if v is not None else ["", ""]
                else:
                    row.append(f"{v:.6g}" if v is not None else "")
            w.writerow(row)
        return out.getvalue()

    def touchstone(self):
        """The sweep as a Touchstone .s2p file. The NanoVNA measures S11 and S21
        only, so S12 and S22 are written as 0, as other NanoVNA tools do."""
        s = self.sweep
        lines = [f"! NanoVNA-H4 sweep saved by NanoVNA viewer, {datetime.now():%Y-%m-%d %H:%M:%S}",
                 f"! Average of {len(self.averaging) or 1} sweep(s). S12 and S22 are not measured; written as 0.",
                 "# HZ S RI R 50"]
        for f, a, b in zip(s.freqs, s.s11, s.s21):
            lines.append(f"{f} {a.real:.9g} {a.imag:.9g} {b.real:.9g} {b.imag:.9g} 0 0 0 0")
        return "\n".join(lines) + "\n"

    def load_decimals(self):
        saved = json.loads(self.settings.value("decimals", "{}"))
        for name in FORMATS:
            if isinstance(saved.get(name), int):
                decimals[name] = saved[name]

    def set_show_lines(self, on):
        self.plot.show_lines = on
        self.plot.update()
        self.settings.setValue("show_lines", on)

    # -- History

    HISTORY_SIZE = 30

    def note_state(self, sweep=None, ifbw=None, markers=None, viewer=None):
        """Record the settings as the newest history entry: the device's range,
        bandwidth and markers, and the viewer's own markers."""
        s = self.state
        if viewer is not None and self.restoring is not None:
            if s is None or (s["start"], s["stop"], s["points"]) != self.restoring:
                viewer = None  # going back: these belong to the entry being restored
            else:
                self.restoring = None
        if s is None and sweep is None:
            return  # nothing to attach it to yet
        new_range = sweep is not None and (s is None or tuple(sweep) != (s["start"], s["stop"], s["points"]))
        if new_range:
            # A new range; the markers and bandwidth carry over until reported
            s = {"start": sweep[0], "stop": sweep[1], "points": sweep[2],
                 "ifbw": s["ifbw"] if s else None, "markers": dict(s["markers"]) if s else {},
                 "viewer_markers": list(s.get("viewer_markers", [])) if s else []}
        else:
            s = dict(s)
        if ifbw is not None:
            s["ifbw"] = ifbw
        if markers is not None:
            s["markers"] = {str(n): f for n, f in markers.items()}
        if viewer is not None:
            s["viewer_markers"] = viewer
        if s == self.state:
            return
        self.state = s
        holding = time.monotonic() < self.hold_until
        was_drag = bool(self.history) and self.history[-1] is self.drag_entry
        if holding and new_range and was_drag:
            self.history.pop()  # superseded by where the drag has got to
        key = (s["start"], s["stop"], s["points"])
        self.history = [h for h in self.history if (h["start"], h["stop"], h["points"]) != key]
        self.history = (self.history + [s])[-self.HISTORY_SIZE:]
        if holding and (new_range or was_drag):
            self.drag_entry = s
        self.settings.setValue("history", json.dumps(self.history))
        self.update_back()

    def hold_history(self):
        self.hold_until = math.inf
        self.drag_entry = None

    @staticmethod
    def describe(h):
        mhz = lambda f: f"{f / 1e6:.6f}".rstrip("0").rstrip(".")
        text = f"{mhz(h['start'])}–{mhz(h['stop'])} MHz, {h['points']} points"
        if h.get("ifbw"):
            text += f", {h['ifbw']} Hz"
        table = [mhz(m["freq"]) for m in h.get("viewer_markers", [])]
        device = [mhz(f) for _, f in sorted(h.get("markers", {}).items())]
        if table and table == device:
            text += ", markers " + ", ".join(table)
        else:
            if table:
                text += ", markers " + ", ".join(table)
            if device:
                text += "; NanoVNA markers " + ", ".join(device)
        return text

    def build_menus(self):
        """File, Sweep, Device and Help menus for the less used commands."""
        bar = self.menuBar()

        file = bar.addMenu("&File")
        act = file.addAction("&Snapshot")
        act.setShortcut(QKeySequence("Ctrl+S"))
        act.triggered.connect(self.snapshot)
        self.snap_folder_action = file.addAction("Snapshot folder…")
        self.snap_folder_action.triggered.connect(self.choose_snapshot_folder)
        self.update_folder_action()
        self.snap_s2p = file.addAction("Snapshots include the sweep as Touchstone (.s2p)")
        self.snap_s2p.setCheckable(True)
        self.snap_s2p.setChecked(self.settings.value("snap_s2p", True, type=bool))
        self.snap_s2p.toggled.connect(lambda on: self.settings.setValue("snap_s2p", on))
        file.addAction("Open the snapshot folder").triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.snapshot_folder()))))
        act = file.addAction("&Copy the display")
        act.setShortcut(QKeySequence("Ctrl+Shift+C"))
        act.triggered.connect(self.copy_display)
        act = file.addAction("Copy the &whole window")
        act.setShortcut(QKeySequence("Ctrl+Alt+C"))
        act.triggered.connect(self.copy_window)
        file.addSeparator()
        act = file.addAction("&Quit")
        act.setShortcut(QKeySequence("Ctrl+Q"))
        act.triggered.connect(self.close)

        sweep = bar.addMenu("&Sweep")
        self.back_action = sweep.addAction("&Back to the previous settings")
        self.back_action.setShortcut(QKeySequence("Alt+Left"))
        self.back_action.triggered.connect(self.controls.back)
        history = sweep.addMenu("&History")
        history.aboutToShow.connect(self.fill_history_menu)
        self.history_menu = history
        act = sweep.addAction("Store the traces in &memory")
        act.setShortcut(QKeySequence("Ctrl+M"))
        act.triggered.connect(self.store_memory)
        sweep.addSeparator()
        pause = sweep.addAction("&Pause the display")
        pause.setCheckable(True)
        pause.setShortcut(QKeySequence("Ctrl+P"))
        pause.toggled.connect(self.pause.setChecked)
        self.pause.toggled.connect(pause.setChecked)
        sweep.addSeparator()
        sweep.addAction("&Edit the band list…").triggered.connect(self.controls.edit_bands)

        device = bar.addMenu("&Device")
        cal = device.addMenu("&Calibration")
        for title, slot_action in (("&Recall slot", self.recall_slot), ("&Save to slot", self.save_slot)):
            sub = cal.addMenu(title)
            for slot in range(CAL_SLOTS):
                sub.addAction(f"Slot {slot}").triggered.connect(lambda _, slot=slot, f=slot_action: f(slot))

        help_ = bar.addMenu("&Help")
        help_.addAction("&Keyboard and mouse").triggered.connect(self.show_help)
        help_.addAction("&About").triggered.connect(lambda: QMessageBox.about(
            self, "About NanoVNA Viewer",
            "<b>NanoVNA Viewer</b><p>Live display of a NanoVNA-H4's measurements, with every "
            "marker read on every trace.</p><p>Tested with DiSlord firmware 1.2.14.</p>"))

    def show_help(self):
        QMessageBox.information(self, "Keyboard and mouse", """<table>
<tr><td>Ctrl+S</td><td>Snapshot</td></tr>
<tr><td>Ctrl+Shift+C</td><td>Copy the display (charts and grid)</td></tr>
<tr><td>Ctrl+Alt+C</td><td>Copy the whole window</td></tr>
<tr><td>Ctrl+P</td><td>Pause the display</td></tr>
<tr><td>Ctrl+M</td><td>Store the shown traces in memory</td></tr>
<tr><td>Alt+Left</td><td>Back to the previous settings</td></tr>
<tr><td>Ctrl+Q</td><td>Quit</td></tr>
<tr><td colspan=2><br><b>On the plot or chart</b></td></tr>
<tr><td>Click a marker's label or triangle<br>(on the chart, its flag)</td><td>Select it; drag to move it</td></tr>
<tr><td>Left / Right</td><td>Step the selected marker one point</td></tr>
<tr><td>Escape, or click outside</td><td>Select no marker</td></tr>
<tr><td colspan=2><br><b>In the traces grid</b></td></tr>
<tr><td>Click a swatch</td><td>Show or hide the trace</td></tr>
<tr><td>Right-click a swatch</td><td>Colour, remove</td></tr>
<tr><td>Click a marker column</td><td>Select the marker</td></tr>
</table>""")

    def update_back(self):
        has = len(self.history) > 1
        self.controls.back_button.setEnabled(has)
        self.back_action.setEnabled(has)
        if has:
            self.controls.back_button.setToolTip("Go back to " + self.describe(self.history[-2]))

    def fill_history_menu(self):
        self.history_menu.clear()
        for i in range(len(self.history) - 1, -1, -1):
            h = self.history[i]
            action = self.history_menu.addAction(self.describe(h))
            if i == len(self.history) - 1:
                action.setText(action.text() + "  (current)")
                action.setEnabled(False)
            else:
                action.triggered.connect(lambda _, i=i: self.go_to(i))
        if not self.history:
            self.history_menu.addAction("No history yet").setEnabled(False)

    def go_to(self, i):
        if 0 <= i < len(self.history) - 1:
            state = self.history[i]
            self.controls.pending = True
            self.controls.display(state["start"], state["stop"], state["points"])
            self.device.restore(state)
            if state.get("viewer_markers"):
                self.restoring = (state["start"], state["stop"], state["points"])
                self.markers = self.load_markers(state["viewer_markers"])
                self.rebuild_table()
            self.statusBar().showMessage("Back to " + self.describe(state), 5000)

    def set_paused(self, paused):
        self.device.paused = paused
        self.pause.setText("Resume" if paused else "Pause")

    # -- Markers

    @staticmethod
    def load_markers(saved):
        """Markers from settings: a list of frequencies (older) or of Marker fields."""
        markers = []
        for m in saved:
            if isinstance(m, (int, float)):
                markers.append(Marker(float(m)))
            elif isinstance(m, dict) and "freq" in m:
                markers.append(Marker(**{k: v for k, v in m.items() if k in Marker.__dataclass_fields__}))
        for m in markers:  # drop references that no longer point anywhere
            if m.ref is not None and not 0 <= m.ref < len(markers):
                m.ref = None
        return markers

    def marker_indices(self):
        if self.sweep is None:
            return []
        # A marker more than half a step outside the sweep is out of range
        freqs = self.sweep.freqs
        half = (freqs[-1] - freqs[0]) / (len(freqs) - 1) / 2 if len(freqs) > 1 else 0
        return [nearest_index(freqs, m.freq) if freqs[0] - half <= m.freq <= freqs[-1] + half else None
                for m in self.markers]

    def selected_marker(self):
        cols = self.table.selectionModel().selectedColumns()
        m = cols[0].column() - self.TRACE_COLS if cols else -1
        return m if 0 <= m < len(self.markers) else -1

    def select_marker(self, m):
        if 0 <= m < len(self.markers):
            self.table.selectColumn(m + self.TRACE_COLS)
        else:
            self.table.clearSelection()

    def selection_changed(self):
        cols = self.table.selectionModel().selectedColumns()
        if cols and not 0 <= cols[0].column() - self.TRACE_COLS < len(self.markers):
            self.table.clearSelection()  # a trace settings or comment column
        self.redraw()

    def add_marker(self):
        sel = self.selected_marker()
        if self.sweep:
            f = (self.sweep.freqs[0] + self.sweep.freqs[-1]) / 2
        else:
            f = self.markers[sel].freq if sel >= 0 else 0
        self.markers.append(Marker(f))
        self.rebuild_table()
        self.select_marker(len(self.markers) - 1)
        self.save_state()

    def remove_marker(self, sel=None):
        if sel is None:
            sel = self.selected_marker()
        if not 0 <= sel < len(self.markers):
            return
        del self.markers[sel]
        for m in self.markers:  # keep delta markers pointing at the same marker
            if m.ref == sel:
                m.ref = None
            elif m.ref is not None and m.ref > sel:
                m.ref -= 1
        self.rebuild_table()
        if self.markers:
            self.select_marker(min(sel, len(self.markers) - 1))
        self.save_state()

    def move_marker(self, sel, f):
        """Move a marker by hand; that stops it tracking a minimum or maximum."""
        m = self.markers[sel]
        m.freq = f
        if m.track:
            m.track, m.before_track = None, None
        self.refresh()

    def drag_marker(self, f):
        sel = self.selected_marker()
        if sel < 0:
            return
        self.move_marker(sel, self.sweep.freqs[nearest_index(self.sweep.freqs, f)])

    def step_marker(self, step):
        sel = self.selected_marker()
        if sel < 0 or self.sweep is None:
            return
        i = nearest_index(self.sweep.freqs, self.markers[sel].freq) + step
        i = max(0, min(len(self.sweep.freqs) - 1, i))
        self.move_marker(sel, self.sweep.freqs[i])

    def marker_typed(self, m, f):
        self.move_marker(m, f)
        self.save_state()

    def set_marker_ref(self, row, ref):
        self.markers[row].ref = ref
        self.rebuild_table()  # the Δf row appears or goes
        self.save_state()

    def set_marker_track(self, row, choice):
        """choice is 'min:<trace index>', 'max:<trace index>', 'stop' (stay on
        what the search found) or None (go back to where it was before)."""
        m = self.markers[row]
        if choice in (None, "stop"):
            if choice is None and m.track and m.before_track is not None:
                m.freq = m.before_track
            m.track, m.before_track = None, None
        else:
            mode, n = choice.split(":")
            if not m.track:
                m.before_track = m.freq
            m.track, m.track_trace = mode, int(n)
        self.refresh()
        self.save_state()

    def marker_menu(self, m, menu):
        """Fill the ▾ menu of marker m: Relative to, Search and Remove."""
        menu.clear()
        marker = self.markers[m]
        later = lambda f: lambda: QTimer.singleShot(0, f)  # after the menu has closed
        rel = menu.addMenu("Relative to")
        for k in [None] + [k for k in range(len(self.markers)) if k != m]:
            act = rel.addAction("None" if k is None else f"M{k + 1}  (show differences from it)")
            act.setCheckable(True)
            act.setChecked(marker.ref == k)
            act.triggered.connect(later(lambda k=k: self.set_marker_ref(m, k)))
        search = menu.addMenu("Search")
        choices = [("None (back to where it was)", None), ("Stop here", "stop")]
        for n, t in enumerate(self.traces.traces):
            if t.enabled and not is_chart(t) and not t.memory:
                choices += [(f"{mode.capitalize()} of {t.name} {t.fmt}", f"{mode}:{n}") for mode in ("min", "max")]
        current = f"{marker.track}:{marker.track_trace}" if marker.track else None
        for label, choice in choices:
            act = search.addAction(label)
            if choice != "stop":
                act.setCheckable(True)
                act.setChecked(choice == current)
            else:
                act.setEnabled(bool(marker.track))
            act.triggered.connect(later(lambda choice=choice: self.set_marker_track(m, choice)))
        menu.addSeparator()
        menu.addAction("Remove marker").triggered.connect(later(lambda: self.remove_marker(m)))

    def apply_tracking(self, values):
        """Move tracking markers to the minimum or maximum of their trace."""
        traces = self.traces.traces
        for m in self.markers:
            if not m.track:
                continue
            if not (0 <= m.track_trace < len(traces) and traces[m.track_trace].enabled
                    and not is_chart(traces[m.track_trace]) and not traces[m.track_trace].memory):
                m.track = None  # its trace went away, was hidden, became a chart or is a memory
                continue
            v = values[m.track_trace]
            finite = [k for k, x in enumerate(v) if math.isfinite(x)]
            if finite:
                pick = min if m.track == "min" else max
                m.freq = self.sweep.freqs[pick(finite, key=lambda k: v[k])]

    # -- Display

    def traces_changed(self):
        self.prune_memories()
        # The chart only when a trace uses it; the rectangular plot unless only charts are shown
        enabled = [t for t in self.traces.traces if t.enabled]
        self.chart.setVisible(any(is_chart(t) for t in enabled))
        self.plot.setVisible(not enabled or any(not is_chart(t) for t in enabled))
        self.refresh()
        self.save_state()

    def rebuild_table(self):
        """Lay out the grid: column 0 holds each trace's settings, then one
        column per marker. Row 0 is the markers' frequencies, then Δf if any
        marker is a delta, then one row per trace with its readings."""
        self.updating = True
        sel = self.selected_marker()
        self.table.setRowCount(0)  # also deletes the old row and cell widgets
        self.has_delta = any(m.ref is not None for m in self.markers)
        self.first_trace_row = 1 + self.has_delta
        rows = self.traces.make_rows()
        self.table.clearSpans()
        self.comment_col = self.TRACE_COLS + len(self.markers)
        self.table.setColumnCount(self.comment_col + 1)
        self.table.setRowCount(self.first_trace_row + len(rows))
        self.table.setHorizontalHeaderLabels(TraceRow.HEADINGS + [f"M{k + 1}" for k in range(len(self.markers))]
                                             + ["Comment"])
        # Rows only as tall as the text needs, with the boxes made to fit
        box = QFontMetrics(self.table.font()).height() + 4
        for r in rows:
            r.compact(box)
        height = box + 2
        self.table.verticalHeader().setMinimumSectionSize(height)
        self.table.verticalHeader().setDefaultSectionSize(height)

        def label(row, text):
            item = QTableWidgetItem(text)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 0, item)
            self.table.setSpan(row, 0, 1, self.TRACE_COLS)  # across the trace settings columns
        label(0, "Marker frequency (MHz)")
        if self.has_delta:
            label(1, "Δf from its reference")
        for k, row in enumerate(rows):
            for c, widget in enumerate(row.cells):
                self.table.setCellWidget(self.first_trace_row + k, c, widget)
            self.table.setCellWidget(self.first_trace_row + k, self.comment_col, row.comment)

        self.freq_edits = []
        for m in range(len(self.markers)):
            cell = QWidget()
            lay = QHBoxLayout(cell)
            lay.setContentsMargins(2, 0, 2, 0)
            lay.setSpacing(2)
            edit = MarkerFreqEdit(f"Frequency of M{m + 1}")
            edit.setFixedHeight(box)
            edit.entered.connect(lambda f, m=m: self.marker_typed(m, f))
            edit.invalid.connect(lambda msg: self.statusBar().showMessage(msg, 4000))
            edit.installEventFilter(self)  # clicking into it selects the marker
            menu_button = QToolButton(text="▾")
            menu_button.setFixedHeight(box)
            menu_button.setToolTip("Relative to, Search, Remove")
            menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu_button.setStyleSheet("QToolButton::menu-indicator { image: none; }")  # the ▾ is enough
            menu = QMenu(menu_button)
            menu.aboutToShow.connect(lambda m=m, menu=menu: self.marker_menu(m, menu))
            menu_button.setMenu(menu)
            lay.addWidget(edit, 1)
            lay.addWidget(menu_button)
            self.table.setCellWidget(0, m + self.TRACE_COLS, cell)
            self.freq_edits.append(edit)
            for r in range(1, self.table.rowCount()):
                item = QTableWidgetItem()
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r, m + self.TRACE_COLS, item)
        header = self.table.horizontalHeader()
        for c in range(self.TRACE_COLS):
            header.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        # The comment column takes the spare width; fit_marker_columns sizes it.
        # (Qt's Stretch mode here, with the marker columns resized on every
        # refresh, left the header's length corrupt and the readings undrawn.)
        header.setSectionResizeMode(self.comment_col, QHeaderView.ResizeMode.Fixed)
        for c in range(self.comment_col):  # heading items are reused: put back the centring
            self.table.horizontalHeaderItem(c).setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.horizontalHeaderItem(self.comment_col).setTextAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        # Tall enough to show every row (up to 8 traces; more scroll), so the
        # splitter above cannot squeeze rows out of sight
        shown = min(self.table.rowCount(), self.first_trace_row + 8)
        frame = 2 * self.table.frameWidth()
        scrollbar = self.table.horizontalScrollBar().sizeHint().height()
        self.table.setMinimumHeight(self.table.horizontalHeader().height() + shown * height + frame + scrollbar)
        if 0 <= sel < len(self.markers):
            self.select_marker(sel)
        self.updating = False
        self.refresh()

    TRACE_COLS = len(TraceRow.HEADINGS)  # trace settings come first, then a column per marker
    MARKER_COLUMN_MAX = 220  # pixels; longer readings are cut short

    def fit_marker_columns(self):
        """Each marker column as wide as its widest content, up to a limit."""
        header = self.table.horizontalHeader()
        # Only columns that exist: before the first rebuild the grid has none for
        # markers, and resizing a missing column corrupts the header for good
        for c in range(self.TRACE_COLS, min(self.TRACE_COLS + len(self.markers), self.table.columnCount())):
            header.setSectionResizeMode(c, QHeaderView.ResizeMode.Fixed)
            want = max(self.table.sizeHintForColumn(c), header.sectionSizeHint(c))
            width = min(self.MARKER_COLUMN_MAX, want + 4)
            if header.sectionSize(c) != width:
                self.table.setColumnWidth(c, width)
        if getattr(self, "comment_col", None) is not None and self.comment_col == self.table.columnCount() - 1:
            spare = self.table.viewport().width() - header.sectionPosition(self.comment_col)
            width = max(160, spare)
            if header.sectionSize(self.comment_col) != width:
                self.table.setColumnWidth(self.comment_col, width)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.FocusIn and obj in self.freq_edits:
            self.select_marker(self.freq_edits.index(obj))
        return super().eventFilter(obj, event)

    def refresh(self):
        traces = self.traces.traces
        values = [t.values(self.sweep_for(t)) for t in traces] if self.sweep else []
        trace_freqs = [self.sweep_for(t).freqs if t.memory else None for t in traces]
        if self.sweep:
            self.apply_tracking(values)
        indices = self.marker_indices()
        refs = [m.ref for m in self.markers]

        self.updating = True
        step = 0
        if self.sweep and len(self.sweep.freqs) > 1:
            freqs = self.sweep.freqs
            step = (freqs[-1] - freqs[0]) / (len(freqs) - 1)
        for c, m in enumerate(self.markers):
            header = self.table.horizontalHeaderItem(c + self.TRACE_COLS)
            if header is None or c >= len(self.freq_edits):
                continue
            # Header: name, and what it is relative to or searching for
            name = f"M{c + 1}"
            if m.ref is not None:
                name += f"  Δ M{m.ref + 1}"
            if m.track:
                tracked = self.traces.traces[m.track_trace] if m.track_trace < len(traces) else None
                name += f"  {m.track} {tracked.name if tracked else ''}"
            header.setText(name)
            i = indices[c] if self.sweep else None
            ri = indices[m.ref] if self.sweep and m.ref is not None else None
            edit = self.freq_edits[c]
            if i is not None:
                edit.set_value(self.sweep.freqs[i], fmt_measured(self.sweep.freqs[i], step))
                edit.setStyleSheet("")
            else:
                edit.set_value(m.freq)  # out of range: the frequency it was set to
                edit.setStyleSheet("color: gray;" if self.sweep else "")
            if self.has_delta:
                cell = self.table.item(1, c + self.TRACE_COLS)
                if m.ref is None or i is None or ri is None:
                    cell.setText("")
                else:
                    df = self.sweep.freqs[i] - self.sweep.freqs[ri]
                    cell.setText(("+" if df >= 0 else "-") + fmt_measured(abs(df), step))
            for k, t in enumerate(traces):
                cell = self.table.item(self.first_trace_row + k, c + self.TRACE_COLS)
                if cell is None:
                    continue
                cell.setForeground(QColor(t.colour).darker(200))
                v = values[k] if values else None
                j = self.reading_index(t, i, m.freq) if v is not None else None
                rj = (self.reading_index(t, ri, self.markers[m.ref].freq)
                      if v is not None and m.ref is not None else None)
                if not t.enabled or v is None:
                    cell.setText("")
                elif j is None:
                    cell.setText("out of range")
                elif m.ref is None:
                    cell.setText(format_value(t.fmt, v[j], dp=t.dp()))
                elif rj is None:
                    cell.setText("Δ —")
                else:
                    cell.setText(delta_text(t.fmt, v[j], v[rj], t.dp()))
        self.fit_marker_columns()
        self.updating = False
        self.plot.set_data(self.sweep, traces, values, indices, self.selected_marker(), refs, trace_freqs)
        self.chart.set_data(self.sweep, traces, values, indices, self.selected_marker(), refs, trace_freqs)
        self.note_state(viewer=[asdict(m) for m in self.markers])

    def redraw(self):
        refs = [m.ref for m in self.markers]
        self.plot.set_data(self.sweep, self.traces.traces, self.plot.values,
                           self.marker_indices(), self.selected_marker(), refs, self.plot.freqs)
        self.chart.set_data(self.sweep, self.traces.traces, self.plot.values,
                            self.marker_indices(), self.selected_marker(), refs, self.plot.freqs)

    def save_state(self):
        self.settings.setValue("traces", json.dumps([asdict(t) for t in self.traces.traces]))
        self.settings.setValue("markers", json.dumps([asdict(m) for m in self.markers]))

    def closeEvent(self, event):
        self.hide()  # a slow scan may take a while to finish; don't make the user wait
        self.save_state()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.saveState())
        self.settings.setValue("plots", self.plots.saveState())
        self.settings.setValue("snap_label", self.snap_label.text())
        self.device.stop()
        super().closeEvent(event)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="serial port (default: auto-detect)")
    args, qt_args = parser.parse_known_args()

    app = QApplication(sys.argv[:1] + qt_args)
    window = MainWindow(args.port)
    window.show()

    # Let Ctrl+C in the terminal close the app; the timer lets Python see it
    signal.signal(signal.SIGINT, lambda *_: window.close())
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(200)

    code = app.exec()
    if window.device.isRunning():
        os._exit(code)  # thread stuck on a hung device; Qt would abort on exit
    sys.exit(code)


if __name__ == "__main__":
    main()
